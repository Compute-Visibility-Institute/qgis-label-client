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
    instance._proxy = SimpleNamespace(port=8123, token="tok")
    read: list[str] = []

    def render(sources, _bounds, *, cover=None, hidden=()):
        # What GDAL would open, given that the image hiding the others opens.
        read.extend(
            rules.parse_source(source).capture_id
            for index, source in enumerate(sources)
            if index not in hidden
        )
        return b"PNG"

    monkeypatch.setattr(imagerystream.imagerymosaic, "render", render)
    monkeypatch.setattr(imagerystream.imagerymosaic, "empty_tile", lambda: b"EMPTY")
    instance._records = (COVERED, COVER)
    instance._rebuild_index()
    return SimpleNamespace(
        streaming=instance, read=read, messages=messages, project=project, plugin=plugin
    )


def _draw_tiles(streaming) -> None:
    """Every zoom-16 tile across the covered image, as the canvas would ask for them."""
    for lon in (-29.999, -29.95, -29.901):
        for lat in (10.001, 10.05, 10.099):
            z, x, y = tile_at(lon, lat)
            streaming._render_tile(rules.TileRef("visual", streaming._generation, z, x, y))


def test_a_covered_image_is_never_fetched_while_off(combined):
    _draw_tiles(combined.streaming)
    assert COVER.capture_id in combined.read
    assert COVERED.capture_id not in combined.read
    assert combined.streaming._covered == {COVERED.capture_id}
    # Its outline is drawn grey, like an image somebody left out.
    assert COVERED.capture_id in combined.streaming._index.hidden


def test_turning_a_covered_image_on_fetches_it(combined):
    combined.streaming.show_images([COVERED.capture_id])
    _draw_tiles(combined.streaming)
    assert COVERED.capture_id in combined.read
    assert "under newer images" in combined.messages[-1]
    assert combined.streaming._covered == frozenset()


def test_show_all_fetches_covered_images_too(combined):
    combined.streaming.show_all()
    _draw_tiles(combined.streaming)
    assert COVERED.capture_id in combined.read
    assert "1 image(s) under newer images" in combined.messages[-1]


def test_hiding_the_cover_brings_back_what_it_covered(combined):
    combined.streaming.hide_images([COVER.capture_id])
    _draw_tiles(combined.streaming)
    assert combined.read and set(combined.read) == {COVERED.capture_id}


def test_a_choice_survives_a_new_catalog_and_a_reopened_project(combined):
    streaming = combined.streaming
    streaming.show_images([COVERED.capture_id])
    # The catalog is read again, as on Connect: new records, the same images.
    streaming._records = (capture(1, OLD, (-30.0, 10.0, -29.9, 10.1), outline=False), COVER)
    streaming._rebuild_index()
    assert COVERED.capture_id not in streaming._index.hidden
    # The project is saved and opened again in another session.
    again = imagerystream.ImageryStreaming(combined.plugin)
    again._cover_factory = lambda: boxes_cover
    again._records = (COVERED, COVER)
    again._load_choices()
    assert COVERED.capture_id not in again._index.hidden
    # Hidden again, it stays hidden even once nothing covers it.
    again.hide_images([COVERED.capture_id])
    again._records = (COVERED,)
    again._rebuild_index()
    assert COVERED.capture_id in again._index.hidden


def test_resetting_the_choices_goes_back_to_what_the_layer_draws_by_itself(combined):
    streaming = combined.streaming
    streaming.show_all()
    assert COVERED.capture_id in streaming._index.chosen and not streaming._covered
    assert "Reset to defaults" in combined.messages[-1]
    streaming.reset_choices()
    assert streaming._hidden == set() and streaming._shown == set()
    assert streaming._index.chosen == frozenset()
    assert streaming._covered == {COVERED.capture_id}
    assert "2 choice(s)" in combined.messages[-1]
    assert "1 image(s) wholly under newer images" in combined.messages[-1]
    _draw_tiles(streaming)
    assert COVERED.capture_id not in combined.read
    # Saved, so the project opens the same way.
    scope = imagerystream._PROJECT_SCOPE
    assert combined.project.entries[(scope, imagerystream._SHOWN_KEY)] == ""
    assert combined.project.entries[(scope, imagerystream._HIDDEN_KEY)] == ""
    # A hidden image comes back too.
    streaming.hide_images([COVER.capture_id])
    streaming.reset_choices()
    assert COVER.capture_id not in streaming._index.hidden


