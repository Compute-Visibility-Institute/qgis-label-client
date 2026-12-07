"""A size-capped, least-recently-used cache of imagery byte ranges on local disk.

WHY CHUNKS AND NOT FILES

A streamed image is never downloaded whole. GDAL reads a Cloud-Optimized GeoTIFF by byte
range: the header, then only the tiles of the one pyramid level that matches the current
zoom, and only the tiles in view. This cache stores exactly those ranges, cut into
fixed-size, aligned chunks, so a second visit to the same place at the same zoom is read
from disk instead of from storage -- and a 1.1 GB analysis COG costs a few megabytes of
cache for the campus somebody is actually labeling.

THE BUDGET IS A HARD CEILING

Every write evicts least-recently-used chunks until the total is back under the budget.
Recency survives a QGIS restart because it is the chunk file's modification time, which a
cache hit touches. Nothing here knows what the bytes are; the caller names each chunk by an
object id that already encodes which object, and which version of it, the bytes came from.

LICENSED PIXELS, SO THE CACHE IS PRIVATE, OWNED AND DISPOSABLE

Directories are created owner-only. The cache records which account filled it
(:meth:`ChunkCache.bind_owner`) and empties itself for any other. :meth:`ChunkCache.clear`
removes everything under the cache directory, and bumps a generation number: a download
that started before the clear and finishes after it is not written. The plugin clears it
on sign-out. A failed write is never an error: caching is an optimisation, and a full disk
must cost speed, not imagery.

Beside the chunks, a small JSON file per asset records what the stored object was -- its
size, version and when access to it was last confirmed -- so a saved project reopens
without a network round trip. It holds no credential.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
from collections import OrderedDict
from contextlib import suppress
from pathlib import Path
from typing import Any

#: Bytes per chunk. Large enough that one storage round trip fetches a useful amount --
#: neighbouring COG tiles sit next to each other in the file -- and small enough that a
#: 16 KB header read does not drag in megabytes.
DEFAULT_CHUNK_SIZE = 256 * 1024

#: The default ceiling: 1 GiB.
DEFAULT_BUDGET_BYTES = 1024 * 1024 * 1024

#: Bumped if the chunk layout ever changes, so an old layout is ignored, not misread.
_LAYOUT = "v1"
_META = "meta"
_OWNER = "owner"
_SUFFIX = ".chunk"
_TEMPORARY = ".tmp"

#: A temporary file older than this was abandoned by a crash. Younger ones may belong to
#: another QGIS process writing into the same profile right now.
_ABANDONED_S = 3600


def object_id(identity: str) -> str:
    """A filesystem-safe name for one version of one stored object."""
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:40]


def _write_atomically(directory: Path, target: Path, data: bytes) -> bool:
    temporary = ""
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        handle, temporary = tempfile.mkstemp(dir=directory, suffix=_TEMPORARY)
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        # Atomic: a reader sees the old file or the new one, never half of either.
        os.replace(temporary, target)
    except OSError:
        if temporary:
            with suppress(OSError):
                os.unlink(temporary)
        return False
    return True


class ChunkCache:
    """Thread-safe LRU of ``(object id, chunk index) -> bytes`` under a byte budget."""

    def __init__(
        self,
        root: Path | str,
        budget_bytes: int = DEFAULT_BUDGET_BYTES,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> None:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        self.base = Path(root)
        self.root = self.base / _LAYOUT
        self.chunk_size = int(chunk_size)
        self._budget = max(0, int(budget_bytes))
        self._lock = threading.Lock()
        self._index: OrderedDict[tuple[str, int], int] = OrderedDict()
        self._total = 0
        self._loaded = False
        self._generation = 0
        # Per object: bumped by drop_object, so a download of an object that was dropped
        # while it was in flight is not written back.
        self._object_generations: dict[str, int] = {}

    # --- public ---------------------------------------------------------------------

    @property
    def budget_bytes(self) -> int:
        return self._budget

    @property
    def generation(self) -> int:
        """Changes on every :meth:`clear`. Pass it to writes that started before one."""
        return self._generation

    def object_generation(self, oid: str) -> int:
        """Changes whenever ``oid`` is dropped. Pass it to writes of that object."""
        with self._lock:
            return self._object_generations.get(oid, 0)

    def set_budget(self, budget_bytes: int) -> None:
        with self._lock:
            self._budget = max(0, int(budget_bytes))
            self._ensure_loaded()
            self._evict()

    def usage(self) -> int:
        """Bytes currently held."""
        with self._lock:
            self._ensure_loaded()
            return self._total

    def get(self, oid: str, index: int) -> bytes | None:
        key = (oid, index)
        with self._lock:
            self._ensure_loaded()
            if key not in self._index:
                return None
            self._index.move_to_end(key)
        path = self._path(oid, index)
        try:
            data = path.read_bytes()
        except OSError:
            # Evicted by another thread between the lookup and the read, or removed by
            # hand. Either way it is a miss, and the index must stop claiming otherwise.
            self.forget(oid, index)
            return None
        # Recency for the next session. Best effort: a read-only file system still serves.
        with suppress(OSError):
            os.utime(path)
        return data

    def put(
        self,
        oid: str,
        index: int,
        data: bytes,
        *,
        generation: int | None = None,
        object_generation: int | None = None,
    ) -> None:
        """Store one chunk, unless the cache or the object was dropped since the
        generations passed in were read."""
        size = len(data)
        with self._lock:
            # Before writing: a first scan that ran after the write would count it twice.
            self._ensure_loaded()
            if (
                self._stale(generation, oid, object_generation)
                or self._budget <= 0
                or size > self._budget
            ):
                return
        path = self._path(oid, index)
        if not _write_atomically(self.root / oid, path, data):
            return
        key = (oid, index)
        with self._lock:
            if self._stale(generation, oid, object_generation):
                # Cleared while this chunk was being written: it must not survive.
                with suppress(OSError):
                    path.unlink()
                with suppress(OSError):
                    path.parent.rmdir()
                return
            previous = self._index.pop(key, None)
            if previous is not None:
                self._total -= previous
            self._index[key] = size
            self._total += size
            self._evict()

    def forget(self, oid: str, index: int) -> None:
        """Drop one chunk, for example one that failed a length check."""
        with self._lock:
            size = self._index.pop((oid, index), None)
            if size is not None:
                self._total -= size
        with suppress(OSError):
            self._path(oid, index).unlink()

    def drop_object(self, oid: str) -> None:
        """Drop every chunk of one object version: the object changed or was refused."""
        with self._lock:
            self._ensure_loaded()
            self._object_generations[oid] = self._object_generations.get(oid, 0) + 1
            for key in [key for key in self._index if key[0] == oid]:
                self._total -= self._index.pop(key)
            shutil.rmtree(self.root / oid, ignore_errors=True)

    def clear(self) -> None:
        """Remove everything under the cache directory, chunks and metadata alike."""
        with self._lock:
            self._generation += 1
            self._index.clear()
            self._total = 0
            self._loaded = True
            shutil.rmtree(self.base, ignore_errors=True)

    def bind_owner(self, owner: str) -> bool:
        """Record who fills this cache; clear it first if somebody else did. True if cleared."""
        path = self.base / _OWNER
        try:
            previous = path.read_text(encoding="utf-8").strip()
        except OSError:
            previous = None
        cleared = False
        if previous is not None and previous != owner:
            self.clear()
            cleared = True
        elif previous is None and self.root.exists():
            # Chunks with no recorded owner cannot be attributed to this account.
            self.clear()
            cleared = True
        if previous != owner:
            _write_atomically(self.base, path, owner.encode("utf-8"))
        return cleared

    # --- metadata ---------------------------------------------------------------------

    def _meta_path(self, key: str) -> Path:
        return self.base / _META / f"{object_id(key)}.json"

    def get_meta(self, key: str) -> Any:
        try:
            return json.loads(self._meta_path(key).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def put_meta(self, key: str, value: Any, *, generation: int | None = None) -> None:
        with self._lock:
            if self._stale(generation):
                return
        path = self._meta_path(key)
        if not _write_atomically(path.parent, path, json.dumps(value).encode("utf-8")):
            return
        with self._lock:
            if self._stale(generation):
                with suppress(OSError):
                    path.unlink()

    def drop_meta(self, key: str) -> None:
        with suppress(OSError):
            self._meta_path(key).unlink()

    # --- internals (call with the lock held) ------------------------------------------

    def _stale(
        self, generation: int | None, oid: str = "", object_generation: int | None = None
    ) -> bool:
        if generation is not None and generation != self._generation:
            return True
        return object_generation is not None and object_generation != self._object_generations.get(
            oid, 0
        )

    def _path(self, oid: str, index: int) -> Path:
        return self.root / oid / f"{index}{_SUFFIX}"

    def _ensure_loaded(self) -> None:
        """Rebuild the index from disk once per process, oldest first."""
        if self._loaded:
            return
        self._loaded = True
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            directories = [path for path in self.root.iterdir() if path.is_dir()]
        except OSError:
            return
        abandoned = time.time() - _ABANDONED_S
        entries: list[tuple[float, str, int, int]] = []
        for directory in directories:
            try:
                children = list(directory.iterdir())
            except OSError:
                continue
            for path in children:
                if path.name.endswith(_TEMPORARY):
                    with suppress(OSError):
                        if path.stat().st_mtime < abandoned:
                            path.unlink()
                    continue
                if not path.name.endswith(_SUFFIX):
                    continue
                try:
                    index = int(path.name[: -len(_SUFFIX)])
                    stat = path.stat()
                except (ValueError, OSError):
                    continue
                entries.append((stat.st_mtime, directory.name, index, stat.st_size))
        entries.sort()
        for _mtime, oid, index, size in entries:
            self._index[(oid, index)] = size
            self._total += size
        self._evict()

    def _evict(self) -> None:
        while self._total > self._budget and self._index:
            (oid, index), size = self._index.popitem(last=False)
            self._total -= size
            with suppress(OSError):
                self._path(oid, index).unlink()
            # Fails, harmlessly, while the directory still holds other chunks.
            with suppress(OSError):
                (self.root / oid).rmdir()
