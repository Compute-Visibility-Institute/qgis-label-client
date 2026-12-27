"""Streamed imagery: the chunk cache, the range service, sources and the loopback handler.

No imagery and no network: storage is a byte string in memory, the API is a function that
hands out fake signatures, and the HTTP handler is driven over a socket pair.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from qgis_label_client.core import imagerysource as rules
from qgis_label_client.core.chunkcache import ChunkCache
from qgis_label_client.core.imageryproxy import ImageryProxy, _Handler
from qgis_label_client.core.streaming import (
    AssetRef,
    Grant,
    NotPermittedError,
    NotSignedInError,
    ObjectChangedError,
    RangeNotSatisfiableError,
    StreamService,
    Upstream,
    UpstreamFailedError,
    parse_range,
)

CHUNK = 1024
REF = AssetRef("2c8aecc6-d81b-4280-9140-6e23d782a212", "visual")


class Storage:
    """An object in a bucket, readable only with a signature the fake API issued."""

    def __init__(self, data: bytes, version: str = "1", delay: float = 0.0) -> None:
        self.data, self.version, self.delay = data, version, delay
        self.valid: set[str] = set()
        self.calls: list[tuple[str, int, int]] = []
        self._lock = threading.Lock()

    def fetch(self, url: str, first: int, last: int) -> Upstream:
        with self._lock:
            self.calls.append((url, first, last))
        if self.delay:
            time.sleep(self.delay)
        if url not in self.valid:
            return Upstream(403)
        if first >= len(self.data):
            return Upstream(416)
        last = min(last, len(self.data) - 1)
        return Upstream(206, self.data[first : last + 1], len(self.data), self.version)


class Api:
    """Signs URLs while it allows access; refuses with ``error`` otherwise."""

    def __init__(self, storage: Storage, lifetime_s: float = 3600) -> None:
        self.storage, self.lifetime_s = storage, lifetime_s
        self.calls = 0
        self.count = 0
        self.error: Exception | None = None
        self.accepted = True
        #: Runs at the start of every call: something else happening meanwhile.
        self.on_call = None

    def __call__(self, ref: AssetRef) -> Grant:
        self.calls += 1
        if self.on_call is not None:
            self.on_call()
        if self.error is not None:
            raise self.error
        self.count += 1
        url = f"https://storage.example/object.tif?sig={self.count}"
        if self.accepted:
            self.storage.valid.add(url)
        return Grant(url=url, identity="gs://bucket/object.tif", lifetime_s=self.lifetime_s)


class Deferred:
    """A ``spawn`` that keeps background work until the test runs it."""

    def __init__(self) -> None:
        self.pending: list = []

    def __call__(self, work) -> None:
        self.pending.append(work)

    def run(self) -> None:
        pending, self.pending = self.pending, []
        for work in pending:
            work()


def _data(size: int = 10 * CHUNK + 300) -> bytes:
    return bytes((index * 7) % 251 for index in range(size))


def _service(tmp_path, storage, api=None, **kwargs) -> tuple[StreamService, Api]:
    api = api or Api(storage)
    cache = ChunkCache(tmp_path / "cache", chunk_size=CHUNK)
    kwargs.setdefault("spawn", lambda work: work())
    return StreamService(cache, api, storage.fetch, **kwargs), api


# --- the chunk cache -----------------------------------------------------------------------


def test_the_cache_evicts_the_least_recently_used_chunk_past_its_budget(tmp_path):
    cache = ChunkCache(tmp_path, budget_bytes=30, chunk_size=10)
    for index in range(3):
        cache.put("obj", index, bytes([index]) * 10)
    assert cache.get("obj", 0) == bytes([0]) * 10  # now the most recent
    cache.put("obj", 3, b"3" * 10)
    assert cache.get("obj", 1) is None
    assert cache.get("obj", 0) is not None
    assert cache.usage() == 30


def test_the_cache_and_its_recency_survive_a_restart(tmp_path):
    cache = ChunkCache(tmp_path, budget_bytes=100, chunk_size=10)
    for index in range(3):
        cache.put("obj", index, bytes([index]) * 10)
    base = time.time() - 100
    for index, age in ((0, 3), (1, 1), (2, 2)):  # chunk 1 is the oldest
        os.utime(cache.root / "obj" / f"{index}.chunk", (base + age, base + age))
    reopened = ChunkCache(tmp_path, budget_bytes=20, chunk_size=10)
    assert reopened.usage() == 20
    assert reopened.get("obj", 1) is None
    assert reopened.get("obj", 0) == bytes([0]) * 10


def test_only_abandoned_temporary_files_are_removed(tmp_path):
    cache = ChunkCache(tmp_path, chunk_size=10)
    cache.put("obj", 0, b"x" * 10)
    abandoned = cache.root / "obj" / "old.tmp"
    in_progress = cache.root / "obj" / "new.tmp"
    abandoned.write_bytes(b"partial")
    in_progress.write_bytes(b"partial")
    two_hours_ago = time.time() - 7200
    os.utime(abandoned, (two_hours_ago, two_hours_ago))
    reopened = ChunkCache(tmp_path, chunk_size=10)
    assert reopened.usage() == 10
    assert not abandoned.exists()
    assert in_progress.exists()  # may be another QGIS process writing right now


def test_clearing_removes_chunks_and_metadata(tmp_path):
    cache = ChunkCache(tmp_path / "cache", chunk_size=10)
    cache.put("a", 0, b"a" * 10)
    cache.put("b", 0, b"b" * 10)
    cache.put_meta("a", {"size": 10})
    cache.drop_object("a")
    assert cache.get("a", 0) is None and cache.get("b", 0) is not None
    cache.clear()
    assert cache.usage() == 0
    assert cache.get_meta("a") is None
    assert not (tmp_path / "cache").exists()


def test_a_download_that_finishes_after_a_clear_is_not_kept(tmp_path):
    cache = ChunkCache(tmp_path, chunk_size=10)
    generation = cache.generation
    cache.clear()
    cache.put("obj", 0, b"x" * 10, generation=generation)
    cache.put_meta("obj", {"size": 10}, generation=generation)
    assert cache.get("obj", 0) is None
    assert cache.get_meta("obj") is None
    assert not (cache.root / "obj" / "0.chunk").exists()


def test_another_accounts_cache_is_deleted_before_use(tmp_path):
    cache = ChunkCache(tmp_path, chunk_size=10)
    assert cache.bind_owner("alice") is False
    cache.put("obj", 0, b"x" * 10)
    assert cache.bind_owner("alice") is False
    assert cache.get("obj", 0) is not None
    assert cache.bind_owner("bob") is True
    assert cache.get("obj", 0) is None


def test_dropping_an_image_discards_its_downloads_in_flight(tmp_path):
    cache = ChunkCache(tmp_path, chunk_size=10)
    version = cache.object_generation("obj")
    cache.drop_object("obj")  # refused while a download was on its way
    cache.put("obj", 0, b"x" * 10, object_generation=version)
    assert cache.get("obj", 0) is None
    cache.put("obj", 0, b"x" * 10, object_generation=cache.object_generation("obj"))
    assert cache.get("obj", 0) is not None


def test_a_zero_budget_caches_nothing(tmp_path):
    cache = ChunkCache(tmp_path, budget_bytes=0, chunk_size=10)
    cache.put("obj", 0, b"x" * 10)
    assert cache.get("obj", 0) is None


# --- ranges ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("bytes=0-99", (0, 99)),
        ("bytes=100-", (100, 999)),
        ("bytes=-10", (990, 999)),
        ("bytes=900-5000", (900, 999)),
    ],
)
def test_byte_ranges_are_parsed_against_the_object_size(header, expected):
    assert parse_range(header, 1000) == expected


@pytest.mark.parametrize(
    "header", ["bytes=1000-", "bytes=5-1", "bytes=0-1,5-9", "items=0-1", "bytes=x-1"]
)
def test_unsatisfiable_or_multipart_ranges_are_refused(header):
    with pytest.raises(RangeNotSatisfiableError):
        parse_range(header, 1000)


# --- the service -------------------------------------------------------------------------------


def test_reads_across_chunk_boundaries_return_exactly_the_stored_bytes(tmp_path):
    data = _data()
    service, _api = _service(tmp_path, Storage(data))
    assert service.size(REF) == len(data)
    end = len(data)
    for first, last in ((0, 15), (1000, 3000), (CHUNK, 2 * CHUNK - 1), (end - 5, end + 50)):
        assert service.read(REF, first, last) == data[first : last + 1]


def test_contiguous_missing_chunks_are_fetched_in_one_request(tmp_path):
    storage = Storage(_data())
    service, _api = _service(tmp_path, storage)
    service.size(REF)
    storage.calls.clear()
    service.read(REF, CHUNK, 5 * CHUNK - 1)
    assert [(first, last) for _url, first, last in storage.calls] == [(CHUNK, 5 * CHUNK - 1)]


def test_an_image_never_opened_here_is_confirmed_before_any_byte(tmp_path):
    storage = Storage(_data())
    service, api = _service(tmp_path, storage)
    api.error = NotPermittedError("no imagery access")
    with pytest.raises(NotPermittedError):
        service.read(REF, 0, 10)
    assert storage.calls == []


def test_a_saved_project_opens_from_the_cache_without_waiting_for_the_api(tmp_path):
    data = _data()
    storage = Storage(data)
    before, _api = _service(tmp_path, storage)
    before.read(REF, 0, len(data) - 1)
    storage.calls.clear()

    later = Deferred()
    again, api = _service(tmp_path, storage, spawn=later)
    assert again.read(REF, 3000, 9000) == data[3000:9001]
    assert (api.calls, storage.calls) == (0, [])  # nothing waited on the network
    later.run()  # the confirmation, in the background
    assert api.count == 1
    assert [(first, last) for _url, first, last in storage.calls] == [(0, CHUNK - 1)]


def test_a_confirmation_within_the_hour_keeps_serving_through_a_token_renewal(tmp_path):
    data = _data()
    storage = Storage(data)
    _service(tmp_path, storage)[0].read(REF, 0, len(data) - 1)

    again, api = _service(tmp_path, storage)
    api.error = NotSignedInError("expired")
    assert again.read(REF, 0, 9) == data[:10]
    assert api.calls == 1  # it did ask, and was not stopped by the stale token


def test_reads_stop_when_the_background_confirmation_fails(tmp_path):
    data = _data()
    storage = Storage(data)
    _service(tmp_path, storage, wall=lambda: 1_000_000.0)[0].read(REF, 0, len(data) - 1)

    later = Deferred()
    # Two hours later: the saved confirmation has run out.
    again, api = _service(tmp_path, storage, spawn=later, wall=lambda: 1_007_200.0)
    api.error = NotSignedInError("expired")
    assert again.read(REF, 0, 9) == data[:10]  # served while the answer is pending
    later.run()
    with pytest.raises(NotSignedInError):
        again.read(REF, 0, 9)

    api.error = None
    again.retry()  # the sign-in was renewed
    assert again.read(REF, 0, 9) == data[:10]
    later.run()
    assert again.read(REF, 0, 9) == data[:10]


def test_an_api_refusal_deletes_the_cached_image(tmp_path):
    data = _data()
    storage = Storage(data)
    first, _api = _service(tmp_path, storage)
    first.read(REF, 0, len(data) - 1)
    assert first.cache.usage() == len(data)

    again, api = _service(tmp_path, storage)
    api.error = NotPermittedError("access withdrawn")
    with pytest.raises(NotPermittedError):
        again.read(REF, 0, 9)
    assert again.cache.usage() == 0
    assert again.cache.get_meta(REF.key) is None


def test_a_failure_is_remembered_rather_than_asked_again_per_tile(tmp_path):
    storage = Storage(_data())
    service, api = _service(tmp_path, storage)
    api.error = UpstreamFailedError("API unavailable")
    for _ in range(20):
        with pytest.raises(UpstreamFailedError):
            service.read(REF, 0, 9)
    assert api.calls == 1


def test_reset_forgets_every_grant(tmp_path):
    service, api = _service(tmp_path, Storage(_data()))
    service.read(REF, 0, 10)
    service.reset()
    service.prepare(REF)
    assert api.count == 2


def test_an_expired_signature_is_renewed_once_through_the_api(tmp_path):
    data = _data()
    storage = Storage(data)
    service, api = _service(tmp_path, storage)
    service.read(REF, 0, 10)
    storage.valid.clear()  # every signature so far has expired
    assert service.read(REF, 4 * CHUNK, 4 * CHUNK + 10) == data[4 * CHUNK : 4 * CHUNK + 11]
    assert api.count == 2


def test_a_signature_storage_keeps_refusing_is_not_retried_forever(tmp_path):
    storage = Storage(_data())
    service, api = _service(tmp_path, storage)
    service.read(REF, 0, 10)
    storage.valid.clear()
    api.accepted = False
    with pytest.raises(UpstreamFailedError):
        service.read(REF, 4 * CHUNK, 4 * CHUNK + 10)
    with pytest.raises(UpstreamFailedError):
        service.read(REF, 5 * CHUNK, 5 * CHUNK + 10)
    assert api.count == 2


def test_grants_are_renewed_before_they_run_out(tmp_path):
    now = [1_000.0]
    storage = Storage(_data())
    api = Api(storage, lifetime_s=400)
    service, _api = _service(tmp_path, storage, api, clock=lambda: now[0], renew_margin_s=300)
    service.read(REF, 0, 10)
    now[0] += 50
    service.read(REF, 2 * CHUNK, 2 * CHUNK)
    assert api.count == 1
    now[0] += 100  # 250 s left, inside the margin
    service.read(REF, 3 * CHUNK, 3 * CHUNK)
    assert api.count == 2


def test_a_failed_renewal_keeps_using_a_url_that_still_works(tmp_path):
    now = [1_000.0]
    storage = Storage(_data())
    api = Api(storage, lifetime_s=400)
    service, _api = _service(tmp_path, storage, api, clock=lambda: now[0], renew_margin_s=300)
    service.read(REF, 0, 10)
    now[0] += 200  # inside the margin, not yet expired
    api.error = UpstreamFailedError("API unavailable")
    assert service.read(REF, 2 * CHUNK, 2 * CHUNK) == storage.data[2 * CHUNK : 2 * CHUNK + 1]


def test_a_replaced_object_is_never_stitched_together_with_the_old_one(tmp_path):
    old = _data()
    storage = Storage(old)
    service, _api = _service(tmp_path, storage)
    assert service.read(REF, 0, 2 * CHUNK - 1) == old[: 2 * CHUNK]

    new = bytes(reversed(old))
    storage.data, storage.version = new, "2"
    with pytest.raises(ObjectChangedError):
        service.read(REF, 6 * CHUNK, 7 * CHUNK)
    # The open dataset still has the old header: nothing is served until it reopens.
    with pytest.raises(ObjectChangedError):
        service.read(REF, 0, 2 * CHUNK - 1)
    service.prepare(REF)  # what the plugin does before re-pointing the layer
    assert service.read(REF, 0, 2 * CHUNK - 1) == new[: 2 * CHUNK]
    assert service.read(REF, 6 * CHUNK, 7 * CHUNK) == new[6 * CHUNK : 7 * CHUNK + 1]


def test_a_change_found_in_the_background_stops_reads_until_reopened(tmp_path):
    old = _data()
    storage = Storage(old)
    wall = [1_000_000.0]
    later = Deferred()
    service, _api = _service(tmp_path, storage, spawn=later, wall=lambda: wall[0])
    service.read(REF, 0, len(old) - 1)

    storage.data, storage.version = bytes(reversed(old)), "2"
    wall[0] += 7200  # the confirmation's hour ran out, e.g. over lunch
    # Still served while the new confirmation is in flight, not refused.
    assert service.read(REF, 0, 9) == old[:10]
    later.run()  # the confirmation finds the new version
    with pytest.raises(ObjectChangedError):
        service.read(REF, 0, 9)
    service.prepare(REF)
    assert service.read(REF, 0, 9) == storage.data[:10]


def test_a_refusal_at_renewal_stops_downloads_at_once(tmp_path):
    now = [1_000.0]
    storage = Storage(_data())
    api = Api(storage, lifetime_s=400)
    service, _api = _service(tmp_path, storage, api, clock=lambda: now[0], renew_margin_s=300)
    service.read(REF, 0, 10)
    now[0] += 200  # inside the renewal margin; the old URL would still work
    api.error = NotPermittedError("access withdrawn")
    storage.calls.clear()
    with pytest.raises(NotPermittedError):
        service.read(REF, 2 * CHUNK, 2 * CHUNK)
    assert storage.calls == []
    assert service.cache.usage() == 0


def test_a_renewal_interrupted_by_a_sign_out_does_not_fall_back(tmp_path):
    now = [1_000.0]
    storage = Storage(_data())
    api = Api(storage, lifetime_s=400)
    service, _api = _service(tmp_path, storage, api, clock=lambda: now[0], renew_margin_s=300)
    service.read(REF, 0, 10)
    now[0] += 200
    api.on_call = service.reset  # signed out while the renewal was being asked for
    api.error = UpstreamFailedError("API unavailable")
    storage.calls.clear()
    with pytest.raises(NotSignedInError):
        service.read(REF, 2 * CHUNK, 2 * CHUNK)
    assert storage.calls == []


def test_warming_confirms_in_the_background(tmp_path):
    later = Deferred()
    service, api = _service(tmp_path, Storage(_data()), spawn=later)
    service.warm(REF)
    assert api.calls == 0 and len(later.pending) == 1
    later.run()
    assert api.count == 1
    service.read(REF, 0, 10)
    assert api.count == 1


def test_reading_the_whole_image_in_one_request_is_refused(tmp_path):
    service, _api = _service(tmp_path, Storage(_data()), max_request_bytes=4 * CHUNK)
    with pytest.raises(RangeNotSatisfiableError):
        service.read(REF, 0, 4 * CHUNK)


def test_concurrent_readers_of_one_chunk_share_one_download(tmp_path):
    data = _data()
    storage = Storage(data, delay=0.05)
    service, _api = _service(tmp_path, storage)
    service.size(REF)
    storage.calls.clear()
    results: list[bytes] = []

    def read() -> None:
        results.append(service.read(REF, 5 * CHUNK, 5 * CHUNK + 99))

    threads = [threading.Thread(target=read) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [data[5 * CHUNK : 5 * CHUNK + 100]] * 8
    assert len(storage.calls) == 1


def test_nothing_is_served_once_signed_out_or_closed(tmp_path):
    signed_in = [True]
    service, _api = _service(tmp_path, Storage(_data()), signed_in=lambda: signed_in[0])
    service.read(REF, 0, 10)
    signed_in[0] = False
    with pytest.raises(NotSignedInError):
        service.read(REF, 0, 10)
    signed_in[0] = True
    service.close()
    with pytest.raises(Exception, match="stopped"):
        service.read(REF, 0, 10)


def test_a_grant_never_prints_its_signed_url():
    url = "https://storage.example/o.tif?X-Goog-Signature=secret"
    grant = Grant(url=url, identity="gs://b/o")
    assert "secret" not in repr(grant)


# --- sources, the catalog and zoom ----------------------------------------------------------


def test_a_streamed_source_round_trips_and_never_saves_its_token():
    source = rules.layer_source(51234, "tok_EN-1", REF)
    assert source.startswith("/vsicurl/http://127.0.0.1:51234/tok_EN-1/cvi-imagery/")
    assert rules.parse_source(source) == REF

    saved = rules.portable(source)
    assert "tok_EN-1" not in saved and ":51234" not in saved
    assert rules.parse_source(saved) == REF
    assert rules.rebase(saved, 40000, "live") == rules.layer_source(40000, "live", REF)


def test_other_sources_are_left_alone():
    for source in ("/vsicurl/https://example.org/a.tif", "/data/local.tif", ""):
        assert rules.parse_source(source) is None
        assert rules.portable(source) == source
    tiff = f"/vsicurl/http://127.0.0.1:1/t/cvi-imagery/{REF.capture_id}/visual.tiff"
    assert rules.parse_source(tiff) is None


def test_the_combined_layer_url_is_portable_and_rebased_too():
    template = rules.mosaic_url(51234, "tok", "visual", 7)
    assert template.endswith("/cvi-imagery/mosaic/visual/g7/{z}/{x}/{y}.png")
    xyz = "type=xyz&url=" + template.replace("{", "%7B").replace("}", "%7D") + "&zmin=10"
    saved = rules.portable(xyz)
    assert "tok" not in saved and ":51234" not in saved
    assert rules.rebase(saved, 40000, "live").startswith(
        "type=xyz&url=http://127.0.0.1:40000/live/cvi-imagery/mosaic/visual/g7/"
    )


def test_tile_paths_name_a_rendering_a_generation_and_a_real_tile():
    token, tile = rules.parse_tile_path("/tok/cvi-imagery/mosaic/visual/g3/12/3285/1540.png")
    assert token == "tok"
    assert tile == rules.TileRef("visual", 3, 12, 3285, 1540)
    for path in (
        "/tok/cvi-imagery/mosaic/visual/g3/1/2/0.png",  # x beyond the zoom
        "/tok/cvi-imagery/mosaic/visual/3/12/1/1.png",  # no generation
        "/tok/cvi-imagery/mosaic/visual/g3/12/1/1.jpg",
    ):
        assert rules.parse_tile_path(path) is None


def test_each_catalogue_has_tile_addresses_of_its_own():
    template = rules.mosaic_url(51234, "tok", "visual", 7, rules.PLANETSCOPE)
    assert template.endswith("/cvi-imagery/mosaic-planetscope/visual/g7/{z}/{x}/{y}.png")
    token, tile = rules.parse_tile_path(
        "/tok/cvi-imagery/mosaic-planetscope/visual/g3/12/3285/1540.png"
    )
    assert token == "tok"
    assert tile == rules.TileRef("visual", 3, 12, 3285, 1540, rules.PLANETSCOPE.key)
    # The purchased imagery's addresses are as they always were, and name it.
    _token, purchased = rules.parse_tile_path("/tok/cvi-imagery/mosaic/visual/g3/12/3285/1540.png")
    assert purchased.catalogue == rules.PURCHASED.key and purchased != tile
    # Tiles of a catalogue this plugin does not know are nobody's.
    for path in (
        "/tok/cvi-imagery/mosaic-other/visual/g3/12/3285/1540.png",
        "/tok/cvi-imagery/mosaicplanetscope/visual/g3/12/3285/1540.png",
        "/tok/cvi-imagery/mosaic-/visual/g3/12/3285/1540.png",
    ):
        assert rules.parse_tile_path(path) is None
    # Saved with a project and opened in another session like any streamed source.
    xyz = "type=xyz&url=" + template.replace("{", "%7B").replace("}", "%7D") + "&zmin=10"
    saved = rules.portable(xyz)
    assert "tok" not in saved and ":51234" not in saved
    assert rules.rebase(saved, 40000, "live").startswith(
        "type=xyz&url=http://127.0.0.1:40000/live/cvi-imagery/mosaic-planetscope/visual/g7/"
    )


def test_the_catalogues_share_no_name_a_project_keeps():
    """A layer or a choice of one catalogue is never taken for the other's."""
    assert rules.CATALOGUES == (rules.PURCHASED, rules.PLANETSCOPE)
    for name in (
        "key",
        "path_setting",
        "tiles",
        "mosaic_property",
        "footprints_property",
        "hidden_key",
        "shown_key",
        "order_key",
        "layer_title",
        "footprints_name",
        "colour",
    ):
        values = [getattr(catalogue, name) for catalogue in rules.CATALOGUES]
        assert len(set(values)) == len(values), name
    assert rules.MOSAIC_PROPERTIES == ("cvi/imagery_mosaic", "cvi/planetscope_mosaic")
    # What projects saved by earlier versions hold is what the purchased imagery keeps.
    assert rules.PURCHASED.mosaic_property == rules.MOSAIC_PROPERTY
    assert rules.PURCHASED.footprints_property == "cvi/imagery_footprints"
    assert (
        rules.PURCHASED.hidden_key,
        rules.PURCHASED.shown_key,
        rules.PURCHASED.order_key,
    ) == ("imagery_hidden", "imagery_shown", "imagery_order")
    assert rules.PURCHASED.mosaic_name("visual") == "CVI imagery · Visual"
    assert rules.PURCHASED.mosaic_name("nir") == "CVI imagery · NIR"
    assert rules.PLANETSCOPE.mosaic_name("visual") == "CVI PlanetScope · Visual"
    assert rules.PLANETSCOPE.assets == ("visual",)