def test_another_projects_choices_are_not_drawn_from_tiles_kept_for_the_last(combined):
    streaming = combined.streaming
    z, x, y = tile_at(-29.95, 10.05)
    before = rules.TileRef("visual", streaming._generation, z, x, y)
    streaming._render_tile(before)
    assert combined.read == [COVER.capture_id]
    assert streaming._tiles.get(before) is not None
    # Another project is opened, in which somebody left the newer image out.
    scope = imagerystream._PROJECT_SCOPE
    combined.project.entries[(scope, imagerystream._HIDDEN_KEY)] = COVER.capture_id
    streaming.on_project_read()
    assert streaming._generation > before.generation
    assert streaming._tiles.get(before) is None
    combined.read.clear()
    streaming._render_tile(rules.TileRef("visual", streaming._generation, z, x, y))
    assert combined.read == [COVERED.capture_id]


def test_an_image_listed_on_two_pages_of_the_catalog_is_kept_once(combined, monkeypatch):
    """Pages count from the newest: an image added between two requests repeats one."""
    streaming = combined.streaming
    streaming._identity = imagerystream._Identity(
        base_url="https://api.example",
        authcfg="cfg",
        account="somebody@example.org",
        signed_urls_path="/v1/signed-urls",
        catalog_path="/v1/imagery/catalog",
    )
    newer = feature(2, NEW, (-30.05, 9.95, -29.85, 10.15))
    older = feature(1, OLD, (-30.0, 10.0, -29.9, 10.1), outline=False)
    pages = {
        0: {"features": [newer], "next_offset": 1, "numberMatched": 2},
        1: {"features": [newer, older], "next_offset": None, "numberMatched": 3},
    }
    asked: list[int] = []

    def fetch(_base_url, _path, _authcfg, _feedback, *, offset, limit):
        asked.append(offset)
        return pages[offset]

    monkeypatch.setattr(imagerystream.client, "fetch_imagery_catalog", fetch)
    feedback = SimpleNamespace(isCanceled=lambda: False)
    combined.plugin._run_read_task = lambda _name, work, done: done(work(feedback))
    streaming._records = None
    streaming._load_catalog()
    assert asked == [0, 1]
    assert streaming._records == (COVER, COVERED)
    # The newer image is drawn, not taken to be under its own second listing.
    assert COVER.capture_id not in streaming._index.hidden
    assert streaming._covered == {COVERED.capture_id}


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
    again._records = tuple(records)
    again._load_choices()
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
    listed.streaming._records = None
    listed.streaming._rebuild_index()
    assert "footprints" in dock.note


def test_ticking_a_covered_image_draws_it_and_is_saved_with_the_project(listed):
    streaming, project = listed.streaming, listed.project
    streaming.set_image_shown(COVERED.capture_id, True)
    _draw_tiles(streaming)
    assert COVERED.capture_id in listed.read
    assert COVERED.capture_id in _saved(project, "imagery_shown")
    assert [row.state for row in listed.plugin.dock.rows] == ["shown", "shown-covered"]
    # A tick says nothing on the message bar: the row says it.
    assert listed.messages == []
    again = _reopened(listed.plugin, (COVERED, COVER))
    assert COVERED.capture_id not in again._index.hidden
    # Unticked: the same choice as Hide selected images.
    streaming.set_image_shown(COVER.capture_id, False)
    assert COVER.capture_id in _saved(project, "imagery_hidden")
    assert COVER.capture_id in streaming._index.hidden
    assert listed.plugin.dock.rows[0].state == "off"


def test_a_tick_is_the_same_choice_as_show_or_hide_selected(listed):
    streaming = listed.streaming
    streaming.set_image_shown(COVERED.capture_id, True)
    by_tick = (set(streaming._shown), set(streaming._hidden))
    streaming.reset_choices()
    streaming.show_images([COVERED.capture_id])
    assert (set(streaming._shown), set(streaming._hidden)) == by_tick


#: Two pixel outlines: a small new image over part of a large old one.
SMALL = capture(3, NEW, (-30.0, 10.0, -29.9, 10.1))
LARGE = capture(4, OLD, (-30.05, 9.95, -29.85, 10.15))


@pytest.fixture
def stacked(listed):
    """The small new image over the large old one: dragging the old one up covers it."""
    listed.streaming._records = (SMALL, LARGE)
    listed.streaming._rebuild_index()
    listed.read.clear()
    return listed


