"""Tiny stdlib HTTP server for the synthetic demo site (offline tests and local seeding).

Replaces the ``__DEMO_HOST__`` token in text files with the served origin, supports
ETag/Last-Modified conditional GETs, directory redirects and per-path forced status codes
(``server.forced_status = {"/path/": 404}``) for tests.
"""
from __future__ import annotations

import email.utils
import hashlib
import mimetypes
import pathlib
import posixpath
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

DEMO_ROOT = pathlib.Path(__file__).resolve().parents[1] / "demo_site"
HOST_TOKEN = b"__DEMO_HOST__"
TEXT_TYPES = (".html", ".xml", ".txt")


class DemoHandler(BaseHTTPRequestHandler):
    server_version = "AUDemo/1.0"

    def log_message(self, fmt, *args):  # keep test output quiet
        pass

    def do_HEAD(self):
        self._serve(head=True)

    def do_GET(self):
        self._serve(head=False)

    def _send(self, status: int, body: bytes = b"", headers: dict | None = None, head: bool = False):
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and not head:
            self.wfile.write(body)

    def _serve(self, head: bool) -> None:
        srv = self.server
        path = posixpath.normpath(unquote(urlsplit(self.path).path))
        url_path = urlsplit(self.path).path
        forced = getattr(srv, "forced_status", {}).get(url_path)
        if forced:
            return self._send(forced, b"forced status", {"Content-Type": "text/plain"}, head)
        override = getattr(srv, "overrides", {}).get(url_path)
        root: pathlib.Path = srv.root
        target = (root / path.lstrip("/")).resolve()
        if root not in target.parents and target != root:
            return self._send(403, b"forbidden", {"Content-Type": "text/plain"}, head)
        if override is None:
            if target.is_dir():
                if not url_path.endswith("/"):
                    return self._send(301, b"", {"Location": url_path + "/"}, head)
                target = target / "index.html"
            if not target.is_file():
                return self._send(404, b"<html><body><h1>Not found</h1></body></html>",
                                  {"Content-Type": "text/html; charset=utf-8"}, head)
            body = target.read_bytes()
            mtime = target.stat().st_mtime
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        else:
            body, mtime, ctype = override.encode("utf-8"), 1_700_000_000, "text/html"
        if target.suffix in TEXT_TYPES or override is not None:
            body = body.replace(HOST_TOKEN, srv.origin.encode())
            ctype += "; charset=utf-8"
        etag = '"' + hashlib.sha1(body).hexdigest()[:16] + '"'
        last_mod = email.utils.formatdate(int(mtime), usegmt=True)
        headers = {"Content-Type": ctype, "ETag": etag, "Last-Modified": last_mod}
        inm = self.headers.get("If-None-Match")
        ims = self.headers.get("If-Modified-Since")
        if inm == etag or (inm is None and ims and _not_after(int(mtime), ims)):
            return self._send(304, b"", {"ETag": etag, "Last-Modified": last_mod}, head)
        self._send(200, body, headers, head)


def _not_after(mtime: int, ims: str) -> bool:
    try:
        return mtime <= email.utils.parsedate_to_datetime(ims).timestamp()
    except (TypeError, ValueError):
        return False


def start_server(port: int = 8765, root: pathlib.Path | None = None, host: str = "127.0.0.1"):
    """Start the demo server in a daemon thread; returns (server, thread). Use port=0 for a free port."""
    srv = ThreadingHTTPServer((host, port), DemoHandler)
    srv.daemon_threads = True
    srv.root = (root or DEMO_ROOT).resolve()
    srv.origin = f"http://{host}:{srv.server_address[1]}"
    srv.forced_status = {}
    srv.overrides = {}
    t = threading.Thread(target=srv.serve_forever, name="demo-site", daemon=True)
    t.start()
    return srv, t
