"""Local-only static & archived media server for the QZoneWatch WebView UI.

Security guarantees:
- Binds strictly to 127.0.0.1 on an ephemeral port.
- Enforces a strict Content-Security-Policy blocking all external network loads.
- Requires a per-launch cryptographic token for all local archived media/avatar routes.
- Validates every local file path with Path.resolve().is_relative_to(account_dir)
  and magic-byte image inspection before serving.
"""
from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import sys
import threading
from urllib.parse import parse_qs, urlsplit

from qzonewatch.desktop.timeline_media import _kind, _local


_BUNDLE_ROOT = Path(sys._MEIPASS) if getattr(sys, "_MEIPASS", None) else Path(__file__).resolve().parents[2]
UI_DIR = (_BUNDLE_ROOT / "ui").resolve()

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "media-src 'none'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/obsidian.css": ("obsidian.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml; charset=utf-8"),
    "/icon.png": ("icon.png", "image/png"),
    "/favicon.ico": ("icon.ico", "image/x-icon"),
}


def _image_mime(path: Path) -> str | None:
    try:
        with path.open("rb") as handle:
            header = handle.read(16)
    except OSError:
        return None
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    if header.startswith(b"BM"):
        return "image/bmp"
    if header.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"
    return None


class LocalAssetServer:
    """Thread-safe loopback HTTP server serving only bundled UI and verified local images."""

    def __init__(self, data_dir: Path, ui_dir: Path = UI_DIR):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.ui_dir = Path(ui_dir).resolve()
        self.token = secrets.token_urlsafe(24)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("LocalAssetServer is not started")
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> str:
        if self._server is not None:
            return self.base_url
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                return

            def _send_bytes(self, body: bytes, content_type: str, status: int = HTTPStatus.OK, cache: str = "no-store"):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Security-Policy", CSP_HEADER)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cache-Control", cache)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _send_error_text(self, status: int, message: str = "Not Found"):
                self._send_bytes(message.encode("utf-8"), "text/plain; charset=utf-8", status=status)

            def do_HEAD(self):  # noqa: N802
                self.do_GET()

            def do_GET(self):  # noqa: N802
                parsed = urlsplit(self.path)
                path = parsed.path
                query = parse_qs(parsed.query, keep_blank_values=False)

                if path in STATIC_FILES:
                    filename, mime = STATIC_FILES[path]
                    target = (outer.ui_dir / filename).resolve()
                    if not target.is_relative_to(outer.ui_dir) or not target.is_file():
                        self._send_error_text(HTTPStatus.NOT_FOUND, "UI asset missing")
                        return
                    try:
                        data = target.read_bytes()
                    except OSError:
                        self._send_error_text(HTTPStatus.INTERNAL_SERVER_ERROR, "Read error")
                        return
                    self._send_bytes(data, mime, cache="no-cache")
                    return

                if path in ("/local/avatar", "/local/media"):
                    req_token = (query.get("token") or [""])[0]
                    if not req_token or not secrets.compare_digest(req_token, outer.token):
                        self._send_error_text(HTTPStatus.FORBIDDEN, "Forbidden")
                        return
                    account = (query.get("account") or [""])[0]
                    if not account.isdigit():
                        self._send_error_text(HTTPStatus.BAD_REQUEST, "Invalid account")
                        return
                    account_dir = (outer.data_dir / account).resolve()
                    if not account_dir.is_relative_to(outer.data_dir) or not account_dir.is_dir():
                        self._send_error_text(HTTPStatus.NOT_FOUND, "Account directory missing")
                        return

                    if path == "/local/avatar":
                        uin = (query.get("uin") or [""])[0]
                        if not uin.isdigit():
                            self._send_error_text(HTTPStatus.BAD_REQUEST, "Invalid uin")
                            return
                        target = _local(account_dir / "avatars" / f"{uin}.png", account_dir)
                        if target is None or target.stat().st_size > 2 * 1024 * 1024 or _kind(target) != "image":
                            self._send_error_text(HTTPStatus.NOT_FOUND, "Avatar not cached")
                            return
                    else:
                        raw_file = (query.get("file") or [""])[0]
                        target = _local(raw_file, account_dir)
                        if target is None or _kind(target) != "image":
                            self._send_error_text(HTTPStatus.NOT_FOUND, "Media unavailable")
                            return

                    mime = _image_mime(target)
                    if not mime:
                        self._send_error_text(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Unsupported image")
                        return
                    try:
                        data = target.read_bytes()
                    except OSError:
                        self._send_error_text(HTTPStatus.NOT_FOUND, "Unreadable file")
                        return
                    self._send_bytes(data, mime, cache="private, max-age=300")
                    return

                self._send_error_text(HTTPStatus.NOT_FOUND, "Not Found")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="qzone-local-ui")
        self._thread.start()
        return self.base_url

    def stop(self):
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
            self._thread = None
