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
meets the tile, newest capture on top whatever its resolution -- the order the web viewer
uses (:func:`stack_key`) -- and which capture is under a point, for a label's date.
Somebody may drag images into an order of their own; :func:`stack_order` merges it with
the default, and that one order is what is drawn and what decides which image covers
which.

:func:`resolve_stack` decides which captures are shown. An image wholly under the pixel
outlines of the shown images over it starts off, and nothing of it is fetched, unless
somebody turns it on. Only a pixel outline covers (:func:`is_pixel_outline`): a
georeferenced box may have empty corners. Same rule and tolerance as the web viewer
(labeling-platform#104); the geometry itself is GEOS's, in ``imagerycover``.

TWO CATALOGUES, ONE LAYER

The server keeps the purchased imagery and the PlanetScope images people requested in two
catalogues (:data:`CATALOGUES`). The plugin reads both and draws them as one stack: a
record says which catalogue listed it (:attr:`CaptureRecord.source`), and that is all
that tells them apart. A PlanetScope image is off until somebody ticks it
(:attr:`Catalogue.starts_off`), as in the web viewer: about 3 m to a pixel and newer than
most of what was bought, it would otherwise lie over the sharper image people label on.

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
from collections.abc import Callable, Collection, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from itertools import pairwise
from typing import Any
from uuid import UUID

from .streaming import AssetRef

#: The path segment that marks a streamed-imagery URL.
ROUTE = "cvi-imagery"

#: Layer custom properties marking the combined imagery layer (the value is the
#: rendering) and the footprints layer.
MOSAIC_PROPERTY = "cvi/imagery_mosaic"
FOOTPRINTS_PROPERTY = "cvi/imagery_footprints"

#: What the combined layer and the footprints layer are called.
MOSAIC_TITLE = "CVI imagery"
FOOTPRINTS_NAME = "Imagery footprints"

#: Project entries the choices about images are kept under: images left out, images
#: turned on though the layer would leave them off, and the order dragged.
HIDDEN_KEY = "imagery_hidden"
SHOWN_KEY = "imagery_shown"
ORDER_KEY = "imagery_order"

#: The renderings the combined layer draws, as a layer's name and a row have them.
SHORT_LABELS = {"visual": "Visual", "nir": "NIR"}


@dataclass(frozen=True)
class Catalogue:
    """One of the server's imagery catalogues.

    The server keeps the purchased imagery and the PlanetScope images people requested
    apart: each has a catalogue of its own, and no search lists the two together. The
    plugin reads both and shows them as one: one combined layer, one footprints layer
    and one list in the panel, in one order, so an image of either may lie over an image
    of the other.
    """

    key: str
    #: The plugin setting that holds the API path of this catalogue.
    path_setting: str
    #: What its images are called, in a row of the list and in a message.
    label: str
    #: The outline colour of its footprints, as QGIS writes one.
    colour: str
    #: Whether its images are off until somebody ticks them, whatever is over them.
    starts_off: bool = False


#: The purchased imagery: what the plugin has always streamed.
PURCHASED = Catalogue(
    key="purchased",
    path_setting="imagery_catalog_path",
    label="Purchased",
    colour="255,140,0,255",
)

#: The PlanetScope images people requested in the web viewer: about 3 m to a pixel, one
#: small square each, and only a visual image.
PLANETSCOPE = Catalogue(
    key="planetscope",
    path_setting="planetscope_catalog_path",
    label="PlanetScope",
    colour="0,160,200,255",
    starts_off=True,
)

#: Every catalogue, in the order they are read. An image two of them list is the
#: earlier one's.
CATALOGUES = (PURCHASED, PLANETSCOPE)
_CATALOGUE = {catalogue.key: catalogue for catalogue in CATALOGUES}

#: What version 0.6.0 marked the PlanetScope images' own combined layer and footprints
#: layer with, and the project entries it kept their choices under. A project saved
#: with them is brought over when it opens: the choices by
#: ``imagerystream.ImageryStack._load_choices``, the layers by
#: ``imagerystream.ImageryStreaming._drop_legacy_layers``.
LEGACY_LAYER_PROPERTIES = ("cvi/planetscope_mosaic", "cvi/planetscope_footprints")
LEGACY_SHOWN_KEY = "planetscope_shown"
LEGACY_CHOICE_KEYS = ("planetscope_hidden", LEGACY_SHOWN_KEY, "planetscope_order")


def mosaic_name(asset: str) -> str:
    """The name of the combined layer for one rendering."""
    return f"{MOSAIC_TITLE} · {SHORT_LABELS.get(asset, ASSET_LABELS.get(asset, asset))}"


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


def capture_url(port: int, token: str, capture_id: str) -> str:
    """What the URL of every rendering of one image starts with, on the local proxy."""
    return f"http://{_HOST}:{int(port)}/{token}/{ROUTE}/{capture_id}/"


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
    #: Whether the footprint outlines the image's pixels rather than boxing them
    #: (:func:`is_pixel_outline`). Only an outline can cover another image.
    outline: bool = False
    #: Every ring of the footprint, polygon after polygon: an outer ring, then its holes.
    shape: tuple[tuple[tuple[float, float], ...], ...] = ()
    #: How many rings of ``shape`` each polygon of the footprint has (:attr:`polygons`).
    parts: tuple[int, ...] = ()
    #: How far the footprint's edges, stored straight in degrees, may lie from the image's
    #: own edges, in metres (:func:`outline_drift_m`).
    drift: float = 0.0
    #: Which catalogue listed it (:attr:`Catalogue.key`).
    source: str = PURCHASED.key

    @property
    def date(self) -> str:
        return self.acquired[:10]

    @property
    def catalogue(self) -> Catalogue:
        """The catalogue that listed it; the purchased imagery's for a source unknown."""
        return _CATALOGUE.get(self.source, PURCHASED)

    @property
    def starts_off(self) -> bool:
        """Whether it is off until somebody ticks it (:attr:`Catalogue.starts_off`)."""
        return self.catalogue.starts_off

    @property
    def polygons(self) -> tuple[tuple[tuple[tuple[float, float], ...], ...], ...]:
        """``shape`` polygon by polygon, each read with the even-odd rule by itself.

        Not the whole shape at once: where two polygons of one footprint overlap, the
        image has pixels, and rings counted together would call that a hole.
        """
        if not self.parts:
            return (self.shape,) if self.shape else ()
        found, start = [], 0
        for count in self.parts:
            found.append(self.shape[start : start + count])
            start += count
        return tuple(found)


#: A STAC property saying whether the capture's geometry outlines its pixels. The
#: platform writes ``false`` on an image added from a lone GeoTIFF whose geometry is its
#: georeferenced box, and has since that upload was first written; it writes ``true`` on
#: one whose outline it traced from the pixels. Read exactly as the web viewer and the
#: platform's own ingest read it.
OUTLINE_FLAG = "cvi:footprint_is_valid_pixel_outline"
#: What ingest records on reading a Maxar delivery's PIXEL_SHAPE, and on tracing an
#: outline. With no flag beside it, this record is what says the geometry is an outline:
#: every Maxar capture has one, and nothing else in the platform has ever written one
#: without the flag. A box is never unmarked: its ``false`` came with the upload itself.
OUTLINE_SOURCE = "cvi:footprint"


def is_pixel_outline(stac: Mapping[str, Any], geometry: Any) -> bool:
    """Whether a catalog geometry outlines the image's pixels, so it may cover another.

    Marked ``true``, or unmarked with a ``cvi:footprint`` record, is an outline. Anything
    else is a box: an image added from a lone GeoTIFF, whose corners may be empty, or a
    backend that says nothing. A box never covers; that is the safe answer, because a
    newer image's empty corners must never hide an older image's pixels.
    """
    if not isinstance(geometry, Mapping) or geometry.get("type") not in ("Polygon", "MultiPolygon"):
        return False
    marked = stac.get(OUTLINE_FLAG)
    return marked is True or (marked is None and isinstance(stac.get(OUTLINE_SOURCE), Mapping))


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


def parse_catalog(
    document: Any, source: str = PURCHASED.key
) -> tuple[list[CaptureRecord], int | None, int | None]:
    """Parse one page of an imagery catalogue: ``(records, next_offset, total)``.

    ``/v1/imagery/catalog`` and ``/v1/imagery/planetscope/catalog`` answer alike, so
    which one the page is of is the caller's to say: ``source`` (:attr:`Catalogue.key`).
    """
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
        geometry = feature.get("geometry")
        footprint_wkt = geojson_to_wkt(geometry)
        extent = _extent(geometry)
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
                footprint_wkt=footprint_wkt,
                # An outline nobody can read whole covers nothing.
                outline=(
                    is_pixel_outline(stac, geometry)
                    and footprint_wkt is not None
                    and bool(extent.get("shape"))
                ),
                drift=outline_drift_m(extent.get("shape", ())),
                source=source,
                **extent,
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


def _points(ring: Any) -> tuple[tuple[float, float], ...] | None:
    if not isinstance(ring, Sequence):
        return None
    points = []
    for point in ring:
        if not isinstance(point, Sequence) or len(point) < 2:
            return None
        lon, lat = _number(point[0]), _number(point[1])
        if lon is None or lat is None:
            return None
        points.append((lon, lat))
    return tuple(points) if len(points) >= 4 else None


def _extent(geometry: Any) -> dict[str, Any]:
    """``bounds``, outer ``rings``, the whole ``shape`` and its ``parts`` of a GeoJSON
    Polygon or MultiPolygon, or nothing."""
    if not isinstance(geometry, Mapping):
        return {}
    kind, coordinates = geometry.get("type"), geometry.get("coordinates")
    if kind == "Polygon":
        polygons: Iterable[Any] = [coordinates]
    elif kind == "MultiPolygon" and isinstance(coordinates, Sequence):
        polygons = coordinates
    else:
        return {}
    rings, shape, parts = [], [], []
    damaged = False
    for polygon in polygons:
        if not isinstance(polygon, Sequence) or not polygon:
            return {}
        outer = _points(polygon[0])
        if outer is None:
            return {}
        rings.append(outer)
        holes = [_points(hole) for hole in polygon[1:]]
        # A hole that cannot be read leaves no shape at all: a shape without its holes
        # would claim pixels the image does not have.
        damaged = damaged or any(hole is None for hole in holes)
        shape.extend([outer, *(hole for hole in holes if hole is not None)])
        parts.append(len(polygon))
    if not rings:
        return {}
    lons = [lon for ring in rings for lon, _lat in ring]
    lats = [lat for ring in rings for _lon, lat in ring]
    return {
        "bounds": (min(lons), min(lats), max(lons), max(lats)),
        "rings": tuple(rings),
        "shape": () if damaged else tuple(shape),
        "parts": () if damaged else tuple(parts),
    }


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
    rf"^/(?P<token>{_TOKEN})/{ROUTE}/mosaic/(?P<asset>{_ASSET})"
    r"/g(?P<generation>\d{1,9})/(?P<z>\d{1,2})/(?P<x>\d{1,8})/(?P<y>\d{1,8})\.png$"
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
        f"http://{_HOST}:{int(port)}/{token}/{ROUTE}/mosaic/{asset}"
        f"/g{int(generation)}"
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


#: The latitude Web Mercator's square world ends at, north and south.
_MERCATOR_LATITUDE = 85.0511287798066


def tile_at(lon: float, lat: float, z: int) -> tuple[int, int]:
    """``(x, y)`` of the XYZ tile at zoom ``z`` that holds a point in degrees."""
    count = 2**z
    lat = max(-_MERCATOR_LATITUDE, min(_MERCATOR_LATITUDE, lat))
    x = math.floor((lon + 180.0) / 360.0 * count)
    y = math.floor((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * count)
    return max(0, min(count - 1, x)), max(0, min(count - 1, y))


def zoom_resolution(z: int) -> float:
    """Web Mercator metres to a pixel of an XYZ tile at zoom ``z``."""
    return 2 * _WORLD / TILE_SIZE / 2**z


def zoom_scale(z: int) -> float:
    """The scale denominator at which XYZ zoom ``z`` is drawn, at the equator."""
    return zoom_resolution(z) / _SCREEN_PIXEL_M


def zoom_drawn(metres_per_pixel: float) -> int:
    """The zoom whose tiles QGIS draws the combined layer from, in a view of this many
    Web Mercator metres to a pixel.

    QGIS takes the zoom nearest in resolution, counted in metres and not in zoom levels:
    it changes from one zoom to the next finer at three quarters of the coarser one's
    resolution. Of the zooms the layer has; a view exactly between two is drawn from the
    coarser.
    """
    return min(
        range(MOSAIC_MIN_ZOOM, MOSAIC_MAX_ZOOM + 1),
        key=lambda z: (abs(zoom_resolution(z) - metres_per_pixel), z),
    )


Point = tuple[float, float]
Ring = Sequence[Point]
Box = tuple[float, float, float, float]


def _contains(ring: Ring, lon: float, lat: float) -> bool:
    inside = False
    for (x1, y1), (x2, y2) in pairwise(ring):
        if (y1 > lat) != (y2 > lat) and lon < x1 + (lat - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def _inside(polygon: Sequence[Ring], lon: float, lat: float) -> bool:
    """Whether a point is inside one polygon: its rings read with the even-odd rule."""
    return sum(_contains(ring, lon, lat) for ring in polygon) % 2 == 1


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _capture_time(text: str) -> float:
    """When an image was taken, in milliseconds; minus infinity when that is not recorded."""
    try:
        moment = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return -math.inf
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return float((moment - _EPOCH) // timedelta(milliseconds=1))


def stack_key(record: CaptureRecord) -> tuple[float, float, str]:
    """Draw order, bottom first, as the web viewer draws it (labeling-platform#104).

    Older images under newer ones, whatever their resolution. Between images taken at the
    same instant -- tiles or products of one acquisition -- the finer one on top, then the
    capture id decides. An image with no capture time is the oldest; one with no recorded
    resolution, the coarsest.
    """
    resolution = record.gsd if record.gsd is not None and record.gsd > 0 else math.inf
    return (_capture_time(record.acquired), -resolution, record.capture_id)


# --- the order somebody set by dragging --------------------------------------------------
#
# The override is a list of capture ids, top first: the images whose order somebody fixed
# by dragging rows in the "Images in view" list. Every row of a list that was dropped is
# in it, in the order it was dropped in. The order drawn merges it with the default:
#
# * images in the override keep its order among themselves;
# * every other image -- one never in a dropped list, or one the catalog gained later --
#   goes directly under the lowest-placed image of the override that is newer than it by
#   default, so it stays under all of them; with none newer, it goes on top. Several such
#   images in one place keep the default order among themselves.
#
# So a capture newer than everything goes on top, and one older than everything goes to
# the bottom, whatever was dragged. Ids no longer in the catalog stay in the override, so
# an image that comes back takes its place again.


def stack_order(
    records: Iterable[CaptureRecord], override: Sequence[str] = ()
) -> list[CaptureRecord]:
    """Every record, top first: the default order (:func:`stack_key`) with ``override``."""
    default = sorted(records, key=stack_key, reverse=True)
    present = {record.capture_id: record for record in default}
    listed = [capture_id for capture_id in dict.fromkeys(override) if capture_id in present]
    if not listed:
        return default
    place = {capture_id: index for index, capture_id in enumerate(listed)}
    # The images not in the override, gathered under the lowest-placed listed image newer
    # than them (None: no listed image is newer, so on top). Walking from the newest
    # down, that is the lowest-placed listed image met so far.
    under: dict[str | None, list[CaptureRecord]] = {}
    lowest: str | None = None
    for record in default:
        index = place.get(record.capture_id)
        if index is None:
            under.setdefault(lowest, []).append(record)
        elif lowest is None or index > place[lowest]:
            lowest = record.capture_id
    order = list(under.get(None, ()))
    for capture_id in listed:
        order.append(present[capture_id])
        order.extend(under.get(capture_id, ()))
    return order


def stack_ranks(order: Sequence[CaptureRecord]) -> dict[str, int]:
    """Each capture's place in ``order`` (top first), counted from the bottom: 0 is lowest."""
    last = len(order) - 1
    return {record.capture_id: last - index for index, record in enumerate(order)}


def order_key(ranks: Mapping[str, int] | None) -> Callable[[CaptureRecord], Any]:
    """Sort key, bottom first: by ``ranks`` (:func:`stack_ranks`) when given, else by date."""
    if not ranks:
        return stack_key
    return lambda record: ranks.get(record.capture_id, -1)


def reorder(override: Sequence[str], current: Sequence[str], dropped: Sequence[str]) -> list[str]:
    """The override once the rows ``dropped`` (capture ids, top first) were dropped in that order.

    ``current`` is every image as drawn just before, top first (:func:`stack_order`). The
    dropped images take the places they held among the listed images, in their new order.
    Listed images that were not dropped keep their places; an image never listed stays
    under the lowest listed image newer than it, so it may move with that image.
    """
    order = list(dict.fromkeys(override))
    known = set(current)
    dropped = [capture_id for capture_id in dict.fromkeys(dropped) if capture_id in known]
    moving = set(dropped)
    listed = set(order)
    # First list the dropped images that were not yet listed, each straight after the
    # listed image drawn nearest above it. That changes nothing drawn: each sat under it,
    # and so does every unlisted image that sat under it after this one.
    above: str | None = None
    for capture_id in current:
        if capture_id in listed:
            above = capture_id
        elif capture_id in moving:
            order.insert(order.index(above) + 1 if above is not None else 0, capture_id)
            listed.add(capture_id)
            above = capture_id
    # Then put them in their new order, in the places they hold.
    places = [index for index, capture_id in enumerate(order) if capture_id in moving]
    for index, capture_id in zip(places, dropped, strict=True):
        order[index] = capture_id
    return order


# --- which images other images cover -----------------------------------------------------

#: How far a point of an image may lie from the pixel outlines over it and still count as
#: covered, in metres, east-west and north-south: above the rounding and reprojection
#: noise where two outlines share an edge, below one pixel of the finest imagery (30 cm).
#: Each outline reaches that far, so an image's edge may stand a quarter metre outside the
#: outline over it, and a seam between two outlines over it is closed up to half a metre:
#: no point of the seam is then further than a quarter metre from an outline. The web
#: viewer's ``COVER_TOLERANCE_M``, read the same way.
COVER_TOLERANCE_M = 0.25

#: An edge that may lie less than this from the pixels' own edge, in metres, is taken to
#: be where it is stored (:func:`drifting_edges`): a twenty-fifth of the tolerance.
DRIFT_IGNORED_M = 0.01

#: How far inside a pixel outline a tile must lie, in metres, before the images under that
#: outline are skipped for the tile -- on top of the outline's own drift
#: (:func:`outline_drift_m`), which is what grows with the length of its edges. This part
#: is for what does not: rounding, and an outline traced a pixel or two off.
TILE_COVER_MARGIN_M = 2.0

_METRES_PER_DEGREE = 111_320.0
_EARTH_RADIUS_M = _METRES_PER_DEGREE * 180.0 / math.pi


def tolerance_at(latitude: float, metres: float = COVER_TOLERANCE_M) -> tuple[float, float]:
    """``metres`` in degrees at ``latitude``: ``(east-west, north-south)``."""
    north_south = metres / _METRES_PER_DEGREE
    return north_south / max(math.cos(math.radians(latitude)), 0.01), north_south


#: Half a UTM zone and a little more, in radians of longitude: no edge of a delivery is
#: further than this from the central meridian of the grid it was made on.
_GRID_HALF_WIDTH = math.radians(3.5)


def edge_drift_m(a: Point, b: Point) -> float:
    """How far a footprint's stored edge ``a``-``b`` may lie from the image's own, in metres.

    A footprint keeps only the corners of the vendor's outline. Between two corners the
    stored edge is straight in degrees and the image's edge straight on the delivery's
    metric grid (UTM), and neither is the shortest path, so they bow apart, most in the
    middle. For an edge reaching ``east`` and ``north`` metres:

    - straight in degrees is off the shortest path by ``east² · tan(latitude) / 8R``
      north-south and ``east · north · tan(latitude) / 4R`` east-west;
    - straight on the grid is off it by ``length · north · d / 8R²``, ``d`` being how far
      the edge is from the grid's central meridian: half a zone at most.

    Centimetres over a kilometre, 4 m over 15 km east-west at 41°N, tens of metres along
    a slanted 100 km strip. The sum of the three is returned. Checked against UTM itself,
    edges up to 300 km anywhere in a zone, it falls short of how far an edge really lies
    off by centimetres at most, which the margin beside it takes up.
    """
    (lon1, lat1), (lon2, lat2) = a, b
    near, far = sorted((min(abs(lat1), 89.0), min(abs(lat2), 89.0)))
    narrowing = math.cos(math.radians(near))
    east = abs(lon2 - lon1) * _METRES_PER_DEGREE * narrowing
    north = abs(lat2 - lat1) * _METRES_PER_DEGREE
    in_degrees = (east * east + 2.0 * east * north) * math.tan(math.radians(far))
    on_the_grid = math.hypot(east, north) * north * _GRID_HALF_WIDTH * narrowing
    return (in_degrees + on_the_grid) / (8.0 * _EARTH_RADIUS_M)


def outline_drift_m(shape: Iterable[Ring]) -> float:
    """How far a footprint's stored edges may lie from the image's own edges, in metres:
    the worst edge's :func:`edge_drift_m`."""
    return max(
        (edge_drift_m(a, b) for ring in shape for a, b in pairwise(ring)),
        default=0.0,
    )


def drifting_edges(
    shape: Iterable[Ring], least_m: float = DRIFT_IGNORED_M
) -> list[tuple[Point, Point, float]]:
    """The edges of ``shape`` that may lie ``least_m`` or more from the image's own edge,
    each with how far (:func:`edge_drift_m`).

    Long edges only: an outline traced from the pixels has a vertex every few tens of
    metres and none of its edges is in here.
    """
    found = []
    for ring in shape:
        for a, b in pairwise(ring):
            drift = edge_drift_m(a, b)
            if drift >= least_m:
                found.append((a, b, drift))
    return found


def anticlockwise(ring: Ring) -> bool:
    """Whether ``ring`` is walked anticlockwise, north up: what it encloses is then on the
    left of each of its edges, and on the right of them when it is walked clockwise."""
    if not ring:
        return False
    # Measured from the ring's first corner: degrees are large beside an image's extent.
    x0, y0 = ring[0]
    doubled = sum(
        (x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0) for (x1, y1), (x2, y2) in pairwise(ring)
    )
    return doubled > 0


def _grow(box: Box, x: float, y: float) -> Box:
    return (box[0] - x, box[1] - y, box[2] + x, box[3] + y)


def _meet(a: Box, b: Box) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def swept_box(a: Point, b: Point, x: float, y: float) -> tuple[Point, ...]:
    """The ``±x, ±y`` box swept along the segment ``a``-``b``, as a closed ring.

    Every point within that box's reach of the segment, and no other: the convex hull of
    the box placed at either end. Their union along an outline's edges is everything within
    the tolerance of the outline but outside it.
    """
    corners = sorted({(px + dx, py + dy) for px, py in (a, b) for dx in (-x, x) for dy in (-y, y)})

    def turn(o: Point, p: Point, q: Point) -> float:
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])

    def half(points: Sequence[Point]) -> list[Point]:
        chain: list[Point] = []
        for point in points:
            while len(chain) >= 2 and turn(chain[-2], chain[-1], point) <= 0:
                chain.pop()
            chain.append(point)
        return chain[:-1]

    hull = half(corners) + half(corners[::-1])
    return (*hull, hull[0])


def edges_near(
    shapes: Iterable[Sequence[Ring]], box: Box, x: float, y: float
) -> list[tuple[Point, Point]]:
    """The edges of ``shapes`` whose ``±x, ±y`` reach meets ``box``."""
    found = []
    for shape in shapes:
        for ring in shape:
            for a, b in pairwise(ring):
                if a == b:
                    continue
                reach = (
                    min(a[0], b[0]) - x,
                    min(a[1], b[1]) - y,
                    max(a[0], b[0]) + x,
                    max(a[1], b[1]) + y,
                )
                if _meet(reach, box):
                    found.append((a, b))
    return found


def _enters(a: Point, b: Point, box: Box) -> bool:
    """Whether the segment ``a``-``b`` passes through the inside of ``box``, not just its edge."""
    west, south, east, north = box
    low, high = 0.0, 1.0
    dx, dy = b[0] - a[0], b[1] - a[1]
    for step, room in (
        (-dx, a[0] - west),
        (dx, east - a[0]),
        (-dy, a[1] - south),
        (dy, north - a[1]),
    ):
        if step == 0:
            if room < 0:
                return False
            continue
        bound = room / step
        if step < 0:
            low = max(low, bound)
        else:
            high = min(high, bound)
        if low > high:
            return False
    # What lies in the box is one piece; it is inside, not on the edge, if its middle is.
    middle = (low + high) / 2
    mx, my = a[0] + dx * middle, a[1] + dy * middle
    return west < mx < east and south < my < north


def shape_contains_box(shape: Sequence[Ring], box: Box) -> bool:
    """Whether ``box`` lies wholly inside ``shape``: one polygon's rings, read with the
    even-odd rule.

    Its corners are inside and no edge of the shape passes through it: then nothing
    separates any of it from its corners.
    """
    if not shape:
        return False
    west, south, east, north = box
    for lon, lat in ((west, south), (east, south), (east, north), (west, north)):
        if not _inside(shape, lon, lat):
            return False
    return not any(_enters(a, b, box) for ring in shape for a, b in pairwise(ring))


def footprint_meets_box(record: CaptureRecord, box: Box) -> bool:
    """Whether the capture's footprint meets ``box`` (WGS84), not just its bounding box.

    A footprint known only by its box meets what its box meets. Otherwise: a vertex of the
    footprint in the box, an edge through it, or -- with neither -- the box wholly inside.
    """
    if record.bounds is None or not _meet(record.bounds, box):
        return False
    shape = record.shape or record.rings
    if not shape:
        return True
    west, south, east, north = box
    for ring in shape:
        for lon, lat in ring:
            if west <= lon <= east and south <= lat <= north:
                return True
    if any(_enters(a, b, box) for ring in shape for a, b in pairwise(ring)):
        return True
    middle = ((west + east) / 2, (south + north) / 2)
    return any(_inside(polygon, *middle) for polygon in _polygons(record))


def _polygons(record: CaptureRecord) -> tuple[Sequence[Ring], ...]:
    """The footprint polygon by polygon: with its holes when they are known
    (:attr:`CaptureRecord.polygons`), else each outer ring by itself."""
    if record.shape:
        return record.polygons
    return tuple((ring,) for ring in record.rings)


def _cross(a: Point, b: Point, c: Point, d: Point) -> bool:
    """Whether the segments ``a``-``b`` and ``c``-``d`` pass through each other."""

    def turn(o: Point, p: Point, q: Point) -> float:
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])

    return (turn(c, d, a) > 0) != (turn(c, d, b) > 0) and (turn(a, b, c) > 0) != (turn(a, b, d) > 0)


