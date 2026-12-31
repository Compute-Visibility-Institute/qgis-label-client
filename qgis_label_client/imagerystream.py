"""Streaming the imagery library into QGIS, and showing where it is.

THE MOVING PARTS

* :class:`~.core.imageryproxy.ImageryProxy` -- a loopback HTTP server. Streamed raster
  layers are ordinary GDAL layers reading ``/vsicurl/http://127.0.0.1:<port>/<token>/...``.
* :class:`~.core.streaming.StreamService` -- serves each byte range GDAL asks for from the
  :class:`~.core.chunkcache.ChunkCache` on disk, fetching the missing chunks from storage
  through signed URLs the API mints for the signed-in account.
* :class:`ImageryStreaming` (here) -- starts those lazily, tells them who is signed in,
  rewrites streamed sources in project files, builds the streamed layers, and empties
  everything on sign-out.
* :class:`ImageryStack` (here) -- the combined layer, the footprints layer and the
  Images in view list. One stack for every image: the purchased imagery and the
  PlanetScope images people requested in the web viewer, which the server keeps in a
  catalogue of their own and the plugin reads beside the other.

WHAT IS DOWNLOADED

Never a whole image. GDAL reads the COG header, chooses the pyramid level that matches
the zoom and reads only the tiles in view; those ranges are all that reaches the disk
cache, which is capped (1 GB by default) and evicts least-recently-used chunks. A layer
whose pyramid is too shallow to be read cheaply from far away is limited to the scales
where it is (:func:`~.core.imagerysource.zoom_out_limit`). In the combined layer, an image
wholly under newer images is not read at all until somebody turns it on
(:func:`~.core.imagerysource.resolve_stack`, :mod:`.imagerycover`), and a tile inside one
image's pixel outline reads nothing under it. An image that cannot be drawn hides
nothing: what is under it is drawn until it can be drawn again. "Over" and "under" follow
the order drawn, which somebody may change by dragging rows of the panel's Images in view
list (:func:`~.core.imagerysource.stack_order`, :mod:`.core.imagerylist`).

THREADS, AND THE MAIN THREAD IN PARTICULAR

QGIS opens raster layers on its main thread, and GDAL's open waits for the proxy. So every
open this module starts is prepared first in a task -- access confirmed, header cached --
and only then handed to QGIS; a saved project's layers open from the cache, with access
confirmed in the background. Storage and API requests run on small pools of long-lived
threads, so each keeps one ``QgsNetworkAccessManager``: the user's proxy settings,
certificate exceptions and the authentication database apply as they do everywhere else
in the plugin. Everything that touches layers or widgets runs on the main thread.
"""

from __future__ import annotations

import hashlib
import math
import threading
import time
import zipfile
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCentroidFillSymbolLayer,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsDataProvider,
    QgsDataSourceUri,
    QgsFeature,
    QgsFeatureRequest,
    QgsFillSymbol,
    QgsGeometry,
    QgsLayerTreeLayer,
    QgsMarkerSymbol,
    QgsNetworkAccessManager,
    QgsPathResolver,
    QgsPointXY,
    QgsProject,
    QgsProperty,
    QgsRasterLayer,
    QgsRectangle,
    QgsSingleSymbolRenderer,
    QgsSymbolLayer,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QByteArray, QEventLoop, QObject, QTimer, QUrl, pyqtSignal, pyqtSlot
from qgis.PyQt.QtNetwork import QNetworkRequest
from qgis.PyQt.QtXml import QDomDocument

from . import auth, client, imagerycover, imagerymosaic, netreset, network, validtime
from .core import imagerylist, imagetone
from .core import imagerysource as rules
from .core.assets import ASSET_KEY_PROPERTY, CAPTURED_AT_PROPERTY
from .core.chunkcache import ChunkCache
from .core.errors import BackendError
from .core.imageryproxy import ImageryProxy
from .core.imagerysource import STREAM_LIMIT, CaptureRecord, TileRef
from .core.streaming import (
    AssetRef,
    ClosedError,
    Grant,
    NotFoundError,
    NotPermittedError,
    NotSignedInError,
    StreamError,
    StreamService,
    Upstream,
    UpstreamFailedError,
    content_range_total,
)
from .core.validtime import CaptureRef
from .log import log, log_warning

#: Requested lifetime of one signed URL. Renewed five minutes before it runs out.
SIGNED_URL_TTL_S = 3600

#: Long-lived threads for storage and API requests, and for background confirmations.
FETCH_WORKERS = 6
CONFIRM_WORKERS = 4

#: Per storage request, at most. Always kept below QGIS's own network timeout: QGIS logs
#: the full URL of a request it times out itself, and this URL carries a signature.
STORAGE_TIMEOUT_MS = 45_000


def _storage_timeout_ms() -> int:
    try:
        qgis_timeout = int(QgsNetworkAccessManager.timeout())
    except (TypeError, ValueError):
        qgis_timeout = 0
    if qgis_timeout <= 0:
        return STORAGE_TIMEOUT_MS
    return max(1_000, min(STORAGE_TIMEOUT_MS, qgis_timeout - 5_000))


#: Most footprints one selection may stream at once.
SELECTION_LIMIT = 20

#: Catalog paging for the footprints layer.
FOOTPRINT_PAGE = 200
FOOTPRINT_MAX_PAGES = 50

#: Where the chunk cache lives, under the QGIS profile.
CACHE_DIRECTORY = ("cvi-label-client", "imagery-cache")

#: The group every imagery layer goes into.
GROUP_PROPERTY = "cvi/imagery_group"
GROUP_NAME = "CVI imagery"

#: QGIS's own flag: do not warn about this scratch layer's contents on project close.
#: The footprints are re-read from the server whenever the project opens.
_SKIP_MEMORY_CHECK = "skipMemoryLayersCheck"

_FOOTPRINT_FIELDS = (
    ("capture_id", "string"),
    ("stac_id", "string"),
    ("title", "string"),
    ("acquired_utc", "string"),
    ("supplier", "string"),
    ("platform", "string"),
    ("gsd_m", "double"),
    ("assets", "string"),
    # 1 while the image is drawn in the combined layer, 0 once left out of it.
    ("shown", "integer"),
    # Which catalogue lists it (core.imagerysource.Catalogue.key): its outline's colour.
    ("source", "string"),
)

#: Where choices about images are remembered: in the project, beside its layers. Images
#: somebody left out, images somebody turned on although newer images cover them, and the
#: order somebody dragged images into (top first; see core.imagerysource.stack_order).
_PROJECT_SCOPE = "cvi-label-client"

#: How long the view must stay still before "Images in view" is listed again, so a pan
#: or a zoom redraws the list once rather than at every step.
VIEW_LIST_DELAY_MS = 400

#: How long an image adjustment must stay as it is before the layer is drawn with it, so a
#: slider being dragged draws it where the drag pauses rather than at every step.
ADJUST_DELAY_MS = 200

#: Seconds a tile waits, for all its images together, for the balance Auto draws them with.
#: Then it is drawn without. Far below QGIS's network timeout (a minute, unless somebody
#: set another), after which the tile would be blank.
_BALANCE_WAIT_S = 10.0

#: Wait before the images Auto balance has no balance for, because their small copy could
#: not be read, are read again (:data:`~.core.imagetone.BALANCE_TRIES` times).
_BALANCE_RETRY_MS = 30_000

#: Wait before the layer is drawn again with a balance found after its image was drawn
#: without, so that it is drawn once for the images found at about the same time.
_BALANCE_FOUND_MS = 500

#: Bytes of images kept as read for the tiles of the combined layer, 256 KB for each image
#: in each tile, so that an adjustment is drawn without GDAL reading anything again. About
#: a screen of 5120 x 2880 pixels, four images deep.
_PICTURE_BYTES = 256 * 1024 * 1024

#: Points given along each side of the map view when its outline is expressed in degrees:
#: a side straight on the map is not straight in degrees.
VIEW_SIDE_POINTS = 8

#: What QGIS asks a layer for, when it draws it in another projection than the layer's
#: own, is coarser than the view by this much: measured in QGIS 3.44, whatever the view's
#: size, rotation or projection. It decides which zoom a view just between two is drawn
#: from (:meth:`ImageryStreaming._view_zoom`).
_REPROJECTED_COARSER = 1.125

#: Footprints get a marker at their centre when zoomed out past this scale, so a 3 km
#: scene is still findable on a map of the whole country.
_MARKER_SCALE = 250_000

#: Wait before retrying layers that failed to open on a server error.
_RECONNECT_DELAY_MS = 30_000

#: What the warning that streamed imagery was refused is remembered under: one for the
#: sign-in, not one for each image it was refused.
_REFUSAL = (403, "")


def _unread(key: str) -> tuple[int, str]:
    """What the warning that a catalogue could not be listed is remembered under, by the
    catalogue's key. Said once an hour while it stays unread without anybody asking,
    and anew once it has been read, and to the next sign-in."""
    return (0, f"catalog:{key}")


#: Wait before the combined layer tries again an image it could not draw, and the longest
#: that wait grows to: doubled each time the image is tried again and fails again, so an
#: image that stays broken is not retried, and the layer not redrawn, every half minute
#: for as long as QGIS is open. The wait is each image's own, and so is the moment it is
#: tried again: one that fails for the first time, or anew after it was drawn, waits the
#: half minute, whatever other images are waiting for.
_RETRY_DELAY_MS = 30_000
_RETRY_DELAY_MAX_MS = 15 * 60_000

#: An image whose wait is nearly over when another's ends is tried at that retry: within
#: this long of it, or within this part of the image's own wait where that is longer (five
#: minutes of a quarter of an hour). Images that failed together are so tried together,
#: and the layer is drawn again once, not once for each. And images that failed minutes
#: apart, in an outage that lasts, fall into step as their waits grow: every retry draws
#: the whole layer again, and a retry for each image would do that all the time.
_RETRY_TOGETHER_S = 10.0
_RETRY_TOGETHER_PART = 3

#: No retry timer runs longer than this before the waits are looked at again. Qt's timers
#: stand still while the computer sleeps, and the waits do not (:class:`_Clock`): a wait
#: that ended in the night is found to be over this long after waking, at the latest.
_RETRY_CHECK_MS = 60_000

#: An image that a tile has drawn since it was tried again, and that fails in a tile asked
#: for later than this after that retry, fails anew. Sooner, it has stayed broken: drawn
#: in one tile and failing in another.
_STILL_BROKEN_S = 300

#: An image no tile has drawn since it was tried again has stayed broken, however late
#: its failure is heard of: a read that hangs takes minutes to give up, and other tiles
#: wait their turn behind it. Unless the tile that fails was asked for later than this
#: after the retry. No tile asked for the image in all that time, out of view as it was,
#: so nothing says how the retry went: the failure is a new one, and waits the half
#: minute. Far longer than a read takes to give up (three tries of a minute each): a
#: tile that tells how the retry itself went is always asked for sooner.
_UNASKED_S = 15 * 60


def _delay_ms(count: int) -> int:
    """The wait of an image tried again and failing again ``count`` times running."""
    return min(_RETRY_DELAY_MS * 2 ** min(count, 16), _RETRY_DELAY_MAX_MS)


def _together_s(count: int) -> float:
    """How long before its own wait ends such an image is tried at another's retry."""
    return max(_RETRY_TOGETHER_S, _delay_ms(count) / 1000.0 / _RETRY_TOGETHER_PART)


#: The wall clock running ahead of the monotonic one by more than this, from one reading
#: to the next, is the computer having slept. Less is the two clocks drifting apart.
_ASLEEP_S = 5.0