def test_tile_bounds_match_the_web_mercator_grid():
    world = 20037508.342789244
    assert rules.tile_bounds_3857(0, 0, 0) == pytest.approx((-world, -world, world, world))
    west, south, east, north = rules.tile_bounds_wgs84(1, 1, 0)
    assert (west, east) == pytest.approx((0.0, 180.0))
    assert south == pytest.approx(0.0, abs=1e-9) and north == pytest.approx(85.0511, abs=1e-4)
    # Zoom 10 is drawn at about 1:546,000, where the web viewer starts showing imagery.
    assert rules.zoom_scale(10) == pytest.approx(545_979, rel=1e-3)


def _record(capture: str, gsd, acquired: str, west: float, assets=("visual",)):
    ring = ((west, 40.0), (west + 1, 40.0), (west + 1, 41.0), (west, 41.0), (west, 40.0))
    return rules.CaptureRecord(
        capture_id=capture,
        stac_id=capture[:4],
        title=capture[:4],
        acquired=acquired,
        supplier="",
        platform="",
        gsd=gsd,
        assets=assets,
        bounds=(west, 40.0, west + 1, 41.0),
        rings=(ring,),
    )


def test_the_combined_layer_draws_newer_images_on_top_whatever_their_resolution():
    coarse_new = _record("c" * 8 + REF.capture_id[8:], 1.5, "2026-06-01T00:00:00+00:00", 113.0)
    fine_old = _record("a" * 8 + REF.capture_id[8:], 0.3, "2025-01-01T00:00:00+00:00", 113.0)
    fine_mid = _record("b" * 8 + REF.capture_id[8:], 0.3, "2026-01-01T00:00:00Z", 113.0)
    undated = _record("d" * 8 + REF.capture_id[8:], 0.1, "", 113.0)
    elsewhere = _record("e" * 8 + REF.capture_id[8:], 0.3, "2026-01-01T00:00:00+00:00", 120.0)
    nir_only = _record(
        "f" * 8 + REF.capture_id[8:], 0.1, "2026-01-01T00:00:00+00:00", 113.0, ("nir",)
    )
    index = rules.MosaicIndex((fine_mid, coarse_new, elsewhere, fine_old, undated, nir_only))

    drawn = index.covering((113.2, 40.2, 113.4, 40.4), "visual")
    # Bottom first: an undated image is the oldest; a coarse image is on top when newer.
    assert drawn == [undated, fine_old, fine_mid, coarse_new]
    assert index.at(113.5, 40.5, "visual") == coarse_new
    assert index.at(113.5, 40.5, "nir") == nir_only
    assert index.at(150.0, 40.5, "visual") is None

    hidden = rules.MosaicIndex(index.records, frozenset({coarse_new.capture_id}))
    assert hidden.at(113.5, 40.5, "visual") == fine_mid