def footprint_meets_polygon(record: CaptureRecord, polygon: Sequence[Point]) -> bool:
    """Whether the capture's footprint meets ``polygon``, one ring in WGS84.

    For a map view that is not a box in degrees: a rotated map, or a projection whose
    view bends once it is expressed in degrees. A footprint known only by its box is that
    box. They meet when an edge of one passes through an edge of the other; with none
    doing so, when one lies wholly inside the other.
    """
    ring = tuple(polygon)
    if len(ring) < 3 or record.bounds is None:
        return False
    if ring[0] != ring[-1]:
        ring = (*ring, ring[0])
    lons, lats = [lon for lon, _lat in ring], [lat for _lon, lat in ring]
    if not _meet(record.bounds, (min(lons), min(lats), max(lons), max(lats))):
        return False
    polygons = _polygons(record)
    if not polygons:
        west, south, east, north = record.bounds
        box = ((west, south), (east, south), (east, north), (west, north), (west, south))
        polygons = ((box,),)
    for own in polygons:
        for part in own:
            for a, b in pairwise(part):
                if any(_cross(a, b, c, d) for c, d in pairwise(ring)):
                    return True
    # No edge passes through another: the view inside the footprint (and not in a hole
    # of it), the footprint inside the view, or the two apart.
    if any(_inside(own, *ring[0]) for own in polygons):
        return True
    return any(_contains(ring, *own[0][0]) for own in polygons if own and own[0])


