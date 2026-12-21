"""Drawing a tile with GDAL: images hidden under a newer one are never opened.

Needs GDAL's Python bindings, which QGIS ships; skipped where they are missing (CI runs
without QGIS). The rasters are made in memory here, flat colours, never files: no imagery
is ever committed to this repository.
"""

from __future__ import annotations

import pytest

from qgis_label_client import imagerymosaic
from qgis_label_client.core import imagerysource as rules

gdal = pytest.importorskip("osgeo.gdal")
osr = pytest.importorskip("osgeo.osr")

TILE = (16, 30000, 30000)
RED, BLUE = (200, 30, 30), (30, 30, 200)


def _solid(name: str, colour, size: int = 64) -> str:
    """A flat-coloured raster in memory, a little larger than the tile."""
    minx, _miny, maxx, maxy = rules.tile_bounds_3857(*TILE)
    pad = (maxx - minx) / 4
    path = f"/vsimem/cover-test-{name}.tif"
    dataset = gdal.GetDriverByName("GTiff").Create(path, size, size, 3, gdal.GDT_Byte)
    width = (maxx - minx + 2 * pad) / size
    dataset.SetGeoTransform((minx - pad, width, 0.0, maxy + pad, 0.0, -width))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    dataset.SetProjection(srs.ExportToWkt())
    for band, value in enumerate(colour, start=1):
        dataset.GetRasterBand(band).Fill(value)
    dataset = None
    return path


def _cut_short(path: str) -> str:
    """A copy of a raster with its header whole and its pixels gone: it opens, and then
    every read of it fails, as when the server stops answering part-way."""
    handle = gdal.VSIFOpenL(path, "rb")
    try:
        head = bytes(gdal.VSIFReadL(1, 4096, handle))
    finally:
        gdal.VSIFCloseL(handle)
    cut = path.replace(".tif", "-cut.tif")
    gdal.FileFromMemBuffer(cut, head)
    return cut


def _centre(png: bytes) -> tuple[int, ...]:
    gdal.FileFromMemBuffer("/vsimem/cover-test-out.png", png)
    try:
        dataset = gdal.Open("/vsimem/cover-test-out.png")
        return tuple(
            dataset.GetRasterBand(band).ReadRaster(128, 128, 1, 1)[0] for band in (1, 2, 3)
        )
    finally:
        gdal.Unlink("/vsimem/cover-test-out.png")


@pytest.fixture
def opened(monkeypatch):
    seen: list[str] = []
    real = gdal.OpenEx

    def record(path, *args, **kwargs):
        seen.append(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(gdal, "OpenEx", record)
    return seen


def test_an_image_hidden_in_the_tile_is_not_opened(opened):
    under, over = _solid("under", RED), _solid("over", BLUE)
    bounds = rules.tile_bounds_3857(*TILE)
    png = imagerymosaic.render([under, over], bounds, cover=1, hidden={0})
    assert _centre(png) == BLUE
    assert opened == [over]
    # Without a cover, both are read, bottom first, and the newer is on top.
    opened.clear()
    assert _centre(imagerymosaic.render([under, over], bounds)) == BLUE
    assert opened == [under, over]


def test_when_the_cover_cannot_be_drawn_what_it_hid_is_drawn():
    under = _solid("under", RED)
    bounds = rules.tile_bounds_3857(*TILE)
    png = imagerymosaic.render(
        [under, "/vsimem/cover-test-missing.tif"], bounds, cover=1, hidden={0}
    )
    assert _centre(png) == RED


@pytest.mark.parametrize("exceptions", [False, True])
def test_when_the_cover_opens_but_cannot_be_read_what_it_hid_is_drawn(exceptions):
    """Whether GDAL raises on a failed read or, as by default, only answers 0.

    QGIS itself leaves GDAL's exceptions off; its Processing plugin turns them on for the
    whole session, so either may be in force when a tile is drawn.
    """
    under = _solid("under", RED)
    cut = _cut_short(_solid("large", BLUE, size=512))
    bounds = rules.tile_bounds_3857(*TILE)
    were_on = gdal.GetUseExceptions()
    (gdal.UseExceptions if exceptions else gdal.DontUseExceptions)()
    try:
        assert gdal.OpenEx(cut, gdal.OF_RASTER | gdal.OF_READONLY) is not None
        png = imagerymosaic.render([under, cut], bounds, cover=1, hidden={0})
    finally:
        (gdal.UseExceptions if were_on else gdal.DontUseExceptions)()
    assert _centre(png) == RED
