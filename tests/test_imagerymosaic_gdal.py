"""Drawing a tile with GDAL: images hidden under a newer one are never opened.

Needs GDAL's Python bindings, which QGIS ships; skipped where they are missing (CI runs
without QGIS). The rasters are made in memory here, flat colours, never files: no imagery
is ever committed to this repository.
"""

from __future__ import annotations

import pytest

from qgis_label_client import imagerymosaic
from qgis_label_client.core import imagerysource as rules
from qgis_label_client.core import imagetone

gdal = pytest.importorskip("osgeo.gdal")
osr = pytest.importorskip("osgeo.osr")

TILE = (16, 30000, 30000)
RED, BLUE = (200, 30, 30), (30, 30, 200)


def _solid(name: str, colour, size: int = 64, pad: float = 0.25, east: float = 0.0) -> str:
    """A flat-coloured raster in memory: larger than the tile by ``pad`` of its width on
    every side, or, with a negative ``pad``, stopping that far short of its edges. Moved
    ``east`` by so many widths of the tile."""
    minx, _miny, maxx, maxy = rules.tile_bounds_3857(*TILE)
    pad = (maxx - minx) * pad
    shift = (maxx - minx) * east
    minx, maxx = minx + shift, maxx + shift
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


def _pixel(png: bytes, x: int, y: int, bands=(1, 2, 3)) -> tuple[int, ...]:
    gdal.FileFromMemBuffer("/vsimem/cover-test-out.png", png)
    try:
        dataset = gdal.Open("/vsimem/cover-test-out.png")
        return tuple(dataset.GetRasterBand(band).ReadRaster(x, y, 1, 1)[0] for band in bands)
    finally:
        gdal.Unlink("/vsimem/cover-test-out.png")


def _centre(png: bytes) -> tuple[int, ...]:
    return _pixel(png, 128, 128)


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


def test_when_the_cover_leaves_part_of_the_tile_clear_what_it_hid_is_drawn(opened):
    """An outline can say an image fills a tile that its pixels stop short of: at zoom 12
    a pixel of the tile is 40 m, and the room left around a tile is a few metres."""
    under = _solid("under", RED)
    short = _solid("short", BLUE, pad=-0.1)
    bounds = rules.tile_bounds_3857(*TILE)
    png = imagerymosaic.render([under, short], bounds, cover=1, hidden={0})
    # The older image shows along the edge the newer one does not reach, and nowhere else.
    assert _pixel(png, 2, 128) == RED
    assert _pixel(png, 2, 128, bands=(4,)) == (255,)
    assert _centre(png) == BLUE
    assert opened == [short, under, short]
    # A cover that fills the tile is still the only image opened.
    opened.clear()
    imagerymosaic.render([under, _solid("over", BLUE)], bounds, cover=1, hidden={0})
    assert [path for path in opened if path == under] == []


def test_the_sources_that_could_not_be_drawn_are_named():
    under, over = _solid("under", RED), _solid("over", BLUE)
    missing = "/vsimem/cover-test-missing.tif"
    bounds = rules.tile_bounds_3857(*TILE)
    failed: list[int] = []
    assert imagerymosaic.render([under, over], bounds, cover=1, hidden={0}, failed=failed)
    assert failed == []
    # The image that hid the other does not open: named once, though it was tried twice.
    png = imagerymosaic.render([under, missing], bounds, cover=1, hidden={0}, failed=failed)
    assert _centre(png) == RED and failed == [1]
    # Any image that does not open is named, whether or not it hid anything.
    failed.clear()
    png = imagerymosaic.render([missing, over], bounds, failed=failed)
    assert _centre(png) == BLUE and failed == [0]
    failed.clear()
    assert imagerymosaic.render([missing], bounds, failed=failed) is None
    assert failed == [0]


def test_the_sources_that_were_read_are_named_too():
    under, over = _solid("under", RED), _solid("over", BLUE)
    missing = "/vsimem/cover-test-missing.tif"
    bounds = rules.tile_bounds_3857(*TILE)
    drawn: list[int] = []
    # The image hidden in the tile is never opened, so it is not said to have been read.
    assert imagerymosaic.render([under, over], bounds, cover=1, hidden={0}, drawn=drawn)
    assert drawn == [1]
    # The image hiding it does not open: the tile is drawn again from every source, and
    # each is named once.
    drawn.clear()
    failed: list[int] = []
    imagerymosaic.render([under, missing], bounds, cover=1, hidden={0}, failed=failed, drawn=drawn)
    assert (drawn, failed) == ([0], [1])
    drawn.clear()
    imagerymosaic.render([under, over], bounds, drawn=drawn)
    assert drawn == [0, 1]


