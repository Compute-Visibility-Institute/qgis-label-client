"""Serving byte ranges of stored imagery from a chunk cache, filled from signed URLs.

WHAT THIS IS FOR

QGIS reads a streamed image through GDAL's ``/vsicurl/`` from a local address the plugin
serves (:mod:`.imageryproxy`). Every range GDAL asks for arrives here. Chunks already in
the :class:`~.chunkcache.ChunkCache` are read from disk; the rest are fetched from storage
in as few range requests as possible, stored, and returned. GDAL only ever asks for the
header and the tiles of the pyramid level the current zoom needs, so the downloads follow
the zoom by construction rather than by a rule here.

WHO MAY READ

Only a signed-in account the API grants the image to. Each grant is an API call that
checks the caller's imagery access and returns a signed URL; it confirms access for one
hour (``trust_s``), after which the next read asks again, in the background.

* An image this computer has never opened is confirmed before a byte is served.
* An image already in the cache -- put there by this same account, because the plugin
  empties the cache on sign-out and on a change of account -- is served from the cache
  for the hour after its last confirmation, the same hour its signed URL was good for.
  Past that hour it is served while the session's first confirmation is still in flight,
  and not once that confirmation has failed. That is what lets a saved project open
  without waiting on the network on QGIS's main thread.
* If the API refuses -- access withdrawn, image gone -- the image's cached chunks are
  deleted at once and nothing more is served. Signing out stops every read.
* Downloading a missing chunk always needs a live grant.

A failed confirmation is remembered for a short while (:data:`HOLD_S`), so a refused or
unreachable API costs one call, not one per tile. A signed URL is a credential: it lives
in memory only, and no message raised from here contains one.

OBJECT VERSIONS

Chunks are keyed by the stored object's identity *and* version (storage generation or
ETag). If an image is replaced in place, the next confirmation or download notices,
drops the old chunks and raises :class:`ObjectChangedError`, so the plugin reopens the
layer rather than letting GDAL stitch tiles from two versions.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from .chunkcache import ChunkCache, object_id

#: Largest range one request may read. GDAL reads a COG tile by tile, a few hundred KB at a
#: time; a request for more than this is something trying to read the whole file, which is
#: exactly what streaming exists to avoid.
MAX_REQUEST_BYTES = 64 * 1024 * 1024

#: Renew a grant this long before it runs out, so no download races the expiry.
RENEW_MARGIN_S = 300

#: How long one confirmation from the API lets cached chunks be served.
TRUST_S = 3600

#: Longest a reader waits for another thread's download or confirmation. Below GDAL's own
#: HTTP timeout for the proxy (60 s), so the proxy answers before GDAL gives up on it.
INFLIGHT_WAIT_S = 45


# --- errors -----------------------------------------------------------------------------


class StreamError(Exception):
    """A read that cannot be served. ``status`` is what the local proxy answers with."""

    status = 502


class NotSignedInError(StreamError):
    status = 401


class NotPermittedError(StreamError):
    status = 403


class NotFoundError(StreamError):
    status = 404


class ObjectChangedError(StreamError):
    """The image was replaced on the server; the layer must be reopened."""

    status = 409


class RangeNotSatisfiableError(StreamError):
    status = 416


class UpstreamFailedError(StreamError):
    status = 502


class ClosedError(StreamError):
    status = 503


#: How long a failed confirmation stops further attempts, by kind of failure. A refusal
#: is cleared early by :meth:`StreamService.retry`, which the plugin calls on sign-in.
HOLD_S: dict[type[StreamError], float] = {
    NotPermittedError: 600,
    NotFoundError: 600,
    NotSignedInError: 30,
}
HOLD_DEFAULT_S = 15


def _recoverable(error: BaseException | None) -> bool:
    """A failure that says nothing about whether this account may see the image."""
    return isinstance(error, (UpstreamFailedError, NotSignedInError))


def _copy(error: BaseException) -> StreamError:
    """A fresh exception of the same kind, safe to raise on another thread."""
    if isinstance(error, StreamError):
        return type(error)(str(error))
    return UpstreamFailedError(f"{type(error).__name__}: {error}")


# --- the shapes passed in and out ------------------------------------------------------


@dataclass(frozen=True)
class AssetRef:
    """One derivative of one capture: what a streamed layer shows."""

    capture_id: str
    asset: str

    @property
    def key(self) -> str:
        return f"{self.capture_id}:{self.asset}"


@dataclass(frozen=True)
class Grant:
    """A signed URL for one asset, and what it identifies."""

    url: str = ""
    #: The stored object, e.g. ``gs://bucket/path.tif``: stable across signatures.
    identity: str = ""
    #: Seconds the URL is good for from when it was received. Measured on this machine's
    #: monotonic clock rather than compared with the server's expiry instant, so a wrong
    #: system clock cannot make every read look expired.
    lifetime_s: float | None = None

    def __repr__(self) -> str:  # never print the URL: it is the credential
        return f"Grant(identity={self.identity!r}, lifetime_s={self.lifetime_s!r})"


@dataclass(frozen=True)
class Upstream:
    """One storage response, already read."""

    status: int
    body: bytes = b""
    #: The object's full length, from ``Content-Range``; ``None`` when not sent.
    total: int | None = None
    #: Storage generation or ETag; empty when the server sent neither.
    version: str = ""


@dataclass(frozen=True)
class ObjectInfo:
    """What one asset currently is in storage. Persisted beside the cache; no credential."""

    identity: str
    size: int
    version: str
    oid: str

    def to_json(self, trusted_until: float) -> dict[str, Any]:
        return {
            "identity": self.identity,
            "size": self.size,
            "version": self.version,
            "oid": self.oid,
            "trusted_until": trusted_until,
        }

    @classmethod
    def from_json(cls, raw: Any) -> tuple[ObjectInfo, float] | None:
        if not isinstance(raw, dict):
            return None
        try:
            info = cls(
                identity=str(raw["identity"]),
                size=int(raw["size"]),
                version=str(raw.get("version") or ""),
                oid=str(raw["oid"]),
            )
            trusted_until = float(raw.get("trusted_until") or 0.0)
        except (KeyError, TypeError, ValueError):
            return None
        if info.size <= 0 or not info.oid:
            return None
        return info, trusted_until


Signer = Callable[[AssetRef], Grant]
Fetcher = Callable[[str, int, int], Upstream]
ProblemCallback = Callable[[AssetRef, StreamError], None]


@dataclass
class _State:
    """Everything known about one asset in this process. Guarded by the service lock."""

    info: ObjectInfo | None = None
    grant: Grant | None = None
    #: Monotonic time after which ``grant`` must not be used.
    deadline: float = 0.0
    #: Wall-clock time until which cached chunks may be served without asking again.
    trusted_until: float = 0.0
    #: A confirmation has completed in this process, successfully or not.
    attempted: bool = False
    attempt: threading.Event | None = None
    #: How the last confirmation failed; ``None`` after a success.
    error: StreamError | None = None
    held_until: float = 0.0
    #: The object changed under an open GDAL dataset. Nothing is served until the layer
    #: is reopened through :meth:`StreamService.prepare`, which clears this.
    reopen_needed: bool = False


@dataclass
class _Flight:
    event: threading.Event = field(default_factory=threading.Event)
    error: BaseException | None = None


# --- HTTP helpers ------------------------------------------------------------------------


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Parse a ``Range`` header against an object of ``size`` bytes.

    Returns ``(first, last)`` inclusive, or ``None`` when no range was asked for. One range
    only: GDAL sends parallel single-range requests, never a multipart one.
    """
    if header is None or not header.strip():
        return None
    unit, _, spec = header.strip().partition("=")
    if unit.strip().lower() != "bytes" or not spec.strip():
        raise RangeNotSatisfiableError("Only byte ranges are served.")
    if "," in spec:
        raise RangeNotSatisfiableError("Only one byte range per request is served.")
    first_text, dash, last_text = spec.strip().partition("-")
    if not dash:
        raise RangeNotSatisfiableError("Malformed byte range.")
    try:
        if not first_text.strip():
            suffix = int(last_text)
            if suffix <= 0:
                raise RangeNotSatisfiableError("Empty suffix range.")
            first, last = max(0, size - suffix), size - 1
        else:
            first = int(first_text)
            last = int(last_text) if last_text.strip() else size - 1
    except ValueError as exc:
        raise RangeNotSatisfiableError("Malformed byte range.") from exc
    if first < 0 or last < first or first >= size:
        raise RangeNotSatisfiableError("The byte range is outside the image.")
    return first, min(last, size - 1)