class _Clock:
    """Seconds that never go back, and go on while the computer sleeps.

    ``time.monotonic`` stops while a Mac or a Linux machine is asleep: by it, a failure
    the morning after comes a minute after last evening's retry. The wall clock goes on,
    but can be set back. So this is the monotonic clock, plus every stretch the wall
    clock ran ahead of it between two readings. A wall clock set back adds nothing; one
    set forward passes for sleep, which ends the waits sooner and does no harm.
    """

    def __init__(
        self,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self._monotonic = monotonic
        self._wall = wall
        self._lock = threading.Lock()
        self._read = (monotonic(), wall())
        self._asleep = 0.0

    def __call__(self) -> float:
        with self._lock:
            now, wall = self._monotonic(), self._wall()
            ahead = (wall - self._read[1]) - (now - self._read[0])
            if ahead > _ASLEEP_S:
                self._asleep += ahead
            self._read = (now, wall)
            return now + self._asleep


#: How often the catalog is read from the top when an image is added while it is read.
CATALOG_READS = 2

#: GDAL settings for the proxy's URLs only (path-specific, never global).
_GDAL_OPTIONS = {
    # No directory listing, so no probing for .aux.xml/.ovr/.msk sidecars that do not exist.
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    # Loopback must never be sent to a configured HTTP proxy. Empty disables it for curl.
    "GDAL_HTTP_PROXY": "",
    "GDAL_HTTP_TIMEOUT": "60",
    "GDAL_HTTP_MAX_RETRY": "2",
    "GDAL_HTTP_RETRY_DELAY": "1",
}


# --- storage ------------------------------------------------------------------------------


def fetch_range(url: str, first: int, last: int) -> Upstream:
    """One range request to storage, through the QGIS network stack. Pool thread only.

    Not through ``QgsBlockingNetworkRequest``: that logs a failed request's error text,
    which quotes the full URL -- and this URL is a credential. Going to the network
    manager directly keeps the proxy settings, certificate exceptions and SSL handling,
    and leaves the wording of failures to this function. No ``authcfg``: the signed URL
    is the credential, and the API's bearer token must never be sent to storage. The
    response is kept out of QGIS's HTTP cache -- the chunk cache is the only place
    streamed bytes are written, so clearing it clears them.
    """
    netreset.drop_stale_connections()
    request = QNetworkRequest(QUrl.fromEncoded(QByteArray(url.encode("ascii"))))
    request.setRawHeader(b"Range", f"bytes={first}-{last}".encode("ascii"))
    request.setRawHeader(b"User-Agent", network.USER_AGENT.encode("ascii"))
    request.setAttribute(QNetworkRequest.Attribute.CacheSaveControlAttribute, False)
    request.setAttribute(
        QNetworkRequest.Attribute.CacheLoadControlAttribute,
        QNetworkRequest.CacheLoadControl.AlwaysNetwork,
    )
    request.setTransferTimeout(_storage_timeout_ms())
    reply = QgsNetworkAccessManager.instance().get(request)
    try:
        if not reply.isFinished():
            loop = QEventLoop()
            reply.finished.connect(loop.quit)
            loop.exec()
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        status = int(status) if status is not None else 0
        if not status:
            raise UpstreamFailedError(
                "Could not reach imagery storage: "
                + rules.scrub(reply.errorString() or "no response")
            )

        def header(name: bytes) -> str:
            return bytes(reply.rawHeader(name)).decode("ascii", errors="replace").strip()

        return Upstream(
            status=status,
            body=bytes(reply.readAll()) if status in (200, 206) else b"",
            total=content_range_total(header(b"Content-Range")),
            version=header(b"x-goog-generation") or header(b"ETag"),
        )
    finally:
        reply.deleteLater()


# --- GDAL --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Probe:
    width: int
    height: int
    overviews: tuple[tuple[int, int], ...]
    pixel_size_m: float | None


def probe(source: str) -> Probe:
    """Open a streamed source with GDAL off the main thread, and warm what QGIS reads first.

    QGIS opens a raster layer -- and computes its default contrast stretch from the
    coarsest pyramid level -- on the main thread. Doing both here first puts the header
    and that level in the caches, so adding the layer does not freeze the window.
    """
    from osgeo import gdal

    try:
        dataset = gdal.OpenEx(source, gdal.OF_RASTER | gdal.OF_READONLY)
    except RuntimeError as exc:  # raised instead of None when GDAL exceptions are on
        raise StreamError(rules.scrub(str(exc))) from None
    if dataset is None:
        raise StreamError(rules.scrub(gdal.GetLastErrorMsg() or "GDAL could not open it."))
    try:
        width, height = dataset.RasterXSize, dataset.RasterYSize
        band = dataset.GetRasterBand(1)
        overviews = tuple(
            (band.GetOverview(i).XSize, band.GetOverview(i).YSize)
            for i in range(band.GetOverviewCount())
        )
        pixel: float | None = None
        geo = dataset.GetGeoTransform(can_return_null=True)
        if geo:
            size = abs(geo[1])
            srs = dataset.GetSpatialRef()
            if srs is not None and srs.IsGeographic():
                pixel = size * 111_320.0
            elif srs is not None and srs.IsProjected():
                pixel = size * srs.GetLinearUnits()
            else:
                pixel = size
        levels = [*overviews, (width, height)]
        coarse_w, coarse_h = min(levels, key=lambda level: level[0] * level[1])
        if coarse_w * coarse_h <= 1024 * 1024:
            with suppress(RuntimeError):
                dataset.ReadRaster(0, 0, width, height, buf_xsize=coarse_w, buf_ysize=coarse_h)
        return Probe(width, height, overviews, pixel)
    finally:
        dataset = None


def _gdal():
    try:
        from osgeo import gdal
    except ImportError:
        return None
    return gdal


def _configure_gdal(prefix: str) -> None:
    gdal = _gdal()
    if gdal is None:
        return
    setter = getattr(gdal, "SetPathSpecificOption", None) or getattr(gdal, "SetCredential", None)
    if setter is None:
        return
    for key, value in _GDAL_OPTIONS.items():
        with suppress(Exception):
            setter("/vsicurl/" + prefix, key, value)


def _forget_gdal(prefix: str, *, options: bool = False) -> None:
    """Drop GDAL's in-memory cache for the proxy's URLs: bytes, sizes, and failed opens."""
    gdal = _gdal()
    if gdal is None or not prefix:
        return
    with suppress(Exception):
        gdal.VSICurlPartialClearCache("/vsicurl/" + prefix)
    if options:
        clear = getattr(gdal, "ClearPathSpecificOptions", None) or getattr(
            gdal, "ClearCredentials", None
        )
        if clear is not None:
            with suppress(Exception):
                clear("/vsicurl/" + prefix)


def _forget_gdal_images(proxy, capture_ids: Iterable[str]) -> None:
    """The same for these images only, in every rendering. Not for the others: one that
    could not be opened, and is waiting its turn to be tried again, is read again by the
    next tile over it as soon as GDAL forgets that it failed."""
    for capture_id in capture_ids:
        _forget_gdal(rules.capture_url(proxy.port, proxy.token, capture_id))


# --- the main-thread side -------------------------------------------------------------------


class _Relay(QObject):
    """Carries a proxy-thread problem to the main thread (queued, by thread affinity)."""

    problem = pyqtSignal(str, str, int, str)
    #: Capture ids, comma separated, of images a tile of the combined layer could not
    #: draw, and when that tile was asked for (seconds of the stream's clock).
    undrawn = pyqtSignal(str, float)
    #: The same for images that had been tried again and that a tile has now drawn.
    drawn = pyqtSignal(str, float)
    #: An image is drawn without Auto's balance, which could not be read.
    unbalanced = pyqtSignal()
    #: Auto's balance was found of an image that is drawn without it.
    balanced = pyqtSignal()

    def __init__(self, callback, undrawn=None, drawn=None, unbalanced=None, balanced=None) -> None:
        super().__init__()
        self._callback = callback
        self._undrawn = undrawn
        self._drawn = drawn
        self._unbalanced = unbalanced
        self._balanced = balanced
        self.problem.connect(self._deliver)
        self.undrawn.connect(self._deliver_undrawn)
        self.drawn.connect(self._deliver_drawn)
        self.unbalanced.connect(self._deliver_unbalanced)
        self.balanced.connect(self._deliver_balanced)

    @pyqtSlot(str, str, int, str)
    def _deliver(self, capture_id: str, asset: str, status: int, message: str) -> None:
        self._callback(capture_id, asset, status, message)

    @pyqtSlot(str, float)
    def _deliver_undrawn(self, capture_ids: str, started: float) -> None:
        if self._undrawn is not None:
            self._undrawn(capture_ids, started)

    @pyqtSlot(str, float)
    def _deliver_drawn(self, capture_ids: str, started: float) -> None:
        if self._drawn is not None:
            self._drawn(capture_ids, started)

    @pyqtSlot()
    def _deliver_unbalanced(self) -> None:
        if self._unbalanced is not None:
            self._unbalanced()

    @pyqtSlot()
    def _deliver_balanced(self) -> None:
        if self._balanced is not None:
            self._balanced()


@dataclass(frozen=True)
class _Identity:
    base_url: str
    authcfg: str
    account: str
    signed_urls_path: str
    catalog_path: str
    #: The catalogue of the PlanetScope images people requested.
    planetscope_catalog_path: str = "v1/imagery/planetscope/catalog"

    def catalog(self, catalogue: rules.Catalogue) -> str:
        """The API path of one catalogue."""
        if catalogue is rules.PLANETSCOPE:
            return self.planetscope_catalog_path
        return self.catalog_path

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.base_url, self.account, self.authcfg)

    @property
    def owner(self) -> str:
        """Who the chunk cache belongs to: one account on one backend, hashed."""
        text = f"{self.base_url}\n{self.account}"
        return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _Wait:
    """A failing image's wait to be tried again."""

    #: How many times running it was tried again and failed again: what the wait grows with.
    count: int
    #: When it is tried again (seconds of the stream's clock).
    due: float


@dataclass(frozen=True)
class _Trial:
    """An image that was tried again and has not been heard to fail since."""

    #: When it was tried again (seconds of the stream's clock).
    at: float
    #: The count it had (:class:`_Wait`), kept in case it fails again.
    count: int
    #: Whether a tile asked for since then has drawn it.
    drawn: bool = False


def _flag(layer, name: str) -> bool:
    getter = getattr(layer, "customProperty", None)
    if getter is None:
        return False
    value = getter(name, False)
    return value is True or (isinstance(value, str) and value.lower() == "true")


def streamed_layers(project: QgsProject | None = None) -> list[tuple[QgsRasterLayer, AssetRef]]:
    """Every layer in the project that streams through this plugin, with its asset."""
    project = QgsProject.instance() if project is None else project
    found = []
    for layer in project.mapLayers().values():
        source = getattr(layer, "source", None)
        ref = rules.parse_source(source()) if callable(source) else None
        if ref is not None and layer.type() == Qgis.LayerType.Raster:
            found.append((layer, ref))
    return found


def _usable(layer) -> bool:
    """A layer that opened and whose provider still has its dataset."""
    if not layer.isValid():
        return False
    provider = layer.dataProvider()
    return provider is not None and provider.isValid()


def _mosaic_asset(layer) -> str:
    """The rendering a combined layer draws; empty for any other layer."""
    getter = getattr(layer, "customProperty", None)
    value = getter(rules.MOSAIC_PROPERTY, "") if getter is not None else ""
    return value if isinstance(value, str) else ""


def mosaic_layers(project: QgsProject | None = None) -> list[QgsRasterLayer]:
    """The combined layers in the project, one per rendering."""
    project = QgsProject.instance() if project is None else project
    return [layer for layer in project.mapLayers().values() if _mosaic_asset(layer)]


def legacy_layers(project: QgsProject | None = None) -> list:
    """The layers version 0.6.0 drew the PlanetScope images in by themselves: their own
    combined layer and footprints layer (:data:`~.core.imagerysource.LEGACY_LAYER_PROPERTIES`)."""
    project = QgsProject.instance() if project is None else project
    found = []
    for layer in project.mapLayers().values():
        getter = getattr(layer, "customProperty", None)
        if getter is not None and any(getter(name, "") for name in rules.LEGACY_LAYER_PROPERTIES):
            found.append(layer)
    return found


