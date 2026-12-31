"""Drawing one tile of the combined imagery layer with GDAL.

Each tile is a 256 x 256 Web Mercator PNG with transparency. The images under it are
warped one after another, bottom first, each into a picture of its own; that is drawn in
its image's tone (:mod:`.core.imagetone`) and laid over what is there, so the newest ends
up on top, and the tile is transparent where no image has pixels, so the basemap shows
through. Images an image over them hides in the whole tile are not opened at all, unless
that image cannot be drawn or leaves any of the tile clear.

The pictures can be kept as read, without a tone, so that a tile whose tone alone changed
is drawn again without GDAL reading anything.

WHAT GDAL READS

Every source is a streamed image on the local proxy (``/vsicurl/http://127.0.0.1...``), so
every byte comes through the same chunk cache, signed URLs and access checks as a
single-image layer. GDAL's warper picks the pyramid level matching the tile's resolution
by itself, so a tile at zoom 12 reads a coarse overview and one at zoom 18 reads full
detail, for that tile's footprint only.

Runs on the proxy's server threads. GDAL is thread-safe for separate datasets, and every
dataset here is opened, used and closed on one thread.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable, Collection, Hashable, Sequence

from .core.imagerysource import TILE_SIZE, TileMemory
from .core.imagetone import Tone, apply_tone

_EMPTY: bytes | None = None
_EMPTY_LOCK = threading.Lock()

#: The alpha of a picture that fills the tile, and of one that leaves all of it clear.
_OPAQUE = b"\xff" * (TILE_SIZE * TILE_SIZE)
_CLEAR = bytes(TILE_SIZE * TILE_SIZE)


def _gdal():
    from osgeo import gdal, osr

    return gdal, osr


def _canvas(bounds: tuple[float, float, float, float], size: int):
    gdal, osr = _gdal()
    minx, miny, maxx, maxy = bounds
    dataset = gdal.GetDriverByName("MEM").Create("", size, size, 4, gdal.GDT_Byte)
    dataset.SetGeoTransform((minx, (maxx - minx) / size, 0.0, maxy, 0.0, -(maxy - miny) / size))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    dataset.SetProjection(srs.ExportToWkt())
    interpretations = (
        gdal.GCI_RedBand,
        gdal.GCI_GreenBand,
        gdal.GCI_BlueBand,
        gdal.GCI_AlphaBand,
    )
    for index, interpretation in enumerate(interpretations, start=1):
        dataset.GetRasterBand(index).SetColorInterpretation(interpretation)
    return dataset


def _png(dataset) -> bytes:
    gdal, _osr = _gdal()
    name = f"/vsimem/cvi-imagery-tile-{uuid.uuid4().hex}.png"
    try:
        # Lightly compressed: a tile goes no further than this computer, and encoding it is
        # most of the work of drawing one again for a slider.
        gdal.GetDriverByName("PNG").CreateCopy(name, dataset, options=["ZLEVEL=1"])
        handle = gdal.VSIFOpenL(name, "rb")
        if handle is None:
            raise RuntimeError("the PNG encoder wrote nothing")
        try:
            gdal.VSIFSeekL(handle, 0, 2)
            size = gdal.VSIFTellL(handle)
            gdal.VSIFSeekL(handle, 0, 0)
            return bytes(gdal.VSIFReadL(1, size, handle))
        finally:
            gdal.VSIFCloseL(handle)
    finally:
        gdal.Unlink(name)


def empty_tile() -> bytes:
    """A fully transparent tile, encoded once."""
    global _EMPTY
    with _EMPTY_LOCK:
        if _EMPTY is None:
            _EMPTY = _png(_canvas((0.0, 0.0, 1.0, 1.0), TILE_SIZE))
        return _EMPTY


def render(
    sources: Sequence[str],
    bounds: tuple[float, float, float, float],
    *,
    cover: int | None = None,
    hidden: Collection[int] = (),
    failed: list[int] | None = None,
    drawn: list[int] | None = None,
    tone: Callable[[int], Tone | None] | None = None,
    kept: TileMemory | None = None,
    keys: Sequence[Hashable] = (),
) -> bytes | None:
    """The tile at ``bounds`` (EPSG:3857) drawn from ``sources``, bottom first.

    ``sources[cover]`` hides the sources at the indices in ``hidden`` everywhere in this
    tile, so those are never opened -- unless ``sources[cover]`` itself cannot be drawn,
    because it does not open or a read of it fails, or what is drawn without them leaves
    any pixel of the tile less than opaque; then the tile is drawn again from every
    source, as if nothing hid them.

    Returns ``None`` when no source drew anything there. A source that cannot be opened
    -- refused, gone, not signed in -- is skipped: one missing image must not blank its
    neighbours, and the access problem itself is reported by the stream that refused it.
    ``failed``, when given, is filled with the indices of the sources that could not be
    drawn, so the caller can stop counting on them to hide anything; ``drawn``, when
    given, with those whose pixels went into the tile. A source that opened and gave the
    tile nothing is in neither: the tile lies in its box and outside its pixels, and
    says nothing of whether they can be read.

    ``tone`` gives the tone to draw the source at an index with, or ``None`` for as it was
    delivered; it is asked only for a source with pixels in the tile. ``kept``, when given,
    holds what was read of each source here, under its key in ``keys``: found there, a
    source is not opened, and one that is read is put there. One that failed is not.
    """
    gdal, _osr = _gdal()

    def read(index: int) -> bytes | None:
        found = kept.get(keys[index]) if kept is not None else None
        if found is None:
            found = _picture(sources[index], bounds)
            if kept is not None and found is not None:
                kept.put(keys[index], found)
        return found

    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        undrawn: list[int] = []
        used: list[int] = []
        body: bytes | object | None = _REDRAW
        everything = range(len(sources))
        if cover is not None and hidden and 0 <= cover < len(sources):
            seen = [index for index in everything if index not in hidden]
            body = _draw(seen, bounds, read, tone, undrawn, used, cover=cover)
        if body is _REDRAW:
            undrawn.clear()
            used.clear()
            body = _draw(everything, bounds, read, tone, undrawn, used)
        if failed is not None:
            failed.extend(undrawn)
        if drawn is not None:
            drawn.extend(used)
        return body  # type: ignore[return-value]
    finally:
        gdal.PopErrorHandler()


def whole(source: str) -> bytes | None:
    """The whole of an image, small and out of proportion, as planes ``TILE_SIZE`` pixels a
    side: enough to judge its brightness by. ``None`` when it cannot be read.

    GDAL takes it from one of the image's smallest pyramid levels, so little is fetched.
    """
    gdal, osr = _gdal()
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        dataset = gdal.OpenEx(source, gdal.OF_RASTER | gdal.OF_READONLY)
        if dataset is None:
            return None
        # Nothing is warped here: this only works out where the image lies.
        outline = gdal.AutoCreateWarpedVRT(dataset, None, srs.ExportToWkt())
        if outline is None:
            return None
        west, across, _, north, _, down = outline.GetGeoTransform()
        east, south = west + across * outline.RasterXSize, north + down * outline.RasterYSize
        outline = dataset = None
        return _picture(source, (west, south, east, north))
    except RuntimeError:  # raised instead of None when GDAL's exceptions are on
        return None
    finally:
        gdal.PopErrorHandler()


#: What :func:`_draw` returns when the sources it left out may show after all: the image
#: that hid them could not be drawn, or the tile came out with a clear pixel in it.
_REDRAW = object()


def _alpha(planes: bytes) -> bytes:
    return planes[3 * TILE_SIZE * TILE_SIZE :]


def _picture(source: str, bounds: tuple[float, float, float, float]) -> bytes | None:
    """One image by itself at ``bounds``, as delivered: its planes (:mod:`.core.imagetone`).
    Empty when it has no pixels there, ``None`` when it cannot be opened or read."""
    gdal, _osr = _gdal()
    options = gdal.WarpOptions(
        dstAlpha=True,
        resampleAlg="bilinear",
        warpOptions=["SKIP_NOSOURCE=YES"],
    )
    try:
        dataset = gdal.OpenEx(source, gdal.OF_RASTER | gdal.OF_READONLY)
        if dataset is None:
            return None
        canvas = _canvas(bounds, TILE_SIZE)
        # Into a dataset, Warp answers 1 or 0; a failed read is 0, not None, unless GDAL's
        # exceptions are on, when it raises instead. Where the bounds are outside the
        # source's pixels it reads none and still answers 1.
        if not gdal.Warp(canvas, dataset, options=options):
            return None
        planes = canvas.ReadRaster()
    except RuntimeError:
        return None
    if planes is None:
        return None
    planes = bytes(planes)
    return planes if _alpha(planes) != _CLEAR else b""


def _dataset(planes: bytes, bounds: tuple[float, float, float, float]):
    canvas = _canvas(bounds, TILE_SIZE)
    canvas.WriteRaster(0, 0, TILE_SIZE, TILE_SIZE, planes)
    return canvas


def _over(below: bytes, above: bytes, bounds: tuple[float, float, float, float]) -> bytes:
    """One picture of the tile laid over another, by GDAL: the same grid, pixel for pixel,
    blended where the one above is neither clear nor opaque."""
    gdal, _osr = _gdal()
    canvas = _dataset(below, bounds)
    options = gdal.WarpOptions(dstAlpha=True, resampleAlg="near")
    gdal.Warp(canvas, _dataset(above, bounds), options=options)
    return bytes(canvas.ReadRaster())


def _draw(
    indices: Collection[int],
    bounds: tuple[float, float, float, float],
    read: Callable[[int], bytes | None],
    tone: Callable[[int], Tone | None] | None,
    undrawn: list[int],
    used: list[int],
    *,
    cover: int | None = None,
) -> bytes | object | None:
    """The tile from the sources at ``indices``. With ``cover``, others were left out."""
    pictures: list[tuple[int, bytes]] = []
    for index in indices:
        picture = read(index)
        if picture is None:
            undrawn.append(index)
            if index == cover:
                return _REDRAW
        elif picture:
            used.append(index)
            if _alpha(picture) == _OPAQUE:
                # Nothing under it shows, so none of that needs a tone, or laying out.
                pictures.clear()
            pictures.append((index, picture))
    tile: bytes | None = None
    for index, picture in pictures:
        toned = tone(index) if tone is not None else None
        if toned is not None:
            picture = apply_tone(picture, toned)
        tile = picture if tile is None else _over(tile, picture, bounds)
    if cover is not None and (tile is None or _alpha(tile) != _OPAQUE):
        # The outline said the image over the others fills this tile, and its pixels do
        # not: they stop short of it, or it is clear inside. What is under may show.
        return _REDRAW
    return _png(_dataset(tile, bounds)) if tile is not None else None