def test_images_of_the_same_instant_put_the_finer_on_top_then_go_by_capture_id():
    when = "2026-03-01T02:00:00+00:00"
    # The same instant written two ways is still the same instant.
    coarse = _record("a" * 8 + REF.capture_id[8:], 0.5, "2026-03-01T04:00:00+02:00", 113.0)
    fine = _record("b" * 8 + REF.capture_id[8:], 0.3, when, 113.0)
    unknown = _record("0" * 8 + REF.capture_id[8:], None, when, 113.0)
    first = _record("1" * 8 + REF.capture_id[8:], 0.3, when, 113.0)
    order = sorted((fine, coarse, first, unknown), key=rules.stack_key)
    assert order == [unknown, coarse, first, fine]


def test_the_catalog_gives_each_capture_its_bounds_and_outline():
    document = {
        "features": [
            {
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[113.0, 40.0], [113.2, 40.0], [113.2, 40.3], [113.0, 40.0]]],
                },
                "properties": {"capture_id": REF.capture_id, "assets": {}},
            }
        ]
    }
    (record,), _next, _total = rules.parse_catalog(document)
    assert record.bounds == (113.0, 40.0, 113.2, 40.3)
    assert len(record.rings) == 1 and record.rings[0][0] == (113.0, 40.0)
    assert record.shape == record.rings