@dataclass(frozen=True)
class StackState:
    """One image in the combined layer: drawn or not, and whether images over it cover it."""

    shown: bool
    #: Wholly under the pixel outlines of shown images over it: off unless somebody chose.
    covered: bool
    #: Off until somebody ticks it, whatever is over it (:attr:`Catalogue.starts_off`).
    starts_off: bool = False

    @property
    def by_itself(self) -> bool:
        """Whether the layer draws it when nobody has chosen."""
        return not (self.covered or self.starts_off)


#: ``covered(image, covers)``: whether the pixel outlines of ``covers`` hide all of
#: ``image``, within :data:`COVER_TOLERANCE_M`. ``covers`` are the shown images over it
#: whose outlines reach it, top first. The geometry lives outside the pure core.
CoverTest = Callable[[CaptureRecord, Sequence[CaptureRecord]], bool]


def _mosaic_assets(
    record: CaptureRecord, assets: Collection[str] = MOSAIC_ASSETS
) -> frozenset[str]:
    return frozenset(record.assets).intersection(assets)


def _placeable(record: CaptureRecord) -> bool:
    """Has a box, and not one wrapped across the antimeridian, which reads as the world."""
    return record.bounds is not None and record.bounds[2] - record.bounds[0] <= 180.0


class _Grid:
    """Boxes by quarter-degree cell, so finding the covers over an image is not quadratic.

    A box spanning more cells than :attr:`_MOST_CELLS` is kept aside and checked against
    everything instead, so no box costs more than that.
    """

    _CELL = 0.25
    _MOST_CELLS = 1024

    def __init__(self) -> None:
        self._cells: dict[tuple[int, int], list[int]] = {}
        self._items: list[CaptureRecord] = []
        self._large: list[int] = []

    def _span(self, box: Box) -> tuple[range, range]:
        cell = self._CELL
        return (
            range(math.floor(box[0] / cell), math.floor(box[2] / cell) + 1),
            range(math.floor(box[1] / cell), math.floor(box[3] / cell) + 1),
        )

    def add(self, record: CaptureRecord) -> None:
        assert record.bounds is not None
        columns, rows = self._span(record.bounds)
        index = len(self._items)
        self._items.append(record)
        if len(columns) * len(rows) > self._MOST_CELLS:
            self._large.append(index)
            return
        for i in columns:
            for j in rows:
                self._cells.setdefault((i, j), []).append(index)

    def meeting(self, box: Box) -> list[CaptureRecord]:
        """Records whose boxes meet ``box``, in the order they were added."""
        columns, rows = self._span(box)
        if len(columns) * len(rows) > self._MOST_CELLS:
            found = set(range(len(self._items)))
        else:
            found = {i for c in columns for r in rows for i in self._cells.get((c, r), ())}
            found.update(self._large)
        return [
            self._items[i]
            for i in sorted(found)
            if _meet(self._items[i].bounds, box)  # type: ignore[arg-type]
        ]


