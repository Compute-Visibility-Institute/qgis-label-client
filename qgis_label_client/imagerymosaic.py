"""Drawing one tile of the combined imagery layer with GDAL.

Each tile is a 256 x 256 Web Mercator PNG with transparency. The images under it are
warped into it one after another, bottom first, so the newest -- warped last -- ends up
on top, and transparent where no image has pixels, so the basemap shows through. Images
an image over them hides in the whole tile are not opened at all, unless that image
cannot be drawn or leaves any of the tile clear.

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
from collections.abc import Collection, Sequence

from .core.imagerysource import TILE_SIZE

_EMPTY: bytes | None = None
_EMPTY_LOCK = threading.Lock()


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
        gdal.GetDriverByName("PNG").CreateCopy(name, dataset)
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
    """
    gdal, _osr = _gdal()
    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        undrawn: list[int] = []
        read: list[int] = []
        body: bytes | object | None = _REDRAW
        if cover is not None and hidden and 0 <= cover < len(sources):
            body = _draw(sources, bounds, undrawn, read, skip=frozenset(hidden), cover=cover)
        if body is _REDRAW:
            undrawn.clear()
            read.clear()
            body = _draw(sources, bounds, undrawn, read)
        if failed is not None:
            failed.extend(undrawn)
        if drawn is not None:
            drawn.extend(read)
        return body  # type: ignore[return-value]
    finally:
        gdal.PopErrorHandler()


#: What :func:`_draw` returns when the sources it left out may show after all: the image
#: that hid them could not be drawn, or the tile came out with a clear pixel in it.
_REDRAW = object()


def _pixels(canvas) -> bytes | None:
    """The tile as drawn so far, to tell whether a source put anything into it."""
    try:
        data = canvas.ReadRaster()
    except RuntimeError:  # raised instead of None when GDAL's exceptions are on
        return None
    return bytes(data) if data is not None else None


def _draw(
    sources: Sequence[str],
    bounds: tuple[float, float, float, float],
    undrawn: list[int],
    read: list[int],
    *,
    skip: frozenset[int] = frozenset(),
    cover: int | None = None,
) -> bytes | object | None:
    gdal, _osr = _gdal()
    canvas = _canvas(bounds, TILE_SIZE)
    drew = False
    options = gdal.WarpOptions(
        dstAlpha=True,
        resampleAlg="bilinear",
        warpOptions=["SKIP_NOSOURCE=YES"],
    )
    for index, source in enumerate(sources):
        if index in skip:
            continue
        warped = False
        try:
            dataset = gdal.OpenEx(source, gdal.OF_RASTER | gdal.OF_READONLY)
        except RuntimeError:
            dataset = None
        before = None
        if dataset is not None:
            before = _pixels(canvas)
            try:
                # Into a dataset, Warp answers 1 or 0; a failed read is 0, not None,
                # unless GDAL's exceptions are on, when it raises instead.
                warped = bool(gdal.Warp(canvas, dataset, options=options))
            except RuntimeError:
                warped = False
            finally:
                dataset = None
        if not warped:
            undrawn.append(index)
            if index == cover:
                return _REDRAW
        elif before is not None and _pixels(canvas) != before:
            # Read, and seen to be. Where the tile is outside the source's pixels Warp
            # reads none and still answers 1: that is no word on whether they can be read.
            read.append(index)
        drew = drew or warped
    if not drew:
        return None
    alpha = canvas.GetRasterBand(4)
    minimum, maximum = alpha.ComputeRasterMinMax(False)
    if skip and minimum < 255:
        # The outline said the image over the others fills this tile, and its pixels do
        # not: they stop short of it, or it is clear inside. What is under may show.
        return _REDRAW
    if maximum <= 0:
        return None
    return _png(canvas)