def _catalog_feature(stac: dict, geometry: dict | None = None) -> dict:
    square = [[[10.0, 0.0], [10.1, 0.0], [10.1, 0.1], [10.0, 0.1], [10.0, 0.0]]]
    return {
        "geometry": geometry or {"type": "Polygon", "coordinates": square},
        "properties": {"capture_id": REF.capture_id, "properties": stac, "assets": {}},
    }


@pytest.mark.parametrize(
    ("stac", "outline"),
    [
        # What the platform writes for a Maxar delivery's PIXEL_SHAPE, old and new.
        ({rules.OUTLINE_FLAG: True}, True),
        ({rules.OUTLINE_SOURCE: {"parts": 1}}, True),
        # A lone GeoTIFF's georeferenced box -- a SkyWatch import, a PlanetScope request.
        ({rules.OUTLINE_FLAG: False, rules.OUTLINE_SOURCE: {"parts": 1}}, False),
        ({"cvi:footprint_method": "georeferenced_bbox", rules.OUTLINE_FLAG: False}, False),
        # A backend that says nothing, or says it in a way nobody wrote.
        ({}, False),
        ({rules.OUTLINE_FLAG: "true"}, False),
    ],
)
def test_only_a_geometry_marked_as_a_pixel_outline_is_one(stac, outline):
    (record,), _next, _total = rules.parse_catalog({"features": [_catalog_feature(stac)]})
    assert record.outline is outline