def content_range_total(header: str) -> int | None:
    """The complete length from ``Content-Range: bytes 0-99/1234``; ``None`` if absent."""
    _, _, total = (header or "").rpartition("/")
    total = total.strip()
    return int(total) if total.isdigit() else None


def _runs(indexes: Iterable[int]) -> list[list[int]]:
    """Group sorted chunk indexes into contiguous runs, one storage request each."""
    runs: list[list[int]] = []
    for index in sorted(indexes):
        if runs and index == runs[-1][-1] + 1:
            runs[-1].append(index)
        else:
            runs.append([index])
    return runs


def _background(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="cvi-imagery-confirm", daemon=True).start()


# --- the service -------------------------------------------------------------------------


class StreamService:
    """Byte-range reads of granted assets, through the chunk cache."""

    def __init__(
        self,
        cache: ChunkCache,
        signer: Signer,
        fetcher: Fetcher,
        *,
        signed_in: Callable[[], bool] | None = None,
        spawn: Callable[[Callable[[], None]], Any] | None = None,
        on_problem: ProblemCallback | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        max_request_bytes: int = MAX_REQUEST_BYTES,
        renew_margin_s: float = RENEW_MARGIN_S,
        trust_s: float = TRUST_S,
        inflight_wait_s: float = INFLIGHT_WAIT_S,
    ) -> None:
        self._cache = cache
        self._signer = signer
        self._fetcher = fetcher
        self._signed_in = signed_in or (lambda: True)
        self._spawn = spawn or _background
        self._on_problem = on_problem
        self._clock = clock
        self._wall = wall
        self._max_request = max_request_bytes
        self._margin = renew_margin_s
        self._trust = trust_s
        self._inflight_wait = inflight_wait_s
        self._lock = threading.Lock()
        self._states: dict[AssetRef, _State] = {}
        self._inflight: dict[tuple[str, int], _Flight] = {}
        # Bumped by reset() and close(). An answer to a question asked before must not be
        # stored after, even if it was already on its way when the reset happened.
        self._epoch = 0
        self._closed = False

    @property
    def cache(self) -> ChunkCache:
        return self._cache

    # --- lifecycle -------------------------------------------------------------------

    def reset(self) -> None:
        """Forget every grant and confirmation: the account or backend changed."""
        with self._lock:
            self._states.clear()
            self._epoch += 1

    def retry(self) -> None:
        """After a sign-in or renewal: let failed confirmations be tried again now."""
        with self._lock:
            for state in self._states.values():
                state.held_until = 0.0
                if state.error is not None:
                    state.error = None
                    state.attempted = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._states.clear()
            self._epoch += 1

    # --- public reads ------------------------------------------------------------------

    def check_open(self) -> None:
        """Raise unless streaming is running and somebody is signed in."""
        self._check_open()

    def size(self, ref: AssetRef) -> int:
        """The asset's length in bytes."""
        return self._readable(ref).size

    def prepare(self, ref: AssetRef) -> int:
        """Confirm access with the API now and wait for the answer. Never the main thread.

        Used before QGIS opens a layer on its main thread, so that open finds everything
        it needs already confirmed and cached.
        """
        self._check_open()
        with self._lock:
            state = self._state(ref)
            fresh = state.grant is not None and (state.trusted_until - self._wall() > self._margin)
        if not fresh:
            self._attempt(ref, wait=True)
        with self._lock:
            # The caller is about to open the layer afresh, with the current header.
            self._state(ref).reopen_needed = False
        return self._readable(ref).size

    def warm(self, ref: AssetRef) -> None:
        """Start confirming ``ref`` in the background if it needs it; never waits.

        Called for every streamed image of a project as it starts to load, so the opens
        QGIS then makes one by one on its main thread find their confirmations already
        under way together, rather than each waiting for its own in turn. Called too for
        an image drawn from memory, which reads nothing here and so would not have its
        access confirmed again.
        """
        with suppress(StreamError):
            self._check_open()
            with self._lock:
                state = self._state(ref)
                fresh = state.grant is not None and (
                    state.trusted_until - self._wall() > self._margin
                )
            if not fresh:
                self._attempt(ref, wait=False)

    def read(self, ref: AssetRef, first: int, last: int) -> bytes:
        """Bytes ``first..last`` inclusive, clamped to the end of the object."""
        if last < first:
            return b""
        if last - first + 1 > self._max_request:
            raise RangeNotSatisfiableError(
                "That read is larger than streaming allows; the image is read by tile."
            )
        info = self._readable(ref)
        if first >= info.size:
            raise RangeNotSatisfiableError("The byte range is outside the image.")
        last = min(last, info.size - 1)
        chunk = self._cache.chunk_size
        low, high = first // chunk, last // chunk
        pieces: dict[int, bytes] = {}
        missing: list[int] = []
        for index in range(low, high + 1):
            data = self._cached(info, index)
            if data is None:
                missing.append(index)
            else:
                pieces[index] = data
        if missing:
            pieces.update(self._fill(ref, info, missing))
        joined = b"".join(pieces[index] for index in range(low, high + 1))
        offset = first - low * chunk
        return joined[offset : offset + (last - first + 1)]

    # --- confirmation -------------------------------------------------------------------

    def _check_open(self) -> None:
        if self._closed:
            raise ClosedError("Imagery streaming has stopped.")
        if not self._signed_in():
            raise NotSignedInError("Sign in to the CVI Label Client to see streamed imagery.")

    def _state(self, ref: AssetRef) -> _State:
        """The state for ``ref``, loading what an earlier session saved. Lock held."""
        state = self._states.get(ref)
        if state is None:
            state = self._states[ref] = _State()
            loaded = ObjectInfo.from_json(self._cache.get_meta(ref.key))
            if loaded is not None:
                state.info, trusted_until = loaded
                # A clock set back cannot stretch a saved confirmation beyond one period.
                state.trusted_until = min(trusted_until, self._wall() + self._trust)
        return state

    def _readable(self, ref: AssetRef) -> ObjectInfo:
        """What ``ref`` is, if its bytes may be served now; raises otherwise."""
        self._check_open()
        with self._lock:
            state = self._state(ref)
            if state.reopen_needed:
                # The open GDAL dataset holds the old header: serve nothing, ask nothing,
                # until the layer is reopened through prepare().
                raise ObjectChangedError("The image was replaced on the server.")
            info = state.info
        if info is None:
            # Never opened on this computer, or dropped: confirm before serving anything.
            self._attempt(ref, wait=True)
        else:
            self._confirm_in_background(ref)
        with self._lock:
            state = self._state(ref)
            if state.reopen_needed:
                raise ObjectChangedError("The image was replaced on the server.")
            info = state.info
            trusted = state.trusted_until > self._wall()
            # Pending: nothing has answered yet in this process, or the confirmation
            # that is answering now follows a success -- the hour simply ran out.
            pending = not state.attempted or (state.attempt is not None and state.error is None)
            error = state.error
        if info is None:
            raise _copy(error) if error else UpstreamFailedError("The image could not be opened.")
        if trusted or pending:
            return info
        raise _copy(error) if error else NotSignedInError("Access to this image is not confirmed.")

    def _confirm_in_background(self, ref: AssetRef) -> None:
        with self._lock:
            state = self._state(ref)
            due = state.grant is None or state.trusted_until - self._wall() < self._margin
            idle = state.attempt is None and self._clock() >= state.held_until
        if due and idle:
            self._attempt(ref, wait=False)

    def _attempt(self, ref: AssetRef, *, wait: bool) -> None:
        """Ask the API for a grant and check it against storage; optionally wait.

        One attempt per asset at a time: a second caller waits for the first one's answer.
        While a failure is held, the held error is raised without asking again.
        """
        with self._lock:
            state = self._state(ref)
            event = state.attempt
            epoch = self._epoch
            starting = event is None
            if starting:
                if self._clock() < state.held_until:
                    if wait:
                        raise _copy(state.error or UpstreamFailedError("Not available yet."))
                    return
                event = state.attempt = threading.Event()
        if starting:
            if wait:
                self._run_attempt(ref, event, epoch)
            else:
                try:
                    self._spawn(lambda: self._run_attempt(ref, event, epoch))
                except Exception:  # noqa: BLE001 - e.g. a pool already shut down
                    # Never leave the attempt marked as running with nobody running it.
                    self._run_attempt(ref, event, epoch)
        if not wait:
            return
        if not event.wait(self._inflight_wait):
            raise UpstreamFailedError("Timed out confirming access to the image.")
        with self._lock:
            if epoch != self._epoch:
                raise NotSignedInError("The sign-in changed while the image was opening.")
            error = self._state(ref).error
        if error is not None:
            raise _copy(error)

    def _run_attempt(self, ref: AssetRef, event: threading.Event, epoch: int) -> None:
        generation = self._cache.generation
        chunk = self._cache.chunk_size
        info: ObjectInfo | None = None
        grant: Grant | None = None
        error: StreamError | None = None
        refused = False
        try:
            try:
                grant = self._signer(ref)
            except (NotPermittedError, NotFoundError) as exc:
                # The API itself said no: this account may not have this image.
                error, refused = exc, True
            except StreamError as exc:
                error = exc
            if error is None and grant is not None:
                try:
                    info, body = self._validate(grant, chunk)
                except StreamError as exc:
                    error = exc
                else:
                    first = body[:chunk]
                    if len(first) == min(chunk, info.size):
                        self._cache.put(info.oid, 0, first, generation=generation)
        except Exception as exc:  # noqa: BLE001 - an attempt must always finish its event
            error = UpstreamFailedError(f"{type(exc).__name__}: {exc}")
        finally:
            changed: ObjectInfo | None = None
            dropped: ObjectInfo | None = None
            trusted_until = 0.0
            current = False
            with self._lock:
                state = self._states.get(ref)
                current = epoch == self._epoch and not self._closed and state is not None
                if current and state is not None:
                    state.attempted = True
                    if error is None and info is not None and grant is not None:
                        if state.info is not None and state.info.oid != info.oid:
                            changed = state.info
                            state.reopen_needed = True
                        state.info, state.grant = info, grant
                        state.deadline = self._clock() + (grant.lifetime_s or self._trust)
                        state.trusted_until = trusted_until = self._wall() + self._trust
                        state.error, state.held_until = None, 0.0
                    else:
                        error = error or UpstreamFailedError("The image could not be opened.")
                        state.error = error
                        state.held_until = self._clock() + HOLD_S.get(type(error), HOLD_DEFAULT_S)
                        if refused:
                            dropped, state.info, state.grant = state.info, None, None
                            state.trusted_until = 0.0
                if state is not None and state.attempt is event:
                    state.attempt = None
            event.set()
        if not current:
            return
        if info is not None and error is None:
            self._cache.put_meta(ref.key, info.to_json(trusted_until), generation=generation)
        if changed is not None:
            self._cache.drop_object(changed.oid)
            self._report(ref, ObjectChangedError("The image was replaced on the server."))
        if dropped is not None or refused:
            if dropped is not None:
                self._cache.drop_object(dropped.oid)
            self._cache.drop_meta(ref.key)
        if error is not None:
            self._report(ref, error)

    def _validate(self, grant: Grant, chunk: int) -> tuple[ObjectInfo, bytes]:
        """Fetch the first chunk with a fresh grant: proves it works, learns the version."""
        upstream = self._fetcher(grant.url, 0, chunk - 1)
        if upstream.status == 416:
            raise NotFoundError("The stored image is empty.")
        self._raise_for(upstream)
        body = upstream.body
        if upstream.status == 200:
            size = len(body)
        elif upstream.total is not None:
            size = upstream.total
        else:
            raise UpstreamFailedError("Storage did not report the image's size.")
        if size <= 0:
            raise NotFoundError("The stored image is empty.")
        identity = grant.identity or "unnamed"
        oid = object_id(f"{identity}#{upstream.version or f'size={size}'}")
        return ObjectInfo(identity, size, upstream.version, oid), body

    def _report(self, ref: AssetRef, error: StreamError) -> None:
        if self._on_problem is not None:
            with suppress(Exception):
                self._on_problem(ref, error)

    # --- downloads ---------------------------------------------------------------------

    def _expected(self, info: ObjectInfo, index: int) -> int:
        chunk = self._cache.chunk_size
        return max(0, min(chunk, info.size - index * chunk))

    def _cached(self, info: ObjectInfo, index: int) -> bytes | None:
        data = self._cache.get(info.oid, index)
        if data is not None and len(data) != self._expected(info, index):
            # A chunk of the wrong length is corrupt or from a different layout.
            self._cache.forget(info.oid, index)
            return None
        return data

    def _grant_for_download(self, ref: AssetRef, info: ObjectInfo) -> Grant:
        """A grant that can download ``info`` now, renewing it if it is about to expire."""
        for _attempt in range(2):
            with self._lock:
                state = self._state(ref)
                epoch = self._epoch
                if state.info is None and state.error is not None:
                    raise _copy(state.error)
                if state.info is None or state.info.oid != info.oid or state.reopen_needed:
                    raise ObjectChangedError("The image was replaced on the server.")
                grant, deadline = state.grant, state.deadline
                held = self._clock() < state.held_until
                error = state.error
            now = self._clock()
            if grant is not None and now < deadline - self._margin:
                return grant
            if held:
                if grant is not None and now < deadline and _recoverable(error):
                    return grant
                raise _copy(error or UpstreamFailedError("Not available yet."))
            try:
                self._attempt(ref, wait=True)
            except StreamError as exc:
                # A renewal that failed for a passing reason is no reason to stop using a
                # URL that still works. A refusal, a sign-out or a change of account is.
                if (
                    _recoverable(exc)
                    and grant is not None
                    and self._clock() < deadline
                    and self._still_current(ref, info, epoch)
                ):
                    return grant
                raise
        raise UpstreamFailedError("Could not get access to the image.")

    def _still_current(self, ref: AssetRef, info: ObjectInfo, epoch: int) -> bool:
        """Nothing has withdrawn ``info`` since ``epoch``: same sign-in, same object."""
        if not self._signed_in():
            return False
        with self._lock:
            state = self._states.get(ref)
            return (
                not self._closed
                and epoch == self._epoch
                and state is not None
                and state.info is not None
                and state.info.oid == info.oid
                and not state.reopen_needed
            )

    def _expire(self, ref: AssetRef, grant: Grant) -> None:
        with self._lock:
            state = self._states.get(ref)
            if state is not None and state.grant is grant:
                state.deadline = 0.0

    def _object_changed(self, ref: AssetRef, info: ObjectInfo) -> ObjectChangedError:
        with self._lock:
            state = self._states.get(ref)
            if state is not None and state.info is not None and state.info.oid == info.oid:
                state.info, state.grant, state.deadline = None, None, 0.0
                state.trusted_until = 0.0
                state.reopen_needed = True
        self._cache.drop_object(info.oid)
        self._cache.drop_meta(ref.key)
        return ObjectChangedError("The image was replaced on the server.")

    def _fill(self, ref: AssetRef, info: ObjectInfo, missing: list[int]) -> dict[int, bytes]:
        """Fetch missing chunks, sharing downloads already in flight on other threads."""
        claimed: list[int] = []
        waiting: list[tuple[int, _Flight]] = []
        with self._lock:
            for index in missing:
                key = (info.oid, index)
                flight = self._inflight.get(key)
                if flight is None:
                    self._inflight[key] = _Flight()
                    claimed.append(index)
                else:
                    waiting.append((index, flight))
        pieces: dict[int, bytes] = {}
        failure: BaseException | None = None
        try:
            # Another thread may have stored a chunk between this thread's cache miss and
            # its claim; look once more rather than download it twice.
            to_fetch: list[int] = []
            for index in claimed:
                data = self._cached(info, index)
                if data is None:
                    to_fetch.append(index)
                else:
                    pieces[index] = data
            for run in _runs(to_fetch):
                pieces.update(self._fetch_run(ref, info, run[0], run[-1]))
        except BaseException as exc:
            failure = exc
            raise
        finally:
            with self._lock:
                for index in claimed:
                    flight = self._inflight.pop((info.oid, index), None)
                    if flight is not None:
                        flight.error = None if index in pieces else failure
                        flight.event.set()
        for index, flight in waiting:
            if not flight.event.wait(self._inflight_wait):
                raise UpstreamFailedError("Timed out waiting for the same part of the image.")
            if flight.error is not None:
                # The download this thread waited for failed; asking again at once would
                # only repeat the failure.
                raise _copy(flight.error)
            data = self._cached(info, index)
            if data is None:
                # The cache could not keep it (no space, or cleared). Fetch it here.
                data = self._fetch_run(ref, info, index, index)[index]
            pieces[index] = data
        return pieces

    def _fetch_run(self, ref: AssetRef, info: ObjectInfo, low: int, high: int) -> dict[int, bytes]:
        chunk = self._cache.chunk_size
        generation = self._cache.generation
        version = self._cache.object_generation(info.oid)
        with self._lock:
            epoch = self._epoch
        first = low * chunk
        last = min((high + 1) * chunk, info.size) - 1
        upstream = Upstream(0)
        for attempt in range(2):
            grant = self._grant_for_download(ref, info)
            upstream = self._fetcher(grant.url, first, last)
            if upstream.status in (400, 401, 403) and attempt == 0:
                # Expired or revoked signature: renew through the API, which checks the
                # caller's access again before signing anything.
                self._expire(ref, grant)
                continue
            self._raise_for(upstream)
            break
        body = upstream.body
        if upstream.status == 200:
            # Storage ignored the range and sent everything; keep the part asked for.
            if len(body) != info.size:
                raise self._object_changed(ref, info)
            body = body[first : last + 1]
        if (info.version and upstream.version and upstream.version != info.version) or (
            upstream.total is not None and upstream.total != info.size
        ):
            raise self._object_changed(ref, info)
        if len(body) != last - first + 1:
            raise UpstreamFailedError("Storage returned fewer bytes than requested.")
        if not self._still_current(ref, info, epoch):
            # Refused, signed out or replaced while this download was in flight: neither
            # keep nor serve what it brought back.
            raise self._withdrawn(ref)
        pieces: dict[int, bytes] = {}
        for index in range(low, high + 1):
            start = (index - low) * chunk
            piece = body[start : start + chunk]
            self._cache.put(
                info.oid, index, piece, generation=generation, object_generation=version
            )
            pieces[index] = piece
        return pieces

    def _withdrawn(self, ref: AssetRef) -> StreamError:
        """Why an asset that was readable a moment ago no longer is."""
        if self._closed:
            return ClosedError("Imagery streaming has stopped.")
        if not self._signed_in():
            return NotSignedInError("Sign in to the CVI Label Client to see streamed imagery.")
        with self._lock:
            state = self._states.get(ref)
            error = state.error if state is not None else None
        if state is None:
            return NotSignedInError("The sign-in changed while the image was being read.")
        if state.info is None and error is not None:
            return _copy(error)
        return ObjectChangedError("The image was replaced on the server.")

    @staticmethod
    def _raise_for(upstream: Upstream) -> None:
        status = upstream.status
        if status in (200, 206):
            return
        if status == 404:
            raise NotFoundError("The image is no longer in storage.")
        if status in (400, 401, 403):
            raise UpstreamFailedError("Storage refused the signed URL for this image.")
        if status == 416:
            raise RangeNotSatisfiableError("The byte range is outside the image.")
        raise UpstreamFailedError(f"Storage answered HTTP {status}.")
