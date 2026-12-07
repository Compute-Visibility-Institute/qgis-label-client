"""Drawing one tile of the combined imagery layer with GDAL.

Each tile is a 256 x 256 Web Mercator PNG with transparency. The images under it are
warped into it one after another, bottom first, so the finest -- warped last -- ends up
on top, and transparent where no image has pixels, so the basemap shows through.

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
from collections.abc import Sequence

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


def render(sources: Sequence[str], bounds: tuple[float, float, float, float]) -> bytes | None:
    """The tile at ``bounds`` (EPSG:3857) drawn from ``sources``, bottom first.

    Returns ``None`` when no source drew anything there. A source that cannot be opened
    -- refused, gone, not signed in -- is skipped: one missing image must not blank its
    neighbours, and the access problem itself is reported by the stream that refused it.
    """
    gdal, _osr = _gdal()
    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        canvas = _canvas(bounds, TILE_SIZE)
        drew = False
        options = gdal.WarpOptions(
            dstAlpha=True,
            resampleAlg="bilinear",
            warpOptions=["SKIP_NOSOURCE=YES"],
        )
        for source in sources:
            try:
                dataset = gdal.OpenEx(source, gdal.OF_RASTER | gdal.OF_READONLY)
            except RuntimeError:
                dataset = None
            if dataset is None:
                continue
            try:
                if gdal.Warp(canvas, dataset, options=options) is not None:
                    drew = True
            except RuntimeError:
                continue
            finally:
                dataset = None
        if not drew:
            return None
        alpha = canvas.GetRasterBand(4)
        _minimum, maximum = alpha.ComputeRasterMinMax(False)
        if maximum <= 0:
            return None
        return _png(canvas)
    finally:
        gdal.PopErrorHandler()