def test_an_outline_that_cannot_be_read_whole_is_no_outline():
    point = {"type": "Point", "coordinates": [10.0, 0.0]}
    (record,), _, _ = rules.parse_catalog(
        {"features": [_catalog_feature({rules.OUTLINE_FLAG: True}, point)]}
    )
    assert record.outline is False
    outer = [[10.0, 0.0], [10.1, 0.0], [10.1, 0.1], [10.0, 0.1], [10.0, 0.0]]
    hole = [[10.02, 0.02], [10.08, 0.02], [10.08, 0.08], [10.02, 0.02]]
    with_hole = {"type": "Polygon", "coordinates": [outer, hole]}
    (record,), _, _ = rules.parse_catalog(
        {"features": [_catalog_feature({rules.OUTLINE_FLAG: True}, with_hole)]}
    )
    assert record.outline is True and len(record.shape) == 2 and len(record.rings) == 1
    broken = {"type": "Polygon", "coordinates": [outer, [[10.02, 0.02], [10.08, 0.02]]]}
    (record,), _, _ = rules.parse_catalog(
        {"features": [_catalog_feature({rules.OUTLINE_FLAG: True}, broken)]}
    )
    assert record.outline is False and record.shape == ()
    assert record.bounds == (10.0, 0.0, 10.1, 0.1)


