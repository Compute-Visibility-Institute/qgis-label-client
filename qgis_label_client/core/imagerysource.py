"""Pure rules for streamed imagery layers: their sources, the catalog, footprints, zoom.

LAYER SOURCES

A single-image layer reads ``/vsicurl/http://127.0.0.1:<port>/<token>/cvi-imagery/
<capture>/<asset>.tif``; the combined imagery layer is an XYZ layer reading
``.../cvi-imagery/mosaic/<asset>/g<generation>/{z}/{x}/{y}.png``. The port and the token
belong to one QGIS session, so a project file stores the portable form
(:func:`portable`), with neither, and :func:`rebase` puts the live ones back when the
project is read. The token is never written into a ``.qgz``.

THE COMBINED LAYER

:class:`MosaicIndex` decides what each tile shows: every shown capture whose footprint
meets the tile, finer ground resolution on top, newer acquisition breaking ties -- the
order the web viewer uses -- and which capture is under a point, for a label's date.

The source names the capture and the asset -- never a bucket, an object path or a signed
URL. Which object that means, and whether this person may read it, is decided by the API
every session.
"""

from __future__ import annotations

import math
import re
import threading
import xml.etree.ElementTree as ElementTree
from collections import OrderedDict
from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any
from uuid import UUID

from .streaming import AssetRef

#: The path segment that marks a streamed-imagery URL.
ROUTE = "cvi-imagery"

#: Layer custom property marking the combined imagery layer; its value is the rendering.
MOSAIC_PROPERTY = "cvi/imagery_mosaic"

#: What :func:`portable` writes in place of the live port and token.
PORTABLE_PORT = 0
PORTABLE_TOKEN = "cvi-session"

_HOST = "127.0.0.1"
_ASSET = r"[A-Za-z0-9_-]{1,64}"
_TOKEN = r"[A-Za-z0-9_-]{1,128}"
_UUID = r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
#: Any URL on the local proxy, up to and including the route: what rebase() rewrites.
_PREFIX = re.compile(rf"http://127\.0\.0\.1:\d{{1,5}}/{_TOKEN}/{ROUTE}/")
_SOURCE = re.compile(
    rf"http://127\.0\.0\.1:(?P<port>\d{{1,5}})/(?P<token>{_TOKEN})/{ROUTE}/"
    rf"(?P<capture>{_UUID})/(?P<asset>{_ASSET})\.tif(?![A-Za-z0-9_.-])"
)
#: Query parameters that make a URL a credential: GCS V4 and V2 signatures.
_SIGNED = re.compile(
    r"((?:X-Goog-[A-Za-z-]+|Signature|GoogleAccessId|Expires)=)[^&\s\"'<>]*", re.IGNORECASE
)
_PATH = re.compile(rf"^/(?P<token>{_TOKEN})/{ROUTE}/(?P<capture>{_UUID})/(?P<asset>{_ASSET})\.tif$")

#: Asset keys never streamed: the archival vendor delivery needs a separate grant and is
#: not a COG, and thumbnails are small JPEG or PNG previews.
NOT_STREAMED = frozenset({"raw", "vendor", "original", "thumbnail"})

#: Labels for the derivatives the ingest pipeline produces. An asset missing here still
#: streams under its own key: the pipeline decides what exists, not the plugin.
ASSET_LABELS = {
    "visual": "Visual (RGB)",
    "analysis": "Analysis (4-band)",
    "nir": "NIR false colour",
}
DEFAULT_ASSET = "visual"

#: Most images one "stream what is in view" request adds. Choosing more is a selection's
#: job: each image is a layer, and a dozen overlapping layers help nobody label.
STREAM_LIMIT = 6


# --- layer sources ---------------------------------------------------------------------


def source_url(port: int, token: str, ref: AssetRef) -> str:
    return f"http://{_HOST}:{int(port)}/{token}/{ROUTE}/{ref.capture_id}/{ref.asset}.tif"


def layer_source(port: int, token: str, ref: AssetRef) -> str:
    """The GDAL data source for a streamed layer."""
    return "/vsicurl/" + source_url(port, token, ref)