def resolve_stack(
    records: Iterable[CaptureRecord],
    choices: Mapping[str, bool],
    covered: CoverTest,
    *,
    unusable: Collection[str] = (),
    ranks: Mapping[str, int] | None = None,
    assets: Collection[str] = MOSAIC_ASSETS,
) -> dict[str, StackState]:
    """Which images the combined layer draws, by capture id.

    An image is drawn when somebody chose so (``choices``: ``True`` on, ``False`` off);
    otherwise unless the shown images over it cover it, or it is of a catalogue whose
    images start off (:attr:`CaptureRecord.starts_off`). Resolved from the top down, as
    in the web viewer, so an image's default depends only on itself and the images above
    it: turning off the image that covered another brings that one back.

    Only an image that can be drawn covers: shown, with a pixel outline, not ``unusable``
    (refused by the API), and holding every rendering of the combined layer the covered
    image has, so it covers it in the Visual layer and in the NIR layer alike.

    "Over" is the order drawn: ``ranks`` (:func:`stack_ranks`) when somebody dragged
    images into an order of their own, else newest on top. ``assets`` are the renderings
    the combined layer draws.
    """
    states: dict[str, StackState] = {}
    over = _Grid()
    for record in sorted(records, key=order_key(ranks), reverse=True):
        needs = _mosaic_assets(record, assets)
        is_covered = False
        if needs and _placeable(record):
            assert record.bounds is not None
            reaching = [
                above
                for above in over.meeting(record.bounds)
                # A catalog read while an image was being added can list one twice, and
                # an image is not under itself.
                if above.capture_id != record.capture_id and needs <= set(above.assets)
            ]
            is_covered = bool(reaching) and covered(record, reaching)
        state = StackState(shown=True, covered=is_covered, starts_off=record.starts_off)
        shown = choices.get(record.capture_id, state.by_itself)
        states[record.capture_id] = replace(state, shown=shown)
        if (
            shown
            and record.outline
            and record.shape
            and needs
            and _placeable(record)
            and record.capture_id not in unusable
        ):
            over.add(record)
    return states


