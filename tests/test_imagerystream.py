"""The QGIS side of streamed imagery: asking the API for grants, and reading project files.

Runs against the QGIS stubs. The API is replaced by a function; nothing touches a network.
"""

from __future__ import annotations

import zipfile
from types import SimpleNamespace

import pytest
from cover_helpers import NEW, OLD, boxes_cover, capture, feature, tile_at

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
    assert "Reset image choices" in combined.messages[-1]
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
