"""The QGIS side of streamed imagery: asking the API for grants, and reading project files.

Runs against the QGIS stubs. The API is replaced by a function; nothing touches a network.
"""

from __future__ import annotations

import time
import zipfile
from types import SimpleNamespace
from typing import ClassVar

import pytest
from cover_helpers import NEW, OLD, boxes_cover, capture, feature, tile_at
from qgis.core import QgsFields
from qgis_stubs import Signal

from qgis_label_client import imagerystream
from qgis_label_client.core import imagerysource as rules
from qgis_label_client.core import imagetone
from qgis_label_client.core.assets import SignedAsset
from qgis_label_client.core.chunkcache import ChunkCache
from qgis_label_client.core.errors import BackendError
from qgis_label_client.core.streaming import (
    AssetRef,
    Grant,
    NotFoundError,
    NotPermittedError,
    NotSignedInError,
    StreamService,
    Upstream,
    UpstreamFailedError,
)
from qgis_label_client.settings import PluginSettings

REF = AssetRef("2c8aecc6-d81b-4280-9140-6e23d782a212", "visual")
#: Where the PlanetScope images' catalogue is read from, unless a setting says otherwise.
PLANETSCOPE_PATH = "v1/imagery/planetscope/catalog"


@pytest.fixture
def streaming(monkeypatch):
    monkeypatch.setattr(imagerystream.auth, "master_password_ready", lambda prompt=True: True)
    instance = imagerystream.ImageryStreaming(SimpleNamespace())
    instance._identity = imagerystream._Identity(
        base_url="https://api.example.org",
        authcfg="abc1234",
        account="analyst@example.org",
        signed_urls_path="v1/imagery/signed-urls",
        catalog_path="v1/imagery/catalog",
    )
    return instance


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (BackendError("HTTP 401", status=401), NotSignedInError),
        (BackendError("HTTP 403: imagery access is not granted", status=403), NotPermittedError),
        (BackendError("HTTP 404", status=404), NotFoundError),
        (BackendError("Signed-URL response contained no usable assets."), NotFoundError),
        (BackendError("Request to https://api.example.org failed: timed out"), UpstreamFailedError),
        (BackendError("HTTP 503", status=503), UpstreamFailedError),
    ],
)
def test_api_answers_become_the_right_stream_errors(streaming, monkeypatch, error, expected):
    def refuse(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(imagerystream.client, "fetch_signed_assets", refuse)
    with pytest.raises(expected):
        streaming._sign(REF)


def test_a_locked_password_store_is_never_prompted_from_a_worker(streaming, monkeypatch):
    asked: list[bool] = []

    def ready(prompt=True):
        asked.append(prompt)
        return False

    def fetch(*_args, **_kwargs):
        pytest.fail("no request may be made without the password store")

    monkeypatch.setattr(imagerystream.auth, "master_password_ready", ready)
    monkeypatch.setattr(imagerystream.client, "fetch_signed_assets", fetch)
    with pytest.raises(NotSignedInError):
        streaming._sign(REF)
    assert asked == [False]


def test_a_grant_is_the_matching_asset_with_its_storage_identity(streaming, monkeypatch):
    seen: dict = {}

    def fetch(_base_url, _path, _authcfg, **kwargs):
        seen.update(kwargs)
        asset = SignedAsset(
            capture_id=REF.capture_id.upper(),
            stac_id="SCENE",
            role="visual",
            url="https://storage.example/v.tif?X-Goog-Signature=secret",
            gs_uri="gs://bucket/v.tif",
        )
        return [asset], None

    monkeypatch.setattr(imagerystream.client, "fetch_signed_assets", fetch)
    grant = streaming._sign(REF)
    assert grant.identity == "gs://bucket/v.tif"
    assert grant.lifetime_s == imagerystream.SIGNED_URL_TTL_S
    assert seen["capture_ids"] == [REF.capture_id] and seen["asset"] == "visual"
    assert "secret" not in repr(grant)


def test_nobody_signed_in_means_no_request():
    with pytest.raises(NotSignedInError):
        imagerystream.ImageryStreaming(SimpleNamespace())._sign(REF)


def test_project_files_are_read_whether_zipped_or_not(tmp_path):
    plain = tmp_path / "plain.qgs"
    plain.write_text("<qgis>plain</qgis>", encoding="utf-8")
    zipped = tmp_path / "zipped.qgz"
    with zipfile.ZipFile(zipped, "w") as archive:
        archive.writestr("zipped.qgs", "<qgis>zipped</qgis>")
    assert imagerystream._project_text(str(plain)) == "<qgis>plain</qgis>"
    assert imagerystream._project_text(str(zipped)) == "<qgis>zipped</qgis>"
    assert imagerystream._project_text(str(tmp_path / "missing.qgz")) == ""
    assert imagerystream._project_text("") == ""


# --- images under newer images ------------------------------------------------------------


class FakeGroup:
    def __init__(self) -> None:
        self.properties: dict = {}
        self.layers: list = []

    def setCustomProperty(self, key, value):  # noqa: N802 - Qt naming
        self.properties[key] = value

    def customProperty(self, key, default=None):  # noqa: N802
        return self.properties.get(key, default)

    def setExpanded(self, _expanded):  # noqa: N802
        pass

    def children(self):
        return list(self.layers)

    def insertLayer(self, index, layer):  # noqa: N802
        self.layers.insert(index, layer)


class FakeRoot:
    def __init__(self) -> None:
        self.groups: list[FakeGroup] = []

    def findGroups(self, _recursive=False):  # noqa: N802
        return list(self.groups)

    def findLayer(self, _layer_id):  # noqa: N802
        return None

    def children(self):
        return []

    def insertGroup(self, _index, _name):  # noqa: N802
        group = FakeGroup()
        self.groups.append(group)
        return group


class FakeProject:
    """Project entries and a layer tree, which is all the imagery choices touch."""

    def __init__(self) -> None:
        self.entries: dict = {}
        self.root = FakeRoot()
        #: The ids of the layers removed from it.
        self.removed: list[str] = []

    def readEntry(self, scope, key, default=""):  # noqa: N802
        return self.entries.get((scope, key), default), (scope, key) in self.entries

    def writeEntry(self, scope, key, value):  # noqa: N802
        self.entries[(scope, key)] = value
        return True

    def mapLayers(self):  # noqa: N802
        return {}

    def mapLayer(self, _layer_id):  # noqa: N802
        return None

    def layerTreeRoot(self):  # noqa: N802
        return self.root

    def addMapLayer(self, layer, _add_to_legend=True):  # noqa: N802
        return layer

    def removeEntry(self, scope, key):  # noqa: N802
        return self.entries.pop((scope, key), None) is not None

    def removeMapLayer(self, layer_id):  # noqa: N802
        self.removed.append(layer_id)

    def removeMapLayers(self, layer_ids):  # noqa: N802
        self.removed.extend(layer_ids)


#: An older image from a lone GeoTIFF, wholly under a newer image's pixel outline.
COVERED = capture(1, OLD, (-30.0, 10.0, -29.9, 10.1), outline=False)
COVER = capture(2, NEW, (-30.05, 9.95, -29.85, 10.15))


@pytest.fixture
def combined(monkeypatch):
    """A combined layer with GDAL replaced: each tile records which images it would read."""
    project = FakeProject()
    monkeypatch.setattr(imagerystream, "QgsProject", SimpleNamespace(instance=lambda: project))
    messages: list[str] = []
    plugin = SimpleNamespace(
        _message=lambda text, *args, **kwargs: messages.append(text),
        _fail=lambda text: messages.append(text),
        dock=None,
        settings=PluginSettings(),
    )
    instance = imagerystream.ImageryStreaming(plugin)
    instance._cover_factory = lambda: boxes_cover
    #: The images whose access the tiles had confirmed again if that was due.
    warmed: list[AssetRef] = []
    instance._service = SimpleNamespace(check_open=lambda: None, warm=warmed.append)
    instance._proxy = SimpleNamespace(port=8123, token="tok", prefix="http://127.0.0.1:8123/tok/")
    read: list[str] = []
    #: Capture ids of images GDAL cannot draw, for a test to fill.
    broken: set[str] = set()
    #: The clock the retries go by, for a test to move on.
    clock = SimpleNamespace(now=1_000.0)
    instance._clock = lambda: clock.now

    #: The tone each image was last drawn with, by capture id, and those whose whole was
    #: read for Auto's balance. A test may empty ``small`` to have that fail.
    tones: dict = {}
    wholes: list[str] = []
    small: list[bytes] = [bytes([40, 44, 40, 255])]

    def whole(source):
        wholes.append(rules.parse_source(source).capture_id)
        return small[0] if small else None

    def render(
        sources, _bounds, *, cover=None, hidden=(), failed=None, drawn=None, tone, kept, keys
    ):
        # What GDAL would open. As in the real one, the image hiding the others must
        # itself be drawn, or the tile is drawn from every source, and an image kept as
        # read is not opened.
        ids = [rules.parse_source(source).capture_id for source in sources]
        skipped = set(hidden) if cover is not None and ids[cover] not in broken else set()
        drew = False
        for index, capture_id in enumerate(ids):
            if index in skipped:
                continue
            if capture_id in broken:
                if failed is not None:
                    failed.append(index)
                continue
            if kept.get(keys[index]) is None:
                read.append(capture_id)
                kept.put(keys[index], b"PICTURE")
            tones[capture_id] = tone(index)
            if drawn is not None:
                drawn.append(index)
            drew = True
        return b"PNG" if drew else None

    monkeypatch.setattr(imagerystream.imagerymosaic, "render", render)
    monkeypatch.setattr(imagerystream.imagerymosaic, "whole", whole)
    monkeypatch.setattr(imagerystream.imagerymosaic, "empty_tile", lambda: b"EMPTY")
    instance.stack._records = (COVERED, COVER)
    instance.stack._rebuild_index()
    return SimpleNamespace(
        streaming=instance,
        read=read,
        warmed=warmed,
        tones=tones,
        wholes=wholes,
        small=small,
        broken=broken,
        clock=clock,
        messages=messages,
        project=project,
        plugin=plugin,
    )


def _sign_in(streaming) -> None:
    streaming._identity = imagerystream._Identity(
        base_url="https://api.example",
        authcfg="cfg",
        account="somebody@example.org",
        signed_urls_path="/v1/signed-urls",
        catalog_path="/v1/imagery/catalog",
    )


def _draw_tiles(streaming) -> None:
    """Every zoom-16 tile across the covered image, as the canvas would ask for them."""
    for lon in (-29.999, -29.95, -29.901):
        for lat in (10.001, 10.05, 10.099):
            z, x, y = tile_at(lon, lat)
            streaming._render_tile(rules.TileRef("visual", streaming.stack._generation, z, x, y))


def test_a_covered_image_is_never_fetched_while_off(combined):
    _draw_tiles(combined.streaming)
    assert COVER.capture_id in combined.read
    assert COVERED.capture_id not in combined.read
    assert combined.streaming.stack._covered == {COVERED.capture_id}
    # Its outline is drawn grey, like an image somebody left out.
    assert COVERED.capture_id in combined.streaming.stack._index.hidden


def test_turning_a_covered_image_on_fetches_it(combined):
    combined.streaming.stack.show_images([COVERED.capture_id])
    _draw_tiles(combined.streaming)
    assert COVERED.capture_id in combined.read
    assert "under newer images" in combined.messages[-1]
    assert combined.streaming.stack._covered == frozenset()


def test_show_all_fetches_covered_images_too(combined):
    combined.streaming.stack.show_all()
    _draw_tiles(combined.streaming)
    assert COVERED.capture_id in combined.read
    assert "(1 brought back)" in combined.messages[-1]
    assert "1 image(s) under newer images" in combined.messages[-1]
    # Again, with every image on already: nothing more is brought back.
    combined.streaming.stack.show_all()
    assert "(0 brought back)" in combined.messages[-1]


def test_hiding_the_cover_brings_back_what_it_covered(combined):
    combined.streaming.stack.hide_images([COVER.capture_id])
    _draw_tiles(combined.streaming)
    assert combined.read and set(combined.read) == {COVERED.capture_id}


def test_a_choice_survives_a_new_catalog_and_a_reopened_project(combined):
    streaming = combined.streaming
    streaming.stack.show_images([COVERED.capture_id])
    # The catalog is read again, as on Connect: new records, the same images.
    streaming.stack._records = (
        capture(1, OLD, (-30.0, 10.0, -29.9, 10.1), outline=False),
        COVER,
    )
    streaming.stack._rebuild_index()
    assert COVERED.capture_id not in streaming.stack._index.hidden
    # The project is saved and opened again in another session.
    again = imagerystream.ImageryStreaming(combined.plugin)
    again._cover_factory = lambda: boxes_cover
    again.stack._records = (COVERED, COVER)
    again.stack._load_choices()
    assert COVERED.capture_id not in again.stack._index.hidden
    # Turned off again, it is as it was before anybody chose: off while the newer image
    # covers it, and back once nothing does.
    again.stack.hide_images([COVERED.capture_id])
    assert again.stack._hidden == set() and again.stack._shown == set()
    assert again.stack._covered == {COVERED.capture_id}
    again.stack._records = (COVERED,)
    again.stack._rebuild_index()
    assert COVERED.capture_id not in again.stack._index.hidden
    # Turned off while nothing covers it, it stays off whatever comes to cover it.
    again.stack.hide_images([COVERED.capture_id])
    assert again.stack._hidden == {COVERED.capture_id}
    again.stack._records = (COVERED, COVER)
    again.stack._rebuild_index()
    assert COVERED.capture_id in again.stack._index.hidden
    # Off because somebody said so, not because it is covered.
    assert again.stack._covered == frozenset()


def test_an_image_turned_off_and_on_again_is_as_it_was(combined):
    """No choice is left behind: it would keep the image on, and downloaded, under
    whatever comes to cover it later."""
    streaming = combined.streaming
    streaming.stack.hide_images([COVER.capture_id])
    assert streaming.stack._hidden == {COVER.capture_id}
    streaming.stack.show_images([COVER.capture_id])
    assert streaming.stack._hidden == set() and streaming.stack._shown == set()
    assert streaming.stack._index.chosen == frozenset()
    assert "under newer images" not in combined.messages[-1]
    scope = imagerystream._PROJECT_SCOPE
    assert combined.project.entries[(scope, rules.SHOWN_KEY)] == ""
    assert combined.project.entries[(scope, rules.HIDDEN_KEY)] == ""


def test_images_turned_on_together_count_the_one_now_under_the_other(combined):
    streaming = combined.streaming
    streaming.stack.hide_images([COVER.capture_id, COVERED.capture_id])
    # With the newer image off nothing covers the older one: both are remembered.
    assert streaming.stack._hidden == {COVER.capture_id, COVERED.capture_id}
    streaming.stack.show_images([COVER.capture_id, COVERED.capture_id])
    assert streaming.stack._hidden == set() and streaming.stack._shown == {COVERED.capture_id}
    assert "1 of them are under newer images" in combined.messages[-1]


def test_show_all_after_hiding_the_image_on_top_says_what_it_turned_on(combined):
    """Bringing the newer image back puts the older one under it again: it is on by
    Show all, downloaded as viewed, and the message says so and how to undo it."""
    streaming = combined.streaming
    streaming.stack.hide_images([COVER.capture_id])
    assert streaming.stack._covered == frozenset()
    streaming.stack.show_all()
    assert "1 brought back" in combined.messages[-1]
    assert "1 image(s) under newer images" in combined.messages[-1]
    assert "Reset to defaults" in combined.messages[-1]
    # Only the image that would otherwise be off is remembered, and read under the other.
    assert streaming.stack._shown == {COVERED.capture_id}
    assert streaming.stack._index.chosen == {COVERED.capture_id}
    scope = imagerystream._PROJECT_SCOPE
    assert combined.project.entries[(scope, rules.SHOWN_KEY)] == COVERED.capture_id


def test_show_all_with_nothing_covered_remembers_nothing(combined):
    streaming = combined.streaming
    streaming.stack._records = (COVER,)
    streaming.stack._rebuild_index()
    streaming.stack.show_all()
    assert streaming.stack._shown == set()
    assert "under newer images" not in combined.messages[-1]


def test_show_all_before_the_catalog_is_known_loads_it_first(combined):
    """Which images are under newer ones is not known without the catalog."""
    streaming = combined.streaming
    _sign_in(streaming)
    streaming.stack._records = None
    streaming.stack._rebuild_index()
    loaded: list = []

    def load(then=None, *, after=None, **_kwargs):
        # Once every catalogue was tried, not as soon as the purchased imagery is read:
        # the PlanetScope images are among what it turns on.
        assert then is None
        loaded.append(after)
        streaming.stack._records = (COVERED, COVER)
        after()

    streaming.stack._load_catalog = load
    streaming.stack.show_all()
    assert len(loaded) == 1
    assert streaming.stack._shown == {COVERED.capture_id}
    assert "1 image(s) under newer images" in combined.messages[-1]


def test_the_images_that_start_off_do_not_count_those_somebody_left_out_or_was_refused(combined):
    streaming = combined.streaming
    assert streaming.stack._covered == {COVERED.capture_id}
    # Left out by somebody while nothing covered it, then covered: off by that choice.
    streaming.stack._hidden = {COVERED.capture_id}
    streaming.stack._rebuild_index()
    assert streaming.stack._covered == frozenset() and streaming.stack._covered_text() == ""
    streaming.stack._hidden = set()
    streaming._refused = {COVERED.capture_id}
    streaming.stack._rebuild_index()
    assert streaming.stack._covered == frozenset()


# --- an image that cannot be drawn ----------------------------------------------------------


def _relay_to(streaming) -> None:
    """Deliver what a tile reports straight away, as the queued signals would later."""
    streaming._relay = SimpleNamespace(
        undrawn=SimpleNamespace(emit=streaming._on_undrawn),
        drawn=SimpleNamespace(emit=streaming._on_drawn),
    )


def _retry(combined) -> None:
    """Let the wait that ends first run out, and try again as the retry timer would."""
    streaming = combined.streaming
    due = min(wait.due for wait in streaming._waits.values())
    combined.clock.now = max(combined.clock.now, due)
    streaming._retry_failing()


def _wait_ms(streaming, capture_id: str) -> int:
    """How long a failing image waits to be tried again, by how often it has failed."""
    return imagerystream._delay_ms(streaming._waits[capture_id].count)


def _combined_layer(asset: str = "visual"):
    return SimpleNamespace(
        customProperty=lambda name, default=None: (
            asset if name == rules.MOSAIC_PROPERTY else default
        ),
        id=lambda: f"combined-{asset}",
        name=lambda: f"CVI imagery · {asset}",
    )


def test_an_image_that_cannot_be_drawn_hides_nothing_until_it_can_be(combined, monkeypatch):
    streaming = combined.streaming
    _sign_in(streaming)
    _relay_to(streaming)
    forgotten: list[str] = []
    monkeypatch.setattr(
        imagerystream, "_forget_gdal", lambda prefix, **_kwargs: forgotten.append(prefix)
    )
    combined.broken.add(COVER.capture_id)
    _draw_tiles(streaming)
    # Storage failed the newer image: nothing was drawn, and the tiles said so.
    assert combined.read == []
    assert streaming._failing == {COVER.capture_id}
    assert streaming._rebuild_scheduled and streaming._retry_due is not None
    generation = streaming.stack._generation
    streaming._rebuild_changed()
    # The older image is drawn where the newer one would have been.
    assert COVERED.capture_id not in streaming.stack._index.hidden
    assert streaming.stack._covered == frozenset()
    assert streaming.stack._generation > generation
    _draw_tiles(streaming)
    assert set(combined.read) == {COVERED.capture_id}
    # Not before its wait is over.
    generation = streaming.stack._generation
    streaming._retry_failing()
    assert streaming._failing == {COVER.capture_id} and streaming.stack._generation == generation
    assert forgotten == []
    # Then it is tried again: GDAL forgets the failed open, and it hides again.
    combined.broken.clear()
    combined.read.clear()
    _retry(combined)
    assert forgotten == [rules.capture_url(8123, "tok", COVER.capture_id)]
    assert streaming._failing == frozenset() and streaming._retry_due is None
    assert streaming.stack._generation > generation
    assert streaming.stack._covered == {COVERED.capture_id}
    _draw_tiles(streaming)
    assert set(combined.read) == {COVER.capture_id}
    # The tiles that drew it say so: it has been read since it was tried again.
    assert streaming._tried[COVER.capture_id].drawn


def test_an_image_that_stays_broken_is_retried_less_and_less_often(combined):
    streaming = combined.streaming
    _sign_in(streaming)
    first = imagerystream._RETRY_DELAY_MS
    streaming._on_undrawn(COVER.capture_id)
    assert _wait_ms(streaming, COVER.capture_id) == first
    # A second report of the same image changes nothing and schedules nothing more.
    streaming._rebuild_scheduled = False
    due = streaming._retry_due
    streaming._on_undrawn(COVER.capture_id)
    assert not streaming._rebuild_scheduled and streaming._retry_due == due
    # Tried again and failing again: twice the wait, each time, up to the longest.
    _retry(combined)
    streaming._on_undrawn(COVER.capture_id)
    assert _wait_ms(streaming, COVER.capture_id) == 2 * first
    for _ in range(12):
        _retry(combined)
        streaming._on_undrawn(COVER.capture_id)
    assert _wait_ms(streaming, COVER.capture_id) == imagerystream._RETRY_DELAY_MAX_MS


def test_an_image_that_fails_anew_waits_the_half_minute_again(combined):
    """The wait grows while an image stays broken, not with every failure of a session."""
    streaming = combined.streaming
    _sign_in(streaming)
    first = imagerystream._RETRY_DELAY_MS
    for _ in range(4):
        streaming._on_undrawn(COVER.capture_id)
        _retry(combined)
    streaming._on_undrawn(COVER.capture_id)
    assert _wait_ms(streaming, COVER.capture_id) == 16 * first
    # Tried again and drawn this time. When it fails long after, that is a new failure.
    _retry(combined)
    streaming._on_drawn(COVER.capture_id, combined.clock.now)
    combined.clock.now += imagerystream._STILL_BROKEN_S + 1
    streaming._on_undrawn(COVER.capture_id)
    assert _wait_ms(streaming, COVER.capture_id) == first


def test_an_image_drawn_in_one_tile_and_failing_in_another_has_stayed_broken(combined):
    """Else an image with one part that cannot be read would have the whole layer drawn
    again every half minute."""
    streaming = combined.streaming
    _sign_in(streaming)
    first = imagerystream._RETRY_DELAY_MS
    streaming._on_undrawn(COVER.capture_id)
    _retry(combined)
    # The tile that draws it is heard first, then the one that cannot.
    streaming._on_drawn(COVER.capture_id, combined.clock.now)
    streaming._on_undrawn(COVER.capture_id, combined.clock.now + 1)
    assert _wait_ms(streaming, COVER.capture_id) == 2 * first


def test_a_failure_heard_of_late_still_counts_against_the_retry(combined):
    """A read that hangs takes minutes to give up, and other tiles wait behind it."""
    streaming = combined.streaming
    _sign_in(streaming)
    first = imagerystream._RETRY_DELAY_MS
    streaming._on_undrawn(COVER.capture_id)
    _retry(combined)
    # Drawn in one tile. Another, asked for with it, gives up only much later: what
    # counts is when it was asked for.
    streaming._on_drawn(COVER.capture_id, combined.clock.now)
    asked = combined.clock.now + 1
    combined.clock.now += 2 * imagerystream._STILL_BROKEN_S
    streaming._on_undrawn(COVER.capture_id, asked)
    assert _wait_ms(streaming, COVER.capture_id) == 2 * first
    # An image no tile has drawn since it was tried again has stayed broken, though the
    # tile that fails was asked for minutes later: it waited its turn behind the others.
    _retry(combined)
    combined.clock.now += 2 * imagerystream._STILL_BROKEN_S
    streaming._on_undrawn(COVER.capture_id)
    assert _wait_ms(streaming, COVER.capture_id) == 4 * first
    # And however late a tile asked for at the retry is heard of.
    _retry(combined)
    asked = combined.clock.now + 1
    combined.clock.now += 2 * imagerystream._UNASKED_S
    streaming._on_undrawn(COVER.capture_id, asked)
    assert _wait_ms(streaming, COVER.capture_id) == 8 * first


def test_an_image_out_of_view_since_it_was_tried_again_fails_anew(combined):
    """No tile asked for it, so nothing says how the retry went: a failure hours later
    must not wait a quarter of an hour for what the image did before."""
    streaming = combined.streaming
    _sign_in(streaming)
    first = imagerystream._RETRY_DELAY_MS
    for _ in range(6):
        streaming._on_undrawn(COVER.capture_id)
        _retry(combined)
    streaming._on_undrawn(COVER.capture_id)
    assert _wait_ms(streaming, COVER.capture_id) == imagerystream._RETRY_DELAY_MAX_MS
    # Tried again with the view elsewhere. The first tile over it is asked for long after.
    _retry(combined)
    combined.clock.now += imagerystream._UNASKED_S + 1
    streaming._on_undrawn(COVER.capture_id)
    assert _wait_ms(streaming, COVER.capture_id) == first
    # Still broken when it is tried again, with the view on it: the wait grows as before.
    _retry(combined)
    streaming._on_undrawn(COVER.capture_id)
    assert _wait_ms(streaming, COVER.capture_id) == 2 * first


def test_a_tile_asked_for_before_the_retry_says_nothing_of_how_it_went(combined):
    streaming = combined.streaming
    _sign_in(streaming)
    asked = combined.clock.now
    streaming._on_undrawn(COVER.capture_id)
    _retry(combined)
    # A tile from before the retry, whose read gives up only now.
    streaming._rebuild_scheduled = False
    streaming._on_undrawn(COVER.capture_id, asked)
    assert streaming._failing == frozenset() and not streaming._rebuild_scheduled
    # Nor does such a tile say the image has been drawn since.
    streaming._on_drawn(COVER.capture_id, asked)
    assert not streaming._tried[COVER.capture_id].drawn
    # A tile asked for since the retry does count.
    streaming._on_undrawn(COVER.capture_id, combined.clock.now)
    assert _wait_ms(streaming, COVER.capture_id) == 2 * imagerystream._RETRY_DELAY_MS


def test_an_image_still_being_read_keeps_its_count_through_another_images_retry(combined):
    streaming = combined.streaming
    _sign_in(streaming)
    first = imagerystream._RETRY_DELAY_MS
    for _ in range(3):
        streaming._on_undrawn(COVER.capture_id)
        _retry(combined)
    # Its tiles are asked for, and their reads hang. Meanwhile another image fails and
    # is tried again.
    asked = combined.clock.now + 1
    streaming._on_undrawn(COVERED.capture_id)
    _retry(combined)
    assert streaming._failing == frozenset()
    # The read gives up: tried again three times, and failing again each time.
    streaming._on_undrawn(COVER.capture_id, asked)
    assert _wait_ms(streaming, COVER.capture_id) == 8 * first


def test_each_failing_image_waits_its_own_wait(combined, monkeypatch):
    streaming = combined.streaming
    _sign_in(streaming)
    timers: list[tuple[int, object]] = []

    def single_shot(delay, call):
        if delay:  # not the rebuild on the next turn of the event loop
            timers.append((delay, call))

    monkeypatch.setattr(imagerystream, "QTimer", SimpleNamespace(singleShot=single_shot))

    def pending_ms() -> int:
        """How long until the retry that is pending. Its timer may come sooner."""
        return round((streaming._retry_due - combined.clock.now) * 1000)

    for _ in range(6):
        streaming._on_undrawn(COVER.capture_id)
        _retry(combined)
    streaming._on_undrawn(COVER.capture_id)
    slow_wait, slow = pending_ms(), timers[-1][1]
    assert slow_wait == imagerystream._RETRY_DELAY_MAX_MS
    # Another image fails for the first time: the timer is brought forward for it.
    streaming._on_undrawn(COVERED.capture_id)
    quick_wait, quick = timers[-1]
    assert quick_wait == imagerystream._RETRY_DELAY_MS == pending_ms() and quick is not slow
    combined.clock.now += quick_wait / 1000
    generation = streaming.stack._generation
    quick()
    # It alone is tried again. The image that stays broken waits out its own wait, and
    # this retry is not one it can fail.
    assert streaming._failing == {COVER.capture_id} and streaming.stack._generation > generation
    assert COVERED.capture_id in streaming._tried and COVER.capture_id not in streaming._tried
    rest_wait, rest = pending_ms(), timers[-1][1]
    assert rest_wait == slow_wait - quick_wait
    # The timer that was replaced has nothing left to do.
    generation = streaming.stack._generation
    slow()
    assert streaming._failing == {COVER.capture_id} and streaming.stack._generation == generation
    # The image that stays broken is tried again when its own wait is over.
    combined.clock.now += rest_wait / 1000
    rest()
    assert streaming._failing == frozenset() and streaming.stack._generation > generation
    streaming._on_undrawn(COVER.capture_id)
    assert pending_ms() == imagerystream._RETRY_DELAY_MAX_MS


def test_a_retry_has_gdal_read_again_only_the_images_it_tries(combined, monkeypatch):
    """GDAL remembers a failed open, and that is all that keeps a tile from reading an
    image that is still waiting. Forgotten for every image, each retry of one would have
    the tiles over the others read those again, and wait on them, long before their turn."""
    streaming = combined.streaming
    _sign_in(streaming)
    forgotten: list[str] = []
    monkeypatch.setattr(
        imagerystream, "_forget_gdal", lambda prefix, **_kwargs: forgotten.append(prefix)
    )
    for _ in range(4):
        streaming._on_undrawn(COVER.capture_id)
        _retry(combined)
    streaming._on_undrawn(COVER.capture_id)
    forgotten.clear()
    streaming._on_undrawn(COVERED.capture_id)
    _retry(combined)
    assert streaming._failing == {COVER.capture_id}
    assert forgotten == [rules.capture_url(8123, "tok", COVERED.capture_id)]
    # An image replaced on the server is forgotten by itself too.
    forgotten.clear()
    streaming._on_problem(COVERED.capture_id, "visual", 409, "changed")
    assert forgotten == [rules.capture_url(8123, "tok", COVERED.capture_id)]


def test_no_retry_timer_outlasts_a_night_asleep(combined, monkeypatch):
    """Qt's timers stand still while the computer sleeps, and the waits do not."""
    streaming = combined.streaming
    _sign_in(streaming)
    timers: list[tuple[int, object]] = []

    def single_shot(delay, call):
        if delay:  # not the rebuild on the next turn of the event loop
            timers.append((delay, call))

    monkeypatch.setattr(imagerystream, "QTimer", SimpleNamespace(singleShot=single_shot))
    for _ in range(6):
        streaming._on_undrawn(COVER.capture_id)
        _retry(combined)
    streaming._on_undrawn(COVER.capture_id)
    delay, look = timers[-1]
    assert delay == imagerystream._RETRY_CHECK_MS < imagerystream._RETRY_DELAY_MAX_MS
    # The timer comes with the wait not over: nothing is tried, and it is set again.
    combined.clock.now += delay / 1000
    generation = streaming.stack._generation
    look()
    assert streaming._failing == {COVER.capture_id} and streaming.stack._generation == generation
    delay, look = timers[-1]
    assert delay == imagerystream._RETRY_CHECK_MS
    # Asleep all night. The wait ended hours ago, and the next look finds it so.
    combined.clock.now += 8 * 3600
    look()
    assert streaming._failing == frozenset() and streaming.stack._generation > generation


def test_the_clock_goes_on_while_the_computer_sleeps():
    times = SimpleNamespace(monotonic=100.0, wall=1_700_000_000.0)
    clock = imagerystream._Clock(lambda: times.monotonic, lambda: times.wall)
    start = clock()

    def passes(awake: float, wall: float | None = None) -> float:
        times.monotonic += awake
        times.wall += awake if wall is None else wall
        return clock() - start

    assert passes(30) == pytest.approx(30)
    # Asleep for a night: the monotonic clock stood still for all but a minute of it.
    night = 15 * 3600
    assert passes(60, 60 + night) == pytest.approx(90 + night)
    # The wall clock set back an hour takes nothing away, and nothing is added after.
    assert passes(10, 10 - 3600) == pytest.approx(100 + night)
    assert passes(10) == pytest.approx(110 + night)
    # The two clocks drifting a little apart is not sleep.
    assert passes(100, 100 + imagerystream._ASLEEP_S / 2) == pytest.approx(210 + night)
    # It is the clock the retries go by.
    streaming = imagerystream.ImageryStreaming(SimpleNamespace())
    assert isinstance(streaming._clock, imagerystream._Clock)


def test_images_that_failed_together_are_tried_together(combined):
    """Tiles report one after another: the layer is drawn again once, not once for each."""
    streaming = combined.streaming
    _sign_in(streaming)
    streaming._on_undrawn(COVER.capture_id)
    combined.clock.now += imagerystream._RETRY_TOGETHER_S - 1
    streaming._on_undrawn(COVERED.capture_id)
    _retry(combined)
    assert streaming._failing == frozenset() and streaming._retry_due is None
    # Further apart than that, each at its own time.
    streaming._forget_failing()
    streaming._on_undrawn(COVER.capture_id)
    combined.clock.now += imagerystream._RETRY_TOGETHER_S + 1
    streaming._on_undrawn(COVERED.capture_id)
    _retry(combined)
    assert streaming._failing == {COVERED.capture_id} and streaming._retry_due is not None


def test_images_whose_long_waits_end_minutes_apart_fall_into_step(combined):
    """In an outage that lasts, images fail as the map is moved, seconds or minutes apart.
    Every retry draws the whole layer again: one for each image would do so all the time."""
    streaming = combined.streaming
    _sign_in(streaming)
    longest = imagerystream._RETRY_DELAY_MAX_MS / 1000
    apart = longest / imagerystream._RETRY_TOGETHER_PART - 1
    assert apart > 10 * imagerystream._RETRY_TOGETHER_S

    def waiting(second_after: float) -> None:
        now = combined.clock.now
        streaming._waits = {
            COVER.capture_id: imagerystream._Wait(5, now + 20),
            COVERED.capture_id: imagerystream._Wait(5, now + 20 + second_after),
        }
        streaming._failing = frozenset(streaming._waits)

    waiting(apart)
    # Looked at before either wait is over, nothing is tried, however near the first is.
    generation = streaming.stack._generation
    streaming._retry_failing()
    assert len(streaming._failing) == 2 and streaming.stack._generation == generation
    # The first wait over, the second goes with it: one retry, the layer drawn again once.
    _retry(combined)
    assert streaming._failing == frozenset() and streaming.stack._generation == generation + 1
    # Not an image with more of its wait to go than that.
    waiting(apart + 2)
    _retry(combined)
    assert streaming._failing == {COVERED.capture_id}
    # Nor one whose own wait is a short one, though it ends as soon after.
    now = combined.clock.now
    streaming._waits = {
        COVER.capture_id: imagerystream._Wait(5, now),
        COVERED.capture_id: imagerystream._Wait(0, now + 3 * imagerystream._RETRY_TOGETHER_S),
    }
    streaming._failing = frozenset(streaming._waits)
    _retry(combined)
    assert streaming._failing == {COVERED.capture_id}


def test_a_reconnect_tries_every_failing_image_afresh(combined):
    streaming = combined.streaming
    _sign_in(streaming)
    for _ in range(3):
        streaming._on_undrawn(COVER.capture_id)
        _retry(combined)
    streaming._on_undrawn(COVER.capture_id)
    turn = streaming._retry_turn
    asked = combined.clock.now
    combined.clock.now += 1
    assert streaming._forget_failing() == {COVER.capture_id}
    assert streaming._failing == frozenset() and streaming._retry_due is None
    # The retry that was pending has nothing left to do.
    generation = streaming.stack._generation
    streaming._retry_failing(turn)
    assert streaming.stack._generation == generation
    # A tile asked for before the reconnect says nothing of what fails after it.
    streaming._on_undrawn(COVER.capture_id, asked)
    assert streaming._failing == frozenset()
    # And the image starts afresh.
    streaming._on_undrawn(COVER.capture_id)
    assert _wait_ms(streaming, COVER.capture_id) == imagerystream._RETRY_DELAY_MS


def test_a_reconnect_after_a_server_error_leaves_the_waits_of_failing_images_alone(
    combined, monkeypatch
):
    """It comes back every half minute for as long as a single image's layer cannot open."""
    streaming = combined.streaming
    _sign_in(streaming)
    monkeypatch.setattr(imagerystream, "mosaic_layers", lambda *_args: [object()])
    forgotten: list[str] = []
    monkeypatch.setattr(
        imagerystream, "_forget_gdal", lambda prefix, **_kwargs: forgotten.append(prefix)
    )
    streaming.ensure_started = lambda: streaming._proxy
    streaming.stack._refresh_mosaic_layers = lambda: None
    for _ in range(3):
        streaming._on_undrawn(COVER.capture_id)
        _retry(combined)
    streaming._on_undrawn(COVER.capture_id)
    forgotten.clear()
    due, generation = streaming._retry_due, streaming.stack._generation
    streaming.reconnect_layers(afresh=False)
    assert streaming._failing == {COVER.capture_id}
    assert streaming._retry_due == due and streaming.stack._generation == generation
    assert _wait_ms(streaming, COVER.capture_id) == 8 * imagerystream._RETRY_DELAY_MS
    # Nor does GDAL forget that the image failed, or the next tile would read it again.
    assert forgotten == []
    # After a sign-in or a renewal every image is tried afresh, at once.
    streaming.reconnect_layers()
    assert forgotten == ["http://127.0.0.1:8123/tok/"]
    assert streaming._failing == frozenset() and streaming.stack._generation > generation
    streaming._on_undrawn(COVER.capture_id)
    assert _wait_ms(streaming, COVER.capture_id) == imagerystream._RETRY_DELAY_MS


def test_a_reconnect_after_a_server_error_has_gdal_forget_only_the_layers_that_cannot_open(
    combined, monkeypatch
):
    streaming = combined.streaming
    _sign_in(streaming)
    other = AssetRef(COVER.capture_id, "analysis")

    def single(ref: AssetRef):
        return SimpleNamespace(
            id=lambda: ref.key,
            source=lambda: rules.layer_source(8123, "tok", ref),
            triggerRepaint=lambda: None,
        )

    shut, fine = single(REF), single(other)
    monkeypatch.setattr(
        imagerystream, "streamed_layers", lambda *_args: [(shut, REF), (fine, other)]
    )
    monkeypatch.setattr(imagerystream, "_usable", lambda layer: layer is fine)
    forgotten: list[str] = []
    monkeypatch.setattr(
        imagerystream, "_forget_gdal", lambda prefix, **_kwargs: forgotten.append(prefix)
    )
    streaming.ensure_started = lambda: streaming._proxy
    reopened: list[list[str]] = []
    streaming._reopen = lambda layer_ids: reopened.append(list(layer_ids))
    streaming.reconnect_layers(afresh=False)
    assert forgotten == [rules.source_url(8123, "tok", REF)]
    assert reopened == [[REF.key]]
    # A sign-in or a renewal forgets everything, as before.
    forgotten.clear()
    streaming.reconnect_layers()
    assert forgotten == ["http://127.0.0.1:8123/tok/"]


def test_the_reconnect_a_server_error_schedules_is_not_one_afresh(combined, monkeypatch):
    streaming = combined.streaming
    _sign_in(streaming)
    timers: list[tuple[int, object]] = []
    monkeypatch.setattr(
        imagerystream,
        "QTimer",
        SimpleNamespace(singleShot=lambda delay, call: timers.append((delay, call))),
    )
    monkeypatch.setattr(imagerystream, "streamed_layers", lambda *_args: [(object(), REF)])
    monkeypatch.setattr(imagerystream, "_usable", lambda _layer: False)
    asked: list[dict] = []
    streaming.reconnect_layers = lambda **kwargs: asked.append(kwargs)
    streaming._schedule_reconnect()
    ((delay, run),) = timers
    assert delay == imagerystream._RECONNECT_DELAY_MS
    run()
    assert asked == [{"afresh": False}]


def _signed_in_as(combined, email: str, authcfg: str = "cfg", *, signed_in: bool = False) -> None:
    """A sign-in as the plugin's settings hold it, told to the stream as every one is:
    ``signed_in`` when somebody signed in, not when the sign-in was renewed."""
    streaming = combined.streaming
    streaming._service = SimpleNamespace(
        check_open=lambda: None,
        reset=lambda: None,
        retry=lambda: None,
        warm=lambda _ref: None,
    )
    streaming._cache = lambda: SimpleNamespace(bind_owner=lambda _owner: False, clear=lambda: None)
    paths = {
        "signed_urls_path": "/v1/signed-urls",
        "imagery_catalog_path": "/v1/imagery/catalog",
        "planetscope_catalog_path": "/elsewhere/planetscope",
    }
    combined.plugin.settings = SimpleNamespace(
        authcfg_for=lambda _track: authcfg,
        api_base_url="https://api.example",
        oauth_email=email,
        get=paths.get,
    )
    streaming.update_identity(signed_in=signed_in)


def test_a_new_sign_in_draws_what_the_last_one_was_refused(combined):
    streaming = combined.streaming
    _signed_in_as(combined, "somebody@example.org", signed_in=True)
    streaming._on_problem(COVER.capture_id, "visual", 403, "refused")
    streaming._on_undrawn(COVERED.capture_id)
    streaming._rebuild_changed()
    assert COVER.capture_id in streaming.stack._index.hidden
    # A renewal is not a sign-in: what this one was refused stays refused.
    generation = streaming.stack._generation
    _signed_in_as(combined, "somebody@example.org")
    assert streaming._refused == {COVER.capture_id}
    assert streaming._failing == {COVERED.capture_id}
    assert streaming.stack._generation == generation
    # Signed in again, to the same account. The stored credentials are reused, so nothing
    # but the plugin's word tells it from a renewal. Every image is asked for afresh, and
    # the stack is worked out without the refusal there and then.
    _signed_in_as(combined, "somebody@example.org", signed_in=True)
    assert streaming._refused == set() and streaming._failing == frozenset()
    assert COVER.capture_id not in streaming.stack._index.hidden
    assert streaming.stack._covered == {COVERED.capture_id}
    assert streaming.stack._generation > generation
    # A sign-in that changes nothing of this draws nothing again.
    generation = streaming.stack._generation
    _signed_in_as(combined, "somebody@example.org", signed_in=True)
    assert streaming.stack._generation == generation
    # A credential stored anew is a new sign-in too, whoever says so.
    streaming._on_problem(COVER.capture_id, "visual", 403, "refused")
    streaming._rebuild_changed()
    assert COVER.capture_id in streaming.stack._index.hidden
    _signed_in_as(combined, "somebody@example.org", "another")
    assert streaming._refused == set()
    assert COVER.capture_id not in streaming.stack._index.hidden


def test_another_account_starts_from_nothing_the_last_one_was_shown(combined, monkeypatch):
    """Signed in as somebody else without signing out first."""
    streaming = combined.streaming
    _signed_in_as(combined, "somebody@example.org")
    streaming._on_problem(COVER.capture_id, "visual", 403, "refused")
    streaming._rebuild_changed()
    streaming._on_undrawn(COVERED.capture_id)
    _draw_tiles(streaming)
    z, x, y = tile_at(-29.95, 10.05)
    drawn = rules.TileRef("visual", streaming.stack._generation, z, x, y)
    assert streaming.stack._tiles.get(drawn) is not None
    timers: list = []
    monkeypatch.setattr(
        imagerystream,
        "QTimer",
        SimpleNamespace(singleShot=lambda _delay, call: timers.append(call)),
    )
    monkeypatch.setattr(imagerystream, "mosaic_layers", lambda *_args: [object()])
    monkeypatch.setattr(imagerystream, "_forget_gdal", lambda prefix, **_kwargs: None)
    streaming.stack._refresh_mosaic_layers = lambda: None
    loaded: list[int] = []
    streaming.stack._load_catalog = lambda *_args, **_kwargs: loaded.append(1)
    generation = streaming.stack._generation
    _signed_in_as(combined, "another@example.org")
    # Not the tiles drawn for the last account, nor its catalog, refusals and failures.
    assert streaming.stack._tiles.get(drawn) is None
    assert streaming.stack._records is None and streaming.stack._index.records == ()
    assert streaming._refused == set() and streaming._failing == frozenset()
    assert streaming._retry_due is None
    # New tile URLs, and this account's own catalog.
    assert streaming.stack._generation > generation
    for call in timers:
        call()
    assert loaded == [1]


def test_another_account_reads_its_catalog_with_only_the_footprints_shown(combined, monkeypatch):
    """Nothing has been streamed, so there is no proxy and no layer to reconnect: the
    footprints on the map are the previous account's all the same."""
    streaming = combined.streaming
    streaming._proxy = None
    _signed_in_as(combined, "somebody@example.org")
    timers: list = []
    monkeypatch.setattr(
        imagerystream,
        "QTimer",
        SimpleNamespace(singleShot=lambda _delay, call: timers.append(call)),
    )
    footprints = SimpleNamespace(fields=lambda: SimpleNamespace(indexOf=lambda _name: -1))
    monkeypatch.setattr(imagerystream, "footprints_layer", lambda *_args: footprints)
    loaded: list[int] = []
    streaming.stack._load_catalog = lambda *_args, **_kwargs: loaded.append(1)
    _signed_in_as(combined, "another@example.org", signed_in=True)
    assert streaming.stack._records is None
    for call in timers:
        call()
    assert loaded == [1]
    # With a combined layer as well, the reconnect is what reads it: once, not twice.
    monkeypatch.setattr(imagerystream, "mosaic_layers", lambda *_args: [object()])
    reconnected: list[int] = []
    streaming.reconnect_layers = lambda **_kwargs: reconnected.append(1)
    timers.clear()
    _signed_in_as(combined, "somebody@example.org", signed_in=True)
    for call in timers:
        call()
    assert (loaded, reconnected) == ([1], [1])


def test_signing_in_after_signing_out_reads_the_catalog_with_only_the_footprints_shown(
    combined, monkeypatch
):
    """The sign-out emptied the catalog, and the footprints on the map are still those of
    whoever signed out."""
    streaming = combined.streaming
    streaming._proxy = None
    _signed_in_as(combined, "somebody@example.org")
    timers: list = []
    monkeypatch.setattr(
        imagerystream,
        "QTimer",
        SimpleNamespace(singleShot=lambda _delay, call: timers.append(call)),
    )
    footprints = SimpleNamespace(fields=lambda: SimpleNamespace(indexOf=lambda _name: -1))
    monkeypatch.setattr(imagerystream, "footprints_layer", lambda *_args: footprints)
    loaded: list[int] = []
    streaming.stack._load_catalog = lambda *_args, **_kwargs: loaded.append(1)
    streaming.sign_out()
    assert streaming.stack._records is None and loaded == []
    _signed_in_as(combined, "another@example.org", signed_in=True)
    for call in timers:
        call()
    assert loaded == [1]
    # The same sign-in told of again reads nothing more: that read is under way.
    timers.clear()
    _signed_in_as(combined, "another@example.org", signed_in=True)
    for call in timers:
        call()
    assert loaded == [1]


def test_another_account_after_a_sign_in_ran_out_hears_of_images_that_cannot_be_drawn(
    combined, monkeypatch
):
    """A sign-in that ran out leaves a reconnect wanted, and failed draws unheard until
    it comes. Signing in as somebody else is that reconnect."""
    streaming = combined.streaming
    _signed_in_as(combined, "somebody@example.org")
    monkeypatch.setattr(
        imagerystream, "QTimer", SimpleNamespace(singleShot=lambda _delay, _call: None)
    )
    monkeypatch.setattr(imagerystream, "mosaic_layers", lambda *_args: [object()])
    monkeypatch.setattr(imagerystream, "_forget_gdal", lambda prefix, **_kwargs: None)
    streaming.stack._refresh_mosaic_layers = lambda: None
    streaming._needs_reconnect = True  # a 401 came: the last account's sign-in ran out
    _signed_in_as(combined, "another@example.org", signed_in=True)
    assert not streaming._needs_reconnect
    streaming._on_undrawn(COVER.capture_id)
    assert streaming._failing == {COVER.capture_id}


def test_a_label_takes_its_date_from_the_image_drawn_not_one_that_cannot_be(combined):
    streaming = combined.streaming
    _sign_in(streaming)
    layer = _combined_layer()
    streaming._view_centre = lambda: (-29.95, 10.05)
    assert streaming._capture_in_view(layer).stac_id == COVER.stac_id
    # The newer image cannot be read: the older one is drawn there, and gives the date.
    streaming._on_undrawn(COVER.capture_id)
    streaming._rebuild_changed()
    assert streaming._capture_in_view(layer).stac_id == COVERED.stac_id
    _retry(combined)
    assert streaming._capture_in_view(layer).stac_id == COVER.stac_id


def test_a_label_takes_its_date_from_what_the_tile_under_the_view_drew(combined):
    """An image that could not be drawn in another tile, or in the other rendering, is
    still the image on top where a tile drew it."""
    streaming = combined.streaming
    _sign_in(streaming)
    layer = _combined_layer()
    centre = (-29.95, 10.05)
    streaming._view_centre = lambda: centre

    def draw_the_middle() -> None:
        z, x, y = tile_at(*centre)
        streaming._render_tile(rules.TileRef("visual", streaming.stack._generation, z, x, y))

    # A tile at the edge of the view could not draw the newer image, which waits to be
    # tried again. The tile in the middle draws it.
    streaming._on_undrawn(COVER.capture_id)
    streaming._rebuild_changed()
    draw_the_middle()
    assert streaming._failing == {COVER.capture_id}
    assert streaming._capture_in_view(layer).stac_id == COVER.stac_id
    # Nothing is known of the NIR layer's tile there: not an image that is waiting.
    assert streaming._capture_in_view(_combined_layer("nir")).stac_id == COVERED.stac_id
    # The tile served again from memory is still the one on the map.
    draw_the_middle()
    assert streaming._capture_in_view(layer).stac_id == COVER.stac_id
    # Tried again, it hides the older image again, and the tile in the middle cannot
    # draw it: nothing shows there, and no image gives a date.
    _retry(combined)
    combined.broken.add(COVER.capture_id)
    draw_the_middle()
    assert streaming._failing == frozenset()
    assert streaming._capture_in_view(layer) is None
    # Once that is heard of, the older image is drawn there, and gives the date.
    streaming._on_undrawn(COVER.capture_id)
    streaming._rebuild_changed()
    draw_the_middle()
    assert streaming._capture_in_view(layer).stac_id == COVERED.stac_id


def test_a_label_takes_its_date_from_the_tile_of_the_zoom_the_view_is_drawn_from(combined):
    """QGIS keeps the tiles it has drawn, and coming back to a zoom asks for none of them
    again: the tile asked for last is then one of another zoom, not the one on the map."""
    streaming = combined.streaming
    _sign_in(streaming)
    _relay_to(streaming)
    # Two images known by their boxes only: neither covers, so one that cannot be drawn
    # changes nothing of what the layer draws, and no tile is drawn again for it.
    under = COVERED
    top = capture(3, NEW, (-30.05, 9.95, -29.85, 10.15), outline=False)
    streaming.stack._records = (under, top)
    streaming.stack._rebuild_index()
    layer = _combined_layer()
    centre = (-29.95, 10.05)
    view = SimpleNamespace(zoom=14)
    streaming._view_centre = lambda: centre
    streaming._view_zoom = lambda: view.zoom

    def draw_the_middle() -> None:
        x, y = rules.tile_at(*centre, view.zoom)
        tile = rules.TileRef("visual", streaming.stack._generation, view.zoom, x, y)
        streaming._render_tile(tile)

    draw_the_middle()
    assert streaming._capture_in_view(layer).stac_id == top.stac_id
    # Zoomed in, the tile in the middle cannot draw the image on top.
    view.zoom = 15
    combined.broken.add(top.capture_id)
    generation = streaming.stack._generation
    draw_the_middle()
    streaming._rebuild_changed()
    assert streaming._failing == {top.capture_id} and streaming.stack._generation == generation
    assert streaming._capture_in_view(layer).stac_id == under.stac_id
    # Zoomed out again, QGIS draws the tile it kept, which shows the image on top.
    view.zoom = 14
    assert streaming._capture_in_view(layer).stac_id == top.stac_id
    # At a zoom with no tile known yet, the nearest one that is: what QGIS shows till then.
    view.zoom = 17
    assert streaming._capture_in_view(layer).stac_id == under.stac_id
    # With the view's zoom not to be had, the tile asked for last.
    view.zoom = None
    assert streaming._capture_in_view(layer).stac_id == under.stac_id


def test_a_failed_draw_is_not_counted_while_signed_out_or_while_the_sign_in_is_renewed(combined):
    streaming = combined.streaming
    streaming._on_undrawn(COVER.capture_id)  # nobody signed in
    assert streaming._failing == frozenset()
    _sign_in(streaming)
    streaming._needs_reconnect = True  # a 401 came first: every image fails, for now
    streaming._on_undrawn(COVER.capture_id)
    assert streaming._failing == frozenset()
    # A refused image has its own list.
    streaming._needs_reconnect = False
    streaming._refused = {COVER.capture_id}
    streaming._on_undrawn(COVER.capture_id)
    assert streaming._failing == frozenset()


def test_a_failed_draw_that_hid_nothing_does_not_redraw_the_layer(combined):
    streaming = combined.streaming
    _sign_in(streaming)
    streaming._on_undrawn(COVERED.capture_id)  # the older image: it covers nothing
    generation = streaming.stack._generation
    streaming._rebuild_changed()
    assert streaming.stack._generation == generation


def test_refusals_arriving_together_work_the_stack_out_once(combined):
    streaming = combined.streaming
    rebuilt: list[int] = []
    rebuild = streaming.stack._rebuild_index
    streaming.stack._rebuild_index = lambda *args, **kwargs: (rebuilt.append(1), rebuild())[1]
    streaming._on_problem(COVER.capture_id, "visual", 403, "refused")
    streaming._on_problem(COVERED.capture_id, "visual", 404, "gone")
    assert rebuilt == [] and streaming._rebuild_scheduled
    generation = streaming.stack._generation
    streaming._rebuild_changed()
    assert rebuilt == [1]
    assert {COVER.capture_id, COVERED.capture_id} <= streaming.stack._index.hidden
    assert streaming.stack._generation > generation


def test_an_account_refused_every_image_is_warned_once(combined):
    """The API refuses an account, not an image: one warning, not one for each image."""
    streaming = combined.streaming
    _signed_in_as(combined, "somebody@example.org", signed_in=True)

    def warnings() -> int:
        return sum("was refused" in message for message in combined.messages)

    streaming._on_problem(COVER.capture_id, "visual", 403, "imagery access is not granted")
    streaming._on_problem(COVERED.capture_id, "visual", 403, "imagery access is not granted")
    assert warnings() == 1
    # Each image is left out all the same, and marked as refused in the list.
    assert streaming._refused == {COVER.capture_id, COVERED.capture_id}
    # A renewal is the same sign-in: it has been told.
    _signed_in_as(combined, "somebody@example.org")
    streaming._on_problem(COVER.capture_id, "analysis", 403, "imagery access is not granted")
    assert warnings() == 1
    # Somebody who signs in again and is refused again is told again, once.
    _signed_in_as(combined, "somebody@example.org", signed_in=True)
    streaming._on_problem(COVER.capture_id, "visual", 403, "imagery access is not granted")
    streaming._on_problem(COVERED.capture_id, "visual", 403, "imagery access is not granted")
    assert warnings() == 2
    # And so is another account, signed in to without signing out first.
    _signed_in_as(combined, "another@example.org")
    streaming._on_problem(COVER.capture_id, "visual", 403, "imagery access is not granted")
    assert warnings() == 3


def test_a_new_project_does_not_keep_the_last_projects_choices(combined):
    streaming = combined.streaming
    streaming.stack.hide_images([COVER.capture_id])
    generation = streaming.stack._generation
    streaming.on_project_cleared()
    assert streaming.stack._hidden == set() and streaming.stack._shown == set()
    assert COVER.capture_id not in streaming.stack._index.hidden
    assert streaming.stack._generation > generation
    # Forgotten in memory only: the project that is gone keeps what was saved in it.
    scope = imagerystream._PROJECT_SCOPE
    assert combined.project.entries[(scope, rules.HIDDEN_KEY)] == COVER.capture_id
    # With nothing to forget, nothing is redrawn.
    generation = streaming.stack._generation
    streaming.on_project_cleared()
    assert streaming.stack._generation == generation


def test_resetting_the_choices_goes_back_to_what_the_layer_draws_by_itself(combined):
    streaming = combined.streaming
    streaming.stack.show_all()
    assert COVERED.capture_id in streaming.stack._index.chosen and not streaming.stack._covered
    assert "Reset to defaults" in combined.messages[-1]
    streaming.stack.reset_choices()
    assert streaming.stack._hidden == set() and streaming.stack._shown == set()
    assert streaming.stack._index.chosen == frozenset()
    assert streaming.stack._covered == {COVERED.capture_id}
    assert "1 choice(s)" in combined.messages[-1]
    assert "1 image(s) wholly under newer images" in combined.messages[-1]
    _draw_tiles(streaming)
    assert COVERED.capture_id not in combined.read
    # Saved, so the project opens the same way.
    scope = imagerystream._PROJECT_SCOPE
    assert combined.project.entries[(scope, rules.SHOWN_KEY)] == ""
    assert combined.project.entries[(scope, rules.HIDDEN_KEY)] == ""
    # A hidden image comes back too.
    streaming.stack.hide_images([COVER.capture_id])
    streaming.stack.reset_choices()
    assert COVER.capture_id not in streaming.stack._index.hidden


def test_another_projects_choices_are_not_drawn_from_tiles_kept_for_the_last(combined):
    streaming = combined.streaming
    z, x, y = tile_at(-29.95, 10.05)
    before = rules.TileRef("visual", streaming.stack._generation, z, x, y)
    streaming._render_tile(before)
    assert combined.read == [COVER.capture_id]
    assert streaming.stack._tiles.get(before) is not None
    # Another project is opened, in which somebody left the newer image out.
    scope = imagerystream._PROJECT_SCOPE
    combined.project.entries[(scope, rules.HIDDEN_KEY)] = COVER.capture_id
    streaming.on_project_read()
    assert streaming.stack._generation > before.generation
    assert streaming.stack._tiles.get(before) is None
    combined.read.clear()
    streaming._render_tile(rules.TileRef("visual", streaming.stack._generation, z, x, y))
    assert combined.read == [COVERED.capture_id]


def _catalog_of(combined, monkeypatch, reads: list[dict], *, planetscope=()) -> list[int]:
    """Serve ``reads`` -- one ``{offset: page}`` per read of the purchased imagery's
    catalog -- and run tasks at once. The PlanetScope images' catalogue lists the
    features ``planetscope``, or fails with it when it is an error. Returns the offsets
    asked for of the purchased imagery's catalog, as they come."""
    _sign_in(combined.streaming)
    asked: list[int] = []
    state = {"read": -1}

    def fetch(_base_url, path, _authcfg, _feedback, *, offset, limit):
        if path == PLANETSCOPE_PATH:
            if isinstance(planetscope, Exception):
                raise planetscope
            listed = list(planetscope)
            return {"features": listed, "next_offset": None, "numberMatched": len(listed)}
        if offset == 0:
            state["read"] += 1
        asked.append(offset)
        return reads[min(state["read"], len(reads) - 1)][offset]

    monkeypatch.setattr(imagerystream.client, "fetch_imagery_catalog", fetch)
    feedback = SimpleNamespace(isCanceled=lambda: False)
    combined.plugin._run_read_task = lambda _name, work, done: done(work(feedback))
    return asked


def test_an_image_added_while_the_catalog_is_read_is_not_missed(combined, monkeypatch):
    """Pages count from the newest: an image added between two requests repeats the last
    image of a page on the next, and is itself on neither. The catalog is read again."""
    streaming = combined.streaming
    added = feature(3, "2026-06-01T00:00:00+00:00", (-40.0, 10.0, -39.9, 10.1))
    newer = feature(2, NEW, (-30.05, 9.95, -29.85, 10.15))
    older = feature(1, OLD, (-30.0, 10.0, -29.9, 10.1), outline=False)
    asked = _catalog_of(
        combined,
        monkeypatch,
        [
            {
                0: {"features": [newer], "next_offset": 1, "numberMatched": 2},
                1: {"features": [newer, older], "next_offset": None, "numberMatched": 3},
            },
            {0: {"features": [added, newer, older], "next_offset": None, "numberMatched": 3}},
        ],
    )
    streaming.stack._records = None
    streaming.stack._load_catalog()
    assert asked == [0, 1, 0]
    assert [record.capture_id for record in streaming.stack._records] == [
        capture(3, NEW, (0, 0, 1, 1)).capture_id,
        COVER.capture_id,
        COVERED.capture_id,
    ]
    assert streaming.stack._covered == {COVERED.capture_id}


def test_an_image_still_repeated_on_the_second_read_is_kept_once(combined, monkeypatch):
    streaming = combined.streaming
    newer = feature(2, NEW, (-30.05, 9.95, -29.85, 10.15))
    older = feature(1, OLD, (-30.0, 10.0, -29.9, 10.1), outline=False)
    pages = {
        0: {"features": [newer], "next_offset": 1, "numberMatched": 2},
        1: {"features": [newer, older], "next_offset": None, "numberMatched": 3},
    }
    asked = _catalog_of(combined, monkeypatch, [pages])
    streaming.stack._records = None
    streaming.stack._load_catalog(footprints=False, announce=True)
    assert asked == [0, 1] * imagerystream.CATALOG_READS
    assert streaming.stack._records == (COVER, COVERED)
    # The newer image is drawn, not taken to be under its own second listing.
    assert COVER.capture_id not in streaming.stack._index.hidden
    assert streaming.stack._covered == {COVERED.capture_id}


def test_the_catalog_is_said_to_be_cut_short_only_when_it_was(combined, monkeypatch):
    streaming = combined.streaming
    filled: list = []
    layer = SimpleNamespace(name=lambda: "Imagery footprints")
    streaming.stack._fill_footprints = lambda records: (filled.append(records), layer)[1]
    newer = feature(2, NEW, (-30.05, 9.95, -29.85, 10.15))
    older = feature(1, OLD, (-30.0, 10.0, -29.9, 10.1), outline=False)
    # The count is one more than was read, as when an image is added meanwhile.
    _catalog_of(
        combined,
        monkeypatch,
        [{0: {"features": [newer, older], "next_offset": None, "numberMatched": 3}}],
    )
    streaming.stack._load_catalog(footprints=True, announce=True)
    assert filled and "only the newest" not in combined.messages[-1]
    # Every page allowed was read and the catalog has more.
    monkeypatch.setattr(imagerystream, "FOOTPRINT_MAX_PAGES", 1)
    _catalog_of(
        combined,
        monkeypatch,
        [{0: {"features": [newer], "next_offset": 1, "numberMatched": 2}}],
    )
    streaming.stack._load_catalog(footprints=True, announce=True)
    assert "The catalog lists 2; only the newest 1 were loaded." in combined.messages[-1]


def test_filling_the_footprints_does_not_recolour_the_ones_it_replaces(combined, monkeypatch):
    streaming = combined.streaming
    updated: list[int] = []
    streaming.stack._update_footprint_shown = lambda: updated.append(1)
    streaming.stack._fill_footprints = lambda records: SimpleNamespace(name=lambda: "footprints")
    newer = feature(2, NEW, (-30.05, 9.95, -29.85, 10.15))
    _catalog_of(
        combined,
        monkeypatch,
        [{0: {"features": [newer], "next_offset": None, "numberMatched": 1}}],
    )
    streaming.stack._load_catalog(footprints=True)
    assert updated == []
    # With no footprints layer to fill, the rebuild keeps what there is up to date.
    monkeypatch.setattr(imagerystream, "footprints_layer", lambda *_args: None)
    streaming.stack._load_catalog()
    assert updated == [1]


def test_images_streamed_together_are_stacked_newest_on_top(combined, monkeypatch):
    created: list[str] = []

    class FakeRaster:
        def __init__(self, _source, name, _provider):
            self._name = name
            created.append(name)

        def isValid(self):  # noqa: N802
            return True

        def name(self):
            return self._name

        def setCustomProperty(self, *_args):  # noqa: N802
            pass

    monkeypatch.setattr(imagerystream, "QgsRasterLayer", FakeRaster)
    probe = imagerystream.Probe(width=512, height=512, overviews=(), pixel_size_m=None)
    middle = capture(3, "2025-06-01T00:00:00+00:00", (-30.0, 10.0, -29.9, 10.1))
    # The API answers newest first.
    results = [
        (record, AssetRef(record.capture_id, "analysis"), probe, "")
        for record in (COVER, middle, COVERED)
    ]
    combined.streaming._add_streamed(combined.streaming._proxy, results, "analysis", 0)
    (group,) = combined.project.root.groups
    top_down = [layer.name() for layer in group.layers]
    assert top_down == [rules.layer_name(r, "analysis") for r in (COVER, middle, COVERED)]


# --- Images in view: ticks, the order dragged, and Reset to defaults ------------------------

#: The map's view, in WGS84: the whole of COVERED, inside COVER.
VIEW = (-30.01, 9.99, -29.89, 10.11)


class FakeDock:
    """What the panel was last told to show under Images in view."""

    def __init__(self) -> None:
        self.rows: list = []
        self.note = ""
        self.selected: list[str] | None = None

    def set_imagery_rows(self, rows, note):
        self.rows, self.note = list(rows), note

    def select_imagery_rows(self, capture_ids):
        self.selected = list(capture_ids)

    def ids(self) -> list[str]:
        return [row.capture_id for row in self.rows]


@pytest.fixture
def listed(combined):
    """The combined layer with a panel and a map view over both images."""
    combined.plugin.dock = FakeDock()
    combined.streaming._canvas_bbox = lambda quiet=False: VIEW
    combined.streaming.refresh_view_list()
    return combined


def _saved(project, key: str) -> str:
    return project.entries.get(("cvi-label-client", key), "")


def _reopened(plugin, records) -> imagerystream.ImageryStreaming:
    """The same project opened again in another session."""
    again = imagerystream.ImageryStreaming(plugin)
    again._cover_factory = lambda: boxes_cover
    again.stack._records = tuple(records)
    again.stack._load_choices()
    return again


def test_the_list_holds_the_images_in_view_top_first_with_their_states(listed):
    dock = listed.plugin.dock
    assert dock.ids() == [COVER.capture_id, COVERED.capture_id]
    assert [row.state for row in dock.rows] == ["shown", "covered"]
    assert dock.note == "2 image(s) in view, top first."
    # Panned away: nothing in view.
    listed.streaming._canvas_bbox = lambda quiet=False: (-28.0, 12.0, -27.9, 12.1)
    listed.streaming.refresh_view_list()
    assert dock.rows == [] and dock.note == "No catalog images in view."
    # Signed out: no catalog to list.
    listed.streaming.stack._records = None
    listed.streaming.stack._rebuild_index()
    assert "footprints" in dock.note


def test_ticking_a_covered_image_draws_it_and_is_saved_with_the_project(listed):
    streaming, project = listed.streaming, listed.project
    streaming.stack.set_image_shown(COVERED.capture_id, True)
    _draw_tiles(streaming)
    assert COVERED.capture_id in listed.read
    assert COVERED.capture_id in _saved(project, "imagery_shown")
    assert [row.state for row in listed.plugin.dock.rows] == ["shown", "shown-covered"]
    # A tick says nothing on the message bar: the row says it.
    assert listed.messages == []
    again = _reopened(listed.plugin, (COVERED, COVER))
    assert COVERED.capture_id not in again.stack._index.hidden
    # Unticked: the same choice as Hide selected images.
    streaming.stack.set_image_shown(COVER.capture_id, False)
    assert COVER.capture_id in _saved(project, "imagery_hidden")
    assert COVER.capture_id in streaming.stack._index.hidden
    assert listed.plugin.dock.rows[0].state == "off"


def test_a_tick_is_the_same_choice_as_show_or_hide_selected(listed):
    streaming = listed.streaming
    streaming.stack.set_image_shown(COVERED.capture_id, True)
    by_tick = (set(streaming.stack._shown), set(streaming.stack._hidden))
    streaming.stack.reset_choices()
    streaming.stack.show_images([COVERED.capture_id])
    assert (set(streaming.stack._shown), set(streaming.stack._hidden)) == by_tick


def test_a_tick_that_changes_nothing_is_not_remembered(listed):
    """Unticked and ticked again, an image is as it was. Remembered as turned on, it
    would be drawn, and downloaded, under images that come to cover it later."""
    streaming, project = listed.streaming, listed.project
    streaming.stack.set_image_shown(COVER.capture_id, False)
    streaming.stack.set_image_shown(COVER.capture_id, True)
    assert (streaming.stack._shown, streaming.stack._hidden) == (set(), set())
    assert _saved(project, "imagery_shown") == "" and _saved(project, "imagery_hidden") == ""
    # A covered image ticked and unticked is covered again, not turned off: turning off
    # the image over it brings it back, as it would any covered image.
    streaming.stack.set_image_shown(COVERED.capture_id, True)
    streaming.stack.set_image_shown(COVERED.capture_id, False)
    assert (streaming.stack._shown, streaming.stack._hidden) == (set(), set())
    assert [row.state for row in listed.plugin.dock.rows] == ["shown", "covered"]
    streaming.stack.set_image_shown(COVER.capture_id, False)
    assert [row.state for row in listed.plugin.dock.rows] == ["off", "shown"]


def test_an_image_that_could_not_be_drawn_says_so_in_the_list(listed):
    streaming, dock = listed.streaming, listed.plugin.dock
    _sign_in(streaming)
    streaming._on_undrawn(COVER.capture_id)
    streaming._rebuild_changed()
    # Ticked still, and tried again; the image under it is drawn meanwhile.
    assert [(row.state, row.ticked) for row in dock.rows] == [("failing", True), ("shown", True)]
    _retry(listed)
    assert [row.state for row in dock.rows] == ["shown", "covered"]


def test_a_turned_view_lists_only_the_images_it_shows(listed):
    """A rotated map: the view's box in degrees reaches past its corners."""
    streaming, dock = listed.streaming, listed.plugin.dock
    corner = capture(8, NEW, (-29.9, 10.1, -29.895, 10.105))
    streaming.stack._records = (COVERED, COVER, corner)
    streaming.stack._rebuild_index()
    assert corner.capture_id in dock.ids()
    streaming._view_polygon = lambda: [
        (-29.95, 9.99),
        (-29.89, 10.05),
        (-29.95, 10.11),
        (-30.01, 10.05),
    ]
    streaming.refresh_view_list()
    assert dock.ids() == [COVER.capture_id, COVERED.capture_id]
    assert dock.note == "2 image(s) in view, top first."


#: Two pixel outlines: a small new image over part of a large old one.
SMALL = capture(3, NEW, (-30.0, 10.0, -29.9, 10.1))
LARGE = capture(4, OLD, (-30.05, 9.95, -29.85, 10.15))


@pytest.fixture
def stacked(listed):
    """The small new image over the large old one: dragging the old one up covers it."""
    listed.streaming.stack._records = (SMALL, LARGE)
    listed.streaming.stack._rebuild_index()
    listed.read.clear()
    return listed


def test_dragging_rows_sets_the_order_drawn_and_covered(stacked):
    streaming, project, dock = stacked.streaming, stacked.project, stacked.plugin.dock
    assert dock.ids() == [SMALL.capture_id, LARGE.capture_id]
    generation = streaming.stack._generation
    streaming.stack._tiles.put("a tile", b"PNG")

    streaming.stack.set_order([LARGE.capture_id, SMALL.capture_id])

    # The tiles drawn before are dropped, and the layer asks for new ones.
    assert streaming.stack._generation > generation and streaming.stack._tiles.get("a tile") is None
    assert _saved(project, "imagery_order") == f"{LARGE.capture_id},{SMALL.capture_id}"
    # The large old image is now on top, and wholly covers the small new one: it starts
    # off and is not downloaded.
    assert dock.ids() == [LARGE.capture_id, SMALL.capture_id]
    assert [row.state for row in dock.rows] == ["shown", "covered"]
    assert "Covered by images above" in dock.rows[1].text
    _draw_tiles(streaming)
    assert set(stacked.read) == {LARGE.capture_id}
    # Turned on, the small one draws, under the large one.
    streaming.stack.set_image_shown(SMALL.capture_id, True)
    plan = streaming.stack._index.tile((-29.96, 10.04, -29.94, 10.06), "visual")
    assert [record.capture_id for record in plan.records] == [SMALL.capture_id, LARGE.capture_id]


def test_messages_name_the_images_above_in_an_order_somebody_dragged(stacked):
    """The large old image dragged on top: what covers the small one is not newer."""
    streaming = stacked.streaming
    streaming.stack.set_order([LARGE.capture_id, SMALL.capture_id])
    assert (
        "1 image(s) wholly under the images above them start off" in streaming.stack._covered_text()
    )
    streaming.stack._announce_mosaic(SimpleNamespace(name=lambda: "Imagery"), added=False)
    assert "in the order you dragged" in stacked.messages[-1]
    streaming.stack.show_images([SMALL.capture_id])
    assert "under the images above them" in stacked.messages[-1]
    assert "although those images hide them" in stacked.messages[-1]
    streaming.stack.set_image_shown(SMALL.capture_id, False)
    streaming.stack.show_all()
    assert "1 image(s) under the images above them" in stacked.messages[-1]
    assert not any("newer" in message for message in stacked.messages)
    # Back to the defaults, the images above are the newer ones again.
    streaming.stack.reset_choices()
    streaming.stack.show_images([LARGE.capture_id])
    assert "newest images on top" in stacked.messages[-2]
    streaming.stack._announce_mosaic(SimpleNamespace(name=lambda: "Imagery"), added=False)
    assert "newer images on top" in stacked.messages[-1]


def test_the_order_dragged_is_restored_with_the_project(stacked):
    stacked.streaming.stack.set_order([LARGE.capture_id, SMALL.capture_id])
    again = _reopened(stacked.plugin, (SMALL, LARGE))
    assert [record.capture_id for record in again.stack._drawn] == [
        LARGE.capture_id,
        SMALL.capture_id,
    ]
    assert SMALL.capture_id in again.stack._covered


def test_new_images_take_their_default_places_around_the_order_dragged(stacked):
    streaming = stacked.streaming
    streaming.stack.set_order([LARGE.capture_id, SMALL.capture_id])
    newest = capture(5, "2026-06-01T00:00:00+00:00", (-30.0, 10.0, -29.95, 10.05))
    oldest = capture(6, "2024-06-01T00:00:00+00:00", (-30.0, 10.0, -29.95, 10.05))
    streaming.stack._records = (SMALL, LARGE, newest, oldest)
    streaming.stack._rebuild_index()
    assert [record.capture_id for record in streaming.stack._drawn] == [
        newest.capture_id,
        LARGE.capture_id,
        SMALL.capture_id,
        oldest.capture_id,
    ]


def test_dropping_rows_in_the_order_they_had_changes_nothing(stacked):
    streaming = stacked.streaming
    generation = streaming.stack._generation
    stacked.plugin.dock.rows = []
    streaming.stack.set_order([SMALL.capture_id, LARGE.capture_id])
    assert streaming.stack._generation == generation
    assert _saved(stacked.project, "imagery_order") == ""
    # The rows are drawn again all the same, as they stand.
    assert stacked.plugin.dock.ids() == [SMALL.capture_id, LARGE.capture_id]


def test_reset_to_defaults_forgets_every_choice_and_the_order(stacked):
    streaming, project = stacked.streaming, stacked.project
    streaming.stack.set_order([LARGE.capture_id, SMALL.capture_id])
    streaming.stack.set_image_shown(SMALL.capture_id, True)
    streaming.stack.hide_images([LARGE.capture_id])
    generation = streaming.stack._generation

    streaming.stack.reset_choices()

    assert streaming.stack._generation > generation
    for key in ("imagery_order", "imagery_shown", "imagery_hidden"):
        assert _saved(project, key) == ""
    assert [record.capture_id for record in streaming.stack._drawn] == [
        SMALL.capture_id,
        LARGE.capture_id,
    ]
    assert stacked.plugin.dock.note == "2 image(s) in view, top first."
    assert "forgot 2 choice(s) about images and the order you dragged" in stacked.messages[-1]
    # And after Show all images, Reset turns images wholly under newer ones off again.
    streaming.stack._records = (COVERED, COVER)
    streaming.stack.show_all()
    streaming.stack.reset_choices()
    assert COVERED.capture_id in streaming.stack._covered
    assert COVERED.capture_id in streaming.stack._index.hidden


def test_a_new_project_starts_from_the_defaults(stacked):
    streaming = stacked.streaming
    streaming.stack.set_order([LARGE.capture_id, SMALL.capture_id])
    streaming.stack.hide_images([LARGE.capture_id])
    # File > New: QGIS clears the project. Nothing of the last one's choices is kept.
    streaming.on_project_cleared()
    assert (
        streaming.stack._hidden,
        streaming.stack._shown,
        streaming.stack._order,
    ) == (set(), set(), [])
    assert [record.capture_id for record in streaming.stack._drawn] == [
        SMALL.capture_id,
        LARGE.capture_id,
    ]
    # Nothing was written into the project on the way: a project being read brings its own.
    assert _saved(stacked.project, "imagery_order") == f"{LARGE.capture_id},{SMALL.capture_id}"


# --- Images in view: selecting rows selects footprints, and back --------------------------


class FakeFeature:
    def __init__(self, fid: int, capture_id: str) -> None:
        self._fid, self._capture_id = fid, capture_id

    def id(self):
        return self._fid

    def __getitem__(self, name):
        return self._capture_id


class FakeFootprints:
    """The footprints layer, as far as selecting goes. Selecting tells the map, as QGIS's
    own layer does, before returning."""

    def __init__(self, records, on_select=None) -> None:
        self.features = [FakeFeature(10 + n, r.capture_id) for n, r in enumerate(records)]
        self.selected: list[int] = []
        self.on_select = on_select
        self.reads = 0

    def id(self):
        return "footprints-layer"

    def fields(self):
        return QgsFields()

    def getFeatures(self, _request=None):  # noqa: N802 - QGIS naming
        self.reads += 1
        return iter(self.features)

    def selectByIds(self, ids):  # noqa: N802
        self.selected = list(ids)
        if self.on_select is not None:
            self.on_select(self)

    def selectedFeatureIds(self):  # noqa: N802
        return list(self.selected)


def test_selecting_rows_selects_their_footprints_and_back(listed, monkeypatch):
    streaming, dock = listed.streaming, listed.plugin.dock
    layer = FakeFootprints((COVERED, COVER), on_select=streaming._map_selection_changed)
    monkeypatch.setattr(imagerystream, "footprints_layer", lambda *_args: layer)

    rows = [COVER.capture_id, COVERED.capture_id]
    streaming.stack.select_footprints([COVER.capture_id], rows)
    assert layer.selected == [11]
    # The map's answer to that selection is not echoed back to the list.
    assert dock.selected is None

    # Footprints selected on the map select their rows.
    layer.selected = [10, 11]
    streaming._map_selection_changed(layer)
    assert dock.selected == [COVERED.capture_id, COVER.capture_id]
    # The footprints were read once, not per selection.
    assert layer.reads == 1


def test_selecting_a_row_leaves_the_footprints_the_list_does_not_hold(listed, monkeypatch):
    """Footprints selected on the map for Hide or Show selected images, one of them out
    of view: a click in the list changes only the footprints of its own rows."""
    streaming = listed.streaming
    elsewhere = capture(7, OLD, (-28.0, 12.0, -27.9, 12.1))
    selections: list[list[int]] = []
    layer = FakeFootprints(
        (COVERED, COVER, elsewhere), on_select=lambda layer: selections.append(layer.selected)
    )
    monkeypatch.setattr(imagerystream, "footprints_layer", lambda *_args: layer)
    rows = [COVER.capture_id, COVERED.capture_id]
    layer.selected = [10, 12]

    streaming.stack.select_footprints([COVER.capture_id], rows)
    assert layer.selected == [11, 12]
    # Rows unselected unselect their own footprints, and no others.
    streaming.stack.select_footprints([], rows)
    assert layer.selected == [12]
    # A selection that changes nothing on the map is not made again.
    streaming.stack.select_footprints([], rows)
    assert selections == [[11, 12], [12]]


def test_rows_listed_anew_are_selected_with_their_footprints(listed, monkeypatch):
    """Footprints selected on the map, then the view moved over them: their rows are new
    to the list, and selected."""
    streaming, dock = listed.streaming, listed.plugin.dock
    layer = FakeFootprints((COVERED, COVER))
    layer.selected = [10]
    monkeypatch.setattr(imagerystream, "footprints_layer", lambda *_args: layer)
    streaming.refresh_view_list()
    assert dock.selected == [COVERED.capture_id]
    # With no footprints layer the list's own selection is left alone.
    dock.selected = None
    monkeypatch.setattr(imagerystream, "footprints_layer", lambda *_args: None)
    streaming.refresh_view_list()
    assert dock.selected is None


# --- two catalogues, one layer: the purchased imagery and the PlanetScope images -------------

LATER = "2026-06-01T00:00:00+00:00"
BETWEEN = "2025-06-01T00:00:00+00:00"
#: What a requested PlanetScope image has: a visual image, and no NIR rendering.
PLANET_ASSETS = ("visual", "thumbnail", "raw")
#: A PlanetScope square newer than every purchased image, known by its box; and an
#: earlier one wholly under the purchased image's pixel outline.
SQUARE = capture(
    11,
    LATER,
    (-30.02, 9.98, -29.88, 10.12),
    gsd=3.0,
    assets=PLANET_ASSETS,
    outline=False,
    source="planetscope",
)
EARLIER = capture(
    12,
    BETWEEN,
    (-30.0, 10.0, -29.9, 10.1),
    gsd=3.0,
    assets=PLANET_ASSETS,
    outline=False,
    source="planetscope",
)


@pytest.fixture
def both(combined):
    """The stack of ``combined`` with two PlanetScope images beside the purchased two."""
    stack = combined.streaming.stack
    stack._records = (COVERED, COVER, EARLIER, SQUARE)
    stack._rebuild_index()
    return combined


def _centre_tile(streaming, asset: str = "visual") -> rules.TileRef:
    z, x, y = tile_at(-29.95, 10.05)
    return rules.TileRef(asset, streaming.stack._generation, z, x, y)


def test_planetscope_images_start_off_in_the_one_stack(both):
    streaming = both.streaming
    stack = streaming.stack
    assert [record.capture_id for record in stack._drawn] == [
        SQUARE.capture_id,
        COVER.capture_id,
        EARLIER.capture_id,
        COVERED.capture_id,
    ]
    # The newest image of all is a PlanetScope one: off until ticked, and not fetched.
    assert stack._waiting == {SQUARE.capture_id}
    # One wholly under the purchased image's outline is covered like any other.
    assert stack._covered == {COVERED.capture_id, EARLIER.capture_id}
    assert stack._index.hidden == {SQUARE.capture_id, EARLIER.capture_id, COVERED.capture_id}
    assert streaming._render_tile(_centre_tile(streaming)) == b"PNG"
    assert both.read == [COVER.capture_id]
    assert "1 PlanetScope image(s) start off" in stack._waiting_text()
    assert "2 image(s) wholly under newer images start off" in stack._covered_text()


def test_a_ticked_planetscope_image_is_drawn_in_the_same_layer(both):
    streaming = both.streaming
    stack = streaming.stack
    scope = imagerystream._PROJECT_SCOPE
    _sign_in(streaming)
    streaming._view_centre = lambda: (-29.95, 10.05)
    assert streaming._capture_in_view(_combined_layer()).stac_id == COVER.stac_id
    generation = stack._generation
    stack.set_image_shown(SQUARE.capture_id, True)
    assert stack._generation == generation + 1
    assert stack._waiting == frozenset() and stack._shown == {SQUARE.capture_id}
    # Kept with the project, under the same entries as every other choice.
    assert both.project.entries[(scope, rules.SHOWN_KEY)] == SQUARE.capture_id
    # Drawn over the purchased image, which its box does not hide: both are read.
    streaming._render_tile(_centre_tile(streaming))
    assert both.read == [COVER.capture_id, SQUARE.capture_id]
    # A label drawn there takes the date of the image on top, of either kind.
    assert streaming._capture_in_view(_combined_layer()).stac_id == SQUARE.stac_id
    # It has no NIR image: the NIR layer draws the purchased one, and dates by it.
    both.read.clear()
    streaming._render_tile(_centre_tile(streaming, "nir"))
    assert both.read == [COVER.capture_id]
    assert streaming._capture_in_view(_combined_layer("nir")).stac_id == COVER.stac_id
    # Unticked, it is as the layer leaves it by itself: no choice is kept.
    stack.set_image_shown(SQUARE.capture_id, False)
    assert stack._shown == set() and stack._hidden == set()
    assert both.project.entries[(scope, rules.SHOWN_KEY)] == ""
    assert stack._waiting == {SQUARE.capture_id}


def test_a_planetscope_image_ticked_under_a_purchased_one_is_on_though_covered(both):
    stack = both.streaming.stack
    stack.set_image_shown(EARLIER.capture_id, True)
    assert stack._shown == {EARLIER.capture_id}
    assert stack._index.chosen == {EARLIER.capture_id}
    assert stack._covered == {COVERED.capture_id}
    # Read under the image that hides it, as a purchased image turned on would be.
    both.streaming._render_tile(_centre_tile(both.streaming))
    assert both.read == [EARLIER.capture_id, COVER.capture_id]


def test_show_all_and_reset_reach_the_planetscope_images(both):
    stack = both.streaming.stack
    stack.show_all()
    # Every image is on; only those the layer would leave off by itself are remembered.
    assert stack._shown == {COVERED.capture_id, EARLIER.capture_id, SQUARE.capture_id}
    assert stack._waiting == frozenset() and stack._covered == frozenset()
    # Three were off: two under the purchased image, one of them a PlanetScope image,
    # and the square on top. Each is counted once.
    assert both.messages[-1] == (
        "The imagery layer draws every image again (3 brought back). That includes "
        "2 image(s) under newer images, now downloaded as you view them and "
        "1 PlanetScope image(s) that were off until ticked; Reset to defaults leaves "
        "them out again."
    )
    # Again: nothing is brought back, and no PlanetScope image is said to be turned on.
    stack.show_all()
    assert "(0 brought back)" in both.messages[-1] and "PlanetScope" not in both.messages[-1]
    stack.reset_choices()
    assert stack._shown == set()
    assert stack._waiting == {SQUARE.capture_id}
    assert "2 image(s) wholly under newer images are left out" in both.messages[-1]
    assert "1 PlanetScope image(s) are off until ticked." in both.messages[-1]


def test_the_one_list_holds_both_kinds_of_image(both):
    streaming = both.streaming
    dock = both.plugin.dock = FakeDock()
    streaming._canvas_bbox = lambda quiet=False: VIEW
    streaming.refresh_view_list()
    assert dock.ids() == [
        SQUARE.capture_id,
        COVER.capture_id,
        EARLIER.capture_id,
        COVERED.capture_id,
    ]
    assert [row.state for row in dock.rows] == ["starts-off", "shown", "covered", "covered"]
    assert [row.ticked for row in dock.rows] == [False, True, False, False]
    assert "PlanetScope" in dock.rows[0].text and "PlanetScope" not in dock.rows[1].text
    assert dock.note == "4 image(s) in view, top first."
    # Dragged under the purchased image, a ticked square is drawn in that order.
    streaming.stack.set_image_shown(SQUARE.capture_id, True)
    streaming.stack.set_order(
        [COVER.capture_id, SQUARE.capture_id, EARLIER.capture_id, COVERED.capture_id]
    )
    assert dock.ids()[:2] == [COVER.capture_id, SQUARE.capture_id]
    assert [row.state for row in dock.rows][:2] == ["shown", "shown-covered"]


def _two_catalogues(combined, monkeypatch, purchased, planetscope) -> SimpleNamespace:
    """Serve the two catalogues from ``served``, whose lists of features, or an error to
    fail with, a test may change between reads. Tasks run at once."""
    _sign_in(combined.streaming)
    served = SimpleNamespace(purchased=purchased, planetscope=planetscope, asked=[])

    def fetch(_base_url, path, _authcfg, _feedback, *, offset, limit):
        served.asked.append(path)
        listed = served.planetscope if path == PLANETSCOPE_PATH else served.purchased
        if isinstance(listed, Exception):
            raise listed
        return {"features": list(listed), "next_offset": None, "numberMatched": len(listed)}

    monkeypatch.setattr(imagerystream.client, "fetch_imagery_catalog", fetch)
    feedback = SimpleNamespace(isCanceled=lambda: False)
    combined.plugin._run_read_task = lambda _name, work, done: done(work(feedback))
    return served


BOUGHT = [
    feature(2, NEW, (-30.05, 9.95, -29.85, 10.15)),
    feature(1, OLD, (-30.0, 10.0, -29.9, 10.1), outline=False),
]
REQUESTED = [
    feature(11, LATER, (-30.02, 9.98, -29.88, 10.12), gsd=3.0, assets=PLANET_ASSETS, outline=False)
]


def test_both_catalogues_are_read_into_one(combined, monkeypatch):
    streaming = combined.streaming
    stack = streaming.stack
    # An image both catalogues list is the purchased imagery's: drawn by itself.
    twice = feature(2, NEW, (-30.05, 9.95, -29.85, 10.15))
    served = _two_catalogues(combined, monkeypatch, BOUGHT, [*REQUESTED, twice])
    generation = stack._generation
    stack._load_catalog()
    assert served.asked == ["/v1/imagery/catalog", PLANETSCOPE_PATH]
    assert [(record.capture_id, record.source) for record in stack._records] == [
        (COVER.capture_id, "purchased"),
        (COVERED.capture_id, "purchased"),
        (SQUARE.capture_id, "planetscope"),
    ]
    assert stack._waiting == {SQUARE.capture_id} and stack._covered == {COVERED.capture_id}
    # Drawn again once, for the purchased imagery: the PlanetScope image that arrives
    # after it is off, and changes nothing the layer draws.
    assert stack._generation == generation + 1
    assert combined.messages == []
    # One that somebody ticked does: the layer is drawn again when it arrives.
    stack._shown = {SQUARE.capture_id}
    generation = stack._generation
    stack._forget_account()
    stack._load_catalog()
    assert stack._generation == generation + 2 and stack._waiting == frozenset()


def test_the_planetscope_catalogue_path_is_a_setting_of_its_own(combined):
    _signed_in_as(combined, "somebody@example.org", signed_in=True)
    identity = combined.streaming._current()
    assert identity.catalog(rules.PURCHASED) == "/v1/imagery/catalog"
    assert identity.catalog(rules.PLANETSCOPE) == "/elsewhere/planetscope"


def test_the_purchased_imagery_is_shown_when_the_planetscope_images_cannot_be_listed(
    combined, monkeypatch
):
    """A server from before it had them, say. The rest is drawn, and a warning says so:
    once, not at every read."""
    stack = combined.streaming.stack
    gone = BackendError("HTTP 404: Not Found", status=404)
    served = _two_catalogues(combined, monkeypatch, BOUGHT, gone)
    stack._records = None
    stack._load_catalog()
    assert [record.capture_id for record in stack._records] == [
        COVER.capture_id,
        COVERED.capture_id,
    ]
    (warning,) = combined.messages
    assert "The PlanetScope images could not be listed (HTTP 404: Not Found)." in warning
    assert "as last read" not in warning
    stack._load_catalog()
    assert len(combined.messages) == 1
    # Listed once, they stand as last read when a later read of them fails.
    served.planetscope = REQUESTED
    stack._load_catalog()
    assert SQUARE.capture_id in {record.capture_id for record in stack._records}
    served.planetscope = BackendError("Request failed: timed out")
    served.purchased = BOUGHT[:1]
    stack._load_catalog()
    assert [record.capture_id for record in stack._records] == [
        COVER.capture_id,
        SQUARE.capture_id,
    ]
    # A read that fails after one that did not is news, within the hour too.
    assert len(combined.messages) == 2
    assert "(Request failed: timed out). They are shown as last read." in combined.messages[-1]
    stack._load_catalog()
    assert len(combined.messages) == 2
    # Asked for by somebody, the read says what it could not list every time.
    filled = SimpleNamespace(name=lambda: "Imagery footprints")
    stack._fill_footprints = lambda _records: filled
    stack.show_footprints()
    assert (
        "Showing 2 imagery footprint(s) in 'Imagery footprints', 1 of them PlanetScope."
        in (combined.messages[-1])
    )
    assert (
        "could not be listed (Request failed: timed out). They are shown as last read."
        in (combined.messages[-1])
    )
    # Another account's catalog is its own: nothing of the last one's stands for it,
    # and it is told that its PlanetScope images could not be listed either.
    said = len(combined.messages)
    combined.streaming._forget_account()
    stack._load_catalog()
    assert [record.capture_id for record in stack._records] == [COVER.capture_id]
    assert len(combined.messages) == said + 1
    assert "The PlanetScope images could not be listed" in combined.messages[-1]
    assert "as last read" not in combined.messages[-1]
    # So is the same account, signed in to again.
    combined.streaming._forget_refused()
    stack._load_catalog()
    assert len(combined.messages) == said + 2


def test_the_purchased_imagery_does_not_wait_for_the_planetscope_images(combined, monkeypatch):
    """Each catalogue is read in a task of its own: the purchased imagery is shown, and
    the layer asked for added, while the PlanetScope images are still being read."""
    stack = combined.streaming.stack
    _two_catalogues(combined, monkeypatch, BOUGHT, REQUESTED)
    feedback = SimpleNamespace(isCanceled=lambda: False)
    tasks: list = []
    combined.plugin._run_read_task = lambda name, work, done: tasks.append((name, work, done))
    filled: list = []
    layer = SimpleNamespace(name=lambda: "Imagery footprints")
    stack._fill_footprints = lambda records: (filled.append(len(records)), layer)[1]
    stack._records = None
    stack._rebuild_index()
    told: list[str] = []
    stack._load_catalog(
        lambda: told.append("then"),
        after=lambda: told.append("after"),
        footprints=True,
        announce=True,
    )
    ((name, work, done),) = tasks
    assert name == "Load the imagery catalog" and stack._records is None
    generation = stack._generation
    done(work(feedback))
    # Shown, with its footprints, and the caller told: nothing has been said yet.
    assert [record.capture_id for record in stack._records] == [
        COVER.capture_id,
        COVERED.capture_id,
    ]
    assert filled == [2] and told == ["then"] and combined.messages == []
    assert stack._generation == generation + 1
    (_first, (name, work, done)) = tasks
    assert name == "Load the PlanetScope images"
    done(work(feedback))
    assert SQUARE.capture_id in {record.capture_id for record in stack._records}
    assert filled == [2, 3] and told == ["then", "after"]
    # The square starts off: the layer is not drawn again for it.
    assert stack._generation == generation + 1
    (said,) = combined.messages
    assert "Showing 3 imagery footprint(s) in 'Imagery footprints', 1 of them PlanetScope." in said
    assert len(tasks) == 2


def test_a_planetscope_catalogue_that_lists_nothing_new_changes_nothing_shown(
    combined, monkeypatch
):
    stack = combined.streaming.stack
    _two_catalogues(combined, monkeypatch, BOUGHT, [])
    rebuilt: list[int] = []
    rebuild = stack._rebuild_index
    stack._rebuild_index = lambda *args, **kwargs: (rebuilt.append(1), rebuild(*args, **kwargs))[1]
    stack._load_catalog()
    assert rebuilt == [1]


def test_a_read_fails_whole_without_the_purchased_imagery_or_a_sign_in(combined, monkeypatch):
    stack = combined.streaming.stack
    served = _two_catalogues(combined, monkeypatch, BackendError("HTTP 500", status=500), [])
    with pytest.raises(BackendError):
        stack._load_catalog()
    assert served.asked == ["/v1/imagery/catalog"]
    # A sign-in that ran out is the read task's to renew, whichever catalogue said so.
    served.purchased, served.planetscope = BOUGHT, BackendError("HTTP 401", status=401)
    with pytest.raises(BackendError):
        stack._load_catalog()
    # The purchased imagery was read and is shown: it did not wait to hear that.
    assert stack._records == (COVER, COVERED)


def test_an_image_no_catalog_lists_does_not_work_the_stack_out_again(both):
    """One opened by itself for analysis, refused: nothing of the stack depends on it."""
    streaming = both.streaming
    _sign_in(streaming)
    rebuilt: list[int] = []
    rebuild = streaming.stack._rebuild_index
    streaming.stack._rebuild_index = lambda *args, **kwargs: (
        rebuilt.append(1),
        rebuild(*args, **kwargs),
    )[1]
    streaming._on_problem(REF.capture_id, "analysis", 403, "refused")
    streaming._rebuild_changed()
    assert rebuilt == []
    # An image of either catalogue does.
    generation = streaming.stack._generation
    streaming._on_problem(COVER.capture_id, "visual", 403, "refused")
    streaming._rebuild_changed()
    assert rebuilt == [1] and streaming.stack._generation == generation + 1
    # What the refused image covered is drawn instead; the PlanetScope one stays off.
    assert streaming.stack._covered == frozenset()
    assert EARLIER.capture_id in streaming.stack._index.hidden


# --- one footprints layer ----------------------------------------------------------------------


class FakeScratchLayer:
    """A memory layer, as far as filling the footprints goes."""

    #: Every one made, in order: a test empties it first.
    made: ClassVar[list[FakeScratchLayer]] = []

    def __init__(self, uri, name, _provider) -> None:
        self._name = name
        self._names = [
            part.split("=")[1].split(":")[0] for part in uri.split("&") if part.startswith("field=")
        ]
        self.properties: dict = {}
        self.rows: list[list] = []
        FakeScratchLayer.made.append(self)

    def id(self):
        return f"footprints-{FakeScratchLayer.made.index(self)}"

    def name(self):
        return self._name

    def fields(self):
        names = self._names
        return SimpleNamespace(indexOf=lambda name: names.index(name) if name in names else -1)

    def setCustomProperty(self, key, value):  # noqa: N802
        self.properties[key] = value

    def dataProvider(self):  # noqa: N802
        return SimpleNamespace(
            truncate=self.rows.clear,
            addFeatures=lambda features: self.rows.extend(f.attributes for f in features),
        )

    def updateExtents(self):  # noqa: N802
        pass

    def setReadOnly(self, _on):  # noqa: N802
        pass

    def triggerRepaint(self):  # noqa: N802
        pass


class FakeNewFeature:
    def __init__(self, _fields) -> None:
        self.attributes: list = []

    def setAttributes(self, values):  # noqa: N802
        self.attributes = list(values)

    def setGeometry(self, _geometry):  # noqa: N802
        pass


def test_one_footprints_layer_says_which_catalogue_lists_each_image(both, monkeypatch):
    stack = both.streaming.stack
    FakeScratchLayer.made = []
    current: list = [None]
    styled: list = []
    monkeypatch.setattr(imagerystream, "QgsVectorLayer", FakeScratchLayer)
    monkeypatch.setattr(imagerystream, "QgsFeature", FakeNewFeature)
    monkeypatch.setattr(imagerystream, "QgsGeometry", SimpleNamespace(fromWkt=lambda wkt: wkt))
    monkeypatch.setattr(imagerystream, "_style_footprints", styled.append)
    monkeypatch.setattr(imagerystream, "footprints_layer", lambda *_args: current[0])
    layer = stack._fill_footprints(stack._records)
    assert layer.name() == "Imagery footprints" and styled == [layer]
    assert layer.properties[rules.FOOTPRINTS_PROPERTY] is True
    names = [name for name, _kind in imagerystream._FOOTPRINT_FIELDS]
    assert names[-2:] == ["shown", "source"]
    by_id = {row[0]: dict(zip(names, row, strict=True)) for row in layer.rows}
    assert {cid: row["source"] for cid, row in by_id.items()} == {
        COVERED.capture_id: "purchased",
        COVER.capture_id: "purchased",
        EARLIER.capture_id: "planetscope",
        SQUARE.capture_id: "planetscope",
    }
    # Grey for an image that is not drawn, of either kind.
    assert {cid: row["shown"] for cid, row in by_id.items()} == {
        COVERED.capture_id: 0,
        COVER.capture_id: 1,
        EARLIER.capture_id: 0,
        SQUARE.capture_id: 0,
    }
    # Filled again, the same layer is; one from before it had the column is replaced.
    current[0] = layer
    assert stack._fill_footprints(stack._records) is layer and both.project.removed == []
    layer._names.remove("source")
    again = stack._fill_footprints(stack._records)
    assert again is not layer and both.project.removed == [layer.id()]
    assert len(again.rows) == 4 and styled == [layer, again]


def test_a_footprint_is_coloured_by_its_catalogue_unless_its_image_is_left_out():
    colour = imagerystream._footprint_colour()
    assert colour == (
        "if(coalesce(\"shown\", 1) = 0, '150,150,150,255', "
        f"if(\"source\" = 'planetscope', '{rules.PLANETSCOPE.colour}', "
        f"'{rules.PURCHASED.colour}'))"
    )


def test_a_selected_footprint_is_read_back_with_its_catalogue():
    row = {
        "capture_id": SQUARE.capture_id,
        "stac_id": "scene-11",
        "title": "Square",
        "acquired_utc": LATER,
        "supplier": "",
        "platform": "",
        "gsd_m": 3.0,
        "assets": "visual",
        "source": "planetscope",
    }
    record = imagerystream._record_from_feature(row)
    assert (record.source, record.starts_off, record.assets) == ("planetscope", True, ("visual",))
    # A footprints layer from before it had the column holds purchased images only.
    del row["source"]
    assert imagerystream._record_from_feature(row).source == "purchased"


def test_a_single_image_is_added_under_the_footprints_layer():
    from qgis.core import QgsLayerTreeLayer

    def node(properties: dict):
        made = QgsLayerTreeLayer()
        layer = SimpleNamespace(
            customProperty=lambda key, default=None: properties.get(key, default)
        )
        made.layer = lambda: layer
        return made

    footprints = node({rules.FOOTPRINTS_PROPERTY: True})
    mosaic = node({rules.MOSAIC_PROPERTY: "visual"})

    def index(children):
        return imagerystream._first_raster_index(SimpleNamespace(children=lambda: list(children)))

    assert index([footprints, mosaic, node({})]) == 1
    assert index([mosaic]) == 0 and index([]) == 0 and index([footprints]) == 1


# --- a project saved by version 0.6.0, with the PlanetScope images in a layer of their own ----


def _old_layer(layer_id: str, name: str, marker: str, value) -> SimpleNamespace:
    return SimpleNamespace(
        id=lambda: layer_id,
        name=lambda: name,
        customProperty=lambda key, default=None: value if key == marker else default,
    )


def test_the_layers_of_the_planetscope_images_alone_are_told_from_the_one_layer(monkeypatch):
    old_mosaic = _old_layer("old-1", "CVI PlanetScope · Visual", "cvi/planetscope_mosaic", "visual")
    old_outlines = _old_layer("old-2", "PlanetScope footprints", "cvi/planetscope_footprints", True)
    mosaic = _old_layer("new-1", "CVI imagery · Visual", rules.MOSAIC_PROPERTY, "visual")
    outlines = _old_layer("new-2", "Imagery footprints", rules.FOOTPRINTS_PROPERTY, True)
    other = SimpleNamespace(id=lambda: "other", name=lambda: "A basemap")
    layers = {layer.id(): layer for layer in (old_mosaic, mosaic, old_outlines, outlines, other)}
    project = SimpleNamespace(mapLayers=lambda: layers)
    assert imagerystream.legacy_layers(project) == [old_mosaic, old_outlines]
    assert imagerystream.mosaic_layers(project) == [mosaic]
    assert imagerystream.footprints_layer(project) is outlines


def test_a_project_saved_with_planetscope_layers_of_its_own_is_brought_over(both, monkeypatch):
    streaming = both.streaming
    stack = streaming.stack
    scope = imagerystream._PROJECT_SCOPE
    entries = both.project.entries
    entries[(scope, rules.HIDDEN_KEY)] = COVER.capture_id
    # What version 0.6.0 kept for the PlanetScope images' own layer: one ticked though
    # covered, one unticked, and the order they were dragged into.
    entries[(scope, "planetscope_shown")] = EARLIER.capture_id
    entries[(scope, "planetscope_hidden")] = SQUARE.capture_id
    entries[(scope, "planetscope_order")] = f"{EARLIER.capture_id},{SQUARE.capture_id}"
    old = [
        _old_layer("old-1", "CVI PlanetScope · Visual", "cvi/planetscope_mosaic", "visual"),
        _old_layer("old-2", "PlanetScope footprints", "cvi/planetscope_footprints", True),
    ]
    present = list(old)
    monkeypatch.setattr(imagerystream, "legacy_layers", lambda *_args: list(present))
    both.project.removeMapLayers = lambda ids: (both.project.removed.extend(ids), present.clear())
    timers: list = []
    monkeypatch.setattr(
        imagerystream,
        "QTimer",
        SimpleNamespace(singleShot=lambda _delay, call: timers.append(call)),
    )
    streaming.on_project_read()
    # Nothing of them is brought over: every PlanetScope image starts off, as the
    # message says. The tick kept there was for an image under the one drawn on top,
    # which nothing recorded: kept alone, it would draw the one that was hidden and
    # leave out the one that was seen.
    assert stack._shown == set() and stack._hidden == {COVER.capture_id}
    assert stack._order == []
    assert stack._waiting == {SQUARE.capture_id, EARLIER.capture_id}
    # The project's own choices stand as they were, and the old entries are gone.
    assert entries == {(scope, rules.HIDDEN_KEY): COVER.capture_id}
    # The layers go once the project is read, not while it is: and the panel says so.
    assert both.project.removed == [] and both.messages == []
    (remove,) = timers
    remove()
    assert both.project.removed == ["old-1", "old-2"]
    (said,) = both.messages
    assert "removed: CVI PlanetScope · Visual; PlanetScope footprints." in said
    assert "start off until ticked" in said and "Click Add imagery layer" in said
    # Read again, the project has nothing left to bring over.
    timers.clear()
    streaming.on_project_read()
    remove()
    assert timers == [] and len(both.messages) == 1 and both.project.removed == ["old-1", "old-2"]
    assert stack._shown == set()


def test_a_project_with_nothing_of_version_0_6_0_is_left_as_it_is(both, monkeypatch):
    scope = imagerystream._PROJECT_SCOPE
    both.project.entries[(scope, rules.SHOWN_KEY)] = COVERED.capture_id
    timers: list = []
    monkeypatch.setattr(
        imagerystream,
        "QTimer",
        SimpleNamespace(singleShot=lambda _delay, call: timers.append(call)),
    )
    both.streaming.on_project_read()
    assert timers == [] and both.messages == [] and both.project.removed == []
    # Nothing is written to a project whose choices are only read.
    assert both.project.entries == {(scope, rules.SHOWN_KEY): COVERED.capture_id}


# --- what the review of the one layer found --------------------------------------------------

#: A PlanetScope record with nothing the plugin streams: a preview and the delivery.
BARE = capture(
    13,
    LATER,
    (-30.02, 9.98, -29.88, 10.12),
    gsd=3.0,
    assets=("thumbnail", "raw"),
    outline=False,
    source="planetscope",
)


class FakeStreamed:
    """A layer opened by itself for analysis, as far as adding it goes."""

    def __init__(self, _source, name, _provider) -> None:
        self._name = name

    def isValid(self):  # noqa: N802
        return True

    def name(self):
        return self._name

    def setCustomProperty(self, *_args):  # noqa: N802
        pass


def test_an_image_opened_as_another_rendering_is_added_not_a_problem(both, monkeypatch):
    """A PlanetScope image has no analysis image: selected, it opens as its Visual one.
    The message says so apart from what was not added, and is no warning."""
    streaming = both.streaming
    said: list[tuple] = []
    both.plugin._message = lambda text, level=None, **_kwargs: said.append((text, level))
    monkeypatch.setattr(imagerystream, "QgsRasterLayer", FakeStreamed)
    probe = imagerystream.Probe(width=512, height=512, overviews=(), pixel_size_m=None)
    levels = imagerystream.Qgis.MessageLevel
    results = [(SQUARE, AssetRef(SQUARE.capture_id, "visual"), probe, "")]
    streaming._add_streamed(streaming._proxy, results, "analysis", 0)
    ((text, level),) = said
    assert "Streaming 1 image(s)." in text
    assert "No Analysis (4-band) image, so another was added: scene-11 as Visual (RGB)." in text
    assert "Not added" not in text and level is levels.Success
    # With an image that really was not added, that one is the warning.
    said.clear()
    results.append((COVER, None, None, "it has no streamable image"))
    streaming._add_streamed(streaming._proxy, results, "analysis", 0)
    ((text, level),) = said
    assert "Not added: scene-2: it has no streamable image." in text
    assert "so another was added: scene-11 as Visual (RGB)." in text
    assert level is levels.Warning and levels.Warning is not levels.Success


def test_analysis_with_nothing_found_points_to_the_planetscope_images_in_view(both):
    """The search is of the purchased imagery alone, while the list and the footprints
    show both kinds in view."""
    streaming = both.streaming
    stack = streaming.stack
    stack._records = (SQUARE, EARLIER)
    stack._rebuild_index()
    streaming._canvas_bbox = lambda quiet=False: VIEW
    streaming._view_polygon = lambda: None
    streaming._add_streamed(streaming._proxy, [], "analysis", 0)
    assert both.messages[-1] == (
        "No purchased imagery covers this view. 2 PlanetScope image(s) are in view: "
        "select a footprint and click Add imagery layer to open that image on its own, "
        "as its Visual (RGB) image."
    )
    # With none of those in view either, there is nothing to point to.
    streaming._canvas_bbox = lambda quiet=False: (10.0, 10.0, 10.1, 10.1)
    streaming._add_streamed(streaming._proxy, [], "analysis", 0)
    assert both.messages[-1] == "No imagery covers this view. Zoom out, or show the footprints."


def test_a_planetscope_image_the_layer_cannot_draw_is_not_one_to_tick(combined):
    """It has no tick box: no message counts it among those to tick, and no button
    leaves it remembered as on, with its outline coloured as drawn."""
    stack = combined.streaming.stack
    stack._records = (COVER, BARE)
    stack._rebuild_index()
    assert BARE.assets == () and stack._waiting == frozenset()
    assert stack._waiting_text() == ""
    assert BARE.capture_id in stack._index.hidden
    scope = imagerystream._PROJECT_SCOPE
    for turn_on in (stack.show_all, lambda: stack.show_images([BARE.capture_id])):
        turn_on()
        assert stack._shown == set()
        assert combined.project.entries[(scope, rules.SHOWN_KEY)] == ""
        assert BARE.capture_id in stack._index.hidden
    stack.show_all()
    assert "(0 brought back)" in combined.messages[-1]
    assert "PlanetScope" not in combined.messages[-1]
    # A tick saved for an image the catalogue does not list just now is kept: its
    # catalogue may not have been read yet.
    stack._shown = {SQUARE.capture_id}
    stack._rebuild_index()
    assert stack._shown == {SQUARE.capture_id}


def test_the_nir_layer_does_not_invite_ticks_it_cannot_draw(both, monkeypatch):
    """A PlanetScope image has a visual image only."""
    streaming = both.streaming
    stack = streaming.stack
    assert "1 PlanetScope image(s) start off" in stack._waiting_text("visual")
    assert stack._waiting_text("nir") == ""
    stack._announce_mosaic(_combined_layer("nir"), added=True)
    assert "PlanetScope" not in both.messages[-1]
    stack._announce_mosaic(_combined_layer("visual"), added=True)
    assert "1 PlanetScope image(s) start off" in both.messages[-1]
    # Ticked all the same, beside the NIR layer alone, its row says which layer draws it.
    dock = both.plugin.dock = FakeDock()
    streaming._canvas_bbox = lambda quiet=False: VIEW
    stack.set_image_shown(SQUARE.capture_id, True)
    assert dock.rows[0].state == "shown"
    layers = [_combined_layer("nir")]
    monkeypatch.setattr(imagerystream, "mosaic_layers", lambda *_args: list(layers))
    streaming.refresh_view_list()
    assert (dock.rows[0].capture_id, dock.rows[0].state) == (SQUARE.capture_id, "other-rendering")
    assert "Only in the Visual layer" in dock.rows[0].text
    # The purchased image under it has both renderings.
    assert dock.rows[1].state == "shown"
    layers.append(_combined_layer("visual"))
    streaming.refresh_view_list()
    assert dock.rows[0].state == "shown"


def test_a_combined_layer_leaving_the_project_lists_the_images_again(combined):
    streaming = combined.streaming
    started: list[int] = []
    streaming._view_timer = SimpleNamespace(start=lambda: started.append(1))
    streaming._layers_removed(["combined-nir"])
    assert started == [1]


def test_the_list_over_many_squares_nobody_ticked_keeps_the_images_drawn(combined):
    streaming = combined.streaming
    stack = streaming.stack
    squares = tuple(
        capture(
            100 + n,
            LATER,
            (-30.02, 9.98, -29.88, 10.12),
            gsd=3.0,
            assets=PLANET_ASSETS,
            outline=False,
            source="planetscope",
        )
        for n in range(imagerystream.imagerylist.ROW_LIMIT + 50)
    )
    stack._records = (COVERED, COVER, *squares)
    stack._rebuild_index()
    dock = combined.plugin.dock = FakeDock()
    streaming._canvas_bbox = lambda quiet=False: VIEW
    streaming.refresh_view_list()
    assert len(dock.rows) == imagerystream.imagerylist.ROW_LIMIT
    # The one image the layer draws is under every square, and is listed all the same.
    assert dock.rows[-1].capture_id == COVER.capture_id and dock.rows[-1].state == "shown"
    assert dock.note == ("200 of 252 images in view, those drawn first; zoom in to list the rest.")


def test_a_new_layer_takes_the_place_of_the_one_it_replaces():
    """Where the old one was in the layer tree, directly above it, ticked as it was."""
    from qgis.core import QgsLayerTreeLayer

    def node(layer_id: str):
        made = QgsLayerTreeLayer()
        made.layerId = lambda: layer_id
        return made

    old = SimpleNamespace(id=lambda: "old")
    new = SimpleNamespace(id=lambda: "new")
    other, mine, added = node("other"), node("old"), node("new")
    ticked: list[bool] = []
    added.setItemVisibilityChecked = ticked.append
    inserted: list = []
    group = SimpleNamespace(
        children=lambda: [other, mine],
        insertLayer=lambda index, layer: (inserted.append((index, layer)), added)[1],
    )
    mine.parent = lambda: group
    mine.itemVisibilityChecked = lambda: False
    root = SimpleNamespace(findLayer=lambda layer_id: mine if layer_id == "old" else None)
    project = SimpleNamespace(layerTreeRoot=lambda: root)
    assert imagerystream._take_place(project, old, new) is True
    assert inserted == [(1, new)] and ticked == [False]
    # One that is not in the layer tree has no place to take.
    assert imagerystream._take_place(project, new, old) is False
    assert inserted == [(1, new)]


# --- image adjustments and opacity -----------------------------------------------------------


def test_an_adjustment_is_drawn_from_what_was_read(combined):
    streaming, stack = combined.streaming, combined.streaming.stack
    streaming._render_tile(_centre_tile(streaming))
    assert combined.read == [COVER.capture_id] and combined.wholes == [COVER.capture_id]
    auto = combined.tones[COVER.capture_id]
    assert auto.curve != bytes(range(256))
    generation = stack._generation
    stack.set_adjustments(imagetone.Adjustments(brightness=0.2))
    assert stack._generation == generation + 1
    streaming._render_tile(_centre_tile(streaming))
    assert combined.tones[COVER.capture_id].curve[40] > auto.curve[40]
    # Neither the image nor its balance was read for it.
    assert combined.read == [COVER.capture_id] and combined.wholes == [COVER.capture_id]
    # Set to what it is, there is nothing to draw.
    stack.set_adjustments(imagetone.Adjustments(brightness=0.2))
    assert stack._generation == generation + 1
    # Anything else that changes the layer has its images read again, but not judged again.
    stack._bump_mosaic()
    streaming._render_tile(_centre_tile(streaming))
    assert combined.read == [COVER.capture_id] * 2 and combined.wholes == [COVER.capture_id]


def test_an_adjustment_has_access_to_the_images_it_draws_confirmed(combined):
    streaming, stack = combined.streaming, combined.streaming.stack
    streaming._render_tile(_centre_tile(streaming))
    combined.warmed.clear()
    stack.set_adjustments(imagetone.Adjustments(brightness=0.2))
    streaming._render_tile(_centre_tile(streaming))
    # Drawn from what was kept, and asked about all the same; the covered image is neither.
    assert combined.read == [COVER.capture_id]
    assert combined.warmed == [AssetRef(COVER.capture_id, "visual")]


def test_a_slider_does_not_go_on_showing_an_image_no_longer_allowed(combined, tmp_path):
    """Access withdrawn while the map stays where it is: nothing is read, so only drawing
    from memory can find out."""
    streaming, stack = combined.streaming, combined.streaming.stack
    ref = AssetRef(COVER.capture_id, "visual")
    allowed, asked, wall = [True], [], [1_000_000.0]

    def sign(asked_for):
        asked.append(asked_for)
        if not allowed[0]:
            raise NotPermittedError("access withdrawn")
        return Grant(url="https://storage.example/a.tif", identity="a", lifetime_s=3600)

    streaming._service = StreamService(
        ChunkCache(tmp_path / "cache", chunk_size=10),
        sign,
        lambda _url, first, last: Upstream(206, bytes(last - first + 1), 100, "1"),
        spawn=lambda work: work(),
        wall=lambda: wall[0],
        on_problem=lambda found, error: streaming._on_problem(
            found.capture_id, found.asset, int(error.status), str(error)
        ),
    )
    streaming._service.prepare(ref)
    streaming._render_tile(_centre_tile(streaming))
    allowed[0] = False
    # Within the hour nothing is asked.
    stack.set_adjustments(imagetone.Adjustments(brightness=0.2))
    streaming._render_tile(_centre_tile(streaming))
    assert asked == [ref] and streaming._refused == set()
    wall[0] += 7200
    kept = stack._pictures
    stack.set_adjustments(imagetone.Adjustments(brightness=0.4))
    streaming._render_tile(_centre_tile(streaming))
    assert asked == [ref, ref] and streaming._refused == {COVER.capture_id}
    streaming._rebuild_changed()
    assert COVER.capture_id in stack._index.hidden and stack._pictures is not kept


def test_a_slider_dragged_is_drawn_where_it_pauses(combined):
    stack = combined.streaming.stack
    started: list[bool] = []
    stack._adjust_timer = SimpleNamespace(start=lambda: started.append(True), stop=lambda: None)
    generation = stack._generation
    for step in (1, 2, 3):
        stack.set_adjustments(imagetone.Adjustments(contrast=step / 20))
    assert len(started) == 3 and stack._generation == generation
    stack._draw_adjusted()
    assert stack._generation == generation + 1
    assert stack._drawn_with == imagetone.Adjustments(contrast=0.15)


def test_the_original_is_drawn_while_the_button_is_held(combined):
    streaming, stack = combined.streaming, combined.streaming.stack
    chosen = imagetone.Adjustments(gamma=0.5)
    stack.set_adjustments(chosen)
    stack.hold_original(True)
    streaming._render_tile(_centre_tile(streaming))
    assert combined.tones == {COVER.capture_id: None}
    # As delivered needs no balance, so none is read.
    assert combined.wholes == []
    stack.hold_original(False)
    assert stack._drawn_with == chosen
    streaming._render_tile(_centre_tile(streaming))
    assert combined.tones[COVER.capture_id] is not None
    assert combined.read == [COVER.capture_id]
    # What was held off is not what was set: the setting is as it was.
    saved = PluginSettings().get("image_adjustments")
    assert imagetone.read_adjustments(saved) == chosen


def test_each_rendering_of_an_image_has_a_balance_of_its_own(combined):
    streaming = combined.streaming
    streaming._render_tile(_centre_tile(streaming))
    streaming._render_tile(_centre_tile(streaming, "nir"))
    assert combined.wholes == [COVER.capture_id] * 2


def test_an_image_whose_balance_cannot_be_read_is_drawn_and_tried_again(combined, monkeypatch):
    streaming, stack = combined.streaming, combined.streaming.stack
    later: list = []
    monkeypatch.setattr(
        imagerystream, "QTimer", SimpleNamespace(singleShot=lambda ms, run: later.append((ms, run)))
    )
    said: list[str] = []
    streaming._relay = SimpleNamespace(
        unbalanced=SimpleNamespace(emit=lambda: said.append("unbalanced")),
        balanced=SimpleNamespace(emit=lambda: said.append("balanced")),
        undrawn=SimpleNamespace(emit=lambda *_args: None),
        drawn=SimpleNamespace(emit=lambda *_args: None),
    )
    picture = combined.small.pop()
    assert streaming._render_tile(_centre_tile(streaming)) == b"PNG"
    assert combined.tones == {COVER.capture_id: None}
    _until(lambda: said == ["unbalanced"])
    stack._on_unbalanced()
    stack._on_unbalanced()  # another image: one retry does for both
    ((delay, retry),) = later
    assert delay == imagerystream._BALANCE_RETRY_MS
    later.clear()
    generation = stack._generation
    # Tried again and still unreadable, the layer is not drawn again for nothing.
    retry()
    _until(lambda: said == ["unbalanced"] * 2)
    assert stack._generation == generation
    combined.small.append(picture)
    retry()
    _until(lambda: said[2:] == ["balanced"])
    stack._on_balanced()
    stack._on_balanced()
    ((delay, draw),) = later
    assert delay == imagerystream._BALANCE_FOUND_MS and stack._generation == generation
    draw()
    # Drawn again as a whole, once, from what was read, with the balance it now has.
    assert stack._generation == generation + 1
    streaming._render_tile(_centre_tile(streaming))
    assert combined.tones[COVER.capture_id] is not None
    assert combined.read == [COVER.capture_id]
    # Found while Auto is off, it is there for when Auto is switched on: nothing to draw.
    stack.set_adjustments(imagetone.AS_DELIVERED)
    generation = stack._generation
    stack._draw_balanced()
    assert stack._generation == generation


def test_a_tile_is_drawn_without_the_balances_that_hang(combined, monkeypatch):
    """However many of its images hang, it waits once: QGIS leaves a late tile blank."""
    streaming, stack = combined.streaming, combined.streaming.stack
    waits: list[float] = []

    def get(_key, _read, wait):
        waits.append(wait)
        combined.clock.now += 7
        return None

    monkeypatch.setattr(stack._balances, "get", get)
    # Both images are drawn in the tile once nothing covers the older.
    stack.set_image_shown(COVERED.capture_id, True)
    assert streaming._render_tile(_centre_tile(streaming)) == b"PNG"
    assert waits == [imagerystream._BALANCE_WAIT_S, imagerystream._BALANCE_WAIT_S - 7]
    assert combined.tones == {COVERED.capture_id: None, COVER.capture_id: None}


def test_another_account_is_shown_nothing_kept_from_the_last(combined):
    streaming = combined.streaming
    streaming._render_tile(_centre_tile(streaming))
    kept = streaming.stack._pictures
    streaming.stack._forget_account()
    assert streaming.stack._pictures is not kept
    assert streaming.stack._balances._images == {}


def test_the_opacity_slider_is_the_layers_own_opacity(combined, monkeypatch):
    stack = combined.streaming.stack
    shown: list = []
    combined.plugin.dock = SimpleNamespace(set_imagery_opacity=shown.append)
    layers = [_FadingLayer("nir", 0.4), _FadingLayer("visual", 0.9)]
    monkeypatch.setattr(stack, "mosaic_layers", lambda project=None: layers)
    dirty: list[bool] = []
    combined.project.setDirty = dirty.append
    stack._watch_opacity(layers)
    assert shown == [0.9]
    shown.clear()
    # The slider sets both, and the panel hears of it once.
    stack.set_opacity(0.5)
    assert [layer.opacity() for layer in layers] == [0.5, 0.5]
    assert shown == [0.5] and dirty == [True]
    # QGIS's own controls move the slider.
    layers[1].value = 0.37
    layers[1].styleChanged.emit()
    assert shown == [0.5, 0.37]
    # Watched once however often it is asked, and not after the plugin has gone.
    stack._watch_opacity(layers)
    assert len(layers[1].styleChanged.slots) == 1
    # A project opened again: other layers, with the ids of those that went.
    combined.streaming._layers_removed([layer.id() for layer in layers])
    layers[:] = [_FadingLayer("nir", 0.4), _FadingLayer("visual", 0.9)]
    stack._watch_opacity(layers)
    layers[1].value = 0.2
    layers[1].styleChanged.emit()
    assert shown[-2:] == [0.9, 0.2]
    stack._unwatch_opacity()
    assert layers[1].styleChanged.slots == []
    shown.clear()
    layers.clear()
    stack.refresh_opacity()
    assert shown == [None]


def _until(happened) -> None:
    """Wait for something another thread does."""
    ends = time.monotonic() + 5
    while not happened():
        assert time.monotonic() < ends, "it did not happen"
        time.sleep(0.005)


class _FadingLayer:
    """A combined layer that has an opacity and says when it changes, as QGIS's does."""

    def __init__(self, asset: str, opacity: float) -> None:
        self.asset, self.value = asset, opacity
        self.styleChanged = Signal("styleChanged")

    def id(self) -> str:
        return self.asset

    def customProperty(self, name, default=None):  # noqa: N802
        return self.asset if name == rules.MOSAIC_PROPERTY else default

    def opacity(self) -> float:
        return self.value

    def setOpacity(self, value: float) -> None:  # noqa: N802
        self.value = value
        self.styleChanged.emit()

    def triggerRepaint(self) -> None:  # noqa: N802
        return