@dataclass(frozen=True)
class TilePlan:
    """What one tile of the combined layer draws.

    ``records`` are the shown images meeting the tile, bottom first. When the pixel outline
    of ``records[cover]`` holds the whole tile, the images under it whose indices are in
    ``hidden`` cannot show there: they are not read for this tile unless that image itself
    cannot be drawn.
    """

    records: tuple[CaptureRecord, ...] = ()
    cover: int | None = None
    hidden: frozenset[int] = frozenset()


@dataclass(frozen=True)
class MosaicIndex:
    """The captures the combined layer draws, and in which order. Immutable: swapped whole.

    ``hidden`` are left out: turned off, covered by default, or refused. ``chosen`` were
    turned on by somebody although images over them cover them: such an image is read
    wherever it is in view, as before covers were worked out, even under an image that
    hides it in a tile. ``ranks`` is the order drawn (:func:`stack_ranks`); without it,
    newest on top (:func:`stack_key`).
    """

    records: tuple[CaptureRecord, ...] = ()
    hidden: frozenset[str] = frozenset()
    chosen: frozenset[str] = frozenset()
    ranks: Mapping[str, int] = field(default_factory=dict, compare=False)

    def _drawn(self, asset: str) -> list[CaptureRecord]:
        return [
            record
            for record in self.records
            if record.bounds is not None
            and asset in record.assets
            and record.capture_id not in self.hidden
        ]

    def covering(self, bounds: Box, asset: str) -> list[CaptureRecord]:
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
        return sorted(found, key=order_key(self.ranks))

    def tile(self, bounds: Box, asset: str) -> TilePlan:
        """What the tile at ``bounds`` (WGS84) draws: :class:`TilePlan`.

        From the top down, the first image whose pixel outline holds the tile, and a margin
        around it, hides every image under it there, apart from those somebody turned on.
        The margin is :data:`TILE_COVER_MARGIN_M` plus however far that outline's stored
        edges may lie from its pixels' edges (:attr:`CaptureRecord.drift`).
        """
        records = tuple(self.covering(bounds, asset))
        latitude = (bounds[1] + bounds[3]) / 2
        for index in range(len(records) - 1, 0, -1):
            record = records[index]
            if not record.outline or record.bounds is None:
                continue
            grown = _grow(bounds, *tolerance_at(latitude, TILE_COVER_MARGIN_M + record.drift))
            west, south, east, north = record.bounds
            if not (
                west <= grown[0] and south <= grown[1] and east >= grown[2] and north >= grown[3]
            ):
                continue
            # Inside one polygon of the outline: rings of two polygons that overlap,
            # counted together, would read their overlap as a hole.
            if any(shape_contains_box(polygon, grown) for polygon in record.polygons):
                hidden = frozenset(
                    below for below in range(index) if records[below].capture_id not in self.chosen
                )
                return TilePlan(records, index, hidden) if hidden else TilePlan(records)
        return TilePlan(records)

    def at(
        self, lon: float, lat: float, asset: str, *, skip: Collection[str] = ()
    ) -> CaptureRecord | None:
        """The shown capture drawn on top at a point, or ``None``.

        An image is at a point inside its footprint and outside the footprint's holes: a
        hole is where it has no pixels, so what shows there is the image under it. A
        footprint that is only a box counts everywhere in the box. Its corners may be
        empty, with an older image showing through, but nothing says where: most of a box
        is pixels, so the box's image is the better guess for a label's date.

        ``skip`` are shown images that cannot be drawn just now: what shows where one of
        them would be is the image under it.
        """
        for record in reversed(self.covering((lon, lat, lon, lat), asset) or []):
            if record.capture_id in skip:
                continue
            if record.shape:
                inside = any(_inside(polygon, lon, lat) for polygon in record.polygons)
            else:
                inside = not record.rings or any(_contains(ring, lon, lat) for ring in record.rings)
            if inside:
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