def test_rendered_tiles_are_kept_in_memory_least_recently_used_first():
    memory = rules.TileMemory(max_bytes=30)
    memory.put("a", b"x" * 10)
    memory.put("b", b"y" * 10)
    memory.put("c", b"z" * 10)
    assert memory.get("a") == b"x" * 10  # now the most recent
    memory.put("d", b"w" * 10)
    assert memory.get("b") is None and memory.get("a") is not None
    memory.clear()
    assert memory.get("a") is None


def test_the_tile_holding_a_point():
    assert rules.tile_at(0.0, 0.0, 1) == (1, 1)
    assert rules.tile_at(-180.0, 89.0, 3) == (0, 0)
    assert rules.tile_at(180.0, -89.0, 3) == (7, 7)
    # A tile's own middle is in it, at any zoom.
    for z, x, y in ((10, 830, 381), (16, 27307, 30924), (20, 5, 1_000_000)):
        west, south, east, north = rules.tile_bounds_wgs84(z, x, y)
        assert rules.tile_at((west + east) / 2, (south + north) / 2, z) == (x, y)


def test_the_zoom_a_view_is_drawn_from_is_the_nearest_in_resolution():
    """As QGIS chooses it, measured in QGIS 3.44: nearest in metres to a pixel."""
    at = rules.zoom_resolution
    assert at(0) * rules.TILE_SIZE == pytest.approx(2 * 20037508.342789244)
    assert rules.zoom_scale(14) == pytest.approx(at(14) / 0.00028)
    assert rules.zoom_drawn(at(14)) == 14
    # It changes three quarters of the way to the finer zoom's resolution, not half-way
    # between the two zooms.
    assert rules.zoom_drawn(at(14) * 0.76) == 14
    assert rules.zoom_drawn(at(14) * 0.74) == 15
    assert rules.zoom_drawn(at(14) * 1.49) == 14
    assert rules.zoom_drawn(at(14) * 1.51) == 13
    # Only the zooms the layer has.
    assert rules.zoom_drawn(at(3)) == rules.MOSAIC_MIN_ZOOM
    assert rules.zoom_drawn(at(25)) == rules.MOSAIC_MAX_ZOOM


def test_every_rendering_of_an_image_is_under_its_own_url():
    ref = AssetRef("2c8aecc6-d81b-4280-9140-6e23d782a212", "nir")
    start = rules.capture_url(8123, "tok", ref.capture_id)
    assert rules.source_url(8123, "tok", ref).startswith(start)
    other = AssetRef("2c8aecc6-d81b-4280-9140-6e23d782a213", "nir")
    assert not rules.source_url(8123, "tok", other).startswith(start)
    assert not rules.mosaic_url(8123, "tok", "nir", 1).startswith(start)