def parse_source(source: str | None) -> AssetRef | None:
    """The asset a layer source streams, or ``None`` for any other source."""
    if not source or ROUTE not in source:
        return None
    match = _SOURCE.search(source)
    if match is None:
        return None
    return AssetRef(capture_id=match.group("capture").lower(), asset=match.group("asset"))


def parse_path(path: str) -> tuple[str, AssetRef] | None:
    """``(token, asset)`` from a request path on the local proxy, or ``None``."""
    match = _PATH.match(path.split("?", 1)[0])
    if match is None:
        return None
    ref = AssetRef(capture_id=match.group("capture").lower(), asset=match.group("asset"))
    return match.group("token"), ref


def rebase(source: str, port: int, token: str) -> str:
    """Point every streamed-imagery URL in ``source`` at the live port and token."""
    if not source or ROUTE not in source:
        return source
    return _PREFIX.sub(f"http://{_HOST}:{int(port)}/{token}/{ROUTE}/", source)


def portable(source: str) -> str:
    """The form written to a project file: no live port, no token."""
    return rebase(source, PORTABLE_PORT, PORTABLE_TOKEN)


def find_sources(text: str) -> set[AssetRef]:
    """Every streamed asset a project file's text refers to, in any port/token form."""
    if not text or ROUTE not in text:
        return set()
    return {
        AssetRef(match.group("capture").lower(), match.group("asset"))
        for match in _SOURCE.finditer(text)
    }


#: Children of a project's ``<maplayer>`` element that say which layer it is rather than
#: how it looks. Left out of a style rebuilt from it.
_LAYER_IDENTITY = frozenset({"id", "datasource", "layername", "provider", "shortname"})


def style_from_layer_xml(layer_xml: str, version: str) -> str | None:
    """A QGIS style document (``<qgis>``) rebuilt from a layer's saved project XML.

    A layer that failed to open with its project still carries the ``<maplayer>`` element
    it was saved with (``QgsMapLayer.originalXmlProperties``); its renderer -- the NIR band
    combination, the contrast stretch -- is in there and nowhere else. Returns ``None``
    when the text is not a layer element.
    """
    if not layer_xml:
        return None
    try:
        layer = ElementTree.fromstring(layer_xml)
    except ElementTree.ParseError:
        return None
    if layer.tag != "maplayer":
        return None
    style = ElementTree.Element("qgis", {"version": version})
    for child in layer:
        if child.tag not in _LAYER_IDENTITY:
            style.append(child)
    return ElementTree.tostring(style, encoding="unicode")


def scrub(text: str) -> str:
    """``text`` without signed-URL signatures or this session's proxy token.

    For anything about to be logged or copied into a trace: QGIS and GDAL put full URLs
    in their own error messages, and those are not ours to word.
    """
    if not text:
        return text
    return _SIGNED.sub(r"\1<redacted>", portable(text))


def valid_capture_id(value: str) -> bool:
    try:
        UUID(str(value))
    except (TypeError, ValueError):
        return False
    return True


# --- the catalog ----------------------------------------------------------------------


@dataclass(frozen=True)
class CaptureRecord:
    """One catalog entry, reduced to what the footprints layer and the stream need."""

    capture_id: str
    stac_id: str
    title: str
    acquired: str
    supplier: str
    platform: str
    gsd: float | None
    assets: tuple[str, ...]
    footprint_wkt: str | None = None
    #: West, south, east, north in WGS84, and the footprint's outer rings as (lon, lat).
    bounds: tuple[float, float, float, float] | None = None
    rings: tuple[tuple[tuple[float, float], ...], ...] = ()

    @property
    def date(self) -> str:
        return self.acquired[:10]