@pytest.mark.parametrize("exceptions", [False, True])
def test_an_image_that_gave_the_tile_nothing_is_not_said_to_have_been_read(exceptions):
    """A tile inside an image's box and outside its pixels. GDAL opens the image, reads
    none of it and says all went well: no word on whether its pixels can be read."""
    over = _solid("over", BLUE)
    beside = _solid("beside", RED, east=3.0)
    bounds = rules.tile_bounds_3857(*TILE)
    drawn: list[int] = []
    failed: list[int] = []
    were_on = gdal.GetUseExceptions()
    (gdal.UseExceptions if exceptions else gdal.DontUseExceptions)()
    try:
        png = imagerymosaic.render([beside, over], bounds, failed=failed, drawn=drawn)
        assert _centre(png) == BLUE and (drawn, failed) == ([1], [])
        # By itself it draws nothing, and has not failed either.
        drawn.clear()
        assert imagerymosaic.render([beside], bounds, failed=failed, drawn=drawn) is None
    finally:
        (gdal.UseExceptions if were_on else gdal.DontUseExceptions)()
    assert (drawn, failed) == ([], [])


# --- each image in its own tone --------------------------------------------------------------

LIGHTER = imagetone.tone_of(None, imagetone.Adjustments(auto=False, brightness=0.4))
GREY = imagetone.tone_of(None, imagetone.Adjustments(auto=False, saturation=-1.0))


def test_each_image_is_drawn_in_its_own_tone():
    under, over = _solid("under", RED), _solid("over-half", BLUE, east=0.75)
    bounds = rules.tile_bounds_3857(*TILE)
    asked: list[int] = []

    def tone(index):
        asked.append(index)
        return (LIGHTER, GREY)[index]

    png = imagerymosaic.render([under, over], bounds, tone=tone)
    assert _pixel(png, 10, 128) == tuple(value + 51 for value in RED)
    grey = _pixel(png, 245, 128)
    assert len(set(grey)) == 1 and _pixel(png, 245, 128, bands=(4,)) == (255,)
    assert asked == [0, 1]
    # Under an image that fills the tile nothing shows, so nothing of it is worked out.
    asked.clear()
    full = _solid("over", BLUE)
    png = imagerymosaic.render([under, full], bounds, tone=lambda i: asked.append(i))
    assert asked == [1] and _centre(png) == BLUE


def test_an_image_laid_over_another_leaves_the_rest_of_it_as_it_was():
    """Each image is warped by itself and laid over the others on the same grid: not a
    pixel of either moves, and where the upper one ends the lower one shows whole."""
    under, over = _solid("under", RED), _solid("over-half", BLUE, east=0.75)
    bounds = rules.tile_bounds_3857(*TILE)
    png = imagerymosaic.render([under, over], bounds)
    row = [_pixel(png, x, 77, bands=(1, 2, 3, 4)) for x in range(256)]
    assert row[:120] == [(*RED, 255)] * 120 and row[-120:] == [(*BLUE, 255)] * 120
    assert {pixel[3] for pixel in row} == {255}


def test_what_was_read_is_drawn_again_without_opening_anything(opened):
    under, over = _solid("under", RED), _solid("over-half", BLUE, east=0.75)
    beside = _solid("beside", RED, east=3.0)
    missing = "/vsimem/cover-test-missing.tif"
    bounds = rules.tile_bounds_3857(*TILE)
    kept = rules.TileMemory()
    sources, keys = [under, beside, missing, over], ["under", "beside", "missing", "over"]
    failed: list[int] = []
    first = imagerymosaic.render(sources, bounds, kept=kept, keys=keys, failed=failed)
    assert opened == sources and failed == [2]
    opened.clear()
    drawn: list[int] = []
    again = imagerymosaic.render(
        sources, bounds, kept=kept, keys=keys, drawn=drawn, tone=lambda _i: LIGHTER
    )
    # But for the one that failed, which is not kept as anything.
    assert opened == [missing] and drawn == [0, 3]
    assert _pixel(again, 10, 128) == tuple(value + 51 for value in RED)
    # As read, not as it was last drawn.
    assert imagerymosaic.render(sources, bounds, kept=kept, keys=keys) == first


def test_the_small_copy_holds_the_whole_image_and_nothing_else():
    whole = imagerymosaic.whole(_solid("whole", BLUE, size=512, pad=4.0))
    size = rules.TILE_SIZE**2
    assert len(whole) == 4 * size
    assert whole[size * 3 :].count(255) > 0.98 * size
    assert whole[size // 2 + 128] == BLUE[0] and whole[size * 2 + size // 2 + 128] == BLUE[2]
    assert imagerymosaic.whole("/vsimem/cover-test-missing.tif") is None


@pytest.mark.parametrize("exceptions", [False, True])
def test_a_small_copy_that_cannot_be_read_is_none(exceptions):
    cut = _cut_short(_solid("large", BLUE, size=512))
    were_on = gdal.GetUseExceptions()
    (gdal.UseExceptions if exceptions else gdal.DontUseExceptions)()
    try:
        assert imagerymosaic.whole(cut) is None
        assert imagerymosaic.whole("/vsimem/cover-test-missing.tif") is None
    finally:
        (gdal.UseExceptions if were_on else gdal.DontUseExceptions)()