def test_what_a_tile_could_not_draw_is_kept_for_the_points_it_holds():
    memory = rules.TileUndrawn(most=3)
    lon, lat = 112.0, 41.0

    def tile(z: int, generation: int = 1, asset: str = "visual") -> rules.TileRef:
        return rules.TileRef(asset, generation, z, *rules.tile_at(lon, lat, z))

    assert memory.at(lon, lat, "visual", 1) is None
    memory.put(tile(14), ["a"])
    assert memory.at(lon, lat, "visual", 1) == {"a"}
    # Not for the other rendering, another generation, or a point outside the tile.
    assert memory.at(lon, lat, "nir", 1) is None
    assert memory.at(lon, lat, "visual", 2) is None
    assert memory.at(lon + 1, lat, "visual", 1) is None
    # Of the tiles at several zooms that hold the point, the one asked for last.
    memory.put(tile(15), [])
    assert memory.at(lon, lat, "visual", 1) == frozenset()
    memory.touch(tile(14))
    assert memory.at(lon, lat, "visual", 1) == {"a"}
    # Told the zoom the view is drawn from, the tile of that zoom, whenever asked for.
    assert memory.at(lon, lat, "visual", 1, 15) == frozenset()
    assert memory.at(lon, lat, "visual", 1, 14) == {"a"}
    # With none known at that zoom, the nearest zoom that has one.
    assert memory.at(lon, lat, "visual", 1, 18) == frozenset()
    assert memory.at(lon, lat, "visual", 1, 11) == {"a"}
    # Only so many are kept, the tiles longest unasked for going first.
    memory.put(tile(16), ["b"])
    memory.put(tile(17), ["c"])
    assert memory.at(lon, lat, "visual", 1) == {"c"}
    # Two zooms as near as each other: the one asked for last.
    assert memory.at(lon, lat, "visual", 1, 15) == {"b"}
    memory.touch(tile(15))  # dropped: nothing to bring forward
    assert memory.at(lon, lat, "visual", 1) == {"c"}
    memory.clear()
    assert memory.at(lon, lat, "visual", 1) is None


def test_logs_lose_signatures_and_the_session_token():
    text = (
        "Error transferring https://storage.googleapis.com/b/o.tif?X-Goog-Algorithm=GOOG4"
        "&X-Goog-Signature=abc123 - server replied: Forbidden; "
        f"HTTP 401 on http://127.0.0.1:5555/s3cret/cvi-imagery/{REF.capture_id}/visual.tif"
    )
    scrubbed = rules.scrub(text)
    assert "abc123" not in scrubbed and "s3cret" not in scrubbed and ":5555" not in scrubbed
    assert "X-Goog-Signature=<redacted>" in scrubbed


def test_a_project_file_names_its_streamed_images():
    text = (
        "<datasource>/vsicurl/http://127.0.0.1:0/cvi-session/cvi-imagery/"
        f"{REF.capture_id}/visual.tif</datasource><datasource>/data/x.tif</datasource>"
    )
    assert rules.find_sources(text) == {REF}
    assert rules.find_sources("<qgis/>") == set()


def test_a_saved_layer_style_is_rebuilt_from_the_project_xml():
    xml = (
        '<maplayer type="raster"><id>abc</id><datasource>/vsicurl/x</datasource>'
        '<pipe><rasterrenderer type="multibandcolor" redBand="4"/></pipe>'
        "<blendMode>0</blendMode></maplayer>"
    )
    style = rules.style_from_layer_xml(xml, "3.44.0")
    assert style.startswith('<qgis version="3.44.0">')
    assert 'redBand="4"' in style and "<blendMode>" in style
    assert "<datasource>" not in style and "<id>" not in style
    assert rules.style_from_layer_xml("<qgis/>", "3.44.0") is None
    assert rules.style_from_layer_xml("not xml", "3.44.0") is None


def test_proxy_paths_must_name_a_capture_and_an_asset_exactly():
    assert rules.parse_path(f"/tok/cvi-imagery/{REF.capture_id}/visual.tif") == ("tok", REF)
    for path in (
        f"/tok/cvi-imagery/{REF.capture_id}/visual.tif.aux.xml",
        f"/tok/cvi-imagery/{REF.capture_id}/../x.tif",
        "/tok/cvi-imagery/not-a-uuid/visual.tif",
        f"/cvi-imagery/{REF.capture_id}/visual.tif",
    ):
        assert rules.parse_path(path) is None


def test_the_catalog_is_parsed_into_streamable_records():
    document = {
        "features": [
            {
                "id": "SCENE",
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[113.0, 40.0], [113.1, 40.0], [113.1, 40.1], [113.0, 40.0]]],
                },
                "properties": {
                    "capture_id": REF.capture_id.upper(),
                    "stac_id": "SCENE",
                    "datetime": "2026-04-21T03:40:14+00:00",
                    "catalog": {"title": "Campus"},
                    "vendor": {"vendor": "Maxar"},
                    "properties": {"gsd": 0.3, "platform": "WorldView Legion 2"},
                    "assets": {
                        "thumbnail": {"href": "gs://b/t.jpg", "type": "image/jpeg"},
                        "nir": {"href": "gs://b/n.tif", "type": "image/tiff"},
                        "raw": {"href": "gs://b/r.tif", "type": "image/tiff"},
                        "visual": {"href": "gs://b/v.tif"},
                    },
                },
            },
            {"properties": {"capture_id": "not-a-uuid"}},
        ],
        "next_offset": None,
        "numberMatched": 1,
    }
    records, next_offset, total = rules.parse_catalog(document)
    assert (next_offset, total) == (None, 1)
    (record,) = records
    assert record.capture_id == REF.capture_id
    assert record.title == "Campus" and record.supplier == "Maxar" and record.gsd == 0.3
    assert record.assets == ("visual", "nir")
    assert record.footprint_wkt.startswith("MULTIPOLYGON (((113.0 40.0")
    assert rules.layer_name(record, "nir") == "Campus · 2026-04-21 · NIR false colour"


