"""The loopback HTTP endpoint GDAL streams imagery from.

WHY A LOCAL SERVER

QGIS draws a GeoTIFF with GDAL, and GDAL already knows how to stream a COG by range
request (``/vsicurl/``): it reads the header, picks the pyramid level for the zoom and
fetches only the tiles in view. What it cannot do is renew a signed URL that expires
mid-session, keep a byte cache on disk, or ask the plugin whether the person is still
allowed to see the image. Pointing GDAL at this server keeps everything GDAL is good at
-- every band, the native renderer, NIR band combinations -- and puts those three things
in the path.

WHO CAN USE IT

It listens on 127.0.0.1 only, on a port the OS picks, and every path starts with a random
per-session token. Anything else gets a 404 that says nothing. Request lines are not
logged, because they carry the token. Bytes come from :class:`~.streaming.StreamService`,
which serves only assets the API granted to the signed-in account in this session.
"""

from __future__ import annotations

import hmac
import secrets
import socket
import threading
from collections.abc import Callable
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .imagerysource import TileRef, parse_path, parse_tile_path
from .streaming import (
    AssetRef,
    NotFoundError,
    RangeNotSatisfiableError,
    StreamError,
    StreamService,
    parse_range,
)

#: Called (from a server thread) when a read fails, for the plugin to act on.
ProblemCallback = Callable[[AssetRef, StreamError], None]

#: Renders one tile of the combined layer as PNG bytes (from a server thread).
TileRenderer = Callable[[TileRef], bytes]


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # Bound to a fresh OS-chosen port each time; nothing to reuse.
    allow_reuse_address = False
    request_queue_size = 64

    proxy: ImageryProxy

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # Open connections, so close() can end GDAL's kept-alive ones instead of leaving
        # their threads serving after the plugin has gone.
        self.connections: set[socket.socket] = set()
        self.connections_lock = threading.Lock()

    def process_request(self, request, client_address) -> None:
        with self.connections_lock:
            self.connections.add(request)
        super().process_request(request, client_address)

    def shutdown_request(self, request) -> None:
        with self.connections_lock:
            self.connections.discard(request)
        super().shutdown_request(request)

    def handle_error(self, request, client_address) -> None:
        # GDAL drops connections whenever QGIS cancels a render. That is routine, and the
        # default handler would print a traceback to stderr for each one.
        return


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "cvi-imagery"
    sys_version = ""
    # Idle keep-alive connections are closed after this, freeing their thread.
    timeout = 60

    server: _Server

    def log_message(self, format: str, *args) -> None:
        # Never log: the request line holds the session token.
        return

    def do_GET(self) -> None:
        self._serve(head=False)

    def do_HEAD(self) -> None:
        self._serve(head=True)

    def _refuse(self, status: int, message: str, size: int | None = None) -> None:
        body = message.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if size is not None and status == 416:
            self.send_header("Content-Range", f"bytes */{size}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _serve(self, *, head: bool) -> None:
        proxy = self.server.proxy
        if proxy.closed:
            self.close_connection = True
            self._refuse(503, "Imagery streaming has stopped.")
            return
        ref = proxy.authorise(self.path, self.headers.get("Host", ""))
        if ref is None:
            self._refuse(404, "Not found.")
            return
        if isinstance(ref, TileRef):
            self._serve_tile(proxy, ref, head=head)
            return
        size: int | None = None
        try:
            size = proxy.service.size(ref)
            requested = parse_range(self.headers.get("Range"), size)
            first, last = requested if requested is not None else (0, size - 1)
            body = b"" if head else proxy.service.read(ref, first, last)
            if not head and len(body) != last - first + 1:
                # The image changed size between the two calls. Never send a body shorter
                # than its Content-Length: GDAL would wait on the socket until it timed out.
                raise StreamError("The image changed while it was being read.")
        except StreamError as exc:
            proxy.report(ref, exc)
            self._refuse(exc.status, str(exc), size)
            return
        except Exception as exc:  # noqa: BLE001 - a server thread must answer, not die
            proxy.report(ref, StreamError(f"{type(exc).__name__}: {exc}"))
            self._refuse(500, "The imagery stream failed.")
            return
        try:
            self.send_response(206 if requested is not None else 200)
            self.send_header("Content-Type", "image/tiff")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            if requested is not None:
                self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
            self.send_header("Content-Length", str(last - first + 1))
            self.end_headers()
            if not head:
                self.wfile.write(body)
        except (ConnectionError, TimeoutError):
            # The render that asked was cancelled. The bytes are cached for next time.
            self.close_connection = True

    def _serve_tile(self, proxy: ImageryProxy, tile: TileRef, *, head: bool) -> None:
        try:
            body = proxy.render_tile(tile)
        except StreamError as exc:
            proxy.report(AssetRef("", tile.asset), exc)
            self._refuse(exc.status, str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - a server thread must answer, not die
            proxy.report(AssetRef("", tile.asset), StreamError(f"{type(exc).__name__}: {exc}"))
            self._refuse(500, "The imagery tile could not be drawn.")
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            # Kept out of QGIS's HTTP cache: rendered tiles are licensed pixels.
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
        except (ConnectionError, TimeoutError):
            self.close_connection = True


class ImageryProxy:
    """A started loopback server in front of a :class:`StreamService`."""

    def __init__(
        self,
        service: StreamService,
        *,
        on_problem: ProblemCallback | None = None,
        token: str | None = None,
        tiles: TileRenderer | None = None,
    ) -> None:
        self.service = service
        self._tiles = tiles
        self.token = token or secrets.token_urlsafe(24)
        self._on_problem = on_problem
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.proxy = self
        self.port = int(self._server.server_address[1])
        self._hosts = {f"127.0.0.1:{self.port}", "127.0.0.1"}
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.5},
            name="cvi-imagery-proxy",
            daemon=True,
        )
        self._closed = False
        self._thread.start()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def prefix(self) -> str:
        """The URL every source on this server starts with."""
        return f"http://127.0.0.1:{self.port}/"

    def authorise(self, path: str, host: str) -> AssetRef | TileRef | None:
        """The asset or tile a request may read, or ``None``.

        The ``Host`` check defeats DNS rebinding: a web page cannot reach this server under
        a name of its own choosing. The token check is constant-time.
        """
        if host not in self._hosts:
            return None
        parsed = parse_path(path) or parse_tile_path(path)
        if parsed is None:
            return None
        token, ref = parsed
        if not hmac.compare_digest(token.encode("ascii"), self.token.encode("ascii")):
            return None
        return ref

    def render_tile(self, tile: TileRef) -> bytes:
        if self._tiles is None:
            raise NotFoundError("This server draws no combined layer.")
        return self._tiles(tile)

    def report(self, ref: AssetRef, error: StreamError) -> None:
        if self._on_problem is None or isinstance(error, RangeNotSatisfiableError):
            return
        # Reporting must never break serving.
        with suppress(Exception):
            self._on_problem(ref, error)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._server.shutdown()
        self._server.server_close()
        with self._server.connections_lock:
            connections = list(self._server.connections)
        for connection in connections:
            # Wakes a handler thread blocked reading the next keep-alive request.
            with suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