class TileUndrawn:
    """Which images each tile of the combined layer could not draw, as it was last drawn.

    What shows at a point is what the tile there drew. An image that could not be drawn
    in one tile, or in one rendering, is still the image on top where another tile drew
    it, so this is asked tile by tile. Small and in memory; the tiles longest unasked for
    are dropped first. Cleared, like :class:`TileMemory`, whenever what the layer shows
    changes.
    """

    def __init__(self, most: int = 4096) -> None:
        self._most = most
        self._lock = threading.Lock()
        self._tiles: OrderedDict[TileRef, tuple[int, frozenset[str]]] = OrderedDict()
        self._asked = 0

    def put(self, tile: TileRef, undrawn: Iterable[str]) -> None:
        """``tile`` was drawn just now, without the images ``undrawn`` (capture ids)."""
        with self._lock:
            self._asked += 1
            self._tiles[tile] = (self._asked, frozenset(undrawn))
            self._tiles.move_to_end(tile)
            while len(self._tiles) > self._most:
                self._tiles.popitem(last=False)

    def touch(self, tile: TileRef) -> None:
        """``tile`` was served again as it was drawn: it is the one asked for last there."""
        with self._lock:
            found = self._tiles.get(tile)
            if found is not None:
                self._asked += 1
                self._tiles[tile] = (self._asked, found[1])
                self._tiles.move_to_end(tile)

    def at(
        self,
        lon: float,
        lat: float,
        asset: str,
        generation: int,
        zoom: int | None = None,
    ) -> frozenset[str] | None:
        """The images the tile over a point could not draw, or ``None`` when no tile there
        is known.

        Tiles of several zooms may hold the point. The one on the map is the one at the
        zoom the view is drawn from (``zoom``, :func:`zoom_drawn`), whenever it was asked
        for: QGIS keeps the tiles it has drawn, and draws a zoom it comes back to without
        asking for them again. With no tile known at that zoom, the nearest zoom that has
        one, which is what QGIS shows until the right one arrives. With no ``zoom`` given,
        or two zooms as near, the tile asked for last.
        """
        best: tuple[int, int, frozenset[str]] | None = None
        with self._lock:
            for z in range(MOSAIC_MIN_ZOOM, MOSAIC_MAX_ZOOM + 1):
                x, y = tile_at(lon, lat, z)
                found = self._tiles.get(TileRef(asset, generation, z, x, y))
                if found is None:
                    continue
                away = abs(z - zoom) if zoom is not None else 0
                if best is None or (away, -found[0]) < (best[0], -best[1]):
                    best = (away, found[0], found[1])
        return best[2] if best is not None else None

    def clear(self) -> None:
        with self._lock:
            self._tiles.clear()