def _instant(text: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def footprints_layer(project: QgsProject | None = None) -> QgsVectorLayer | None:
    """The footprints layer, if the project has it."""
    project = QgsProject.instance() if project is None else project
    for layer in project.mapLayers().values():
        if _flag(layer, rules.FOOTPRINTS_PROPERTY):
            return layer
    return None


def _record_from_feature(feature) -> CaptureRecord | None:
    def text(name: str) -> str:
        try:
            value = feature[name]
        except KeyError:
            # A footprints layer from before it had this column.
            return ""
        if value is None or _is_null(value):
            return ""
        return str(value).strip()

    capture_id = text("capture_id").lower()
    if not rules.valid_capture_id(capture_id):
        return None
    gsd = feature["gsd_m"]
    return CaptureRecord(
        capture_id=capture_id,
        stac_id=text("stac_id"),
        title=text("title"),
        acquired=text("acquired_utc"),
        supplier=text("supplier"),
        platform=text("platform"),
        gsd=float(gsd) if isinstance(gsd, (int, float)) else None,
        assets=tuple(part for part in text("assets").split(",") if part),
        source=text("source") or rules.PURCHASED.key,
    )


def _is_null(value) -> bool:
    try:
        from qgis.core import QgsVariantUtils

        return bool(QgsVariantUtils.isNull(value))
    except Exception:  # noqa: BLE001 - an unknown value is simply not null
        return False


def _style_of(layer) -> QDomDocument | None:
    """The layer's style, so a re-point cannot quietly reset a NIR band combination.

    A layer that failed to open with its project has no live renderer to export; its
    saved one is in the project XML QGIS kept for it, and is rebuilt from there.
    """
    document = QDomDocument()
    if layer.isValid():
        layer.exportNamedStyle(document)
        return document
    getter = getattr(layer, "originalXmlProperties", None)
    text = rules.style_from_layer_xml(getter() if callable(getter) else "", Qgis.version())
    if not text:
        return None
    document.setContent(text)
    return document if document.documentElement().tagName() == "qgis" else None


def _project_text(path: str) -> str:
    """A project file's XML, from a .qgs or the .qgs inside a .qgz; empty if unreadable."""
    if not path:
        return ""
    try:
        if path.lower().endswith(".qgz"):
            with zipfile.ZipFile(path) as archive:
                names = [name for name in archive.namelist() if name.lower().endswith(".qgs")]
                if not names:
                    return ""
                return archive.read(names[0]).decode("utf-8", errors="replace")
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except (OSError, zipfile.BadZipFile, KeyError):
        return ""


def _repoint(layer, source: str, style: QDomDocument | None) -> bool:
    layer.setDataSource(source, layer.name(), "gdal", QgsDataProvider.ProviderOptions())
    if not layer.isValid():
        return False
    if style is not None:
        restored, message = layer.importNamedStyle(style)
        if not restored:
            log_warning(f"Renderer not restored on {layer.name()!r}: {message}")
    layer.triggerRepaint()
    return True


class ImageryStreaming:
    """Owns the proxy, the cache and the imagery layers for one plugin load.

    What the combined layer draws -- the catalog, the choices, the footprints and the
    list in the panel -- is its :class:`ImageryStack`'s: :attr:`stack`.
    """

    def __init__(self, plugin) -> None:
        self.plugin = plugin
        #: The clock the combined layer's retries go by: seconds that go on through sleep.
        self._clock: Callable[[], float] = _Clock()
        self._lock = threading.Lock()
        self._identity: _Identity | None = None
        self._cache_store: ChunkCache | None = None
        self._service: StreamService | None = None
        self._proxy: ImageryProxy | None = None
        self._pools: list[ThreadPoolExecutor] = []
        self._relay: _Relay | None = None
        self._seen: dict[tuple[int, str], float] = {}
        self._renewal_asked_at = 0.0
        self._needs_reconnect = False
        self._reconnect_scheduled = False
        #: Styles of layers closed on sign-out, restored when they reopen.
        self._styles: dict[str, QDomDocument] = {}
        #: Layer ids being reopened by a task, so two tasks never race on one layer, and
        #: ids asked for meanwhile, reopened when that task ends.
        self._reopening: set[str] = set()
        self._reopen_queued: set[str] = set()
        # Images are known by capture id, which is one image in whichever catalogue
        # lists it: refused by the server, or failing.
        self._refused: set[str] = set()
        #: Images a tile could not draw, for a reason that may pass: they hide nothing
        #: until they are tried again. Swapped whole; the proxy's threads read it.
        self._failing: frozenset[str] = frozenset()
        #: Each failing image's own wait: how often it has failed running, and when it
        #: is tried again (by :attr:`_clock`, as every time below).
        self._waits: dict[str, _Wait] = {}
        #: The images tried again and not heard to fail since. Swapped whole; the proxy's
        #: threads read it.
        self._tried: dict[str, _Trial] = {}
        #: A tile asked for before this says nothing of what fails now: every image was
        #: tried afresh then.
        self._afresh_at = 0.0
        #: When the pending retry is due, or ``None`` with none pending; and which timer
        #: is the one to act, so that a retry brought forward leaves the later timer it
        #: replaces with nothing to do.
        self._retry_due: float | None = None
        self._retry_turn = 0
        self._rebuild_scheduled = False
        #: The images refused or found failing since the stack was last worked out for
        #: them: what the rebuild that is scheduled is for.
        self._rebuild_for: set[str] = set()
        #: Makes what answers which images cover which, for one catalog as read.
        self._cover_factory: Callable[[], rules.CoverTest] = imagerycover.CoverCheck
        #: The one combined layer: the purchased imagery and the PlanetScope images
        #: people requested, in one order.
        self.stack = ImageryStack(self)
        #: "Images in view": the timer that waits for the view to settle.
        self._view_timer: QTimer | None = None
        self.closed = False

    # --- lifecycle ---------------------------------------------------------------------

    def install(self) -> None:
        self._relay = _Relay(
            self._on_problem,
            self._on_undrawn,
            self._on_drawn,
            self.stack._on_unbalanced,
            self.stack._on_balanced,
        )
        teardown = self.plugin.teardown
        reader = QgsPathResolver.setPathPreprocessor(self._read_source)
        teardown.add(
            "imagery source preprocessor", lambda: QgsPathResolver.removePathPreprocessor(reader)
        )
        writer = QgsPathResolver.setPathWriter(self._write_source)
        teardown.add("imagery source writer", lambda: QgsPathResolver.removePathWriter(writer))
        # A label drawn over the combined layer takes its date from the image under the
        # view, which only this module knows.
        validtime.set_mosaic_resolver(self._capture_in_view)
        teardown.add("imagery valid-time source", lambda: validtime.set_mosaic_resolver(None))
        # "Images in view" follows the map: listed again once the view settles, and its
        # rows selected with the footprints selected on the map.
        timer = QTimer()
        timer.setSingleShot(True)
        timer.setInterval(VIEW_LIST_DELAY_MS)
        timer.timeout.connect(self.refresh_view_list)
        self._view_timer = timer
        adjusting = QTimer()
        adjusting.setSingleShot(True)
        adjusting.setInterval(ADJUST_DELAY_MS)
        adjusting.timeout.connect(self.stack._draw_adjusted)
        self.stack._adjust_timer = adjusting
        canvas = self._canvas()
        if canvas is not None:
            canvas.extentsChanged.connect(self._view_changed)
            teardown.add(
                "imagery list view changes",
                lambda: canvas.extentsChanged.disconnect(self._view_changed),
            )
            canvas.selectionChanged.connect(self._map_selection_changed)
            teardown.add(
                "imagery list footprint selection",
                lambda: canvas.selectionChanged.disconnect(self._map_selection_changed),
            )
        # A row says when its image is in none of the combined layers in the project:
        # with one of them removed, that is asked again.
        project = QgsProject.instance()
        project.layersRemoved.connect(self._layers_removed)
        teardown.add(
            "imagery list layer removals",
            lambda: project.layersRemoved.disconnect(self._layers_removed),
        )
        # The panel's opacity slider is the combined layers' own opacity, which QGIS sets
        # in places of its own too.
        project.layersAdded.connect(self.stack._watch_opacity)
        teardown.add(
            "imagery opacity on added layers",
            lambda: project.layersAdded.disconnect(self.stack._watch_opacity),
        )
        self.stack._watch_opacity(self.stack.mosaic_layers())
        teardown.add("imagery opacity changes", self.stack._unwatch_opacity)
        # The plugin may be loaded into a project that is already open -- enabled,
        # upgraded, reloaded -- and no readProject follows to bring its choices.
        self.stack._load_choices()
        self.stack._load_adjustments()
        self._drop_legacy_layers()
        self.update_identity()
        self._rebase_open_layers()
        self.refresh_cache_label()
        self.refresh_view_list()

    def close(self) -> None:
        self.closed = True
        timer, self._view_timer = self._view_timer, None
        if timer is not None:
            timer.stop()
        adjusting, self.stack._adjust_timer = self.stack._adjust_timer, None
        if adjusting is not None:
            adjusting.stop()
        with self._lock:
            proxy, self._proxy = self._proxy, None
            service, self._service = self._service, None
            pools, self._pools = self._pools, []
        if service is not None:
            service.close()
        if proxy is not None:
            _forget_gdal(proxy.prefix, options=True)
            proxy.close()
        for pool in pools:
            pool.shutdown(wait=False, cancel_futures=True)
        self._relay = None
        self._reopening.clear()
        self._reopen_queued.clear()
        self.stack._tiles.clear()
        self.stack._forget_pictures()

    def _cache(self) -> ChunkCache:
        """The one cache instance, so its index is scanned from disk once per load."""
        with self._lock:
            if self._cache_store is None:
                megabytes = max(0, int(self.plugin.settings.get("imagery_cache_mb")))
                self._cache_store = ChunkCache(
                    Path(QgsApplication.qgisSettingsDirPath()).joinpath(*CACHE_DIRECTORY),
                    budget_bytes=megabytes * 1024 * 1024,
                )
            return self._cache_store

    def ensure_started(self) -> ImageryProxy:
        """Start the fetch pools, the service and the proxy, once. Any thread."""
        cache = self._cache()
        with self._lock:
            if self.closed:
                raise StreamError("The plugin is unloading.")
            if self._proxy is not None:
                return self._proxy
            fetch_pool = ThreadPoolExecutor(FETCH_WORKERS, thread_name_prefix="cvi-imagery-fetch")
            # Separate from the fetch pool: a confirmation waits on fetches, and must never
            # hold a fetch thread while doing so.
            confirm_pool = ThreadPoolExecutor(
                CONFIRM_WORKERS, thread_name_prefix="cvi-imagery-confirm"
            )

            def sign(ref: AssetRef) -> Grant:
                return fetch_pool.submit(self._sign, ref).result()

            def fetch(url: str, first: int, last: int) -> Upstream:
                return fetch_pool.submit(fetch_range, url, first, last).result()

            service = StreamService(
                cache,
                sign,
                fetch,
                signed_in=lambda: self._current() is not None,
                spawn=confirm_pool.submit,
                on_problem=self._problem_from_thread,
            )
            proxy = ImageryProxy(
                service, on_problem=self._problem_from_thread, tiles=self._render_tile
            )
            # Before the proxy is published: nothing may open a layer without these.
            _configure_gdal(proxy.prefix)
            self._pools = [fetch_pool, confirm_pool]
            self._service, self._proxy = service, proxy
            identity = self._identity
        if identity is not None:
            cache.bind_owner(identity.owner)
        log("Imagery streaming started on a local port.")
        return proxy

    # --- identity --------------------------------------------------------------------------

    def update_identity(self, *, signed_in: bool = False) -> None:
        """Re-read who is signed in. Main thread; called whenever the sign-in changes.

        ``signed_in`` when somebody has just signed in, as against a sign-in renewed by
        itself. A sign-in reuses the stored credentials, so one to the account already
        signed in changes nothing that is read here: untold, it would pass for a renewal.
        """
        settings = self.plugin.settings
        authcfg = settings.authcfg_for("")
        base_url = settings.api_base_url
        identity = (
            _Identity(
                base_url=base_url,
                authcfg=authcfg,
                account=(settings.oauth_email or "").casefold(),
                signed_urls_path=str(settings.get("signed_urls_path")),
                catalog_path=str(settings.get(rules.PURCHASED.path_setting)),
                planetscope_catalog_path=str(settings.get(rules.PLANETSCOPE.path_setting)),
            )
            if authcfg and base_url
            else None
        )
        with self._lock:
            previous, self._identity = self._identity, identity
            service = self._service
            proxy = self._proxy
        before = previous.key if previous else None
        after = identity.key if identity else None
        switched = (
            previous is not None and identity is not None and previous.owner != identity.owner
        )
        # A new sign-in: to another account or backend, or to the same one over again.
        anew = before != after or signed_in
        if service is not None:
            if before != after:
                # Grants belong to one account on one backend. A different one asks again.
                # First, so nothing downloads with the old grants into the new cache.
                service.reset()
            elif identity is not None:
                # A renewal, or the same account signed in to again: its grants stand, and
                # what failed or was refused under the last token may be tried again.
                service.retry()
        if identity is not None and (proxy is not None or switched):
            # Another account's cached pixels are deleted, never shown.
            self._cache().bind_owner(identity.owner)
        self._prune_styles()
        if switched:
            # The combined layer was worked out for the previous account: the catalogs
            # it may see, what it was refused, what failed for it, the tiles drawn for it.
            self._forget_account()
        if switched and proxy is not None:
            # GDAL still holds the previous account's decoded tiles. Reopening the layers
            # closes those datasets, and confirms the new account's access first.
            _forget_gdal(proxy.prefix)
            # New tile URLs, so QGIS drops the combined layer's tiles it holds in memory.
            self._bump_mosaic()
            # The reconnect a sign-in that ran out was waiting for is this one. Left
            # waiting, it would have every image that cannot be drawn go unheard
            # (:meth:`_on_undrawn`) until the next renewal.
            self._needs_reconnect = False
            QTimer.singleShot(
                0, lambda: self._reopen([layer.id() for layer, _ in streamed_layers()])
            )
            if self.stack.on_map():
                # A combined layer draws nothing until this account's catalog is read.
                QTimer.singleShot(0, self.stack._load_catalog)
            return
        if (
            before != after
            and identity is not None
            and self.stack._records is None
            and self.stack.footprints_layer() is not None
            and not self.stack.mosaic_layers()
        ):
            # Somebody signed in, and the catalog went with the last sign-in: at a
            # sign-out, or just above for another account that had streamed nothing.
            # With no combined layer the reconnect below reads none, so the footprints
            # on the map would still be the last account's, with Images in view empty
            # beside them. Not for the same sign-in told of twice: one read is under way.
            QTimer.singleShot(0, self.stack._load_catalog)
        if anew:
            # Refusals belonged to the previous sign-in; this one is asked afresh.
            stale = bool(self._refused) or bool(self._failing)
            self._forget_refused()
            self._forget_failing()
            if stale:
                # Worked out without them here: the reconnect below finds nothing failing
                # any more, and so would leave the stack as it was.
                self._rebuild_index()
                self._bump_mosaic()
        wants_reconnect = anew or self._needs_reconnect or bool(self._styles)
        if (
            identity is not None
            and wants_reconnect
            and (self._styles or streamed_layers() or self.stack.mosaic_layers())
        ):
            self._needs_reconnect = False
            QTimer.singleShot(0, self.reconnect_layers)

    def _prune_styles(self) -> None:
        """Forget styles kept for layers that are no longer in the project."""
        if not self._styles:
            return
        project = QgsProject.instance()
        for layer_id in [key for key in self._styles if project.mapLayer(key) is None]:
            del self._styles[layer_id]

    def _current(self) -> _Identity | None:
        with self._lock:
            return self._identity

    def _sign(self, ref: AssetRef) -> Grant:
        """Ask the API for a signed URL. Pool thread. The API decides who may stream."""
        identity = self._current()
        if identity is None:
            raise NotSignedInError("Sign in to the CVI Label Client to see streamed imagery.")
        if not auth.master_password_ready(prompt=False):
            # Never prompt from here: QGIS would ask on the main thread, which may itself
            # be waiting on this request inside GDAL. The panel's sign-in asks instead.
            raise NotSignedInError(
                "Unlock QGIS's password store (sign in from the CVI Label Client panel) "
                "to see streamed imagery."
            )
        try:
            assets, _expiry = client.fetch_signed_assets(
                identity.base_url,
                identity.signed_urls_path,
                identity.authcfg,
                capture_ids=[ref.capture_id],
                asset=ref.asset,
                ttl=SIGNED_URL_TTL_S,
            )
        except BackendError as exc:
            status = getattr(exc, "status", None)
            if status == 401:
                raise NotSignedInError("The sign-in has expired and is being renewed.") from None
            if status == 403:
                raise NotPermittedError(str(exc)) from None
            # An empty asset list is how the API answers a capture without this rendering.
            if status == 404 or (status is None and "no usable assets" in str(exc)):
                raise NotFoundError(f"The server offers no {ref.asset!r} image for it.") from None
            raise UpstreamFailedError(f"Could not get access to the image: {exc}") from None
        for asset in assets:
            if (asset.capture_id or "").lower() == ref.capture_id and asset.role == ref.asset:
                return Grant(
                    url=asset.url,
                    identity=asset.gs_uri or asset.object_key or f"{ref.capture_id}/{ref.asset}",
                    lifetime_s=SIGNED_URL_TTL_S,
                )
        raise NotFoundError(f"The server offers no {ref.asset!r} image for it.")

    # --- problems from the proxy and the service ---------------------------------------------

    def _problem_from_thread(self, ref: AssetRef, error: StreamError) -> None:
        relay = self._relay
        if relay is not None:
            relay.problem.emit(
                ref.capture_id, ref.asset, int(error.status), rules.scrub(str(error))
            )

    def _first_time(self, key: tuple[int, str], every_s: float) -> bool:
        now = time.monotonic()
        if now - self._seen.get(key, -every_s - 1) < every_s:
            return False
        self._seen[key] = now
        return True

    def _on_problem(self, capture_id: str, asset: str, status: int, message: str) -> None:
        if self.closed:
            return
        ref = AssetRef(capture_id, asset)
        if status == 401:
            self._needs_reconnect = True
            if self.plugin.settings.oauth_expires_at:
                if time.monotonic() - self._renewal_asked_at > 60:
                    self._renewal_asked_at = time.monotonic()
                    self.plugin._refresh_credential(quiet=True)
            elif self._first_time((401, ""), 300):
                self.plugin._message(
                    "Streamed imagery needs a sign-in. Sign in from the CVI Label Client panel.",
                    Qgis.MessageLevel.Warning,
                )
            return
        if status in (403, 404) and capture_id and capture_id not in self._refused:
            # Leave it out of the combined layer, or every repaint would ask again. An
            # account refused many images hears of them one by one as it pans: the stack
            # is worked out once for all that arrive together.
            self._refused.add(capture_id)
            self._schedule_rebuild([capture_id])
        if status == 403:
            # The API refuses an account, not an image: an account that may list images
            # and not stream them is refused every image in view. Said once for all of
            # them, and again to the next sign-in; which images they were is in the list.
            if self._first_time(_REFUSAL, 3600):
                self.plugin._message(
                    f"Streamed imagery was refused: {message}",
                    Qgis.MessageLevel.Warning,
                    escape=True,
                )
            return
        if status == 409:
            # Replaced on the server: GDAL still holds the old header, so reopen the layer.
            log(f"Image {capture_id} ({asset}) changed on the server; reopening it.")
            proxy = self._proxy
            if proxy is not None and capture_id:
                _forget_gdal_images(proxy, [capture_id])
            elif proxy is not None:
                _forget_gdal(proxy.prefix)
            self._reopen([layer.id() for layer, found in streamed_layers() if found == ref])
            service = self._service
            combined = bool(self.stack.mosaic_layers()) and self.stack.lists([capture_id])
            if service is not None and capture_id and combined:
                # A combined layer opens images per tile; it may use the new version once
                # prepare() has confirmed it, off the main thread, and then redraws.
                def reopen(_feedback):
                    with suppress(StreamError):
                        service.prepare(ref)

                self.plugin.tasks.run(
                    "Reopen replaced imagery",
                    reopen,
                    lambda _result: self.stack._image_replaced(capture_id),
                    lambda _message: None,
                    busy=False,
                )
            return
        if status >= 500 or status == 0:
            self._schedule_reconnect()
        if self._first_time((status, ref.key), 120):
            log_warning(f"Streaming {capture_id} ({asset}) failed: {message}")

    def _schedule_rebuild(self, capture_ids: Iterable[str]) -> None:
        """Work the stack out again for these images, newly refused or failing, on the
        next turn of the event loop: once for every refusal and failed draw reported
        until then."""
        self._rebuild_for.update(capture_ids)
        if self._rebuild_scheduled:
            return
        self._rebuild_scheduled = True
        QTimer.singleShot(0, self._rebuild_changed)

    def _rebuild_changed(self) -> None:
        self._rebuild_scheduled = False
        changed, self._rebuild_for = self._rebuild_for, set()
        stack = self.stack
        # Not for an image no catalog lists, such as one opened by itself for analysis:
        # nothing of the stack depends on it.
        if self.closed or not stack.lists(changed):
            return
        before = stack._index
        stack._rebuild_index()
        if stack._index != before:
            stack._bump_mosaic()

    def _rebuild_index(self, capture_ids: Iterable[str] | None = None) -> None:
        """Work out again what the combined layer draws: always, or, given images, only
        if a catalog lists one of them. Nothing of the stack depends on any other."""
        if capture_ids is None or self.stack.lists(capture_ids):
            self.stack._rebuild_index()

    def _bump_mosaic(self, capture_ids: Iterable[str] | None = None) -> None:
        """Draw the combined layer again from new tiles: always, or, given images, only
        if a catalog lists one of them."""
        if capture_ids is None or self.stack.lists(capture_ids):
            self.stack._bump_mosaic()

    def _undrawn_from_thread(self, capture_ids: Iterable[str], started: float) -> None:
        relay = self._relay
        if relay is not None:
            relay.undrawn.emit(",".join(capture_ids), started)

    def _drawn_from_thread(self, capture_ids: Iterable[str], started: float) -> None:
        relay = self._relay
        if relay is not None:
            relay.drawn.emit(",".join(capture_ids), started)

    def _on_undrawn(self, capture_ids: str, started: float | None = None) -> None:
        """A tile of the combined layer could not draw these images. Main thread.

        Storage or the API failed, a read timed out, GDAL could not make sense of the
        file. Whatever it was, an image that is not drawn hides nothing: the images under
        it are drawn until it is tried again. A refusal is not this: it has its own list,
        and lasts as long as the sign-in. Nor is a sign-in that ran out, which fails
        every image at once and ends with a reconnect.

        ``started`` is when the tile was asked for (by :attr:`_clock`; now, when not
        given), and what the report is judged by, however long the tile then took. A
        tile asked for before an image was tried again says nothing of how that went. One
        asked for after it says the image failed again, and its wait doubles. Unless it
        was asked for long after the retry, which is a new failure: more than
        :data:`_STILL_BROKEN_S` after it when a tile has drawn the image since, more than
        :data:`_UNASKED_S` when none has, the image having been out of view.
        """
        if self.closed or self._current() is None or self._needs_reconnect:
            return
        now = self._clock()
        started = now if started is None else started
        if started < self._afresh_at:
            # Asked for before a sign-in or a reconnect tried every image afresh.
            return
        tried = dict(self._tried)
        for capture_id in capture_ids.split(","):
            if not capture_id or capture_id in self._waits or capture_id in self._refused:
                continue
            count = 0
            trial = tried.get(capture_id)
            if trial is not None:
                if started < trial.at:
                    continue
                # Stayed broken, when the tile was asked for soon enough after the retry
                # to tell of it; else broken anew.
                if started - trial.at <= (_STILL_BROKEN_S if trial.drawn else _UNASKED_S):
                    count = trial.count + 1
                del tried[capture_id]
            self._waits[capture_id] = _Wait(count, now + _delay_ms(count) / 1000.0)
        if len(self._waits) == len(self._failing):
            return
        self._tried = tried
        failing = frozenset(self._waits)
        new = failing - self._failing
        self._failing = failing
        self._schedule_rebuild(new)
        self._schedule_retry(now)

    def _on_drawn(self, capture_ids: str, started: float) -> None:
        """A tile asked for at ``started`` drew these images, which had been tried again:
        they have been read since. Main thread."""
        if self.closed:
            return
        tried = dict(self._tried)
        for capture_id in capture_ids.split(","):
            trial = tried.get(capture_id)
            if trial is not None and not trial.drawn and started >= trial.at:
                tried[capture_id] = replace(trial, drawn=True)
        if tried != self._tried:
            self._tried = tried

    def _schedule_retry(self, now: float) -> None:
        """Set the retry timer for the failing image whose wait ends first, unless it is
        set for then or sooner. So an image new to failing does not wait for one that
        stays broken, and that one is tried with it only if its own wait is nearly over
        (:func:`_together_s`)."""
        if not self._waits:
            return
        due = min(wait.due for wait in self._waits.values())
        if self._retry_due is not None and self._retry_due <= due:
            return
        self._retry_due = due
        self._retry_turn += 1
        turn = self._retry_turn
        # Not past the wait's end, and never longer than :data:`_RETRY_CHECK_MS`: the
        # timer may then come before the wait is over, and is set again.
        delay_ms = min(max(0, math.ceil((due - now) * 1000)), _RETRY_CHECK_MS)
        QTimer.singleShot(delay_ms, lambda: self._retry_failing(turn))

    def _retry_failing(self, turn: int | None = None) -> None:
        """Try again the failing images whose wait is over, and with them those it is
        nearly over for (:func:`_together_s`). The others stay as they are until their
        own. With no wait over yet, only the timer is set again."""
        if turn is not None and turn != self._retry_turn:
            # Brought forward, or called off, since this timer was started.
            return
        self._retry_due = None
        if self.closed or not self._failing or self._current() is None:
            return
        now = self._clock()
        if not any(wait.due <= now for wait in self._waits.values()):
            self._schedule_retry(now)
            return
        due = {
            capture_id
            for capture_id, wait in self._waits.items()
            if wait.due <= now + _together_s(wait.count)
        }
        proxy = self._proxy
        if proxy is not None:
            # GDAL remembers a failed open as "file not found"; without this it never
            # retries. Forgotten for these images only: the others are not to be read
            # again before their own wait is over.
            _forget_gdal_images(proxy, due)
        # Timed once GDAL has forgotten: a tile asked for from here on reads these images
        # anew, and what it says of them is how this retry went.
        tried_at = self._clock()
        tried = dict(self._tried)
        for capture_id in due:
            tried[capture_id] = _Trial(tried_at, self._waits.pop(capture_id).count)
        self._tried = tried
        self._failing = frozenset(self._waits)
        # Always: the tiles drawn without those images are tried with them again.
        self._rebuild_index(due)
        self._bump_mosaic(due)
        self._schedule_retry(now)

    def _forget_failing(self) -> frozenset[str]:
        """Count no image as failing, or as having failed before: each is tried afresh.

        After a sign-in, a sign-out or a reconnect. Returns the images that were failing.
        """
        failing, self._failing = self._failing, frozenset()
        self._waits.clear()
        self._tried = {}
        # What a tile asked for before now could not draw is not held against the image.
        self._afresh_at = self._clock()
        # A retry still pending has nothing left to try.
        self._retry_due = None
        self._retry_turn += 1
        return failing

    def _forget_refused(self) -> None:
        """Refusals belong to one sign-in: the next is asked for every image afresh,
        and told if it is refused too. So is a catalogue that could not be listed: the
        next sign-in, or another account, is told if it cannot be listed for it either."""
        self._refused.clear()
        self._seen.pop(_REFUSAL, None)
        for catalogue in rules.CATALOGUES:
            self._seen.pop(_unread(catalogue.key), None)

    def _forget_account(self) -> None:
        """Forget what the combined layer was worked out from for one account: the
        tiles drawn for it, the catalogs it may see, what it was refused and what failed
        for it. The caller gives the layer new tile URLs."""
        self.stack._forget_account()
        self._forget_refused()
        self._forget_failing()
        self._rebuild_index()

    def _schedule_reconnect(self) -> None:
        """Retry layers that failed to open on a server error, once, a little later."""
        if self._reconnect_scheduled or not any(
            not _usable(layer) for layer, _ref in streamed_layers()
        ):
            return
        self._reconnect_scheduled = True

        def run() -> None:
            self._reconnect_scheduled = False
            # Not afresh: the combined layer's failing images keep their own waits.
            self.reconnect_layers(afresh=False)

        QTimer.singleShot(_RECONNECT_DELAY_MS, run)

    # --- project files ---------------------------------------------------------------------

    def _read_source(self, path: str) -> str:
        """Path preprocessor: give a saved streamed source this session's port and token."""
        if self.closed or rules.ROUTE not in path or rules.parse_source(path) is None:
            return path
        try:
            proxy = self.ensure_started()
        except Exception as exc:  # noqa: BLE001 - a project must still open
            log_warning(f"Could not start imagery streaming: {exc}")
            return path
        return rules.rebase(path, proxy.port, proxy.token)

    @staticmethod
    def _write_source(path: str) -> str:
        """Path writer: never save this session's port and token into a project."""
        return rules.portable(path) if rules.ROUTE in path else path

    def _rebase_open_layers(self) -> None:
        """After a plugin reload, re-aim layers still pointing at the previous proxy."""
        layers = streamed_layers()
        if not layers:
            return
        proxy = self.ensure_started()
        stale = [
            layer.id()
            for layer, _ref in layers
            if rules.rebase(layer.source(), proxy.port, proxy.token) != layer.source()
        ]
        self._reopen(stale)

    def on_project_cleared(self) -> None:
        """A new project, or one about to be read: the last one's choices are not its own.

        Forgotten in memory only; a project being read brings its own right after.
        """
        self.stack._forget_choices()

    def on_project_read(self) -> None:
        stack = self.stack
        stack._load_choices()
        # This project's choices are not the last one's: tiles drawn under those must
        # not be served for it. The saved tile URL names no live port or token either;
        # this gives it this session's.
        stack._bump_mosaic()
        self._drop_legacy_layers()
        if self._current() is not None and stack.on_map():
            stack._load_catalog()

    def _drop_legacy_layers(self) -> None:
        """A project saved by version 0.6.0 has the PlanetScope images in a combined
        layer and a footprints layer of their own. Nothing draws those any more: they
        are removed, on the next turn of the event loop, and the panel says so once.

        Not while the project is being read, or the plugin loaded: other listeners are
        still going through the layers then.
        """
        if legacy_layers():
            QTimer.singleShot(0, self._remove_legacy_layers)

    def _remove_legacy_layers(self) -> None:
        if self.closed:
            return
        project = QgsProject.instance()
        layers = legacy_layers(project)
        if not layers:
            return
        names = "; ".join(sorted(layer.name() for layer in layers))
        project.removeMapLayers([layer.id() for layer in layers])
        add = "" if self.stack.mosaic_layers() else " Click Add imagery layer to draw them."
        self.plugin._message(
            "PlanetScope images are now drawn in the imagery layer and listed with the "
            "purchased images under Images in view, where they start off until ticked. "
            f"This project's separate PlanetScope layers were removed: {names}.{add}",
            Qgis.MessageLevel.Info,
            duration=0,
            escape=True,
        )

    def write_layer_source(self, layer, element, document) -> None:
        """Project save: write a streamed layer's source without this session's token."""
        source = element.firstChildElement("datasource")
        if source.isNull():
            return
        text = source.text()
        if rules.ROUTE not in text:
            return
        saved = rules.portable(text)
        if saved == text:
            return
        while not source.firstChild().isNull():
            source.removeChild(source.firstChild())
        source.appendChild(document.createTextNode(saved))

    def prefetch_project(self) -> None:
        """A project has started loading: confirm all its streamed images together.

        QGIS then opens the layers one by one on its main thread. Each open still waits
        for its own image if nothing is cached, but the confirmations are already under
        way in parallel, so a project waits about one round trip rather than one per layer.
        """
        if self.closed or self._current() is None:
            return
        refs = rules.find_sources(_project_text(QgsProject.instance().fileName()))
        if not refs:
            return
        try:
            self.ensure_started()
        except StreamError:
            return
        service = self._service
        if service is not None:
            for ref in refs:
                service.warm(ref)

    # --- reopening ---------------------------------------------------------------------------

    def _reopen(self, layer_ids: Iterable[str]) -> None:
        """Re-point layers at this session's proxy without blocking the main thread.

        Access is confirmed and the header cached by a task first; only then is the layer
        handed back to QGIS, whose open runs on the main thread.
        """
        requested = list(layer_ids)
        # Asked for while a reopen of the same layer is running: done after it, not dropped.
        self._reopen_queued.update(
            layer_id for layer_id in requested if layer_id in self._reopening
        )
        wanted = [layer_id for layer_id in requested if layer_id not in self._reopening]
        if not wanted or self.closed or self._current() is None:
            return
        proxy = self.ensure_started()
        service = self._service
        project = QgsProject.instance()
        targets: list[tuple[str, AssetRef]] = []
        for layer_id in wanted:
            layer = project.mapLayer(layer_id)
            ref = rules.parse_source(layer.source()) if layer is not None else None
            if ref is None:
                continue
            if layer_id not in self._styles:
                style = _style_of(layer)
                if style is not None:
                    self._styles[layer_id] = style
            targets.append((layer_id, ref))
        if not targets or service is None:
            return
        self._reopening.update(layer_id for layer_id, _ref in targets)
        refs = {ref for _layer_id, ref in targets}

        def work(feedback):
            opened, failures = set(), {}
            for ref in refs:
                if feedback.isCanceled():
                    break
                try:
                    service.prepare(ref)
                    probe(rules.layer_source(proxy.port, proxy.token, ref))
                except StreamError as exc:
                    failures[ref] = str(exc)
                else:
                    opened.add(ref)
            return opened, failures

        def finish() -> None:
            for layer_id, _ref in targets:
                self._reopening.discard(layer_id)
            queued = [
                layer_id for layer_id in self._reopen_queued if layer_id not in self._reopening
            ]
            self._reopen_queued.difference_update(queued)
            if queued and not self.closed:
                QTimer.singleShot(0, lambda: self._reopen(queued))

        def done(result) -> None:
            finish()
            opened, failures = result
            current = QgsProject.instance()
            for layer_id, ref in targets:
                layer = current.mapLayer(layer_id)
                if layer is None or ref not in opened:
                    continue
                source = rules.rebase(layer.source(), proxy.port, proxy.token)
                if _repoint(layer, source, self._styles.get(layer_id)):
                    self._styles.pop(layer_id, None)
            for ref, message in failures.items():
                if self._first_time((0, f"reopen:{ref.key}"), 300):
                    log_warning(f"Could not reopen streamed image {ref.key}: {message}")

        def failed(message) -> None:
            finish()
            log_warning(f"Reopening streamed imagery failed: {message}")

        # Delivered even when cancelled from the task manager: finish() must run, or these
        # layers would be skipped by every later reopen.
        self.plugin.tasks.run(
            "Reopen streamed imagery",
            work,
            done,
            failed,
            deliver_when_cancelled=True,
            busy=False,
        )

    def reconnect_layers(self, *, afresh: bool = True) -> None:
        """After a sign-in, renewal or server error: reopen the layers that need it.

        ``afresh`` after a sign-in or a renewal: the combined layer then tries every image
        it could not draw again at once. Not after a server error, which comes back every
        half minute for as long as a single image's layer cannot open: the combined
        layer's failing images keep their own waits then, it is not drawn again, and no
        tile of it reads them again before their wait is over.
        """
        if self.closed or self._current() is None:
            return
        self._prune_styles()
        layers = streamed_layers()
        combined = bool(self.stack.mosaic_layers())
        if not layers and not combined:
            return
        proxy = self.ensure_started()
        # GDAL remembers a failed open as "file not found"; without this it never retries,
        # in a single image's layer or in a tile of the combined one.
        if afresh:
            _forget_gdal(proxy.prefix)
        else:
            # Only what the layers that cannot open read, each its own image and rendering.
            for layer, ref in layers:
                if not _usable(layer):
                    _forget_gdal(rules.source_url(proxy.port, proxy.token, ref))
        if combined:
            # The images that could not be drawn are tried again, and hide again.
            failing = self._forget_failing() if afresh else frozenset()
            if failing:
                self._rebuild_index(failing)
            if self.stack._records is None:
                self.stack._load_catalog()  # repaints the combined layer once loaded
            elif afresh:
                self.stack._bump_mosaic()
        if not layers:
            return
        broken = [
            layer.id()
            for layer, _ref in layers
            if not _usable(layer)
            or layer.id() in self._styles
            # Still aimed at a previous load's proxy, e.g. reloaded while signed out.
            or rules.rebase(layer.source(), proxy.port, proxy.token) != layer.source()
        ]
        for layer, _ref in layers:
            if layer.id() not in broken:
                layer.triggerRepaint()
        self._reopen(broken)

    # --- sign-out and the cache ------------------------------------------------------------

    def sign_out(self) -> None:
        """Forget every grant, delete every cached chunk, stop drawing streamed layers."""
        with self._lock:
            self._identity = None
            service = self._service
            proxy = self._proxy
        if service is not None:
            service.reset()
        self._cache().clear()
        self._forget_account()
        if proxy is not None:
            _forget_gdal(proxy.prefix)
            # New tile URLs, so QGIS drops the tiles it holds in memory; with nobody
            # signed in the new ones come back empty.
            self._bump_mosaic()
        # The layers below are about to fail for want of a sign-in, which is the point;
        # the person who just signed out does not need telling.
        self._seen[(401, "")] = time.monotonic()
        # Re-pointing closes GDAL's dataset, and its block cache with it. With nobody
        # signed in the open fails at once, without the network, so the layer shows as
        # unavailable rather than drawing licensed pixels; its style is kept for sign-in.
        for layer, _ref in streamed_layers():
            style = _style_of(layer)
            if style is not None:
                self._styles[layer.id()] = style
            with suppress(Exception):
                layer.setDataSource(
                    layer.source(), layer.name(), "gdal", QgsDataProvider.ProviderOptions()
                )
            layer.triggerRepaint()
        self.refresh_cache_label()

    def clear_cache(self) -> None:
        self._cache().clear()
        self.refresh_cache_label()
        self.plugin._message("Cleared the imagery cache on this computer.")

    def cache_text(self) -> str:
        cache = self._cache()
        used = cache.usage() / (1024 * 1024)
        budget = cache.budget_bytes / (1024 * 1024)
        return f"Cache on this computer: {used:,.0f} MB of {budget:,.0f} MB."

    def refresh_cache_label(self) -> None:
        dock = self.plugin.dock
        if dock is None:
            return
        try:
            dock.set_imagery_cache(self.cache_text())
        except OSError as exc:
            dock.set_imagery_cache(f"Cache unavailable: {exc}")

    # --- streaming ---------------------------------------------------------------------------

    def stream_requested(self, wanted: str) -> None:
        """Add the combined layer, or, for analysis, each selected image as its own layer."""
        if self._current() is None:
            self.plugin._fail("Sign in first: streaming checks your imagery access.")
            return
        if wanted in rules.MOSAIC_ASSETS:
            self.stack.add_mosaic(wanted)
            return
        layer = self.stack.footprints_layer()
        selected = []
        if layer is not None:
            selected = [
                record
                for record in (_record_from_feature(f) for f in layer.selectedFeatures())
                if record is not None
            ]
        if len(selected) > SELECTION_LIMIT:
            self.plugin._fail(
                f"{len(selected)} footprints are selected. Select at most {SELECTION_LIMIT}: "
                "each one becomes a layer."
            )
            return
        if selected:
            self.stream(selected, wanted)
            return
        bbox = self._canvas_bbox()
        if bbox is None:
            # Typically an empty project: the map shows nothing yet, so "what is in view"
            # has no answer. The footprints are the way in -- show them and say so.
            self.plugin._message(
                "The map has no view to search yet. Showing the imagery footprints: zoom "
                "to one, or select some, and click Stream imagery again.",
                Qgis.MessageLevel.Info,
            )
            if self.stack.footprints_layer() is None:
                self.stack.show_footprints(quiet=True)
            return
        self.stream(None, wanted, bbox=bbox)

    def _canvas(self):
        iface = getattr(self.plugin, "iface", None)
        try:
            return iface.mapCanvas() if iface is not None else None
        except Exception:  # noqa: BLE001 - no canvas simply means no view to list
            return None

    def _canvas_bbox(self, *, quiet: bool = False) -> tuple[float, float, float, float] | None:
        try:
            canvas = self.plugin.iface.mapCanvas()
            extent = canvas.extent()
            if extent.isNull() or extent.isEmpty():
                if not quiet:
                    log("Stream imagery: the map canvas has an empty extent.")
                return None
            transform = QgsCoordinateTransform(
                canvas.mapSettings().destinationCrs(),
                QgsCoordinateReferenceSystem("EPSG:4326"),
                QgsProject.instance(),
            )
            box = transform.transformBoundingBox(extent)
        except Exception as exc:  # noqa: BLE001 - the caller falls back to the footprints
            if not quiet:
                log_warning(f"Stream imagery: could not express the map view in WGS84: {exc}")
            return None
        west, south = max(-180.0, box.xMinimum()), max(-90.0, box.yMinimum())
        east, north = min(180.0, box.xMaximum()), min(90.0, box.yMaximum())
        if not (west < east and south < north):
            return None
        return west, south, east, north

    def _view_polygon(self) -> list[tuple[float, float]] | None:
        """The map view's own outline in WGS84, or ``None`` where it cannot be had.

        Not the box :meth:`_canvas_bbox` gives: on a rotated map that box reaches past the
        view's corners, and so it does in a projection whose view bends in degrees.
        """
        try:
            settings = self.plugin.iface.mapCanvas().mapSettings()
            corners = [(point.x(), point.y()) for point in settings.visiblePolygon()]
            if len(corners) < 3:
                return None
            transform = QgsCoordinateTransform(
                settings.destinationCrs(),
                QgsCoordinateReferenceSystem("EPSG:4326"),
                QgsProject.instance(),
            )
            ring = []
            for (ax, ay), (bx, by) in zip(corners, corners[1:] + corners[:1], strict=True):
                for step in range(VIEW_SIDE_POINTS):
                    part = step / VIEW_SIDE_POINTS
                    point = transform.transform(
                        QgsPointXY(ax + (bx - ax) * part, ay + (by - ay) * part)
                    )
                    ring.append((float(point.x()), float(point.y())))
        except Exception:  # noqa: BLE001 - the view's box in degrees is used by itself
            return None
        lons = [lon for lon, _lat in ring]
        if not all(math.isfinite(value) for point in ring for value in point):
            return None
        if max(lons) - min(lons) > 180.0:
            # Across the antimeridian, or most of the world: no one ring in degrees.
            return None
        return ring

    def stream(
        self,
        records: list[CaptureRecord] | None,
        wanted: str,
        *,
        bbox: tuple[float, float, float, float] | None = None,
    ) -> None:
        identity = self._current()
        if identity is None:
            self.plugin._fail("Sign in first: streaming checks your imagery access.")
            return
        proxy = self.ensure_started()
        service = self._service
        # Only layers that work count as present: a broken one is repaired, not duplicated.
        present = {ref for layer, ref in streamed_layers() if _usable(layer)}

        def work(feedback):
            found = records
            extra = 0
            if found is None:
                document = client.fetch_imagery_catalog(
                    identity.base_url,
                    identity.catalog_path,
                    identity.authcfg,
                    feedback,
                    bbox=bbox,
                    limit=STREAM_LIMIT,
                )
                found, _next, total = rules.parse_catalog(document)
                extra = max(0, (total or 0) - len(found))
            results = []
            for record in found:
                if feedback.isCanceled():
                    break
                asset = rules.choose_asset(record.assets, wanted)
                if asset is None:
                    results.append((record, None, None, "it has no streamable image"))
                    continue
                ref = AssetRef(record.capture_id, asset)
                if ref in present:
                    results.append((record, ref, None, "it is already in the project"))
                    continue
                try:
                    service.prepare(ref)
                    found_probe = probe(rules.layer_source(proxy.port, proxy.token, ref))
                except NotSignedInError:
                    # Raised whole, so the read-task wrapper renews the sign-in and retries.
                    raise
                except StreamError as exc:
                    results.append((record, ref, None, str(exc)))
                    continue
                results.append((record, ref, found_probe, ""))
            return results, extra

        def done(result):
            results, extra = result
            self._add_streamed(proxy, results, wanted, extra)

        self.plugin._run_read_task("Stream imagery", work, done)

    def _add_streamed(self, proxy, results, wanted: str, extra: int) -> None:
        project = QgsProject.instance()
        broken = {ref: layer for layer, ref in streamed_layers(project) if not _usable(layer)}
        added, repaired, problems, limited, instead = [], [], [], [], []
        # Each new layer goes on top of the group, so the oldest goes in first: the newest
        # capture ends up on top, the order the combined layer draws in.
        results = sorted(results, key=lambda result: rules.stack_key(result[0]))
        for record, ref, found_probe, problem in results:
            name = record.title or record.stac_id
            if problem or found_probe is None:
                problems.append(f"{name}: {problem}")
                continue
            source = rules.layer_source(proxy.port, proxy.token, ref)
            existing = broken.get(ref)
            if existing is not None:
                style = self._styles.get(existing.id()) or _style_of(existing)
                if _repoint(existing, source, style):
                    self._styles.pop(existing.id(), None)
                    repaired.append(existing.name())
                else:
                    problems.append(f"{name}: QGIS could not reopen it")
                continue
            layer = QgsRasterLayer(source, rules.layer_name(record, ref.asset), "gdal")
            if not layer.isValid():
                problems.append(f"{name}: QGIS could not open it")
                continue
            if record.stac_id:
                layer.setCustomProperty(ASSET_KEY_PROPERTY, f"{record.stac_id}:{ref.asset}")
            if record.acquired:
                # Read back by cvi_valid_from(): a label traced over this layer defaults to
                # the instant the scene was captured.
                layer.setCustomProperty(CAPTURED_AT_PROPERTY, record.acquired)
            limit = (
                rules.zoom_out_limit(
                    found_probe.pixel_size_m,
                    found_probe.width,
                    found_probe.height,
                    found_probe.overviews,
                )
                if found_probe.pixel_size_m
                else None
            )
            if limit is not None:
                layer.setScaleBasedVisibility(True)
                layer.setMinimumScale(limit)
                limited.append(f"{layer.name()} (from 1:{limit:,.0f})")
            group = _imagery_group(project)
            project.addMapLayer(layer, False)
            group.insertLayer(_first_raster_index(group), layer)
            added.append(layer.name())
            if ref.asset != wanted:
                # Added all the same, so nothing of it is a problem: said apart.
                instead.append(f"{name} as {rules.ASSET_LABELS.get(ref.asset, ref.asset)}")
        self.refresh_cache_label()
        if not results:
            self.plugin._message(self._none_in_view_text(), Qgis.MessageLevel.Warning)
            return
        parts = []
        if added:
            parts.append(
                f"Streaming {len(added)} image(s). Only the parts you view are downloaded, "
                "at the detail your zoom needs."
            )
        if repaired:
            parts.append("Reconnected: " + "; ".join(repaired) + ".")
        if limited:
            parts.append(
                "Drawn only when zoomed in, because their pyramids are shallow: "
                + "; ".join(limited)
                + "."
            )
        if instead:
            parts.append(
                f"No {rules.ASSET_LABELS.get(wanted, wanted)} image, so another was added: "
                + "; ".join(instead)
                + "."
            )
        if extra:
            parts.append(
                f"{extra} more image(s) cover this view; show the footprints and select them."
            )
        if problems:
            parts.append("Not added: " + "; ".join(problems) + ".")
        succeeded = added or repaired
        level = (
            Qgis.MessageLevel.Success if succeeded and not problems else Qgis.MessageLevel.Warning
        )
        self.plugin._message(" ".join(parts), level, escape=True)

    def _none_in_view_text(self) -> str:
        """What is said when no image was found for the view. The search is of the
        purchased imagery alone, so where the one list and the one footprints layer show
        images of another catalogue in view, it says how one of those is opened."""
        box = self._canvas_bbox(quiet=True)
        polygon = self._view_polygon() if box is not None else None
        others = [
            record
            for record in imagerylist.in_view(self.stack._records or (), box, polygon)
            if record.catalogue is not rules.PURCHASED
        ]
        if not others:
            return "No imagery covers this view. Zoom out, or show the footprints."
        labels = " and ".join(dict.fromkeys(record.catalogue.label for record in others))
        return (
            f"No purchased imagery covers this view. {len(others)} {labels} image(s) are "
            "in view: select a footprint and click Add imagery layer to open that image "
            f"on its own, as its {rules.ASSET_LABELS[rules.DEFAULT_ASSET]} image."
        )

    # --- the map view ------------------------------------------------------------------------

    def _view_changed(self) -> None:
        """The map moved: list the images in view again once it stops."""
        if self._view_timer is not None and not self.closed:
            self._view_timer.start()

    def _layers_removed(self, layer_ids) -> None:
        """Layers left the project, a combined layer perhaps: list the images again, once
        for all that go together."""
        self._view_changed()
        self.stack._opacity_layers_removed(layer_ids)

    def _view_centre(self) -> tuple[float, float] | None:
        try:
            canvas = self.plugin.iface.mapCanvas()
            transform = QgsCoordinateTransform(
                canvas.mapSettings().destinationCrs(),
                QgsCoordinateReferenceSystem("EPSG:4326"),
                QgsProject.instance(),
            )
            centre = transform.transform(canvas.center())
        except Exception:  # noqa: BLE001 - no centre simply means no default from here
            return None
        return centre.x(), centre.y()

    def _view_zoom(self) -> int | None:
        """The zoom whose tiles the combined layer is drawn from in this view, as near as
        can be told; ``None`` when it cannot.

        By the view's resolution in the layer's own projection, Web Mercator, as QGIS
        chooses it (:func:`~.core.imagerysource.zoom_drawn`): in pixels of the screen,
        two to a point on a dense one, and coarser by :data:`_REPROJECTED_COARSER` when
        the map is in another projection.
        """
        try:
            canvas = self.plugin.iface.mapCanvas()
            settings = canvas.mapSettings()
            per_point = float(settings.mapUnitsPerPixel())
            dense = float(settings.devicePixelRatio()) or 1.0
            crs = settings.destinationCrs()
            mercator = QgsCoordinateReferenceSystem("EPSG:3857")
            if crs == mercator:
                metres = per_point / dense
            else:
                # A tile's width of the map either way from the centre, measured in Web
                # Mercator; the lesser of the two, which is the one QGIS goes by.
                transform = QgsCoordinateTransform(crs, mercator, QgsProject.instance())
                centre = canvas.center()
                half = per_point * rules.TILE_SIZE / 2
                spans = []
                for dx, dy in ((half, 0.0), (0.0, half)):
                    a = transform.transform(QgsPointXY(centre.x() - dx, centre.y() - dy))
                    b = transform.transform(QgsPointXY(centre.x() + dx, centre.y() + dy))
                    spans.append(math.hypot(b.x() - a.x(), b.y() - a.y()))
                metres = min(spans) / rules.TILE_SIZE / dense * _REPROJECTED_COARSER
        except Exception:  # noqa: BLE001 - no zoom simply means the tile asked for last
            return None
        if not math.isfinite(metres) or metres <= 0:
            return None
        return rules.zoom_drawn(metres)

    # --- what is the stack's to do -------------------------------------------------------------

    def _render_tile(self, tile: TileRef) -> bytes:
        """One tile of the combined layer. Proxy thread."""
        return self.stack._render_tile(tile)

    def _capture_in_view(self, layer) -> CaptureRef | None:
        """The image a combined layer draws at the centre of the view, for valid time."""
        return self.stack._capture_in_view(layer)

    def refresh_view_list(self) -> None:
        """List the images in view again. Main thread."""
        self.stack.refresh_view_list()

    def _map_selection_changed(self, layer) -> None:
        """Features selected on the map: the footprints layer's are the list's rows."""
        self.stack._map_selection_changed(layer)


class ImageryStack:
    """The combined layer, with the footprints and the list in the panel.

    One stack for every image the account may see: the purchased imagery and the
    PlanetScope images people requested, read from the server's two catalogues
    (:data:`~.core.imagerysource.CATALOGUES`) and drawn in one order, with one set of
    choices, in one layer. A PlanetScope image is off until somebody ticks it
    (:attr:`~.core.imagerysource.Catalogue.starts_off`). The proxy, the cache, who is
    signed in, and which images were refused or cannot be drawn just now are
    :class:`ImageryStreaming`'s.

    Main thread, apart from :meth:`_render_tile`.
    """

    def __init__(self, streaming: ImageryStreaming) -> None:
        self.streaming = streaming
        # The catalog the layer draws from, what somebody turned off or on, and a
        # generation in its tile URLs that moves whenever what it shows changes, so QGIS
        # never keeps drawing tiles it cached from before.
        self._records: tuple[CaptureRecord, ...] | None = None
        #: Each catalogue as last read, by its key: what ``_records`` is put together
        #: from, and what stands for a catalogue whose next read fails.
        self._listed: dict[str, tuple[CaptureRecord, ...]] = {}
        self._hidden: set[str] = set()
        self._shown: set[str] = set()
        #: The order somebody dragged images into, top first; empty: newest on top.
        self._order: list[str] = []
        #: What the last rebuild worked out: every image as drawn, top first, whether
        #: that differs from newest on top, and each image's state.
        self._drawn: tuple[CaptureRecord, ...] = ()
        self._custom_order = False
        self._states: dict[str, rules.StackState] = {}
        #: Images off only because newer images cover them, and nobody turned them on.
        self._covered: frozenset[str] = frozenset()
        #: PlanetScope images off only because they start off: under no image that
        #: covers them, and nobody ticked them.
        self._waiting: frozenset[str] = frozenset()
        #: Answers which images cover which, for one catalog; a new catalog, a new one.
        self._cover_test: rules.CoverTest | None = None
        self._cover_records: tuple[CaptureRecord, ...] | None = None
        self._index = rules.MosaicIndex()
        self._generation = 1
        self._tiles = rules.TileMemory()
        #: What each tile drawn since the layer last changed could not draw.
        self._undrawn_at = rules.TileUndrawn()
        #: What the tiles were made of: each image in each tile, as read, without a tone.
        #: Kept when only the adjustments change. Another one whenever anything else does,
        #: so that a tile still being drawn puts what it read where nothing looks for it.
        self._pictures = rules.TileMemory(_PICTURE_BYTES)
        #: Auto's balance of each image.
        self._balances = imagetone.Balances(
            self._unbalanced_from_thread, self._balanced_from_thread
        )
        self._balance_retry_set = False
        self._balance_draw_set = False
        #: The image adjustments somebody set, whether they are held off to see the images
        #: as delivered, and those the layer is drawn with now. Swapped whole; the proxy's
        #: threads read the last.
        self._adjustments = imagetone.DEFAULT_ADJUSTMENTS
        self._held_off = False
        self._drawn_with = imagetone.DEFAULT_ADJUSTMENTS
        #: Waits for a slider being dragged to pause; ``None`` while not installed.
        self._adjust_timer: QTimer | None = None
        #: The combined layers whose opacity is watched, by id; and a guard against the
        #: panel being told of each layer in turn while it sets them all.
        self._opacity_watched: set[str] = set()
        self._setting_opacity = False
        #: The footprints layer's id, its feature ids by capture id, and the other way.
        self._footprint_ids: tuple[str, dict[str, int], dict[int, str]] | None = None
        #: A guard against a selection made here echoing back from the map.
        self._selecting = False

    @property
    def plugin(self):
        return self.streaming.plugin

    @property
    def closed(self) -> bool:
        return self.streaming.closed

    # --- its layers ----------------------------------------------------------------------------

    def footprints_layer(self, project: QgsProject | None = None) -> QgsVectorLayer | None:
        return footprints_layer(project)

    def mosaic_layers(self, project: QgsProject | None = None) -> list[QgsRasterLayer]:
        return mosaic_layers(project)

    def _mosaic_asset(self, layer) -> str:
        return _mosaic_asset(layer)

    def on_map(self) -> bool:
        """Whether the project has the footprints layer or a combined layer."""
        return self.footprints_layer() is not None or bool(self.mosaic_layers())

    def lists(self, capture_ids: Iterable[str]) -> bool:
        """Whether the catalog, as last read, has any of these images."""
        wanted = set(capture_ids)
        return any(record.capture_id in wanted for record in self._records or ())

    def _forget_account(self) -> None:
        """Forget what was worked out for one account: the tiles drawn for it and the
        catalog it may see. The caller works the stack out again."""
        self._tiles.clear()
        self._undrawn_at.clear()
        self._forget_pictures()
        self._balances.clear()
        # The catalog is per account too: what one may see is not what another may.
        self._records = None
        self._listed = {}

    def _forget_choices(self) -> None:
        """The last project's choices are not the next one's. In memory only."""
        if not (self._hidden or self._shown or self._order):
            return
        self._hidden, self._shown, self._order = set(), set(), []
        self._rebuild_index()
        self._bump_mosaic()

    # --- footprints --------------------------------------------------------------------------

    def show_footprints(self, quiet: bool = False) -> None:
        if self.streaming._current() is None:
            if not quiet:
                self.plugin._fail("Sign in first: the imagery catalog needs your account.")
            return
        self._load_catalog(footprints=True, announce=not quiet)

    def _load_catalog(
        self,
        then: Callable[[], None] | None = None,
        *,
        after: Callable[[], None] | None = None,
        footprints: bool = False,
        announce: bool = False,
    ) -> None:
        """Fetch the catalog, then refresh the footprints and the combined layer.

        Both of the server's catalogues, each in a task of its own, one after the other,
        put together into one (:meth:`_merge`). The purchased imagery's is read first and
        shown as soon as it is: it does not wait for the PlanetScope images', which are
        added when they arrive, and stand as last read meanwhile. ``then`` runs once the
        purchased imagery is shown; ``after``, and what ``announce`` says, once every
        catalogue was tried.

        The purchased imagery's has to be read: without it the read fails. The
        PlanetScope images' may fail -- a server from before it had them, say -- and then
        they stand as last read, the rest is shown, and a warning says so.
        """
        identity = self.streaming._current()
        if identity is None:
            return
        #: Each catalogue read here, by its key; why another could not be; and the
        #: name of the footprints layer, once this read has filled it.
        found: dict[str, tuple[list[CaptureRecord], int | None, bool]] = {}
        problems: dict[str, str] = {}
        filled: list[str] = []

        def read(feedback, catalogue):
            """Every page, newest first: the records, the count, and how the read went."""
            records: list[CaptureRecord] = []
            listed: set[str] = set()
            offset = 0
            total = None
            repeated = False
            for _page in range(FOOTPRINT_MAX_PAGES):
                document = client.fetch_imagery_catalog(
                    identity.base_url,
                    identity.catalog(catalogue),
                    identity.authcfg,
                    feedback,
                    offset=offset,
                    limit=FOOTPRINT_PAGE,
                )
                page, next_offset, total = rules.parse_catalog(document, catalogue.key)
                for record in page:
                    if record.capture_id in listed:
                        repeated = True
                    else:
                        listed.add(record.capture_id)
                        records.append(record)
                if next_offset is None or not page or feedback.isCanceled():
                    return records, total, repeated, False
                offset = next_offset
            # Every page allowed was read and the catalog has more.
            return records, total, repeated, True

        def read_whole(feedback, catalogue):
            # Pages are counted from the newest image: one added between two requests
            # pushes the last image of a page onto the next as well, and is itself on
            # neither. So a repeat means an image is missing: read again from the top.
            # Should images keep arriving, the last read stands, each image listed once.
            for _attempt in range(CATALOG_READS):
                records, total, repeated, cut_short = read(feedback, catalogue)
                if not repeated or feedback.isCanceled():
                    break
            return records, total, cut_short

        def show(first: bool) -> None:
            """Draw from the catalogues as they now stand."""
            records = self._merge()
            if not first and records == self._records:
                # A later catalogue that lists what it did before, or could not be
                # read: what is shown already stands.
                return
            drew = self._draws()
            self._records = records
            refill = footprints or self.footprints_layer() is not None
            # First, so the footprints are filled knowing which images are covered. The
            # filling gives every outline its colour itself: no need to recolour the old
            # features it is about to replace.
            self._rebuild_index(footprints=not refill)
            if refill:
                filled[:] = [self._fill_footprints(records).name()]
            # A later catalogue's images are mostly off until ticked: the layer is drawn
            # again for them only where what it draws has changed.
            if first or self._draws() != drew:
                self._bump_mosaic()

        def finish() -> None:
            records = self._records or ()
            unread = self._unread_text(problems)
            if announce and filled:
                shown = sum(1 for record in records if record.footprint_wkt)
                planet = sum(1 for record in records if record.footprint_wkt and record.starts_off)
                among = f", {planet} of them {rules.PLANETSCOPE.label}" if planet else ""
                more = ""
                for key, (listed, total, cut_short) in found.items():
                    if cut_short and total is not None and total > len(listed):
                        whose = "" if key == rules.PURCHASED.key else f"{self._label(key)} "
                        more += (
                            f" The {whose}catalog lists {total}; only the newest "
                            f"{len(listed)} were loaded."
                        )
                self.plugin._message(
                    f"Showing {shown} imagery footprint(s) in {filled[0]!r}{among}."
                    f"{more}{self._covered_text()}{self._waiting_text()}{unread}",
                    Qgis.MessageLevel.Warning if unread else Qgis.MessageLevel.Success,
                    escape=True,
                )
            elif unread:
                # Nobody asked for this read. Every catalogue is marked as said here,
                # not only the first that is news.
                news = [key for key in problems if self.streaming._first_time(_unread(key), 3600)]
                if news:
                    self.plugin._message(unread.strip(), Qgis.MessageLevel.Warning, escape=True)
            if after is not None:
                after()

        def load(position: int) -> None:
            catalogue = rules.CATALOGUES[position]
            first = position == 0

            def work(feedback):
                try:
                    return read_whole(feedback, catalogue), ""
                except BackendError as exc:
                    # Raised whole for the purchased imagery, and for a sign-in that ran
                    # out whichever catalogue said so: the read-task wrapper renews the
                    # sign-in and reads again.
                    if catalogue is rules.PURCHASED or getattr(exc, "status", None) == 401:
                        raise
                    return None, rules.scrub(str(exc))

            def done(result):
                listing, problem = result
                if listing is None:
                    problems[catalogue.key] = problem
                else:
                    found[catalogue.key] = listing
                    self._listed[catalogue.key] = tuple(listing[0])
                    # Read: should it not be the next time, that is news again.
                    self.streaming._seen.pop(_unread(catalogue.key), None)
                show(first)
                if first and then is not None:
                    then()
                if position + 1 < len(rules.CATALOGUES):
                    load(position + 1)
                else:
                    finish()

            what = "imagery catalog" if first else f"{catalogue.label} images"
            self.plugin._run_read_task(f"Load the {what}", work, done)

        load(0)

    def _draws(self) -> tuple[tuple[str, ...], frozenset[str]]:
        """What the combined layer draws, as last worked out: the images that are on,
        top first, and those read even where another hides them. While this stays the
        same, so does every tile."""
        index = self._index
        return (
            tuple(r.capture_id for r in self._drawn if r.capture_id not in index.hidden),
            index.chosen,
        )

    def _merge(self) -> tuple[CaptureRecord, ...]:
        """Every image the catalogues list, as last read: each once, the purchased
        imagery's first. An image two catalogues list is the earlier one's."""
        records: list[CaptureRecord] = []
        seen: set[str] = set()
        for catalogue in rules.CATALOGUES:
            for record in self._listed.get(catalogue.key, ()):
                if record.capture_id not in seen:
                    seen.add(record.capture_id)
                    records.append(record)
        return tuple(records)

    @staticmethod
    def _label(key: str) -> str:
        """What a catalogue's images are called, by its key."""
        return next((c.label for c in rules.CATALOGUES if c.key == key), key)

    def _unread_text(self, problems: dict[str, str]) -> str:
        """A line on the catalogues that could not be read, for a message: empty when
        every one was."""
        if not problems:
            return ""
        parts = []
        for key, reason in problems.items():
            kept = " They are shown as last read." if self._listed.get(key) else ""
            parts.append(f" The {self._label(key)} images could not be listed ({reason}).{kept}")
        return "".join(parts) + " Show imagery footprints reads them again."

    def _fill_footprints(self, records: Iterable[CaptureRecord]) -> QgsVectorLayer:
        project = QgsProject.instance()
        layer = self.footprints_layer(project)
        old = None
        if layer is not None and layer.fields().indexOf("source") < 0:
            # Made by a version that drew the purchased imagery alone: nothing in it
            # says which catalogue lists an image. A scratch layer, filled anew here
            # whenever the catalog is read, so a new one takes its place: where the old
            # one was in the layer tree, ticked or unticked as it was.
            old, layer = layer, None
        if layer is None:
            fields = "&".join(f"field={name}:{kind}" for name, kind in _FOOTPRINT_FIELDS)
            layer = QgsVectorLayer(
                f"MultiPolygon?crs=EPSG:4326&{fields}&index=yes",
                rules.FOOTPRINTS_NAME,
                "memory",
            )
            layer.setCustomProperty(rules.FOOTPRINTS_PROPERTY, True)
            layer.setCustomProperty(_SKIP_MEMORY_CHECK, 1)
            _style_footprints(layer)
            project.addMapLayer(layer, False)
            if old is None or not _take_place(project, old, layer):
                _imagery_group(project).insertLayer(0, layer)
            if old is not None:
                # Last: its group is never left empty meanwhile.
                project.removeMapLayer(old.id())
        provider = layer.dataProvider()
        provider.truncate()
        self._footprint_ids = None
        features = []
        for record in records:
            if not record.footprint_wkt:
                continue
            feature = QgsFeature(layer.fields())
            feature.setAttributes(
                [
                    record.capture_id,
                    record.stac_id,
                    record.title,
                    record.acquired,
                    record.supplier,
                    record.platform,
                    record.gsd,
                    ",".join(record.assets),
                    0 if record.capture_id in self._index.hidden else 1,
                    record.source,
                ]
            )
            feature.setGeometry(QgsGeometry.fromWkt(record.footprint_wkt))
            features.append(feature)
        provider.addFeatures(features)
        layer.updateExtents()
        layer.setReadOnly(True)
        layer.triggerRepaint()
        return layer

    # --- the combined layer ------------------------------------------------------------------

    def add_mosaic(self, asset: str) -> None:
        """Add the one layer that draws every image, or show it if it is already there."""
        try:
            self.streaming.ensure_started()
        except StreamError as exc:
            self.plugin._fail(str(exc))
            return
        existing = next(
            (layer for layer in self.mosaic_layers() if self._mosaic_asset(layer) == asset), None
        )
        if existing is not None:
            node = QgsProject.instance().layerTreeRoot().findLayer(existing.id())
            if node is not None:
                node.setItemVisibilityChecked(True)
            if self._records is None:
                self._load_catalog()
            self._announce_mosaic(existing, added=False)
            return
        if self.footprints_layer() is None:
            # Footprints first: they show where the imagery is, and in an empty project
            # they are what the map zooms to, rather than the whole world. The layer is
            # added as soon as the purchased imagery is listed, and said to be once the
            # PlanetScope images are too: how many of those start off is part of it.
            self._load_catalog(
                lambda: self._add_mosaic_layer(asset, announce=False),
                after=lambda: self._announce_added(asset),
                footprints=True,
            )
        else:
            self._add_mosaic_layer(asset)
            if self._records is None:
                self._load_catalog()

    def _add_mosaic_layer(self, asset: str, *, announce: bool = True) -> None:
        if any(self._mosaic_asset(layer) == asset for layer in self.mosaic_layers()):
            return
        proxy = self.streaming.ensure_started()
        name = rules.mosaic_name(asset)
        layer = QgsRasterLayer(self._mosaic_source(proxy, asset), name, "wms")
        if not layer.isValid():
            self.plugin._fail("QGIS could not create the imagery layer.")
            return
        layer.setCustomProperty(rules.MOSAIC_PROPERTY, asset)
        # Zoomed out past the first imagery zoom, the footprints say where imagery is and
        # nothing is downloaded.
        layer.setScaleBasedVisibility(True)
        layer.setMinimumScale(rules.zoom_scale(rules.MOSAIC_MIN_ZOOM) * 1.2)
        project = QgsProject.instance()
        group = _imagery_group(project)
        project.addMapLayer(layer, False)
        group.insertLayer(_first_raster_index(group), layer)
        # A row says when its image is in none of the combined layers in the project.
        self.refresh_view_list()
        if announce:
            self._announce_mosaic(layer, added=True)

    def _announce_added(self, asset: str) -> None:
        """Say that the combined layer of this rendering was added, if it was."""
        for layer in self.mosaic_layers():
            if self._mosaic_asset(layer) == asset:
                self._announce_mosaic(layer, added=True)
                return

    def _announce_mosaic(self, layer, *, added: bool) -> None:
        scale = rules.zoom_scale(rules.MOSAIC_MIN_ZOOM) * 1.2
        first = f"Added {layer.name()!r}" if added else f"{layer.name()!r} is on"
        order = "in the order you dragged" if self._custom_order else "newer images on top"
        self.plugin._message(
            f"{first}: every image you can access, drawn when zoomed in past "
            f"1:{scale:,.0f}, {order}. Only the tiles in view are downloaded. "
            "Under Images in view in the panel, tick images on or off and drag them to "
            "reorder."
            f"{self._covered_text()}{self._waiting_text(self._mosaic_asset(layer) or None)}",
            Qgis.MessageLevel.Success,
            escape=True,
        )

    def _mosaic_source(self, proxy: ImageryProxy, asset: str) -> str:
        uri = QgsDataSourceUri()
        uri.setParam("type", "xyz")
        uri.setParam(
            "url",
            rules.mosaic_url(proxy.port, proxy.token, asset, self._generation),
        )
        uri.setParam("zmin", str(rules.MOSAIC_MIN_ZOOM))
        uri.setParam("zmax", str(rules.MOSAIC_MAX_ZOOM))
        return bytes(uri.encodedUri()).decode("utf-8")

    def _refresh_mosaic_layers(self) -> None:
        """Point the combined layers at this session's proxy and the current generation."""
        layers = self.mosaic_layers()
        if not layers or self.closed:
            return
        try:
            proxy = self.streaming.ensure_started()
        except StreamError:
            return
        for layer in layers:
            source = self._mosaic_source(proxy, self._mosaic_asset(layer))
            if layer.source() != source:
                layer.setDataSource(source, layer.name(), "wms", QgsDataProvider.ProviderOptions())
            layer.triggerRepaint()

    def _bump_mosaic(self) -> None:
        """What the combined layer shows changed: drop its tiles and what they were made of,
        and draw it again."""
        self._forget_pictures()
        self._balances.forget_unread()
        self._recolour()

    def _recolour(self) -> None:
        """Only the tone of the images changed: draw the tiles again from what was read."""
        self._generation += 1
        self._tiles.clear()
        self._undrawn_at.clear()
        self._refresh_mosaic_layers()

    def _forget_pictures(self) -> None:
        self._pictures = rules.TileMemory(_PICTURE_BYTES)

    def _image_replaced(self, capture_id: str) -> None:
        """An image changed on the server, and its new version may be read."""
        self._balances.forget(capture_id)
        self._bump_mosaic()

    def _rebuild_index(self, asked: Iterable[str] = (), *, footprints: bool = True) -> None:
        """Work out what the combined layer draws. Main thread; once per change, not per tile.

        Which images cover which is asked of GEOS only for images whose covers changed:
        the answers are kept for as long as the catalog is the same one. They are keyed by
        the exact images over each image, so they stay right when the order changes; what
        is worked out again here, for every change, is which images are over which.

        ``asked`` are the images somebody has just turned on or off. Such a choice is
        remembered only where it differs from what the layer does by itself: an image
        turned on is remembered if images over it cover it or it starts off, as a
        PlanetScope image does, and the layer can draw it; one turned off if neither. So
        turning an image off and on again leaves it as it was, and an image never stays
        on, and downloaded, under images that come to cover it later, unless somebody
        turned it on while it was covered.
        """
        records = self._records or ()
        if self._cover_test is None or self._cover_records is not records:
            self._cover_test = self.streaming._cover_factory()
            self._cover_records = records
        # An image with no rendering the layer draws has no tick box, and a tick given
        # it all the same -- by Show all images, or Show selected images -- is nothing
        # to keep: it would colour the outline as drawn, and be saved with the project.
        undrawable = {
            record.capture_id
            for record in records
            if not set(record.assets).intersection(rules.MOSAIC_ASSETS)
        }
        self._shown.difference_update(undrawable)
        drawn = rules.stack_order(records, self._order)
        ranks = rules.stack_ranks(drawn)
        choices = dict.fromkeys(self._hidden, False)
        choices.update(dict.fromkeys(self._shown, True))
        # Only those of the images listed: one opened by itself for analysis that no
        # catalog lists is nothing of the stack's.
        refused = self.streaming._refused.intersection(record.capture_id for record in records)
        states = rules.resolve_stack(
            records,
            choices,
            self._cover_test,
            unusable=refused | self.streaming._failing,
            ranks=ranks,
        )
        for capture_id in asked:
            state = states.get(capture_id)
            # As the layer would draw it, or leave it out, with nobody choosing.
            if state is not None and state.shown == state.by_itself:
                self._shown.discard(capture_id)
                self._hidden.discard(capture_id)
        self._drawn = tuple(drawn)
        self._custom_order = bool(self._order) and [r.capture_id for r in drawn] != [
            r.capture_id for r in rules.stack_order(records)
        ]
        self._states = states
        off = self._hidden | refused
        self._covered = frozenset(
            capture_id
            for capture_id, state in states.items()
            if state.covered and not state.shown and capture_id not in off
        )
        self._waiting = frozenset(
            capture_id
            for capture_id, state in states.items()
            if state.starts_off
            and not state.covered
            and not state.shown
            and capture_id not in refused
            # Nor one with no tick box to tick.
            and capture_id not in undrawable
        )
        left_out = {capture_id for capture_id, state in states.items() if not state.shown}
        self._index = rules.MosaicIndex(
            records,
            frozenset(left_out | self._hidden | refused),
            # Read under an image that hides it in a tile only while it is on though
            # covered: any other image is hidden there as it always was.
            frozenset(
                capture_id
                for capture_id in self._shown
                if capture_id in states and states[capture_id].covered
            ),
            ranks,
        )
        if footprints:
            self._update_footprint_shown()
        self.refresh_view_list()

    def _render_tile(self, tile: TileRef) -> bytes:
        """One tile of its combined layer. Proxy thread."""
        # When it was asked for: what it reports is judged by this, however long it takes.
        started = self.streaming._clock()
        service, proxy = self.streaming._service, self.streaming._proxy
        if service is None or proxy is None:
            raise ClosedError("Imagery streaming has stopped.")
        service.check_open()
        if tile.asset not in rules.MOSAIC_ASSETS or tile.z < rules.MOSAIC_MIN_ZOOM:
            return imagerymosaic.empty_tile()
        cached = self._tiles.get(tile)
        if cached is not None:
            self._undrawn_at.touch(tile)
            return cached
        index, generation = self._index, self._generation
        pictures, adjustments = self._pictures, self._drawn_with
        plan = index.tile(rules.tile_bounds_wgs84(tile.z, tile.x, tile.y), tile.asset)
        body = None
        undrawn: list[str] = []
        if plan.records:
            sources = [
                rules.layer_source(proxy.port, proxy.token, AssetRef(record.capture_id, tile.asset))
                for record in plan.records
            ]
            failed: list[int] = []
            read: list[int] = []

            wait_until: float | None = None

            def tone(position: int) -> imagetone.Tone | None:
                nonlocal wait_until
                balance = None
                if adjustments.auto:
                    now = self.streaming._clock()
                    if wait_until is None:
                        wait_until = now + _BALANCE_WAIT_S
                    balance = self._balances.get(
                        (plan.records[position].capture_id, tile.asset),
                        lambda: imagerymosaic.whole(sources[position]),
                        wait_until - now,
                    )
                return imagetone.tone_of(balance, adjustments)

            body = imagerymosaic.render(
                sources,
                rules.tile_bounds_3857(tile.z, tile.x, tile.y),
                cover=plan.cover,
                hidden=plan.hidden,
                failed=failed,
                drawn=read,
                tone=tone,
                kept=pictures,
                keys=[
                    (record.capture_id, tile.asset, tile.z, tile.x, tile.y)
                    for record in plan.records
                ],
            )
            undrawn = [plan.records[position].capture_id for position in failed]
            if any(capture_id not in self.streaming._failing for capture_id in undrawn):
                self.streaming._undrawn_from_thread(undrawn, started)
            # An image tried again whose pixels went into this tile has been read since:
            # said too, once, so that a failure of it long after counts as a new one.
            tried = self.streaming._tried
            again = [
                capture_id
                for capture_id in (plan.records[position].capture_id for position in read)
                if capture_id in tried and not tried[capture_id].drawn
            ]
            if again:
                self.streaming._drawn_from_thread(again, started)
            # An image drawn from what was kept was not asked of the service, which is where
            # access is confirmed again once its hour is over. A refusal has it left out.
            for position in read:
                service.warm(AssetRef(plan.records[position].capture_id, tile.asset))
        body = body or imagerymosaic.empty_tile()
        if tile.generation == generation:
            self._tiles.put(tile, body)
            self._undrawn_at.put(tile, undrawn)
        return body

    # --- brightness and colour --------------------------------------------------------------

    def _load_adjustments(self) -> None:
        """The image adjustments as last set in this QGIS profile, for every project."""
        saved = str(self.plugin.settings.get("image_adjustments"))
        self._adjustments = imagetone.read_adjustments(saved)
        self._held_off = False
        # Nothing is drawn yet in this load of the plugin, so nothing is drawn again.
        self._drawn_with = self._adjustments
        dock = self.plugin.dock
        if dock is not None:
            dock.set_image_adjustments(self._adjustments)

    def set_adjustments(self, adjustments: imagetone.Adjustments) -> None:
        """Somebody moved a slider, ticked Auto balance or clicked Reset."""
        self._adjustments = adjustments
        self.plugin.settings.set("image_adjustments", imagetone.saved_adjustments(adjustments))
        if self._adjust_timer is not None:
            self._adjust_timer.start()
        else:
            self._draw_adjusted()

    def hold_original(self, held: bool) -> None:
        """Draw the images as delivered for as long as the panel's button is held."""
        self._held_off = held
        self._draw_adjusted()

    def _draw_adjusted(self) -> None:
        """Draw the combined layer with the adjustments as they are by now."""
        if self._adjust_timer is not None:
            self._adjust_timer.stop()
        wanted = imagetone.AS_DELIVERED if self._held_off else self._adjustments
        if self.closed or wanted == self._drawn_with:
            return
        if wanted.auto and not self._drawn_with.auto:
            # Whoever switches Auto on asks for every balance, those given up included.
            self._balances.forget_unread()
        self._drawn_with = wanted
        self._recolour()

    def _unbalanced_from_thread(self) -> None:
        relay = self.streaming._relay
        if relay is not None:
            relay.unbalanced.emit()

    def _balanced_from_thread(self) -> None:
        relay = self.streaming._relay
        if relay is not None:
            relay.balanced.emit()

    def _on_unbalanced(self) -> None:
        """An image is drawn without Auto's balance because its small copy could not be
        read: have that tried again in a while. Main thread."""
        if self.closed or self._balance_retry_set:
            return
        self._balance_retry_set = True
        QTimer.singleShot(_BALANCE_RETRY_MS, self._retry_balances)

    def _retry_balances(self) -> None:
        self._balance_retry_set = False
        if not self.closed and self._drawn_with.auto:
            self._balances.retry()

    def _on_balanced(self) -> None:
        """An image drawn without Auto's balance now has one: have the layer drawn again
        with it. Main thread."""
        if self.closed or self._balance_draw_set:
            return
        self._balance_draw_set = True
        QTimer.singleShot(_BALANCE_FOUND_MS, self._draw_balanced)

    def _draw_balanced(self) -> None:
        self._balance_draw_set = False
        if not self.closed and self._drawn_with.auto:
            self._recolour()

    # --- opacity --------------------------------------------------------------------------

    def set_opacity(self, opacity: float) -> None:
        """Somebody moved the panel's slider: it is QGIS's own opacity of the layers."""
        self._setting_opacity = True
        try:
            for layer in self.mosaic_layers():
                layer.setOpacity(opacity)
                layer.triggerRepaint()
        finally:
            self._setting_opacity = False
        # Saved with the project, which a layer's opacity alone does not count as a change to.
        QgsProject.instance().setDirty(True)
        self.refresh_opacity()

    def refresh_opacity(self) -> None:
        """Show the opacity of the combined layer in the panel, the Visual one's if there are
        two; none without a layer."""
        dock = self.plugin.dock
        if dock is None or self.closed or self._setting_opacity:
            return
        layer = min(
            self.mosaic_layers(),
            key=lambda layer: self._mosaic_asset(layer) != rules.DEFAULT_ASSET,
            default=None,
        )
        dock.set_imagery_opacity(layer.opacity() if layer is not None else None)

    def _watch_opacity(self, layers: Iterable) -> None:
        """Follow the opacity of the combined layers among these. By their style: that is
        said to change however the opacity is set, and all the Layer Styling panel says."""
        for layer in layers:
            if _mosaic_asset(layer) and layer.id() not in self._opacity_watched:
                self._opacity_watched.add(layer.id())
                layer.styleChanged.connect(self.refresh_opacity)
        self.refresh_opacity()

    def _opacity_layers_removed(self, layer_ids: Iterable[str]) -> None:
        """The connections went with the layers. A project opened again brings back the same
        ids on new layers, which must be watched anew."""
        self._opacity_watched.difference_update(layer_ids)
        self.refresh_opacity()

    def _unwatch_opacity(self) -> None:
        for layer in self.mosaic_layers():
            if layer.id() in self._opacity_watched:
                with suppress(TypeError):
                    layer.styleChanged.disconnect(self.refresh_opacity)
        self._opacity_watched.clear()

    # --- turning images off and on ------------------------------------------------------------

    def _selected_ids(self) -> list[str]:
        layer = self.footprints_layer()
        if layer is None:
            return []
        records = (_record_from_feature(feature) for feature in layer.selectedFeatures())
        return [record.capture_id for record in records if record is not None]

    def _covered_text(self) -> str:
        """A line on the images that start off, for messages: empty when there are none."""
        if not self._covered:
            return ""
        return (
            f" {len(self._covered)} image(s) wholly under {self._above()} start off and are "
            "not downloaded; their outlines are grey. Tick one under Images in view, or "
            "select it and use Show selected images, to draw it anyway."
        )

    def _waiting_text(self, asset: str | None = None) -> str:
        """A line on the PlanetScope images that are off until ticked, for messages:
        empty when there are none.

        ``asset``: for a message about the combined layer of that rendering. Only the
        images that layer would draw once ticked are counted: a PlanetScope image has no
        NIR image, and a tick on it changes nothing in the NIR layer.
        """
        count = sum(
            1
            for record in self._records or ()
            if record.capture_id in self._waiting and (asset is None or asset in record.assets)
        )
        if not count:
            return ""
        return (
            f" {count} {rules.PLANETSCOPE.label} image(s) start off and are "
            "not downloaded: tick one under Images in view to draw it."
        )

    def _above(self) -> str:
        """What the images over some images are called in a message: newer, unless the
        order drawn is one somebody dragged."""
        return imagerylist.above_words(self._custom_order, several=True)

    def hide_selected(self) -> None:
        capture_ids = self._selected_ids()
        if not capture_ids:
            self.plugin._fail(f"Select footprints in the {rules.FOOTPRINTS_NAME} layer first.")
            return
        self.hide_images(capture_ids)

    def show_selected(self) -> None:
        capture_ids = self._selected_ids()
        if not capture_ids:
            self.plugin._fail(f"Select footprints in the {rules.FOOTPRINTS_NAME} layer first.")
            return
        self.show_images(capture_ids)

    def _choose(self, capture_ids: Iterable[str], shown: bool) -> set[str]:
        """Turn these images on or off. Remembered, and saved with the project, only where
        the layer would not do the same by itself (:meth:`_rebuild_index`)."""
        wanted = set(capture_ids)
        (self._hidden if shown else self._shown).difference_update(wanted)
        (self._shown if shown else self._hidden).update(wanted)
        self._choices_changed(wanted)
        return wanted

    def _on(self) -> set[str]:
        """The images that are on: drawn, or would be could they be read just now."""
        on = {capture_id for capture_id, state in self._states.items() if state.shown}
        return on - self.streaming._refused

    def _on_though_covered(self, capture_ids: Iterable[str]) -> int:
        """How many of these images are drawn although images over them cover them."""
        states = self._states
        return sum(
            1
            for capture_id in capture_ids
            if capture_id in states and states[capture_id].covered and states[capture_id].shown
        )

    def hide_images(self, capture_ids: Iterable[str]) -> None:
        """Leave these images out of the combined layer."""
        wanted = self._choose(capture_ids, False)
        self.plugin._message(
            f"Left {len(wanted)} image(s) out of the imagery layer; their outlines turn "
            "grey. Show selected images or Show all images brings them back."
        )

    def show_images(self, capture_ids: Iterable[str]) -> None:
        """Draw these images, even under newer images: then they are downloaded as viewed."""
        wanted = self._choose(capture_ids, True)
        # Counted once they are on: an image may be covered only by one turned on with it.
        covered = self._on_though_covered(wanted)
        hiding = "those images" if self._custom_order else "the newer images"
        under = (
            f" {covered} of them are under {self._above()}: they are now downloaded as "
            f"you view them, although {hiding} hide them."
            if covered
            else ""
        )
        self.plugin._message(f"The imagery layer draws the {len(wanted)} image(s).{under}")

    def show_all(self) -> None:
        """Draw every image, those under newer images and the PlanetScope images too, as
        a tick on each would."""
        if self._records is None and self.streaming._current() is not None:
            # Which images are under newer ones is not known before the catalog is, nor
            # which PlanetScope images there are before theirs is.
            self._load_catalog(after=self.show_all)
            return
        on, waiting = self._on(), self._waiting
        self._hidden.clear()
        everything = {record.capture_id for record in self._records or ()}
        self._shown.update(everything)
        self._choices_changed(everything)
        # Every image this turned on: left out by somebody, under other images, or off
        # until ticked.
        brought = self._on() - on
        # Counted once every image is on: bringing back the image on top is what puts
        # the images under it under a newer image again.
        covered = self._on_though_covered(everything)
        # One that is now under another image is counted with those, not twice.
        planet = sum(1 for capture_id in brought & waiting if not self._states[capture_id].covered)
        among = []
        if covered:
            among.append(
                f"{covered} image(s) under {self._above()}, now downloaded as you view them"
            )
        if planet:
            among.append(f"{planet} {rules.PLANETSCOPE.label} image(s) that were off until ticked")
        under = (
            f" That includes {' and '.join(among)}; Reset to defaults leaves them out again."
            if among
            else ""
        )
        self.plugin._message(
            f"The imagery layer draws every image again ({len(brought)} brought back).{under}"
        )

    def set_image_shown(self, capture_id: str, shown: bool) -> None:
        """A row of Images in view ticked or unticked: Show or Hide selected, for one image.

        No message: the row says what it did. A covered image ticked on is downloaded as
        it is viewed, exactly as after Show selected images.
        """
        if rules.valid_capture_id(capture_id):
            self._choose([capture_id.lower()], shown)

    def set_order(self, dropped: Iterable[str]) -> None:
        """Rows of Images in view dropped in a new order (capture ids, top first).

        Kept in the project; the combined layer draws in that order and works out which
        images cover which in it. See ``core.imagerysource.stack_order`` for how it merges
        with newest-on-top as the catalog gains images.
        """
        before = [record.capture_id for record in self._drawn]
        order = rules.reorder(self._order, before, [str(cid).lower() for cid in dropped])
        after = [record.capture_id for record in rules.stack_order(self._records or (), order)]
        if self._records is None or after == before:
            # Nothing to change; the rows are drawn again as they stand all the same.
            self.refresh_view_list()
            return
        self._order = order
        self._choices_changed()

    def reset_choices(self) -> None:
        """Forget every image turned on or off and the order dragged: the defaults again."""
        count = len(self._hidden | self._shown)
        order = " and the order you dragged" if self._custom_order else ""
        self._hidden.clear()
        self._shown.clear()
        self._order = []
        self._choices_changed()
        off = (
            f" {len(self._covered)} image(s) wholly under newer images are left out and "
            "not downloaded."
            if self._covered
            else ""
        )
        waiting = (
            f" {len(self._waiting)} {rules.PLANETSCOPE.label} image(s) are off until ticked."
            if self._waiting
            else ""
        )
        self.plugin._message(
            f"Back to the defaults: forgot {count} choice(s) about images{order}. The "
            f"imagery layer draws the newest images on top.{off}{waiting}"
        )

    def _choices_changed(self, asked: Iterable[str] = ()) -> None:
        # Worked out first: which of the choices just made are worth keeping is known
        # only once the stack is.
        self._rebuild_index(asked)
        self._save_choices()
        self._bump_mosaic()

    def _load_choices(self) -> None:
        def read(key: str) -> tuple[list[str], bool]:
            """The capture ids kept under ``key``, and whether the project has it."""
            try:
                value, found = QgsProject.instance().readEntry(_PROJECT_SCOPE, key, "")
            except (TypeError, ValueError):
                value, found = "", False
            text = value if isinstance(value, str) else ""
            ids = dict.fromkeys(
                part.lower() for part in text.split(",") if rules.valid_capture_id(part)
            )
            return list(ids), bool(found)

        self._hidden = set(read(rules.HIDDEN_KEY)[0])
        self._shown = set(read(rules.SHOWN_KEY)[0]) - self._hidden
        self._order = read(rules.ORDER_KEY)[0]
        # A project saved by version 0.6.0 kept the PlanetScope images' choices apart,
        # for a layer of their own that drew every one of them unless a newer one
        # covered it. None is brought over: here they all start off, as the message
        # about that project's removed layers says. The ticks kept there were only for
        # images drawn under the ones on top, which are not kept anywhere: brought over
        # alone, they would draw the hidden images and leave out the ones that were
        # seen. The order dragged was among those images alone. The entries are then the
        # project's no more.
        project = QgsProject.instance()
        for key in rules.LEGACY_CHOICE_KEYS:
            if read(key)[1]:
                project.removeEntry(_PROJECT_SCOPE, key)
        self._rebuild_index()

    def _save_choices(self) -> None:
        project = QgsProject.instance()
        project.writeEntry(_PROJECT_SCOPE, rules.HIDDEN_KEY, ",".join(sorted(self._hidden)))
        project.writeEntry(_PROJECT_SCOPE, rules.SHOWN_KEY, ",".join(sorted(self._shown)))
        project.writeEntry(_PROJECT_SCOPE, rules.ORDER_KEY, ",".join(self._order))

    # --- images in view ------------------------------------------------------------------------

    def refresh_view_list(self) -> None:
        """Hand the panel the rows of its Images in view list. Main thread.

        Only the images in view, from the catalog and the states the last rebuild worked
        out: nothing is fetched and nothing is asked of GEOS here.
        """
        dock = getattr(self.plugin, "dock", None)
        if dock is None or self.closed:
            return
        if self._records is None:
            dock.set_imagery_rows([], imagerylist.summary(None))
            return
        box = self.streaming._canvas_bbox(quiet=True)
        polygon = self.streaming._view_polygon() if box is not None else None
        visible = imagerylist.in_view(self._drawn, box, polygon)
        # With more in view than the list holds, the images that are on come first.
        listed = imagerylist.listed(visible, self._states)
        rows = imagerylist.rows(
            listed,
            self._states,
            self.streaming._refused,
            failing=self.streaming._failing,
            custom_order=self._custom_order,
            layers={self._mosaic_asset(layer) for layer in self.mosaic_layers()},
        )
        note = imagerylist.summary(
            len(visible),
            custom_order=self._custom_order,
            drawn_first=listed != visible[: imagerylist.ROW_LIMIT],
        )
        dock.set_imagery_rows(rows, note)
        # Rows new to the list are selected if their footprints already are on the map.
        footprints = self.footprints_layer()
        if footprints is not None:
            dock.select_imagery_rows(self._selected_on_map(footprints))

    def _footprint_index(self, layer) -> dict[str, int]:
        """The footprints layer's feature ids by capture id, read once per filling."""
        if self._footprint_ids is not None and self._footprint_ids[0] == layer.id():
            return self._footprint_ids[1]
        request = QgsFeatureRequest()
        request.setFlags(Qgis.FeatureRequestFlag.NoGeometry)
        request.setSubsetOfAttributes(["capture_id"], layer.fields())
        found = {}
        for feature in layer.getFeatures(request):
            value = feature["capture_id"]
            if isinstance(value, str):
                found[value.lower()] = feature.id()
        self._footprint_ids = (layer.id(), found, {fid: cid for cid, fid in found.items()})
        return found

    def _selected_on_map(self, footprints) -> list[str]:
        """The capture ids of the footprints selected on the map."""
        self._footprint_index(footprints)
        assert self._footprint_ids is not None
        by_feature = self._footprint_ids[2]
        return [by_feature[fid] for fid in footprints.selectedFeatureIds() if fid in by_feature]

    def select_footprints(self, selected: Iterable[str], listed: Iterable[str]) -> None:
        """Rows selected in Images in view: select their footprints on the map.

        ``listed`` are all the rows of the list. Only their footprints are selected or
        unselected, as their rows are. A footprint the list does not hold -- out of view,
        or past the rows it shows -- stays as it was selected on the map, so selecting a
        row does not undo a selection made there for Hide or Show selected images.
        """
        layer = self.footprints_layer()
        if layer is None or self._selecting:
            return
        ids = self._footprint_index(layer)
        wanted = {ids[cid] for cid in selected if cid in ids}
        ruled = {ids[cid] for cid in listed if cid in ids}
        before = set(layer.selectedFeatureIds())
        after = (before - ruled) | wanted
        if after == before:
            return
        self._selecting = True
        try:
            layer.selectByIds(sorted(after))
        finally:
            self._selecting = False

    def _map_selection_changed(self, layer) -> None:
        """Footprints selected on the map: select their rows in Images in view."""
        dock = getattr(self.plugin, "dock", None)
        footprints = self.footprints_layer()
        if (
            self._selecting
            or self.closed
            or dock is None
            or footprints is None
            or layer is None
            or layer.id() != footprints.id()
        ):
            return
        dock.select_imagery_rows(self._selected_on_map(footprints))

    def zoom_to_image(self, capture_id: str) -> None:
        """A row of Images in view double-clicked: show all of that image."""
        record = next((r for r in self._records or () if r.capture_id == capture_id), None)
        canvas = self.streaming._canvas()
        if record is None or record.bounds is None or canvas is None:
            return
        try:
            transform = QgsCoordinateTransform(
                QgsCoordinateReferenceSystem("EPSG:4326"),
                canvas.mapSettings().destinationCrs(),
                QgsProject.instance(),
            )
            extent = transform.transformBoundingBox(QgsRectangle(*record.bounds))
        except Exception as exc:  # noqa: BLE001 - a failed zoom leaves the view as it was
            log_warning(f"Could not zoom to the image: {exc}")
            return
        extent.scale(1.1)
        canvas.setExtent(extent)
        canvas.refresh()

    def _update_footprint_shown(self) -> None:
        layer = self.footprints_layer()
        if layer is None:
            return
        field = layer.fields().indexOf("shown")
        if field < 0:
            return
        left_out = self._index.hidden
        changes = {
            feature.id(): {field: 0 if feature["capture_id"] in left_out else 1}
            for feature in layer.getFeatures()
        }
        if changes:
            layer.dataProvider().changeAttributeValues(changes)
            layer.triggerRepaint()

    # --- the date a label drawn over the combined layer gets ------------------------------------

    def _capture_in_view(self, layer) -> CaptureRef | None:
        """The image its combined layer draws at the centre of the view, for valid time."""
        asset = self._mosaic_asset(layer)
        centre = self.streaming._view_centre() if asset else None
        if centre is None:
            return None
        # Not an image the tile there could not draw: the one under it is what shows.
        # An image that failed in another tile, in another zoom's tile over the same
        # place, or in the other rendering, is still the one on top where it was drawn.
        # With no tile known there, not one that is waiting to be tried again.
        undrawn = self._undrawn_at.at(
            centre[0],
            centre[1],
            asset,
            self._generation,
            self.streaming._view_zoom(),
        )
        skip = self.streaming._failing if undrawn is None else undrawn
        record = self._index.at(centre[0], centre[1], asset, skip=skip)
        if record is None:
            return None
        return CaptureRef(
            layer_id=layer.id(),
            layer_name=f"{layer.name()}: {record.title or record.stac_id}",
            captured_at=_instant(record.acquired),
            capture_id=f"{record.stac_id}:{asset}" if record.stac_id else None,
            stac_id=record.stac_id or None,
        )


# --- layer tree and styling ----------------------------------------------------------------


def _imagery_group(project: QgsProject):
    """The plugin's imagery group: above any basemap, below the label layers."""
    root = project.layerTreeRoot()
    for group in root.findGroups(True):
        if _flag(group, GROUP_PROPERTY):
            return group
    children = root.children()
    index = len(children)
    for position, node in enumerate(children):
        if (
            isinstance(node, QgsLayerTreeLayer)
            and node.layer() is not None
            and node.layer().type() == Qgis.LayerType.Raster
        ):
            index = position
            break
    group = root.insertGroup(index, GROUP_NAME)
    group.setCustomProperty(GROUP_PROPERTY, True)
    group.setExpanded(True)
    return group


def _take_place(project: QgsProject, old, layer) -> bool:
    """Put ``layer`` in the layer tree where ``old`` is, directly above it, ticked or
    unticked as it is. ``False`` when ``old`` is not in the tree: nothing was done."""
    node = project.layerTreeRoot().findLayer(old.id())
    parent = node.parent() if node is not None else None
    if parent is None:
        return False
    position = next(
        (
            index
            for index, child in enumerate(parent.children())
            if isinstance(child, QgsLayerTreeLayer) and child.layerId() == old.id()
        ),
        0,
    )
    added = parent.insertLayer(position, layer)
    if added is not None:
        added.setItemVisibilityChecked(node.itemVisibilityChecked())
    return True


def _first_raster_index(group) -> int:
    """Below the footprints, above earlier images: the newest stream is on top."""
    for position, node in enumerate(group.children()):
        if not (
            isinstance(node, QgsLayerTreeLayer)
            and node.layer() is not None
            and _flag(node.layer(), rules.FOOTPRINTS_PROPERTY)
        ):
            return position
    return len(group.children())


def _footprint_colour() -> str:
    """The expression that colours a footprint: grey when its image is left out of the
    combined layer, so the map says what it is not drawing; else its catalogue's own
    colour, so the purchased imagery and the PlanetScope images tell apart."""
    colour = f"'{rules.PURCHASED.colour}'"
    for catalogue in rules.CATALOGUES:
        if catalogue is not rules.PURCHASED:
            colour = f"if(\"source\" = '{catalogue.key}', '{catalogue.colour}', {colour})"
    return f"if(coalesce(\"shown\", 1) = 0, '150,150,150,255', {colour})"


def _style_footprints(layer: QgsVectorLayer) -> None:
    """An outline at every scale, and a marker at the centre when zoomed far out."""
    outline = rules.PURCHASED.colour
    symbol = QgsFillSymbol.createSimple(
        {
            "color": "0,0,0,0",
            "outline_color": outline,
            "outline_width": "0.6",
            "outline_width_unit": "MM",
        }
    )
    colour = QgsProperty.fromExpression(_footprint_colour())
    symbol.symbolLayer(0).setDataDefinedProperty(QgsSymbolLayer.Property.StrokeColor, colour)
    marker = QgsMarkerSymbol.createSimple(
        {
            "name": "circle",
            "color": outline,
            "outline_color": "255,255,255,255",
            "outline_width": "0.4",
            "size": "3",
            "size_unit": "MM",
        }
    )
    marker.symbolLayer(0).setDataDefinedProperty(QgsSymbolLayer.Property.FillColor, colour)
    centre = QgsCentroidFillSymbolLayer()
    centre.setSubSymbol(marker)
    centre.setPointOnSurface(True)
    centre.setDataDefinedProperty(
        QgsSymbolLayer.Property.LayerEnabled,
        QgsProperty.fromExpression(f"@map_scale > {_MARKER_SCALE}"),
    )
    symbol.appendSymbolLayer(centre)
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    layer.setDisplayExpression('"title" || \' · \' || left("acquired_utc", 10)')
    planet = rules.PLANETSCOPE
    layer.setMapTipTemplate(
        '<b>[% "title" %]</b><br>[% "acquired_utc" %]<br>'
        f"[% if(\"source\" = '{planet.key}', '{planet.label} image<br>', '') %]"
        '[% "supplier" %] [% "platform" %]<br>Images: [% "assets" %]'
    )