def streamable_assets(assets: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Asset keys that are GeoTIFFs this plugin may stream, visual first."""
    keys: list[str] = []
    for key, asset in (assets or {}).items():
        if not isinstance(key, str) or key in NOT_STREAMED or not re.fullmatch(_ASSET, key):
            continue
        media = str(asset.get("type") or "") if isinstance(asset, Mapping) else ""
        href = str(asset.get("href") or "") if isinstance(asset, Mapping) else str(asset or "")
        if "tiff" in media.lower() or href.lower().endswith((".tif", ".tiff")):
            keys.append(key)
    order = list(ASSET_LABELS)
    return tuple(
        sorted(keys, key=lambda key: (order.index(key) if key in order else len(order), key))
    )


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def parse_catalog(document: Any) -> tuple[list[CaptureRecord], int | None, int | None]:
    """Parse one page of ``/v1/imagery/catalog``: ``(records, next_offset, total)``."""
    if not isinstance(document, Mapping):
        return [], None, None
    records: list[CaptureRecord] = []
    for feature in document.get("features") or ():
        if not isinstance(feature, Mapping):
            continue
        props = feature.get("properties")
        if not isinstance(props, Mapping):
            continue
        capture_id = _text(props.get("capture_id"))
        if not valid_capture_id(capture_id):
            continue
        catalog = props.get("catalog") if isinstance(props.get("catalog"), Mapping) else {}
        vendor = props.get("vendor") if isinstance(props.get("vendor"), Mapping) else {}
        stac = props.get("properties") if isinstance(props.get("properties"), Mapping) else {}
        stac_id = _text(props.get("stac_id")) or _text(feature.get("id"))
        title = _text(catalog.get("title")) or _text(vendor.get("aoi_name")) or stac_id
        records.append(
            CaptureRecord(
                capture_id=capture_id.lower(),
                stac_id=stac_id,
                title=title,
                acquired=_text(props.get("datetime")),
                supplier=_text(vendor.get("vendor")) or _text(vendor.get("reseller")),
                platform=_text(stac.get("platform")),
                gsd=_number(stac.get("gsd")),
                assets=streamable_assets(
                    props.get("assets") if isinstance(props.get("assets"), Mapping) else None
                ),
                footprint_wkt=geojson_to_wkt(feature.get("geometry")),
                **_extent(feature.get("geometry")),
            )
        )
    next_offset = document.get("next_offset")
    total = document.get("numberMatched")
    return (
        records,
        next_offset if isinstance(next_offset, int) and not isinstance(next_offset, bool) else None,
        total if isinstance(total, int) and not isinstance(total, bool) else None,
    )


def choose_asset(available: Sequence[str], wanted: str) -> str | None:
    """The asset to stream: the one asked for, else the visual one, else the first."""
    if wanted in available:
        return wanted
    if DEFAULT_ASSET in available:
        return DEFAULT_ASSET
    return available[0] if available else None


def layer_name(record: CaptureRecord, asset: str) -> str:
    label = ASSET_LABELS.get(asset, asset)
    parts = [record.title or record.stac_id or record.capture_id]
    if record.date:
        parts.append(record.date)
    parts.append(label)
    return " · ".join(parts)


# --- footprints --------------------------------------------------------------------------


def _ring(points: Any) -> str | None:
    if not isinstance(points, Sequence) or len(points) < 4:
        return None
    coordinates: list[str] = []
    for point in points:
        if (
            not isinstance(point, Sequence)
            or len(point) < 2
            or _number(point[0]) is None
            or _number(point[1]) is None
        ):
            return None
        coordinates.append(f"{float(point[0])!r} {float(point[1])!r}")
    return "(" + ", ".join(coordinates) + ")"


def _polygon(rings: Any) -> str | None:
    if not isinstance(rings, Sequence) or not rings:
        return None
    parts = [_ring(ring) for ring in rings]
    if any(part is None for part in parts):
        return None
    return "(" + ", ".join(parts) + ")"  # type: ignore[arg-type]


def _extent(geometry: Any) -> dict[str, Any]:
    """``bounds`` and outer ``rings`` of a GeoJSON Polygon or MultiPolygon, or nothing."""
    if not isinstance(geometry, Mapping):
        return {}
    kind, coordinates = geometry.get("type"), geometry.get("coordinates")
    if kind == "Polygon":
        polygons: Iterable[Any] = [coordinates]
    elif kind == "MultiPolygon" and isinstance(coordinates, Sequence):
        polygons = coordinates
    else:
        return {}
    rings = []
    for polygon in polygons:
        if not isinstance(polygon, Sequence) or not polygon:
            return {}
        ring = []
        for point in polygon[0] if isinstance(polygon[0], Sequence) else ():
            if not isinstance(point, Sequence) or len(point) < 2:
                return {}
            lon, lat = _number(point[0]), _number(point[1])
            if lon is None or lat is None:
                return {}
            ring.append((lon, lat))
        if len(ring) < 4:
            return {}
        rings.append(tuple(ring))
    if not rings:
        return {}
    lons = [lon for ring in rings for lon, _lat in ring]
    lats = [lat for ring in rings for _lon, lat in ring]
    return {"bounds": (min(lons), min(lats), max(lons), max(lats)), "rings": tuple(rings)}


def geojson_to_wkt(geometry: Any) -> str | None:
    """A GeoJSON Polygon or MultiPolygon as MultiPolygon WKT; ``None`` for anything else."""
    if not isinstance(geometry, Mapping):
        return None
    kind = geometry.get("type")
    coordinates = geometry.get("coordinates")
    if kind == "Polygon":
        polygons: Iterable[Any] = [coordinates]
    elif kind == "MultiPolygon" and isinstance(coordinates, Sequence):
        polygons = coordinates
    else:
        return None
    parts = [_polygon(polygon) for polygon in polygons]
    if not parts or any(part is None for part in parts):
        return None
    return "MULTIPOLYGON (" + ", ".join(parts) + ")"  # type: ignore[arg-type]


# --- zoom ------------------------------------------------------------------------------

#: OGC's standard rendering pixel, used to turn a ground size into a scale denominator.
_SCREEN_PIXEL_M = 0.00028

#: A pyramid whose coarsest level fits in this many pixels a side is cheap to read whole.
COARSEST_LEVEL_LIMIT = 2048


def zoom_out_limit(
    pixel_size_m: float,
    width: int,
    height: int,
    overviews: Sequence[tuple[int, int]],
    *,
    coarsest_limit: int = COARSEST_LEVEL_LIMIT,
) -> float | None:
    """The most zoomed-out scale denominator a streamed layer should draw at.

    GDAL reads the pyramid level nearest the zoom. Zoomed out past the coarsest level, it
    reads that whole level for the view. That is harmless when the coarsest level is
    small -- a properly built COG's is -- and is a download of most of the image when the
    pyramid is shallow or missing. Then the layer is limited to scales where one screen
    pixel covers at most two pixels of its coarsest level, so a view never asks for
    more than about twice the screen's own pixels.

    Returns ``None`` when no limit is needed or the inputs make no sense.
    """
    if not (pixel_size_m > 0 and math.isfinite(pixel_size_m)) or width <= 0 or height <= 0:
        return None
    levels = [*((w, h) for w, h in overviews if w > 0 and h > 0), (width, height)]
    coarse_w, coarse_h = min(levels, key=lambda level: level[0] * level[1])
    if max(coarse_w, coarse_h) <= coarsest_limit:
        return None
    coarse_pixel_m = pixel_size_m * (width / coarse_w)
    return coarse_pixel_m * 2.0 / _SCREEN_PIXEL_M


# --- the combined layer ----------------------------------------------------------------

#: Renderings drawn into the combined imagery layer. The 4-band analysis product has no
#: single right way to become colour, so it is opened image by image instead.
MOSAIC_ASSETS = ("visual", "nir")

#: Imagery appears from this XYZ zoom, as in the web viewer; below it the footprints show
#: where it is, and nothing is downloaded.
MOSAIC_MIN_ZOOM = 10
MOSAIC_MAX_ZOOM = 20
TILE_SIZE = 256
_WORLD = 20037508.342789244

_TILE_PATH = re.compile(
    rf"^/(?P<token>{_TOKEN})/{ROUTE}/mosaic/(?P<asset>{_ASSET})/g(?P<generation>\d{{1,9}})/"
    r"(?P<z>\d{1,2})/(?P<x>\d{1,8})/(?P<y>\d{1,8})\.png$"
)


@dataclass(frozen=True)
class TileRef:
    """One XYZ tile of the combined layer, for one rendering."""

    asset: str
    generation: int
    z: int
    x: int
    y: int


def mosaic_url(port: int, token: str, asset: str, generation: int) -> str:
    """The XYZ URL template of the combined layer for ``asset``."""
    return (
        f"http://{_HOST}:{int(port)}/{token}/{ROUTE}/mosaic/{asset}/g{int(generation)}"
        "/{z}/{x}/{y}.png"
    )


def parse_tile_path(path: str) -> tuple[str, TileRef] | None:
    """``(token, tile)`` from a request path on the local proxy, or ``None``."""
    match = _TILE_PATH.match(path.split("?", 1)[0])
    if match is None:
        return None
    z, x, y = int(match.group("z")), int(match.group("x")), int(match.group("y"))
    if z > 24 or x >= 2**z or y >= 2**z:
        return None
    tile = TileRef(match.group("asset"), int(match.group("generation")), z, x, y)
    return match.group("token"), tile


def tile_bounds_3857(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    """``(minx, miny, maxx, maxy)`` of an XYZ tile in Web Mercator metres."""
    size = 2 * _WORLD / 2**z
    return (
        -_WORLD + x * size,
        _WORLD - (y + 1) * size,
        -_WORLD + (x + 1) * size,
        _WORLD - y * size,
    )


def tile_bounds_wgs84(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    """``(west, south, east, north)`` of an XYZ tile in degrees."""

    def lat(row: float) -> float:
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * row / 2**z))))

    return (x / 2**z * 360.0 - 180.0, lat(y + 1), (x + 1) / 2**z * 360.0 - 180.0, lat(y))


def zoom_scale(z: int) -> float:
    """The scale denominator at which XYZ zoom ``z`` is drawn, at the equator."""
    return (2 * _WORLD / TILE_SIZE / 2**z) / _SCREEN_PIXEL_M


def _contains(ring: Sequence[tuple[float, float]], lon: float, lat: float) -> bool:
    inside = False
    for (x1, y1), (x2, y2) in pairwise(ring):
        if (y1 > lat) != (y2 > lat) and lon < x1 + (lat - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def _priority(record: CaptureRecord) -> tuple[bool, float, str]:
    """Draw order, bottom first: unknown resolution, then coarse to fine, then old to new."""
    return (record.gsd is not None, -(record.gsd or 0.0), record.acquired)


@dataclass(frozen=True)
class MosaicIndex:
    """The captures the combined layer draws, and in which order. Immutable: swapped whole."""

    records: tuple[CaptureRecord, ...] = ()
    hidden: frozenset[str] = frozenset()

    def _drawn(self, asset: str) -> list[CaptureRecord]:
        return [
            record
            for record in self.records
            if record.bounds is not None
            and asset in record.assets
            and record.capture_id not in self.hidden
        ]

    def covering(
        self, bounds: tuple[float, float, float, float], asset: str
    ) -> list[CaptureRecord]:
        """Shown captures meeting ``bounds`` (WGS84), bottom first."""
        west, south, east, north = bounds
        found = [
            record
            for record in self._drawn(asset)
            if record.bounds is not None
            and record.bounds[0] < east
            and record.bounds[2] > west
            and record.bounds[1] < north
            and record.bounds[3] > south
        ]
        return sorted(found, key=_priority)

    def at(self, lon: float, lat: float, asset: str) -> CaptureRecord | None:
        """The shown capture drawn on top at a point, or ``None``."""
        for record in reversed(self.covering((lon, lat, lon, lat), asset) or []):
            if not record.rings or any(_contains(ring, lon, lat) for ring in record.rings):
                return record
        return None


class TileMemory:
    """Rendered tiles of the combined layer, in memory only, least recently used out.

    Never on disk: a rendered tile is licensed pixels too, and the chunk cache is the one
    place those are kept. Cleared whenever what the layer shows changes.
    """

    def __init__(self, max_bytes: int = 64 * 1024 * 1024) -> None:
        self._max = max_bytes
        self._lock = threading.Lock()
        self._tiles: OrderedDict[Hashable, bytes] = OrderedDict()
        self._total = 0

    def get(self, key: Hashable) -> bytes | None:
        with self._lock:
            data = self._tiles.get(key)
            if data is not None:
                self._tiles.move_to_end(key)
            return data

    def put(self, key: Hashable, data: bytes) -> None:
        if len(data) > self._max:
            return
        with self._lock:
            previous = self._tiles.pop(key, None)
            if previous is not None:
                self._total -= len(previous)
            self._tiles[key] = data
            self._total += len(data)
            while self._total > self._max and self._tiles:
                _key, dropped = self._tiles.popitem(last=False)
                self._total -= len(dropped)

    def clear(self) -> None:
        with self._lock:
            self._tiles.clear()
            self._total = 0