def test_a_missing_rendering_falls_back_to_visual():
    assert rules.choose_asset(("visual", "nir"), "analysis") == "visual"
    assert rules.choose_asset(("nir",), "analysis") == "nir"
    assert rules.choose_asset((), "visual") is None


def test_footprints_reject_geometry_they_cannot_draw():
    assert rules.geojson_to_wkt({"type": "Point", "coordinates": [1, 2]}) is None
    assert rules.geojson_to_wkt({"type": "Polygon", "coordinates": [[[0, 0], [1, 1]]]}) is None
    multi = {
        "type": "MultiPolygon",
        "coordinates": [[[[0, 0], [1, 0], [1, 1], [0, 0]]], [[[2, 2], [3, 2], [3, 3], [2, 2]]]],
    }
    assert rules.geojson_to_wkt(multi).count("((") == 2


def test_a_proper_pyramid_needs_no_zoom_limit_and_a_flat_image_gets_one():
    overviews = [(20000, 20000), (5000, 5000), (625, 625)]
    assert rules.zoom_out_limit(0.3, 40000, 40000, overviews) is None
    limit = rules.zoom_out_limit(0.3, 40000, 40000, [])
    # One screen pixel may cover at most two image pixels: 0.6 m / 0.28 mm.
    assert limit == pytest.approx(0.6 / 0.00028)


# --- the loopback handler ------------------------------------------------------------------


class _Proxy:
    """The parts of ImageryProxy the handler uses, without binding a port."""

    authorise = ImageryProxy.authorise
    render_tile = ImageryProxy.render_tile

    def __init__(self, service: StreamService) -> None:
        self.service, self.token, self.port = service, "s3cret-token", 8123
        self._hosts = {f"127.0.0.1:{self.port}", "127.0.0.1"}
        self.closed = False
        self._tiles = None
        self.problems: list[tuple[AssetRef, Exception]] = []

    def report(self, ref, error) -> None:
        self.problems.append((ref, error))


def _exchange(proxy: _Proxy, request: str) -> tuple[int, dict[str, str], bytes]:
    ours, theirs = socket.socketpair()
    try:
        ours.sendall(request.encode("ascii"))
        ours.shutdown(socket.SHUT_WR)
        _Handler(theirs, ("127.0.0.1", 0), SimpleNamespace(proxy=proxy))
        theirs.close()
        raw = b""
        while chunk := ours.recv(65536):
            raw += chunk
    finally:
        ours.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = dict(line.split(": ", 1) for line in lines[1:])
    return int(lines[0].split()[1]), headers, body


def _request(method: str, path: str, host: str = "127.0.0.1:8123", extra: str = "") -> str:
    return f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n{extra}Connection: close\r\n\r\n"


def test_the_handler_serves_ranges_only_with_the_session_token(tmp_path):
    data = _data()
    service, _api = _service(tmp_path, Storage(data))
    proxy = _Proxy(service)
    path = f"/{proxy.token}/cvi-imagery/{REF.capture_id}/visual.tif"

    status, headers, _ = _exchange(proxy, _request("HEAD", path))
    assert status == 200
    assert headers["Content-Length"] == str(len(data)) and headers["Accept-Ranges"] == "bytes"

    ranged = _request("GET", path, extra="Range: bytes=2000-2099\r\n")
    status, headers, body = _exchange(proxy, ranged)
    assert status == 206
    assert headers["Content-Range"] == f"bytes 2000-2099/{len(data)}"
    assert body == data[2000:2100]

    wrong_token = f"/other/cvi-imagery/{REF.capture_id}/visual.tif"
    assert _exchange(proxy, _request("GET", wrong_token))[0] == 404
    assert _exchange(proxy, _request("GET", path, host="evil.example:8123"))[0] == 404

    proxy.closed = True
    assert _exchange(proxy, _request("GET", path))[0] == 503


def test_the_handler_says_why_a_read_was_refused(tmp_path):
    storage = Storage(_data())
    service, api = _service(tmp_path, storage)
    api.error = NotSignedInError("Sign in to see streamed imagery.")
    proxy = _Proxy(service)
    path = f"/{proxy.token}/cvi-imagery/{REF.capture_id}/visual.tif"
    status, _headers, body = _exchange(proxy, _request("GET", path, extra="Range: bytes=0-9\r\n"))
    assert status == 401
    assert b"Sign in" in body
    assert [type(error) for _ref, error in proxy.problems] == [NotSignedInError]
    assert storage.calls == []


def test_the_handler_serves_tiles_of_the_combined_layer(tmp_path):
    service, _api = _service(tmp_path, Storage(_data()))
    proxy = _Proxy(service)
    drawn: list = []

    def tiles(tile):
        drawn.append(tile)
        return b"PNG-BYTES"

    proxy._tiles = tiles
    path = f"/{proxy.token}/cvi-imagery/mosaic/visual/g2/12/3285/1540.png"
    status, headers, body = _exchange(proxy, _request("GET", path))
    assert status == 200 and body == b"PNG-BYTES"
    assert headers["Content-Type"] == "image/png" and headers["Cache-Control"] == "no-store"
    assert drawn == [rules.TileRef("visual", 2, 12, 3285, 1540)]

    def refuse(_tile):
        raise NotSignedInError("Sign in to see streamed imagery.")

    proxy._tiles = refuse
    assert _exchange(proxy, _request("GET", path))[0] == 401
    wrong_token = "/other/cvi-imagery/mosaic/visual/g2/12/3285/1540.png"
    assert _exchange(proxy, _request("GET", wrong_token))[0] == 404
