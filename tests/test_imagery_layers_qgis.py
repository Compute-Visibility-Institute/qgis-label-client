"""The imagery layers in a real QGIS: one footprints layer for both catalogues, and a
project saved by version 0.6.0 brought over.

What the stubs cannot tell: whether the expression that colours a footprint parses and
gives each catalogue its colour, whether QGIS accepts the layer and its columns, and
whether a project really loses the layers and entries the plugin takes from it. Run
inside the QGIS Python environment (see the README's Testing section); skipped elsewhere.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import qgis.core
from cover_helpers import NEW, OLD, boxes_cover, capture
from qgis_stubs import StubMeta

pytestmark = pytest.mark.skipif(
    isinstance(qgis.core.QgsGeometry, StubMeta), reason="needs a real Qt and QGIS"
)

BOUGHT = capture(1, OLD, (-30.0, 10.0, -29.9, 10.1))
SQUARE = capture(
    2, NEW, (-30.0, 10.0, -29.9, 10.1), gsd=3.0, assets=("visual",), source="planetscope"
)
SCOPE = "cvi-label-client"


@pytest.fixture
def imagery(qgis_app):
    from qgis.core import QgsProject

    from qgis_label_client import imagerystream

    messages: list[str] = []
    plugin = SimpleNamespace(
        _message=lambda text, *args, **kwargs: messages.append(text),
        _fail=messages.append,
        dock=None,
    )
    project = QgsProject.instance()
    project.clear()
    streaming = imagerystream.ImageryStreaming(plugin)
    streaming._cover_factory = lambda: boxes_cover
    streaming.stack._records = (BOUGHT, SQUARE)
    streaming.stack._rebuild_index()
    yield SimpleNamespace(
        streaming=streaming, stack=streaming.stack, project=project, messages=messages
    )
    streaming.closed = True
    project.clear()


def _stroke(layer) -> str:
    from qgis.core import QgsSymbolLayer

    symbol_layer = layer.renderer().symbol().symbolLayer(0)
    return (
        symbol_layer.dataDefinedProperties()
        .property(QgsSymbolLayer.Property.StrokeColor)
        .expressionString()
    )


def _context(layer, feature):
    from qgis.core import QgsExpressionContext

    context = QgsExpressionContext()
    context.setFields(layer.fields())
    context.setFeature(feature)
    return context


def test_one_footprints_layer_colours_each_catalogue_and_greys_what_is_not_drawn(imagery):
    from qgis.core import QgsExpression

    from qgis_label_client import imagerystream
    from qgis_label_client.core import imagerysource as rules

    stack = imagery.stack
    stack.set_image_shown(SQUARE.capture_id, True)
    layer = stack._fill_footprints(stack._records)
    assert layer.isValid() and layer.name() == "Imagery footprints"
    assert imagerystream.footprints_layer(imagery.project) is layer
    assert [field.name() for field in layer.fields()][-2:] == ["shown", "source"]
    expression = QgsExpression(_stroke(layer))
    assert not expression.hasParserError(), expression.parserErrorString()
    features = {feature["capture_id"]: feature for feature in layer.getFeatures()}
    assert features[BOUGHT.capture_id]["source"] == "purchased"
    assert features[SQUARE.capture_id]["source"] == "planetscope"

    def colour(capture_id: str) -> str:
        return QgsExpression(_stroke(layer)).evaluate(_context(layer, features[capture_id]))

    assert colour(BOUGHT.capture_id) == rules.PURCHASED.colour
    assert colour(SQUARE.capture_id) == rules.PLANETSCOPE.colour
    # The map tip says which kind an outline is, for one drawn grey as much as any.
    tip = {
        cid: QgsExpression.replaceExpressionText(layer.mapTipTemplate(), _context(layer, found))
        for cid, found in features.items()
    }
    assert "PlanetScope image" in tip[SQUARE.capture_id]
    assert "PlanetScope" not in tip[BOUGHT.capture_id]
    # Unticked, the square is off by itself again, and its outline grey.
    stack.set_image_shown(SQUARE.capture_id, False)
    features = {feature["capture_id"]: feature for feature in layer.getFeatures()}
    assert features[SQUARE.capture_id]["shown"] == 0
    assert colour(SQUARE.capture_id) == "150,150,150,255"
    assert colour(BOUGHT.capture_id) == rules.PURCHASED.colour


def test_a_footprints_layer_without_the_source_column_is_replaced(imagery):
    from qgis.core import QgsVectorLayer

    from qgis_label_client import imagerystream
    from qgis_label_client.core import imagerysource as rules

    fields = "&".join(f"field={name}:{kind}" for name, kind in imagerystream._FOOTPRINT_FIELDS[:-1])
    old = QgsVectorLayer(f"MultiPolygon?crs=EPSG:4326&{fields}", "Imagery footprints", "memory")
    old.setCustomProperty(rules.FOOTPRINTS_PROPERTY, True)
    # Where somebody left it: in a group of their own, under another layer, unticked.
    above = QgsVectorLayer("Point?crs=EPSG:4326", "Somebody's own layer", "memory")
    root = imagery.project.layerTreeRoot()
    group = root.addGroup("Somebody's group")
    for made in (above, old):
        imagery.project.addMapLayer(made, False)
        group.addLayer(made)
    root.findLayer(old.id()).setItemVisibilityChecked(False)
    old_id = old.id()
    layer = imagery.stack._fill_footprints(imagery.stack._records)
    assert imagery.project.mapLayer(old_id) is None
    assert layer.id() != old_id and layer.fields().indexOf("source") >= 0
    assert layer.featureCount() == 2
    assert imagerystream.footprints_layer(imagery.project) is layer
    # The new one is where the old one was, and unticked as it was.
    assert [node.layerId() for node in group.children()] == [above.id(), layer.id()]
    assert root.findLayer(layer.id()).itemVisibilityChecked() is False
    assert [found.name() for found in root.findGroups()] == ["Somebody's group"]
    # Filled again, it is the same layer in the same place.
    assert imagery.stack._fill_footprints(imagery.stack._records) is layer
    assert [node.layerId() for node in group.children()] == [above.id(), layer.id()]


def test_a_project_of_version_0_6_0_loses_its_planetscope_layers_and_entries(imagery):
    from qgis.core import QgsRasterLayer, QgsVectorLayer
    from qgis.PyQt.QtCore import QCoreApplication

    from qgis_label_client import imagerystream
    from qgis_label_client.core import imagerysource as rules

    project, stack = imagery.project, imagery.stack
    mosaic = QgsRasterLayer(
        "type=xyz&url=http://127.0.0.1:9/tok/cvi-imagery/mosaic-planetscope/visual/g1/"
        "%7Bz%7D/%7Bx%7D/%7By%7D.png&zmin=10&zmax=20",
        "CVI PlanetScope · Visual",
        "wms",
    )
    mosaic.setCustomProperty("cvi/planetscope_mosaic", "visual")
    outlines = QgsVectorLayer("MultiPolygon?crs=EPSG:4326", "PlanetScope footprints", "memory")
    outlines.setCustomProperty("cvi/planetscope_footprints", True)
    kept = QgsVectorLayer("Point?crs=EPSG:4326", "Somebody's own layer", "memory")
    for layer in (mosaic, outlines, kept):
        project.addMapLayer(layer)
    kept_id = kept.id()
    project.writeEntry(SCOPE, "planetscope_shown", SQUARE.capture_id)
    project.writeEntry(SCOPE, "planetscope_hidden", "")
    project.writeEntry(SCOPE, "planetscope_order", "")
    assert {layer.name() for layer in imagerystream.legacy_layers(project)} == {
        "CVI PlanetScope · Visual",
        "PlanetScope footprints",
    }
    imagery.streaming.on_project_read()
    # Nothing ticked in the old layer is brought over: every PlanetScope image starts
    # off in the one layer, and the project is written nothing in its place.
    assert stack._shown == set() and stack._waiting == {SQUARE.capture_id}
    assert project.readEntry(SCOPE, rules.SHOWN_KEY, "") == ("", False)
    for key in rules.LEGACY_CHOICE_KEYS:
        assert project.readEntry(SCOPE, key, "") == ("", False)
    # The layers go on the next turn of the event loop.
    assert len(imagerystream.legacy_layers(project)) == 2 and imagery.messages == []
    QCoreApplication.processEvents()
    assert imagerystream.legacy_layers(project) == []
    assert list(project.mapLayers()) == [kept_id]
    (said,) = imagery.messages
    assert "CVI PlanetScope · Visual; PlanetScope footprints" in said


class _Files:
    """In place of the stream service: one small made-up image for each capture, counting
    what is read of it. Nothing is signed, fetched or kept on disk."""

    def __init__(self, images: dict[str, bytes]) -> None:
        self.images = images
        self.reads: list[str] = []

    def check_open(self) -> None:
        return

    def warm(self, ref) -> None:
        return

    def size(self, ref) -> int:
        return len(self.images[ref.capture_id])

    def read(self, ref, first: int, last: int) -> bytes:
        self.reads.append(ref.capture_id)
        return self.images[ref.capture_id][first : last + 1]


def _flat_image(colour, box) -> bytes:
    """A flat-coloured GeoTIFF over ``box`` (degrees), as bytes. Made here, never a file."""
    from osgeo import gdal, osr

    from qgis_label_client.core import imagerysource as rules

    x0, y1, _x, _y = rules.tile_bounds_3857(20, *rules.tile_at(box[0], box[1], 20))
    x1, _y, _x, y0 = rules.tile_bounds_3857(20, *rules.tile_at(box[2], box[3], 20))
    path, size = "/vsimem/imagery-layers-flat.tif", 512
    dataset = gdal.GetDriverByName("GTiff").Create(
        path, size, size, 3, gdal.GDT_Byte, options=["TILED=YES"]
    )
    dataset.SetGeoTransform((x0, (x1 - x0) / size, 0.0, y0, 0.0, (y1 - y0) / size))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    dataset.SetProjection(srs.ExportToWkt())
    for band, value in enumerate(colour, start=1):
        dataset.GetRasterBand(band).Fill(value)
    dataset = None
    handle = gdal.VSIFOpenL(path, "rb")
    try:
        return bytes(gdal.VSIFReadL(1, gdal.VSIStatL(path).size, handle))
    finally:
        gdal.VSIFCloseL(handle)
        gdal.Unlink(path)


def _on_the_map(layer, box) -> tuple[int, ...]:
    """The colour in the middle of a small map of ``box`` with only this layer on it."""
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsMapRendererSequentialJob,
        QgsMapSettings,
        QgsProject,
        QgsRectangle,
    )
    from qgis.PyQt.QtCore import QSize
    from qgis.PyQt.QtGui import QColor

    mercator = QgsCoordinateReferenceSystem("EPSG:3857")
    degrees = QgsCoordinateReferenceSystem("EPSG:4326")
    middle = QgsRectangle(*box).scaled(0.2)
    settings = QgsMapSettings()
    settings.setLayers([layer])
    settings.setDestinationCrs(mercator)
    settings.setOutputSize(QSize(64, 64))
    settings.setBackgroundColor(QColor(255, 255, 255))
    settings.setExtent(
        QgsCoordinateTransform(degrees, mercator, QgsProject.instance()).transform(middle)
    )
    job = QgsMapRendererSequentialJob(settings)
    job.start()
    job.waitForFinished()
    return job.renderedImage().pixelColor(32, 32).getRgb()[:3]


def test_adjustments_and_opacity_change_the_map_without_reading_the_image_again(imagery):
    """The whole way: a slider, the tiles the local server draws, the map QGIS draws."""
    from qgis_label_client.core.imageryproxy import ImageryProxy
    from qgis_label_client.core.imagetone import AS_DELIVERED, DEFAULT_ADJUSTMENTS, Adjustments

    streaming, stack = imagery.streaming, imagery.stack
    box = BOUGHT.bounds
    files = _Files({BOUGHT.capture_id: _flat_image((40, 60, 80), box)})
    proxy = ImageryProxy(files, tiles=streaming._render_tile)
    streaming._service, streaming._proxy = files, proxy
    shown: list = []
    # Neither the settings nor the disk cache of whoever runs this.
    streaming.plugin.settings = SimpleNamespace(set=lambda _key, _value: None)
    streaming._cache_store = SimpleNamespace()
    streaming.plugin.dock = SimpleNamespace(
        set_imagery_opacity=shown.append, set_imagery_rows=lambda *_args: None
    )
    streaming.plugin.dock.select_imagery_rows = lambda _ids: None
    imagery.project.layersAdded.connect(stack._watch_opacity)
    try:
        stack._add_mosaic_layer("visual")
        (layer,) = stack.mosaic_layers()
        assert shown[-1] == 1.0
        auto = _on_the_map(layer, box)
        assert auto != (40, 60, 80) and min(auto) > 40
        reads = len(files.reads)
        assert reads > 0
        stack.set_adjustments(AS_DELIVERED)
        assert _on_the_map(layer, box) == (40, 60, 80)
        stack.set_adjustments(Adjustments(auto=False, brightness=0.4))
        assert _on_the_map(layer, box) == (91, 111, 131)
        stack.set_adjustments(DEFAULT_ADJUSTMENTS)
        assert _on_the_map(layer, box) == auto
        stack.hold_original(True)
        assert _on_the_map(layer, box) == (40, 60, 80)
        assert len(files.reads) == reads
        # Half of it, over a white map; saved with the project, and kept when the layer is
        # drawn from new tiles.
        imagery.project.setDirty(False)
        stack.set_opacity(0.5)
        assert imagery.project.isDirty() and shown[-1] == 0.5
        for drawn, value in zip(_on_the_map(layer, box), (40, 60, 80), strict=True):
            assert abs(drawn - (255 + value) / 2) <= 2
        stack.hold_original(False)
        assert layer.opacity() == 0.5
        # As the Layer Styling panel sets it: on the renderer.
        layer.renderer().setOpacity(0.25)
        layer.emitStyleChanged()
        assert shown[-1] == 0.25
        stack._unwatch_opacity()
    finally:
        imagery.project.layersAdded.disconnect(stack._watch_opacity)
        proxy.close()


def _combined_layer(name: str = "CVI imagery · Visual"):
    """A combined layer as a project holds it; nothing is listening where it points."""
    from qgis.core import QgsRasterLayer

    from qgis_label_client.core import imagerysource as rules

    layer = QgsRasterLayer(
        "type=xyz&url=http://127.0.0.1:9/tok/cvi-imagery/mosaic/visual/g1/"
        "%7Bz%7D/%7Bx%7D/%7By%7D.png&zmin=10&zmax=20",
        name,
        "wms",
    )
    layer.setCustomProperty(rules.MOSAIC_PROPERTY, "visual")
    return layer


def test_the_opacity_slider_follows_the_layer_of_a_project_opened_again(imagery, tmp_path):
    """QGIS brings the same layer ids back, on new layers."""
    project, stack = imagery.project, imagery.stack
    shown: list = []
    imagery.streaming.plugin.dock = SimpleNamespace(set_imagery_opacity=shown.append)
    project.layersAdded.connect(stack._watch_opacity)
    project.layersRemoved.connect(imagery.streaming._layers_removed)
    try:
        project.addMapLayer(_combined_layer())
        (layer,) = stack.mosaic_layers()
        layer_id = layer.id()
        layer.setOpacity(0.8)
        assert shown[-1] == 0.8
        path = str(tmp_path / "again.qgs")
        assert project.write(path)
        for opacity in (0.6, 0.3):
            assert project.read(path)
            (layer,) = stack.mosaic_layers()
            assert layer.id() == layer_id and shown[-1] == 0.8
            layer.setOpacity(opacity)
            assert shown[-1] == opacity
        stack._unwatch_opacity()
    finally:
        project.layersAdded.disconnect(stack._watch_opacity)
        project.layersRemoved.disconnect(imagery.streaming._layers_removed)


def test_an_imagery_layer_faded_to_nothing_dates_no_label(imagery, monkeypatch):
    from datetime import datetime, timezone

    from qgis.core import QgsRasterLayer

    from qgis_label_client import validtime
    from qgis_label_client.core.validtime import CaptureRef

    taken = datetime(2026, 4, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(
        validtime,
        "_mosaic_resolver",
        lambda layer: CaptureRef(
            layer_id=layer.id(), layer_name=layer.name(), captured_at=taken, capture_id="image"
        ),
    )
    layer = _combined_layer()
    imagery.project.addMapLayer(layer)
    # One that cannot be opened has an opacity too, and is no reason to fail.
    imagery.project.addMapLayer(QgsRasterLayer("/nowhere.tif", "Broken"))
    assert validtime.current_stack().top_dated().captured_at == taken
    imagery.stack.set_opacity(0.0)
    assert validtime.current_stack().top_dated() is None
    imagery.stack.set_opacity(0.05)
    assert validtime.current_stack().top_dated().captured_at == taken


def test_a_map_is_drawn_while_the_read_for_auto_hangs_and_again_once_it_is_through(
    imagery, monkeypatch
):
    """The whole way: the tiles do not wait for it, and the signal from the thread that
    reads has the layer drawn again."""
    import threading
    import time

    from qgis.PyQt.QtCore import QCoreApplication

    from qgis_label_client import imagerystream
    from qgis_label_client.core.imageryproxy import ImageryProxy

    streaming, stack = imagery.streaming, imagery.stack
    box = BOUGHT.bounds
    files = _Files({BOUGHT.capture_id: _flat_image((40, 60, 80), box)})
    proxy = ImageryProxy(files, tiles=streaming._render_tile)
    streaming._service, streaming._proxy = files, proxy
    streaming._cache_store = SimpleNamespace()
    streaming._relay = imagerystream._Relay(
        lambda *_args: None, unbalanced=stack._on_unbalanced, balanced=stack._on_balanced
    )
    go_on = threading.Event()
    whole = imagerystream.imagerymosaic.whole

    def hangs(source):
        assert go_on.wait(30)
        return whole(source)

    monkeypatch.setattr(imagerystream.imagerymosaic, "whole", hangs)
    monkeypatch.setattr(imagerystream, "_BALANCE_WAIT_S", 0.2)
    try:
        stack._add_mosaic_layer("visual")
        (layer,) = stack.mosaic_layers()
        assert _on_the_map(layer, box) == (40, 60, 80)
        generation = stack._generation
        go_on.set()
        ends = time.monotonic() + 10
        while stack._generation == generation:
            assert time.monotonic() < ends, "the layer was not drawn again"
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert min(_on_the_map(layer, box)) > 40
    finally:
        go_on.set()
        proxy.close()
