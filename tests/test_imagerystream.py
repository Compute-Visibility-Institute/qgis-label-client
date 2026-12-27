"""The QGIS side of streamed imagery: asking the API for grants, and reading project files.

Runs against the QGIS stubs. The API is replaced by a function; nothing touches a network.
"""

from __future__ import annotations

import zipfile
from types import SimpleNamespace

import pytest
from cover_helpers import NEW, OLD, boxes_cover, capture, feature, tile_at
from qgis.core import QgsFields

from qgis_label_client import imagerystream
from qgis_label_client.core import imagerysource as rules
from qgis_label_client.core.assets import SignedAsset
from qgis_label_client.core.errors import BackendError
from qgis_label_client.core.streaming import (
    AssetRef,
    NotFoundError,
    NotPermittedError,
    NotSignedInError,
    UpstreamFailedError,
)

REF = AssetRef("2c8aecc6-d81b-4280-9140-6e23d782a212", "visual")


def of_purchased(found, otherwise=None):
    """A stand-in for ``footprints_layer`` or ``mosaic_layers``: a project that has that
    layer for the purchased imagery and none for the PlanetScope images."""

    def answer(_project=None, catalogue=rules.PURCHASED):
        return found if catalogue is rules.PURCHASED else otherwise

    return answer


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
    )
    instance = imagerystream.ImageryStreaming(plugin)
    instance._cover_factory = lambda: boxes_cover
    instance._service = SimpleNamespace(check_open=lambda: None)
    instance._proxy = SimpleNamespace(port=8123, token="tok", prefix="http://127.0.0.1:8123/tok/")
    read: list[str] = []
    #: Capture ids of images GDAL cannot draw, for a test to fill.
    broken: set[str] = set()
    #: The clock the retries go by, for a test to move on.
    clock = SimpleNamespace(now=1_000.0)
    instance._clock = lambda: clock.now

    def render(sources, _bounds, *, cover=None, hidden=(), failed=None, drawn=None):
        # What GDAL would open. As in the real one, the image hiding the others must
        # itself be drawn, or the tile is drawn from every source.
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
            read.append(capture_id)
            if drawn is not None:
                drawn.append(index)
            drew = True
        return b"PNG" if drew else None

    monkeypatch.setattr(imagerystream.imagerymosaic, "render", render)
    monkeypatch.setattr(imagerystream.imagerymosaic, "empty_tile", lambda: b"EMPTY")
    instance.purchased._records = (COVERED, COVER)
    instance.purchased._rebuild_index()
    return SimpleNamespace(
        streaming=instance,
        read=read,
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
            streaming._render_tile(
                rules.TileRef("visual", streaming.purchased._generation, z, x, y)
            )


def test_a_covered_image_is_never_fetched_while_off(combined):
    _draw_tiles(combined.streaming)
    assert COVER.capture_id in combined.read
    assert COVERED.capture_id not in combined.read
    assert combined.streaming.purchased._covered == {COVERED.capture_id}
    # Its outline is drawn grey, like an image somebody left out.
    assert COVERED.capture_id in combined.streaming.purchased._index.hidden


def test_turning_a_covered_image_on_fetches_it(combined):
    combined.streaming.purchased.show_images([COVERED.capture_id])
    _draw_tiles(combined.streaming)
    assert COVERED.capture_id in combined.read
    assert "under newer images" in combined.messages[-1]
    assert combined.streaming.purchased._covered == frozenset()


def test_show_all_fetches_covered_images_too(combined):
    combined.streaming.purchased.show_all()
    _draw_tiles(combined.streaming)
    assert COVERED.capture_id in combined.read
    assert "1 image(s) under newer images" in combined.messages[-1]


def test_hiding_the_cover_brings_back_what_it_covered(combined):
    combined.streaming.purchased.hide_images([COVER.capture_id])
    _draw_tiles(combined.streaming)
    assert combined.read and set(combined.read) == {COVERED.capture_id}


def test_a_choice_survives_a_new_catalog_and_a_reopened_project(combined):
    streaming = combined.streaming
    streaming.purchased.show_images([COVERED.capture_id])
    # The catalog is read again, as on Connect: new records, the same images.
    streaming.purchased._records = (
        capture(1, OLD, (-30.0, 10.0, -29.9, 10.1), outline=False),
        COVER,
    )
    streaming.purchased._rebuild_index()
    assert COVERED.capture_id not in streaming.purchased._index.hidden
    # The project is saved and opened again in another session.
    again = imagerystream.ImageryStreaming(combined.plugin)
    again._cover_factory = lambda: boxes_cover
    again.purchased._records = (COVERED, COVER)
    again.purchased._load_choices()
    assert COVERED.capture_id not in again.purchased._index.hidden
    # Turned off again, it is as it was before anybody chose: off while the newer image
    # covers it, and back once nothing does.
    again.purchased.hide_images([COVERED.capture_id])
    assert again.purchased._hidden == set() and again.purchased._shown == set()
    assert again.purchased._covered == {COVERED.capture_id}
    again.purchased._records = (COVERED,)
    again.purchased._rebuild_index()
    assert COVERED.capture_id not in again.purchased._index.hidden
    # Turned off while nothing covers it, it stays off whatever comes to cover it.
    again.purchased.hide_images([COVERED.capture_id])
    assert again.purchased._hidden == {COVERED.capture_id}
    again.purchased._records = (COVERED, COVER)
    again.purchased._rebuild_index()
    assert COVERED.capture_id in again.purchased._index.hidden
    # Off because somebody said so, not because it is covered.
    assert again.purchased._covered == frozenset()


def test_an_image_turned_off_and_on_again_is_as_it_was(combined):
    """No choice is left behind: it would keep the image on, and downloaded, under
    whatever comes to cover it later."""
    streaming = combined.streaming
    streaming.purchased.hide_images([COVER.capture_id])
    assert streaming.purchased._hidden == {COVER.capture_id}
    streaming.purchased.show_images([COVER.capture_id])
    assert streaming.purchased._hidden == set() and streaming.purchased._shown == set()
    assert streaming.purchased._index.chosen == frozenset()
    assert "under newer images" not in combined.messages[-1]
    scope = imagerystream._PROJECT_SCOPE
    assert combined.project.entries[(scope, rules.PURCHASED.shown_key)] == ""
    assert combined.project.entries[(scope, rules.PURCHASED.hidden_key)] == ""


def test_images_turned_on_together_count_the_one_now_under_the_other(combined):
    streaming = combined.streaming
    streaming.purchased.hide_images([COVER.capture_id, COVERED.capture_id])
    # With the newer image off nothing covers the older one: both are remembered.
    assert streaming.purchased._hidden == {COVER.capture_id, COVERED.capture_id}
    streaming.purchased.show_images([COVER.capture_id, COVERED.capture_id])
    assert streaming.purchased._hidden == set() and streaming.purchased._shown == {
        COVERED.capture_id
    }
    assert "1 of them are under newer images" in combined.messages[-1]


def test_show_all_after_hiding_the_image_on_top_says_what_it_turned_on(combined):
    """Bringing the newer image back puts the older one under it again: it is on by
    Show all, downloaded as viewed, and the message says so and how to undo it."""
    streaming = combined.streaming
    streaming.purchased.hide_images([COVER.capture_id])
    assert streaming.purchased._covered == frozenset()
    streaming.purchased.show_all()
    assert "1 brought back" in combined.messages[-1]
    assert "1 image(s) under newer images" in combined.messages[-1]
    assert "Reset to defaults" in combined.messages[-1]
    # Only the image that would otherwise be off is remembered, and read under the other.
    assert streaming.purchased._shown == {COVERED.capture_id}
    assert streaming.purchased._index.chosen == {COVERED.capture_id}
    scope = imagerystream._PROJECT_SCOPE
    assert combined.project.entries[(scope, rules.PURCHASED.shown_key)] == COVERED.capture_id


def test_show_all_with_nothing_covered_remembers_nothing(combined):
    streaming = combined.streaming
    streaming.purchased._records = (COVER,)
    streaming.purchased._rebuild_index()
    streaming.purchased.show_all()
    assert streaming.purchased._shown == set()
    assert "under newer images" not in combined.messages[-1]


def test_show_all_before_the_catalog_is_known_loads_it_first(combined):
    """Which images are under newer ones is not known without the catalog."""
    streaming = combined.streaming
    _sign_in(streaming)
    streaming.purchased._records = None
    streaming.purchased._rebuild_index()
    loaded: list = []

    def load(then=None, **_kwargs):
        loaded.append(then)
        streaming.purchased._records = (COVERED, COVER)
        then()

    streaming.purchased._load_catalog = load
    streaming.purchased.show_all()
    assert len(loaded) == 1
    assert streaming.purchased._shown == {COVERED.capture_id}
    assert "1 image(s) under newer images" in combined.messages[-1]


def test_the_images_that_start_off_do_not_count_those_somebody_left_out_or_was_refused(combined):
    streaming = combined.streaming
    assert streaming.purchased._covered == {COVERED.capture_id}
    # Left out by somebody while nothing covered it, then covered: off by that choice.
    streaming.purchased._hidden = {COVERED.capture_id}
    streaming.purchased._rebuild_index()
    assert streaming.purchased._covered == frozenset() and streaming.purchased._covered_text() == ""
    streaming.purchased._hidden = set()
    streaming._refused = {COVERED.capture_id}
    streaming.purchased._rebuild_index()
    assert streaming.purchased._covered == frozenset()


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
    generation = streaming.purchased._generation
    streaming._rebuild_changed()
    # The older image is drawn where the newer one would have been.
    assert COVERED.capture_id not in streaming.purchased._index.hidden
    assert streaming.purchased._covered == frozenset()
    assert streaming.purchased._generation > generation
    _draw_tiles(streaming)
    assert set(combined.read) == {COVERED.capture_id}
    # Not before its wait is over.
    generation = streaming.purchased._generation
    streaming._retry_failing()
    assert (
        streaming._failing == {COVER.capture_id} and streaming.purchased._generation == generation
    )
    assert forgotten == []
    # Then it is tried again: GDAL forgets the failed open, and it hides again.
    combined.broken.clear()
    combined.read.clear()
    _retry(combined)
    assert forgotten == [rules.capture_url(8123, "tok", COVER.capture_id)]
    assert streaming._failing == frozenset() and streaming._retry_due is None
    assert streaming.purchased._generation > generation
    assert streaming.purchased._covered == {COVERED.capture_id}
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
    generation = streaming.purchased._generation
    quick()
    # It alone is tried again. The image that stays broken waits out its own wait, and
    # this retry is not one it can fail.
    assert streaming._failing == {COVER.capture_id} and streaming.purchased._generation > generation
    assert COVERED.capture_id in streaming._tried and COVER.capture_id not in streaming._tried
    rest_wait, rest = pending_ms(), timers[-1][1]
    assert rest_wait == slow_wait - quick_wait
    # The timer that was replaced has nothing left to do.
    generation = streaming.purchased._generation
    slow()
    assert (
        streaming._failing == {COVER.capture_id} and streaming.purchased._generation == generation
    )
    # The image that stays broken is tried again when its own wait is over.
    combined.clock.now += rest_wait / 1000
    rest()
    assert streaming._failing == frozenset() and streaming.purchased._generation > generation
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
    generation = streaming.purchased._generation
    look()
    assert (
        streaming._failing == {COVER.capture_id} and streaming.purchased._generation == generation
    )
    delay, look = timers[-1]
    assert delay == imagerystream._RETRY_CHECK_MS
    # Asleep all night. The wait ended hours ago, and the next look finds it so.
    combined.clock.now += 8 * 3600
    look()
    assert streaming._failing == frozenset() and streaming.purchased._generation > generation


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
    generation = streaming.purchased._generation
    streaming._retry_failing()
    assert len(streaming._failing) == 2 and streaming.purchased._generation == generation
    # The first wait over, the second goes with it: one retry, the layer drawn again once.
    _retry(combined)
    assert streaming._failing == frozenset() and streaming.purchased._generation == generation + 1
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
    generation = streaming.purchased._generation
    streaming._retry_failing(turn)
    assert streaming.purchased._generation == generation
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
    monkeypatch.setattr(imagerystream, "mosaic_layers", of_purchased([object()], []))
    forgotten: list[str] = []
    monkeypatch.setattr(
        imagerystream, "_forget_gdal", lambda prefix, **_kwargs: forgotten.append(prefix)
    )
    streaming.ensure_started = lambda: streaming._proxy
    streaming.purchased._refresh_mosaic_layers = lambda: None
    for _ in range(3):
        streaming._on_undrawn(COVER.capture_id)
        _retry(combined)
    streaming._on_undrawn(COVER.capture_id)
    forgotten.clear()
    due, generation = streaming._retry_due, streaming.purchased._generation
    streaming.reconnect_layers(afresh=False)
    assert streaming._failing == {COVER.capture_id}
    assert streaming._retry_due == due and streaming.purchased._generation == generation
    assert _wait_ms(streaming, COVER.capture_id) == 8 * imagerystream._RETRY_DELAY_MS
    # Nor does GDAL forget that the image failed, or the next tile would read it again.
    assert forgotten == []
    # After a sign-in or a renewal every image is tried afresh, at once.
    streaming.reconnect_layers()
    assert forgotten == ["http://127.0.0.1:8123/tok/"]
    assert streaming._failing == frozenset() and streaming.purchased._generation > generation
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
        check_open=lambda: None, reset=lambda: None, retry=lambda: None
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
    assert COVER.capture_id in streaming.purchased._index.hidden
    # A renewal is not a sign-in: what this one was refused stays refused.
    generation = streaming.purchased._generation
    _signed_in_as(combined, "somebody@example.org")
    assert streaming._refused == {COVER.capture_id}
    assert streaming._failing == {COVERED.capture_id}
    assert streaming.purchased._generation == generation
    # Signed in again, to the same account. The stored credentials are reused, so nothing
    # but the plugin's word tells it from a renewal. Every image is asked for afresh, and
    # the stack is worked out without the refusal there and then.
    _signed_in_as(combined, "somebody@example.org", signed_in=True)
    assert streaming._refused == set() and streaming._failing == frozenset()
    assert COVER.capture_id not in streaming.purchased._index.hidden
    assert streaming.purchased._covered == {COVERED.capture_id}
    assert streaming.purchased._generation > generation
    # A sign-in that changes nothing of this draws nothing again.
    generation = streaming.purchased._generation
    _signed_in_as(combined, "somebody@example.org", signed_in=True)
    assert streaming.purchased._generation == generation
    # A credential stored anew is a new sign-in too, whoever says so.
    streaming._on_problem(COVER.capture_id, "visual", 403, "refused")
    streaming._rebuild_changed()
    assert COVER.capture_id in streaming.purchased._index.hidden
    _signed_in_as(combined, "somebody@example.org", "another")
    assert streaming._refused == set()
    assert COVER.capture_id not in streaming.purchased._index.hidden


def test_another_account_starts_from_nothing_the_last_one_was_shown(combined, monkeypatch):
    """Signed in as somebody else without signing out first."""
    streaming = combined.streaming
    _signed_in_as(combined, "somebody@example.org")
    streaming._on_problem(COVER.capture_id, "visual", 403, "refused")
    streaming._rebuild_changed()
    streaming._on_undrawn(COVERED.capture_id)
    _draw_tiles(streaming)
    z, x, y = tile_at(-29.95, 10.05)
    drawn = rules.TileRef("visual", streaming.purchased._generation, z, x, y)
    assert streaming.purchased._tiles.get(drawn) is not None
    timers: list = []
    monkeypatch.setattr(
        imagerystream,
        "QTimer",
        SimpleNamespace(singleShot=lambda _delay, call: timers.append(call)),
    )
    monkeypatch.setattr(imagerystream, "mosaic_layers", of_purchased([object()], []))
    monkeypatch.setattr(imagerystream, "_forget_gdal", lambda prefix, **_kwargs: None)
    streaming.purchased._refresh_mosaic_layers = lambda: None
    loaded: list[int] = []
    streaming.purchased._load_catalog = lambda *_args, **_kwargs: loaded.append(1)
    generation = streaming.purchased._generation
    _signed_in_as(combined, "another@example.org")
    # Not the tiles drawn for the last account, nor its catalog, refusals and failures.
    assert streaming.purchased._tiles.get(drawn) is None
    assert streaming.purchased._records is None and streaming.purchased._index.records == ()
    assert streaming._refused == set() and streaming._failing == frozenset()
    assert streaming._retry_due is None
    # New tile URLs, and this account's own catalog.
    assert streaming.purchased._generation > generation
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
    monkeypatch.setattr(imagerystream, "footprints_layer", of_purchased(footprints))
    loaded: list[int] = []
    streaming.purchased._load_catalog = lambda *_args, **_kwargs: loaded.append(1)
    _signed_in_as(combined, "another@example.org", signed_in=True)
    assert streaming.purchased._records is None
    for call in timers:
        call()
    assert loaded == [1]
    # With a combined layer as well, the reconnect is what reads it: once, not twice.
    monkeypatch.setattr(imagerystream, "mosaic_layers", of_purchased([object()], []))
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
    monkeypatch.setattr(imagerystream, "footprints_layer", of_purchased(footprints))
    loaded: list[int] = []
    streaming.purchased._load_catalog = lambda *_args, **_kwargs: loaded.append(1)
    streaming.sign_out()
    assert streaming.purchased._records is None and loaded == []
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
    monkeypatch.setattr(imagerystream, "mosaic_layers", of_purchased([object()], []))
    monkeypatch.setattr(imagerystream, "_forget_gdal", lambda prefix, **_kwargs: None)
    streaming.purchased._refresh_mosaic_layers = lambda: None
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
        streaming._render_tile(rules.TileRef("visual", streaming.purchased._generation, z, x, y))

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
    streaming.purchased._records = (under, top)
    streaming.purchased._rebuild_index()
    layer = _combined_layer()
    centre = (-29.95, 10.05)
    view = SimpleNamespace(zoom=14)
    streaming._view_centre = lambda: centre
    streaming._view_zoom = lambda: view.zoom

    def draw_the_middle() -> None:
        x, y = rules.tile_at(*centre, view.zoom)
        tile = rules.TileRef("visual", streaming.purchased._generation, view.zoom, x, y)
        streaming._render_tile(tile)

    draw_the_middle()
    assert streaming._capture_in_view(layer).stac_id == top.stac_id
    # Zoomed in, the tile in the middle cannot draw the image on top.
    view.zoom = 15
    combined.broken.add(top.capture_id)
    generation = streaming.purchased._generation
    draw_the_middle()
    streaming._rebuild_changed()
    assert streaming._failing == {top.capture_id} and streaming.purchased._generation == generation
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
    generation = streaming.purchased._generation
    streaming._rebuild_changed()
    assert streaming.purchased._generation == generation


def test_refusals_arriving_together_work_the_stack_out_once(combined):
    streaming = combined.streaming
    rebuilt: list[int] = []
    rebuild = streaming.purchased._rebuild_index
    streaming.purchased._rebuild_index = lambda *args, **kwargs: (rebuilt.append(1), rebuild())[1]
    streaming._on_problem(COVER.capture_id, "visual", 403, "refused")
    streaming._on_problem(COVERED.capture_id, "visual", 404, "gone")
    assert rebuilt == [] and streaming._rebuild_scheduled
    generation = streaming.purchased._generation
    streaming._rebuild_changed()
    assert rebuilt == [1]
    assert {COVER.capture_id, COVERED.capture_id} <= streaming.purchased._index.hidden
    assert streaming.purchased._generation > generation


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
    streaming.purchased.hide_images([COVER.capture_id])
    generation = streaming.purchased._generation
    streaming.on_project_cleared()
    assert streaming.purchased._hidden == set() and streaming.purchased._shown == set()
    assert COVER.capture_id not in streaming.purchased._index.hidden
    assert streaming.purchased._generation > generation
    # Forgotten in memory only: the project that is gone keeps what was saved in it.
    scope = imagerystream._PROJECT_SCOPE
    assert combined.project.entries[(scope, rules.PURCHASED.hidden_key)] == COVER.capture_id
    # With nothing to forget, nothing is redrawn.
    generation = streaming.purchased._generation
    streaming.on_project_cleared()
    assert streaming.purchased._generation == generation


def test_resetting_the_choices_goes_back_to_what_the_layer_draws_by_itself(combined):
    streaming = combined.streaming
    streaming.purchased.show_all()
    assert (
        COVERED.capture_id in streaming.purchased._index.chosen and not streaming.purchased._covered
    )
    assert "Reset to defaults" in combined.messages[-1]
    streaming.purchased.reset_choices()
    assert streaming.purchased._hidden == set() and streaming.purchased._shown == set()
    assert streaming.purchased._index.chosen == frozenset()
    assert streaming.purchased._covered == {COVERED.capture_id}
    assert "1 choice(s)" in combined.messages[-1]
    assert "1 image(s) wholly under newer images" in combined.messages[-1]
    _draw_tiles(streaming)
    assert COVERED.capture_id not in combined.read
    # Saved, so the project opens the same way.
    scope = imagerystream._PROJECT_SCOPE
    assert combined.project.entries[(scope, rules.PURCHASED.shown_key)] == ""
    assert combined.project.entries[(scope, rules.PURCHASED.hidden_key)] == ""
    # A hidden image comes back too.
    streaming.purchased.hide_images([COVER.capture_id])
    streaming.purchased.reset_choices()
    assert COVER.capture_id not in streaming.purchased._index.hidden


def test_another_projects_choices_are_not_drawn_from_tiles_kept_for_the_last(combined):
    streaming = combined.streaming
    z, x, y = tile_at(-29.95, 10.05)
    before = rules.TileRef("visual", streaming.purchased._generation, z, x, y)
    streaming._render_tile(before)
    assert combined.read == [COVER.capture_id]
    assert streaming.purchased._tiles.get(before) is not None
    # Another project is opened, in which somebody left the newer image out.
    scope = imagerystream._PROJECT_SCOPE
    combined.project.entries[(scope, rules.PURCHASED.hidden_key)] = COVER.capture_id
    streaming.on_project_read()
    assert streaming.purchased._generation > before.generation
    assert streaming.purchased._tiles.get(before) is None
    combined.read.clear()
    streaming._render_tile(rules.TileRef("visual", streaming.purchased._generation, z, x, y))
    assert combined.read == [COVERED.capture_id]


def _catalog_of(combined, monkeypatch, reads: list[dict]) -> list[int]:
    """Serve ``reads`` -- one ``{offset: page}`` per read of the catalog -- and run tasks
    at once. Returns the offsets asked for, as they come."""
    _sign_in(combined.streaming)
    asked: list[int] = []
    state = {"read": -1}

    def fetch(_base_url, _path, _authcfg, _feedback, *, offset, limit):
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
    streaming.purchased._records = None
    streaming.purchased._load_catalog()
    assert asked == [0, 1, 0]
    assert [record.capture_id for record in streaming.purchased._records] == [
        capture(3, NEW, (0, 0, 1, 1)).capture_id,
        COVER.capture_id,
        COVERED.capture_id,
    ]
    assert streaming.purchased._covered == {COVERED.capture_id}


def test_an_image_still_repeated_on_the_second_read_is_kept_once(combined, monkeypatch):
    streaming = combined.streaming
    newer = feature(2, NEW, (-30.05, 9.95, -29.85, 10.15))
    older = feature(1, OLD, (-30.0, 10.0, -29.9, 10.1), outline=False)
    pages = {
        0: {"features": [newer], "next_offset": 1, "numberMatched": 2},
        1: {"features": [newer, older], "next_offset": None, "numberMatched": 3},
    }
    asked = _catalog_of(combined, monkeypatch, [pages])
    streaming.purchased._records = None
    streaming.purchased._load_catalog(footprints=False, announce=True)
    assert asked == [0, 1] * imagerystream.CATALOG_READS
    assert streaming.purchased._records == (COVER, COVERED)
    # The newer image is drawn, not taken to be under its own second listing.
    assert COVER.capture_id not in streaming.purchased._index.hidden
    assert streaming.purchased._covered == {COVERED.capture_id}


def test_the_catalog_is_said_to_be_cut_short_only_when_it_was(combined, monkeypatch):
    streaming = combined.streaming
    filled: list = []
    layer = SimpleNamespace(name=lambda: "Imagery footprints")
    streaming.purchased._fill_footprints = lambda records: (filled.append(records), layer)[1]
    newer = feature(2, NEW, (-30.05, 9.95, -29.85, 10.15))
    older = feature(1, OLD, (-30.0, 10.0, -29.9, 10.1), outline=False)
    # The count is one more than was read, as when an image is added meanwhile.
    _catalog_of(
        combined,
        monkeypatch,
        [{0: {"features": [newer, older], "next_offset": None, "numberMatched": 3}}],
    )
    streaming.purchased._load_catalog(footprints=True, announce=True)
    assert filled and "only the newest" not in combined.messages[-1]
    # Every page allowed was read and the catalog has more.
    monkeypatch.setattr(imagerystream, "FOOTPRINT_MAX_PAGES", 1)
    _catalog_of(
        combined,
        monkeypatch,
        [{0: {"features": [newer], "next_offset": 1, "numberMatched": 2}}],
    )
    streaming.purchased._load_catalog(footprints=True, announce=True)
    assert "The catalog lists 2; only the newest 1 were loaded." in combined.messages[-1]


def test_filling_the_footprints_does_not_recolour_the_ones_it_replaces(combined, monkeypatch):
    streaming = combined.streaming
    updated: list[int] = []
    streaming.purchased._update_footprint_shown = lambda: updated.append(1)
    streaming.purchased._fill_footprints = lambda records: SimpleNamespace(
        name=lambda: "footprints"
    )
    newer = feature(2, NEW, (-30.05, 9.95, -29.85, 10.15))
    _catalog_of(
        combined,
        monkeypatch,
        [{0: {"features": [newer], "next_offset": None, "numberMatched": 1}}],
    )
    streaming.purchased._load_catalog(footprints=True)
    assert updated == []
    # With no footprints layer to fill, the rebuild keeps what there is up to date.
    monkeypatch.setattr(imagerystream, "footprints_layer", lambda *_args: None)
    streaming.purchased._load_catalog()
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
    """What the panel was last told to show under Images in view.

    ``rows``, ``note`` and ``selected`` are the purchased imagery's list; the PlanetScope
    section's list is in ``planetscope``, a panel like this one.
    """

    def __init__(self, *, planetscope: bool = True) -> None:
        self.rows: list = []
        self.note = ""
        self.selected: list[str] | None = None
        self.planetscope = FakeDock(planetscope=False) if planetscope else None

    def _of(self, catalogue: str) -> FakeDock:
        return self if catalogue == rules.PURCHASED.key else self.planetscope

    def set_imagery_rows(self, rows, note, catalogue=rules.PURCHASED.key):
        listed = self._of(catalogue)
        listed.rows, listed.note = list(rows), note

    def select_imagery_rows(self, capture_ids, catalogue=rules.PURCHASED.key):
        self._of(catalogue).selected = list(capture_ids)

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
    again.purchased._records = tuple(records)
    again.purchased._load_choices()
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
    listed.streaming.purchased._records = None
    listed.streaming.purchased._rebuild_index()
    assert "footprints" in dock.note


def test_ticking_a_covered_image_draws_it_and_is_saved_with_the_project(listed):
    streaming, project = listed.streaming, listed.project
    streaming.purchased.set_image_shown(COVERED.capture_id, True)
    _draw_tiles(streaming)
    assert COVERED.capture_id in listed.read
    assert COVERED.capture_id in _saved(project, "imagery_shown")
    assert [row.state for row in listed.plugin.dock.rows] == ["shown", "shown-covered"]
    # A tick says nothing on the message bar: the row says it.
    assert listed.messages == []
    again = _reopened(listed.plugin, (COVERED, COVER))
    assert COVERED.capture_id not in again.purchased._index.hidden
    # Unticked: the same choice as Hide selected images.
    streaming.purchased.set_image_shown(COVER.capture_id, False)
    assert COVER.capture_id in _saved(project, "imagery_hidden")
    assert COVER.capture_id in streaming.purchased._index.hidden
    assert listed.plugin.dock.rows[0].state == "off"


def test_a_tick_is_the_same_choice_as_show_or_hide_selected(listed):
    streaming = listed.streaming
    streaming.purchased.set_image_shown(COVERED.capture_id, True)
    by_tick = (set(streaming.purchased._shown), set(streaming.purchased._hidden))
    streaming.purchased.reset_choices()
    streaming.purchased.show_images([COVERED.capture_id])
    assert (set(streaming.purchased._shown), set(streaming.purchased._hidden)) == by_tick


def test_a_tick_that_changes_nothing_is_not_remembered(listed):
    """Unticked and ticked again, an image is as it was. Remembered as turned on, it
    would be drawn, and downloaded, under images that come to cover it later."""
    streaming, project = listed.streaming, listed.project
    streaming.purchased.set_image_shown(COVER.capture_id, False)
    streaming.purchased.set_image_shown(COVER.capture_id, True)
    assert (streaming.purchased._shown, streaming.purchased._hidden) == (set(), set())
    assert _saved(project, "imagery_shown") == "" and _saved(project, "imagery_hidden") == ""
    # A covered image ticked and unticked is covered again, not turned off: turning off
    # the image over it brings it back, as it would any covered image.
    streaming.purchased.set_image_shown(COVERED.capture_id, True)
    streaming.purchased.set_image_shown(COVERED.capture_id, False)
    assert (streaming.purchased._shown, streaming.purchased._hidden) == (set(), set())
    assert [row.state for row in listed.plugin.dock.rows] == ["shown", "covered"]
    streaming.purchased.set_image_shown(COVER.capture_id, False)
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
    streaming.purchased._records = (COVERED, COVER, corner)
    streaming.purchased._rebuild_index()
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
    listed.streaming.purchased._records = (SMALL, LARGE)
    listed.streaming.purchased._rebuild_index()
    listed.read.clear()
    return listed


def test_dragging_rows_sets_the_order_drawn_and_covered(stacked):
    streaming, project, dock = stacked.streaming, stacked.project, stacked.plugin.dock
    assert dock.ids() == [SMALL.capture_id, LARGE.capture_id]
    generation = streaming.purchased._generation
    streaming.purchased._tiles.put("a tile", b"PNG")

    streaming.purchased.set_order([LARGE.capture_id, SMALL.capture_id])

    # The tiles drawn before are dropped, and the layer asks for new ones.
    assert (
        streaming.purchased._generation > generation
        and streaming.purchased._tiles.get("a tile") is None
    )
    assert _saved(project, "imagery_order") == f"{LARGE.capture_id},{SMALL.capture_id}"
    # The large old image is now on top, and wholly covers the small new one: it starts
    # off and is not downloaded.
    assert dock.ids() == [LARGE.capture_id, SMALL.capture_id]
    assert [row.state for row in dock.rows] == ["shown", "covered"]
    assert "Covered by images above" in dock.rows[1].text
    _draw_tiles(streaming)
    assert set(stacked.read) == {LARGE.capture_id}
    # Turned on, the small one draws, under the large one.
    streaming.purchased.set_image_shown(SMALL.capture_id, True)
    plan = streaming.purchased._index.tile((-29.96, 10.04, -29.94, 10.06), "visual")
    assert [record.capture_id for record in plan.records] == [SMALL.capture_id, LARGE.capture_id]


def test_messages_name_the_images_above_in_an_order_somebody_dragged(stacked):
    """The large old image dragged on top: what covers the small one is not newer."""
    streaming = stacked.streaming
    streaming.purchased.set_order([LARGE.capture_id, SMALL.capture_id])
    assert (
        "1 image(s) wholly under the images above them start off"
        in streaming.purchased._covered_text()
    )
    streaming.purchased._announce_mosaic(SimpleNamespace(name=lambda: "Imagery"), added=False)
    assert "in the order you dragged" in stacked.messages[-1]
    streaming.purchased.show_images([SMALL.capture_id])
    assert "under the images above them" in stacked.messages[-1]
    assert "although those images hide them" in stacked.messages[-1]
    streaming.purchased.set_image_shown(SMALL.capture_id, False)
    streaming.purchased.show_all()
    assert "1 image(s) under the images above them" in stacked.messages[-1]
    assert not any("newer" in message for message in stacked.messages)
    # Back to the defaults, the images above are the newer ones again.
    streaming.purchased.reset_choices()
    streaming.purchased.show_images([LARGE.capture_id])
    assert "newest images on top" in stacked.messages[-2]
    streaming.purchased._announce_mosaic(SimpleNamespace(name=lambda: "Imagery"), added=False)
    assert "newer images on top" in stacked.messages[-1]


def test_the_order_dragged_is_restored_with_the_project(stacked):
    stacked.streaming.purchased.set_order([LARGE.capture_id, SMALL.capture_id])
    again = _reopened(stacked.plugin, (SMALL, LARGE))
    assert [record.capture_id for record in again.purchased._drawn] == [
        LARGE.capture_id,
        SMALL.capture_id,
    ]
    assert SMALL.capture_id in again.purchased._covered


def test_new_images_take_their_default_places_around_the_order_dragged(stacked):
    streaming = stacked.streaming
    streaming.purchased.set_order([LARGE.capture_id, SMALL.capture_id])
    newest = capture(5, "2026-06-01T00:00:00+00:00", (-30.0, 10.0, -29.95, 10.05))
    oldest = capture(6, "2024-06-01T00:00:00+00:00", (-30.0, 10.0, -29.95, 10.05))
    streaming.purchased._records = (SMALL, LARGE, newest, oldest)
    streaming.purchased._rebuild_index()
    assert [record.capture_id for record in streaming.purchased._drawn] == [
        newest.capture_id,
        LARGE.capture_id,
        SMALL.capture_id,
        oldest.capture_id,
    ]


def test_dropping_rows_in_the_order_they_had_changes_nothing(stacked):
    streaming = stacked.streaming
    generation = streaming.purchased._generation
    stacked.plugin.dock.rows = []
    streaming.purchased.set_order([SMALL.capture_id, LARGE.capture_id])
    assert streaming.purchased._generation == generation
    assert _saved(stacked.project, "imagery_order") == ""
    # The rows are drawn again all the same, as they stand.
    assert stacked.plugin.dock.ids() == [SMALL.capture_id, LARGE.capture_id]


def test_reset_to_defaults_forgets_every_choice_and_the_order(stacked):
    streaming, project = stacked.streaming, stacked.project
    streaming.purchased.set_order([LARGE.capture_id, SMALL.capture_id])
    streaming.purchased.set_image_shown(SMALL.capture_id, True)
    streaming.purchased.hide_images([LARGE.capture_id])
    generation = streaming.purchased._generation

    streaming.purchased.reset_choices()

    assert streaming.purchased._generation > generation
    for key in ("imagery_order", "imagery_shown", "imagery_hidden"):
        assert _saved(project, key) == ""
    assert [record.capture_id for record in streaming.purchased._drawn] == [
        SMALL.capture_id,
        LARGE.capture_id,
    ]
    assert stacked.plugin.dock.note == "2 image(s) in view, top first."
    assert "forgot 2 choice(s) about images and the order you dragged" in stacked.messages[-1]
    # And after Show all images, Reset turns images wholly under newer ones off again.
    streaming.purchased._records = (COVERED, COVER)
    streaming.purchased.show_all()
    streaming.purchased.reset_choices()
    assert COVERED.capture_id in streaming.purchased._covered
    assert COVERED.capture_id in streaming.purchased._index.hidden


def test_a_new_project_starts_from_the_defaults(stacked):
    streaming = stacked.streaming
    streaming.purchased.set_order([LARGE.capture_id, SMALL.capture_id])
    streaming.purchased.hide_images([LARGE.capture_id])
    # File > New: QGIS clears the project. Nothing of the last one's choices is kept.
    streaming.on_project_cleared()
    assert (
        streaming.purchased._hidden,
        streaming.purchased._shown,
        streaming.purchased._order,
    ) == (set(), set(), [])
    assert [record.capture_id for record in streaming.purchased._drawn] == [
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
    monkeypatch.setattr(imagerystream, "footprints_layer", of_purchased(layer))

    rows = [COVER.capture_id, COVERED.capture_id]
    streaming.purchased.select_footprints([COVER.capture_id], rows)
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
    monkeypatch.setattr(imagerystream, "footprints_layer", of_purchased(layer))
    rows = [COVER.capture_id, COVERED.capture_id]
    layer.selected = [10, 12]

    streaming.purchased.select_footprints([COVER.capture_id], rows)
    assert layer.selected == [11, 12]
    # Rows unselected unselect their own footprints, and no others.
    streaming.purchased.select_footprints([], rows)
    assert layer.selected == [12]
    # A selection that changes nothing on the map is not made again.
    streaming.purchased.select_footprints([], rows)
    assert selections == [[11, 12], [12]]


def test_rows_listed_anew_are_selected_with_their_footprints(listed, monkeypatch):
    """Footprints selected on the map, then the view moved over them: their rows are new
    to the list, and selected."""
    streaming, dock = listed.streaming, listed.plugin.dock
    layer = FakeFootprints((COVERED, COVER))
    layer.selected = [10]
    monkeypatch.setattr(imagerystream, "footprints_layer", of_purchased(layer))
    streaming.refresh_view_list()
    assert dock.selected == [COVERED.capture_id]
    # With no footprints layer the list's own selection is left alone.
    dock.selected = None
    monkeypatch.setattr(imagerystream, "footprints_layer", lambda *_args: None)
    streaming.refresh_view_list()
    assert dock.selected is None


# --- the PlanetScope layer: a second catalogue, drawn the same way ---------------------------

#: What a requested PlanetScope image has: a visual image, and no NIR rendering.
PLANET_ASSETS = ("visual", "thumbnail", "raw")
#: A PlanetScope square with its pixel outline, and an earlier one wholly under it.
SQUARE = capture(11, NEW, (-30.02, 9.98, -29.88, 10.12), gsd=3.0, assets=PLANET_ASSETS)
EARLIER = capture(12, OLD, (-30.0, 10.0, -29.9, 10.1), gsd=3.0, assets=PLANET_ASSETS, outline=False)
PLANETSCOPE_PATH = "v1/imagery/planetscope/catalog"


@pytest.fixture
def both(combined):
    """The purchased layer of ``combined``, and the PlanetScope layer with two images."""
    planetscope = combined.streaming.planetscope
    planetscope._records = (EARLIER, SQUARE)
    planetscope._rebuild_index()
    return combined


def _generations(streaming) -> tuple[int, int]:
    return streaming.purchased._generation, streaming.planetscope._generation


def _planet_tile(streaming, asset: str = "visual") -> rules.TileRef:
    z, x, y = tile_at(-29.95, 10.05)
    return rules.TileRef(asset, streaming.planetscope._generation, z, x, y, rules.PLANETSCOPE.key)


def _planetscope_layer():
    return SimpleNamespace(
        customProperty=lambda name, default=None: (
            "visual" if name == rules.PLANETSCOPE.mosaic_property else default
        ),
        id=lambda: "combined-planetscope",
        name=lambda: "CVI PlanetScope · Visual",
    )


def test_each_layer_starts_from_its_own_catalogue(both):
    streaming = both.streaming
    assert streaming.stacks == (streaming.purchased, streaming.planetscope)
    assert streaming.purchased._covered == {COVERED.capture_id}
    # The same rules: the earlier square, wholly under the newer one, starts off.
    assert streaming.planetscope._covered == {EARLIER.capture_id}
    # An image of one catalogue is never over or under an image of the other.
    assert set(streaming.purchased._states) == {COVERED.capture_id, COVER.capture_id}
    assert set(streaming.planetscope._states) == {EARLIER.capture_id, SQUARE.capture_id}


def test_the_planetscope_layer_reads_the_planetscope_catalogue(combined, monkeypatch):
    streaming = combined.streaming
    _sign_in(streaming)
    asked: list[str] = []

    def fetch(_base_url, path, _authcfg, _feedback, *, offset, limit):
        asked.append(path)
        listed = [feature(11, NEW, (-30.02, 9.98, -29.88, 10.12), gsd=3.0, assets=PLANET_ASSETS)]
        return {"features": listed, "next_offset": None, "numberMatched": 1}

    monkeypatch.setattr(imagerystream.client, "fetch_imagery_catalog", fetch)
    feedback = SimpleNamespace(isCanceled=lambda: False)
    combined.plugin._run_read_task = lambda _name, work, done: done(work(feedback))
    before = _generations(streaming)
    streaming.planetscope._load_catalog()
    assert asked == [PLANETSCOPE_PATH]
    assert [record.capture_id for record in streaming.planetscope._records] == [SQUARE.capture_id]
    # The purchased imagery is as it was read, and as it was drawn.
    assert streaming.purchased._records == (COVERED, COVER)
    assert _generations(streaming) == (before[0], before[1] + 1)
    streaming.purchased._load_catalog()
    assert asked == [PLANETSCOPE_PATH, "/v1/imagery/catalog"]


def test_the_planetscope_catalogue_path_is_a_setting_of_its_own(combined):
    _signed_in_as(combined, "somebody@example.org", signed_in=True)
    identity = combined.streaming._current()
    assert identity.catalog(rules.PURCHASED) == "/v1/imagery/catalog"
    assert identity.catalog(rules.PLANETSCOPE) == "/elsewhere/planetscope"


def test_a_tile_is_drawn_from_the_catalogue_its_address_names(both):
    streaming = both.streaming
    assert streaming._render_tile(_planet_tile(streaming)) == b"PNG"
    # The newer square only: the earlier one under it is off, and never fetched.
    assert both.read == [SQUARE.capture_id]
    both.read.clear()
    z, x, y = tile_at(-29.95, 10.05)
    purchased = rules.TileRef("visual", streaming.purchased._generation, z, x, y)
    assert streaming._render_tile(purchased) == b"PNG"
    assert both.read == [COVER.capture_id]
    both.read.clear()
    # PlanetScope images have no NIR rendering, and a catalogue nobody knows has no tiles.
    assert streaming._render_tile(_planet_tile(streaming, "nir")) == b"EMPTY"
    unknown = rules.TileRef("visual", 1, z, x, y, "another")
    assert streaming._render_tile(unknown) == b"EMPTY"
    assert both.read == []


def test_a_choice_in_one_layer_does_not_draw_the_other_again(both):
    streaming = both.streaming
    scope = imagerystream._PROJECT_SCOPE
    before = _generations(streaming)
    streaming.planetscope.set_image_shown(EARLIER.capture_id, True)
    assert _generations(streaming) == (before[0], before[1] + 1)
    assert streaming.planetscope._covered == frozenset()
    assert streaming.purchased._covered == {COVERED.capture_id}
    # Kept in the project under the PlanetScope layer's own entries.
    entries = both.project.entries
    assert entries[(scope, rules.PLANETSCOPE.shown_key)] == EARLIER.capture_id
    assert (scope, rules.PURCHASED.shown_key) not in entries
    # And the other way about.
    before = _generations(streaming)
    streaming.purchased.hide_images([COVER.capture_id])
    assert _generations(streaming) == (before[0] + 1, before[1])
    assert entries[(scope, rules.PURCHASED.hidden_key)] == COVER.capture_id
    assert entries[(scope, rules.PLANETSCOPE.hidden_key)] == ""
    assert "imagery layer" in both.messages[-1]


def test_each_layers_choices_come_back_with_the_project(both):
    streaming = both.streaming
    streaming.planetscope.set_image_shown(EARLIER.capture_id, True)
    streaming.planetscope.set_order([EARLIER.capture_id, SQUARE.capture_id])
    again = imagerystream.ImageryStreaming(both.plugin)
    again._cover_factory = lambda: boxes_cover
    again.purchased._records = (COVERED, COVER)
    again.planetscope._records = (EARLIER, SQUARE)
    again.on_project_read()
    assert again.planetscope._order == [EARLIER.capture_id, SQUARE.capture_id]
    assert [record.capture_id for record in again.planetscope._drawn] == [
        EARLIER.capture_id,
        SQUARE.capture_id,
    ]
    # Nothing of it reached the purchased imagery's choices.
    assert again.purchased._order == [] and again.purchased._shown == set()
    assert again.purchased._covered == {COVERED.capture_id}
    # A new project forgets both layers' choices.
    again.on_project_cleared()
    assert again.planetscope._order == [] and again.planetscope._shown == set()
    assert again.planetscope._covered == {EARLIER.capture_id}


def test_an_image_refused_in_one_layer_leaves_the_other_as_drawn(both):
    streaming = both.streaming
    _sign_in(streaming)
    before = _generations(streaming)
    streaming._on_problem(SQUARE.capture_id, "visual", 403, "refused")
    streaming._rebuild_changed()
    assert _generations(streaming) == (before[0], before[1] + 1)
    assert SQUARE.capture_id in streaming.planetscope._index.hidden
    # What the refused image covered is drawn instead.
    assert streaming.planetscope._covered == frozenset()
    assert SQUARE.capture_id not in streaming.purchased._index.hidden


def test_an_image_tried_again_draws_only_its_own_layer_again(both):
    streaming = both.streaming
    _sign_in(streaming)
    _relay_to(streaming)
    both.broken.add(SQUARE.capture_id)
    streaming._render_tile(_planet_tile(streaming))
    assert streaming._failing == {SQUARE.capture_id}
    streaming._rebuild_changed()
    # Until it can be read, the square under it is drawn.
    assert streaming._render_tile(_planet_tile(streaming)) == b"PNG"
    assert both.read == [EARLIER.capture_id]
    before = _generations(streaming)
    both.broken.clear()
    _retry(both)
    assert _generations(streaming) == (before[0], before[1] + 1)
    both.read.clear()
    streaming._render_tile(_planet_tile(streaming))
    assert both.read == [SQUARE.capture_id]


def _count_rebuilds(stack) -> list[int]:
    """One entry for each time the stack is worked out again from here on."""
    rebuilt: list[int] = []
    rebuild = stack._rebuild_index
    stack._rebuild_index = lambda *args, **kwargs: (rebuilt.append(1), rebuild(*args, **kwargs))[1]
    return rebuilt


def test_an_image_of_one_catalogue_does_not_work_the_others_stack_out_again(both, monkeypatch):
    """Working a stack out writes every footprint of it and fills its list again: not
    for an image of the other catalogue, of which nothing in it depends."""
    streaming = both.streaming
    _sign_in(streaming)
    purchased = _count_rebuilds(streaming.purchased)
    planetscope = _count_rebuilds(streaming.planetscope)

    def rebuilt() -> tuple[int, int]:
        return len(purchased), len(planetscope)

    # A PlanetScope image that cannot be read: the square under it is drawn meanwhile.
    streaming._on_undrawn(SQUARE.capture_id)
    streaming._rebuild_changed()
    assert rebuilt() == (0, 1)
    assert streaming.planetscope._covered == frozenset()
    # Tried again when its wait is over.
    _retry(both)
    assert rebuilt() == (0, 2)
    assert streaming.planetscope._covered == {EARLIER.capture_id}
    # With nothing reported since, there is nothing to work out.
    streaming._rebuild_changed()
    assert rebuilt() == (0, 2)
    # Refused.
    streaming._on_problem(SQUARE.capture_id, "visual", 403, "refused")
    streaming._rebuild_changed()
    assert rebuilt() == (0, 3)
    assert SQUARE.capture_id in streaming.planetscope._index.hidden
    # Failing when the sign-in is renewed, and every image is tried afresh.
    streaming._on_undrawn(EARLIER.capture_id)
    streaming._rebuild_changed()
    assert rebuilt() == (0, 4)
    monkeypatch.setattr(imagerystream, "mosaic_layers", lambda *_args, **_kwargs: [object()])
    monkeypatch.setattr(imagerystream, "_forget_gdal", lambda prefix, **_kwargs: None)
    streaming.ensure_started = lambda: streaming._proxy
    for stack in streaming.stacks:
        stack._refresh_mosaic_layers = lambda: None
    streaming.reconnect_layers()
    assert streaming._failing == frozenset() and rebuilt() == (0, 5)
    # And the other way about: an image of the purchased imagery.
    streaming._on_undrawn(COVER.capture_id)
    streaming._rebuild_changed()
    assert rebuilt() == (1, 5)
    _retry(both)
    assert rebuilt() == (2, 5)


def test_a_label_over_the_planetscope_layer_takes_the_date_of_its_image(both):
    streaming = both.streaming
    _sign_in(streaming)
    streaming._view_centre = lambda: (-29.95, 10.05)
    found = streaming._capture_in_view(_planetscope_layer())
    assert found.stac_id == SQUARE.stac_id
    assert found.layer_id == "combined-planetscope"
    assert streaming._capture_in_view(_combined_layer()).stac_id == COVER.stac_id
    # Turned off, the square under it is the one drawn there.
    streaming.planetscope.set_image_shown(SQUARE.capture_id, False)
    assert streaming._capture_in_view(_planetscope_layer()).stac_id == EARLIER.stac_id
    # A layer that is neither catalogue's combined layer has no image to name.
    other = SimpleNamespace(customProperty=lambda _name, default=None: default)
    assert streaming._capture_in_view(other) is None


def test_each_layer_has_its_own_list_in_the_panel(both):
    streaming = both.streaming
    dock = both.plugin.dock = FakeDock()
    streaming._canvas_bbox = lambda quiet=False: VIEW
    streaming.refresh_view_list()
    assert dock.ids() == [COVER.capture_id, COVERED.capture_id]
    assert dock.planetscope.ids() == [SQUARE.capture_id, EARLIER.capture_id]
    assert [row.state for row in dock.planetscope.rows] == ["shown", "covered"]
    assert "PlanetScope layer" in dock.planetscope.rows[0].tooltip
    # Before its catalogue is read, the section says how to get the list.
    streaming.planetscope._records = None
    streaming.refresh_view_list()
    assert dock.planetscope.rows == []
    assert "PlanetScope footprints" in dock.planetscope.note
    assert dock.ids() == [COVER.capture_id, COVERED.capture_id]


def test_footprints_selected_on_the_map_select_rows_of_their_own_list(both, monkeypatch):
    streaming = both.streaming
    dock = both.plugin.dock = FakeDock()
    streaming._canvas_bbox = lambda quiet=False: VIEW
    purchased = FakeFootprints((COVERED, COVER))
    planet = FakeFootprints((EARLIER, SQUARE))
    planet.id = lambda: "planetscope-footprints"

    def footprints(_project=None, catalogue=rules.PURCHASED):
        return purchased if catalogue is rules.PURCHASED else planet

    monkeypatch.setattr(imagerystream, "footprints_layer", footprints)
    planet.selected = [11]
    streaming._map_selection_changed(planet)
    assert dock.planetscope.selected == [SQUARE.capture_id]
    assert dock.selected is None
    # A row selected in the PlanetScope list selects its footprint, and only there.
    streaming.planetscope.select_footprints(
        [EARLIER.capture_id], [SQUARE.capture_id, EARLIER.capture_id]
    )
    assert planet.selected == [10] and purchased.selected == []


def test_the_planetscope_layer_is_added_under_its_own_name_and_address(both, monkeypatch):
    streaming = both.streaming
    created: list = []

    class FakeUri:
        def __init__(self) -> None:
            self.params: dict = {}

        def setParam(self, key, value):  # noqa: N802
            self.params[key] = value

        def encodedUri(self):  # noqa: N802
            return "&".join(f"{key}={value}" for key, value in self.params.items()).encode()

    class FakeRaster:
        def __init__(self, source, name, provider):
            self.made = (source, name, provider)
            self.properties: dict = {}
            created.append(self)

        def isValid(self):  # noqa: N802
            return True

        def name(self):
            return self.made[1]

        def setCustomProperty(self, key, value):  # noqa: N802
            self.properties[key] = value

        def customProperty(self, key, default=None):  # noqa: N802
            return self.properties.get(key, default)

        def setScaleBasedVisibility(self, _on):  # noqa: N802
            pass

        def setMinimumScale(self, _scale):  # noqa: N802
            pass

    monkeypatch.setattr(imagerystream, "QgsDataSourceUri", FakeUri)
    monkeypatch.setattr(imagerystream, "QgsRasterLayer", FakeRaster)
    streaming.ensure_started = lambda: streaming._proxy
    # Not signed in: nothing is added, and the message says why.
    streaming.planetscope.add_layer()
    assert created == [] and "Sign in first" in both.messages[-1]
    _sign_in(streaming)
    loads: list[dict] = []

    def load(then=None, **kwargs):
        loads.append(kwargs)
        if then is not None:
            then()

    streaming.planetscope._load_catalog = load
    streaming.planetscope.add_layer()
    # The footprints first, as for the purchased imagery: they say where the images are.
    assert loads == [{"footprints": True}]
    (layer,) = created
    source, name, provider = layer.made
    assert name == "CVI PlanetScope · Visual" and provider == "wms"
    generation = streaming.planetscope._generation
    assert f"/cvi-imagery/mosaic-planetscope/visual/g{generation}/" in source
    assert layer.properties == {rules.PLANETSCOPE.mosaic_property: "visual"}
    # It is not one of the purchased imagery's layers, to this plugin or an earlier one.
    assert imagerystream._mosaic_asset(layer) == ""
    assert imagerystream._mosaic_asset(layer, rules.PLANETSCOPE) == "visual"
    assert "CVI PlanetScope · Visual" in both.messages[-1]
    assert "PlanetScope section" in both.messages[-1]


def test_a_new_combined_layer_goes_under_the_layers_of_the_catalogues_over_it():
    from qgis.core import QgsLayerTreeLayer

    def node(properties: dict):
        made = QgsLayerTreeLayer()
        layer = SimpleNamespace(
            customProperty=lambda key, default=None: properties.get(key, default)
        )
        made.layer = lambda: layer
        return made

    footprints = node({rules.PURCHASED.footprints_property: True})
    planet_footprints = node({rules.PLANETSCOPE.footprints_property: True})
    planet = node({rules.PLANETSCOPE.mosaic_property: "visual"})
    purchased = node({rules.PURCHASED.mosaic_property: "visual"})
    streamed = node({})

    def index(children, catalogue):
        group = SimpleNamespace(children=lambda: list(children))
        return imagerystream._combined_index(group, catalogue)

    # The PlanetScope layer goes right under the footprints: over the purchased imagery.
    assert index([footprints, purchased, streamed], rules.PLANETSCOPE) == 1
    assert index([planet_footprints, footprints, purchased], rules.PLANETSCOPE) == 2
    # The purchased layer, added second, goes under the PlanetScope layer all the same.
    assert index([planet_footprints, planet, streamed], rules.PURCHASED) == 2
    assert index([footprints, planet_footprints, planet], rules.PURCHASED) == 3
    # With no layer of the other catalogue there, as it always did.
    assert index([footprints, streamed], rules.PURCHASED) == 1
    assert index([], rules.PLANETSCOPE) == 0
    # A single image's layer is still added under every footprints layer.
    group = SimpleNamespace(children=lambda: [footprints, planet_footprints, planet])
    assert imagerystream._first_raster_index(group) == 2