def test_dragging_rows_sets_the_order_drawn_and_covered(stacked):
    streaming, project, dock = stacked.streaming, stacked.project, stacked.plugin.dock
    assert dock.ids() == [SMALL.capture_id, LARGE.capture_id]
    generation = streaming._generation
    streaming._tiles.put("a tile", b"PNG")

    streaming.set_order([LARGE.capture_id, SMALL.capture_id])

    # The tiles drawn before are dropped, and the layer asks for new ones.
    assert streaming._generation > generation and streaming._tiles.get("a tile") is None
    assert _saved(project, "imagery_order") == f"{LARGE.capture_id},{SMALL.capture_id}"
    # The large old image is now on top, and wholly covers the small new one: it starts
    # off and is not downloaded.
    assert dock.ids() == [LARGE.capture_id, SMALL.capture_id]
    assert [row.state for row in dock.rows] == ["shown", "covered"]
    assert "Covered by images above" in dock.rows[1].text
    _draw_tiles(streaming)
    assert set(stacked.read) == {LARGE.capture_id}
    # Turned on, the small one draws, under the large one.
    streaming.set_image_shown(SMALL.capture_id, True)
    plan = streaming._index.tile((-29.96, 10.04, -29.94, 10.06), "visual")
    assert [record.capture_id for record in plan.records] == [SMALL.capture_id, LARGE.capture_id]


def test_the_order_dragged_is_restored_with_the_project(stacked):
    stacked.streaming.set_order([LARGE.capture_id, SMALL.capture_id])
    again = _reopened(stacked.plugin, (SMALL, LARGE))
    assert [record.capture_id for record in again._drawn] == [LARGE.capture_id, SMALL.capture_id]
    assert SMALL.capture_id in again._covered


def test_new_images_take_their_default_places_around_the_order_dragged(stacked):
    streaming = stacked.streaming
    streaming.set_order([LARGE.capture_id, SMALL.capture_id])
    newest = capture(5, "2026-06-01T00:00:00+00:00", (-30.0, 10.0, -29.95, 10.05))
    oldest = capture(6, "2024-06-01T00:00:00+00:00", (-30.0, 10.0, -29.95, 10.05))
    streaming._records = (SMALL, LARGE, newest, oldest)
    streaming._rebuild_index()
    assert [record.capture_id for record in streaming._drawn] == [
        newest.capture_id,
        LARGE.capture_id,
        SMALL.capture_id,
        oldest.capture_id,
    ]


def test_dropping_rows_in_the_order_they_had_changes_nothing(stacked):
    streaming = stacked.streaming
    generation = streaming._generation
    stacked.plugin.dock.rows = []
    streaming.set_order([SMALL.capture_id, LARGE.capture_id])
    assert streaming._generation == generation
    assert _saved(stacked.project, "imagery_order") == ""
    # The rows are drawn again all the same, as they stand.
    assert stacked.plugin.dock.ids() == [SMALL.capture_id, LARGE.capture_id]


def test_reset_to_defaults_forgets_every_choice_and_the_order(stacked):
    streaming, project = stacked.streaming, stacked.project
    streaming.set_order([LARGE.capture_id, SMALL.capture_id])
    streaming.set_image_shown(SMALL.capture_id, True)
    streaming.hide_images([LARGE.capture_id])
    generation = streaming._generation

    streaming.reset_choices()

    assert streaming._generation > generation
    for key in ("imagery_order", "imagery_shown", "imagery_hidden"):
        assert _saved(project, key) == ""
    assert [record.capture_id for record in streaming._drawn] == [
        SMALL.capture_id,
        LARGE.capture_id,
    ]
    assert stacked.plugin.dock.note == "2 image(s) in view, top first."
    assert "forgot 2 choice(s) about images and the order you dragged" in stacked.messages[-1]
    # And after Show all images, Reset turns images wholly under newer ones off again.
    streaming._records = (COVERED, COVER)
    streaming.show_all()
    streaming.reset_choices()
    assert COVERED.capture_id in streaming._covered
    assert COVERED.capture_id in streaming._index.hidden


def test_a_new_project_starts_from_the_defaults(stacked):
    streaming = stacked.streaming
    streaming.set_order([LARGE.capture_id, SMALL.capture_id])
    streaming.hide_images([LARGE.capture_id])
    # File > New: QGIS clears the project. Nothing of the last one's choices is kept.
    streaming.on_project_cleared()
    assert (streaming._hidden, streaming._shown, streaming._order) == (set(), set(), [])
    assert [record.capture_id for record in streaming._drawn] == [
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
    monkeypatch.setattr(imagerystream, "footprints_layer", lambda project=None: layer)

    streaming.select_footprints([COVER.capture_id])
    assert layer.selected == [11]
    # The map's answer to that selection is not echoed back to the list.
    assert dock.selected is None

    # Footprints selected on the map select their rows.
    layer.selected = [10, 11]
    streaming._map_selection_changed(layer)
    assert dock.selected == [COVERED.capture_id, COVER.capture_id]
    # The footprints were read once, not per selection.
    assert layer.reads == 1
