"""Serve a real AU Small Finance Bank static snapshot (real_snapshot/) over local HTTP.

Builds a deterministic route map at startup without modifying any files in the snapshot directory:
  - HTML files with a valid AU Bank canonical (<link rel="canonical" href="https://(www.)?au.bank.in/...">
    or aubank.in) are served at their canonical path (collisions deduplicated with numeric suffixes).
  - HTML files without a valid AU Bank canonical are served under /pages/<slug>/.
  - PDF files are served under /docs/<url-safe-slug>.pdf with Content-Type: application/pdf.
  - Serves /robots.txt, /sitemap.xml (all HTML routes + /docs-index/), /docs-index/ (linking to every
    /docs/*.pdf for 1-hop PDF discovery), and /_manifest.json for auditing.
  - Rewrites AU Bank <link rel="canonical"> tags in-memory to the local server origin so the crawler
    never drops pages due to off-host canonical URLs and never contacts the live internet. Also
    rewrites unserved root-relative .pdf links inside snapshot HTML to https://www.au.bank.in/...
    so the crawler does not chase hundreds of uncaptured live-site PDF paths (getting 404s) while
    remaining strictly offline (off-host URLs are ignored by crawler.discover.normalize_url).

Usage:
    python scripts/serve_real_snapshot.py [--host 127.0.0.1] [--port 8766] [--dir real_snapshot]
    python scripts/serve_real_snapshot.py --dry-run
"""
from __future__ import annotations

import argparse
import email.utils
import hashlib
import html as html_lib
import json
import pathlib
import posixpath
import re
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
from xml.sax.saxutils import escape as xml_escape

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_SNAPSHOT_DIR = ROOT / "real_snapshot"

AU_CANONICAL_HOSTS = frozenset({
    "www.au.bank.in",
    "au.bank.in",
    "www.aubank.in",
    "aubank.in",
})
RESERVED_ROUTES = frozenset({
    "/robots.txt",
    "/sitemap.xml",
    "/docs-index",
    "/docs-index/",
    "/_manifest.json",
})

_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_ANCHOR_TAG_RE = re.compile(r"<a\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(
    r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""",
    re.DOTALL,
)
_HREF_ATTR_RE = re.compile(
    r"""(\bhref\s*=\s*)(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""",
    re.IGNORECASE | re.DOTALL,
)
_MULTI_SLASH_RE = re.compile(r"/{2,}")
_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class RouteEntry:
    route: str
    filepath: pathlib.Path
    filename: str
    kind: str  # "html" | "pdf"
    size_bytes: int
    original_canonical: str | None = None

    def to_manifest_dict(self) -> dict:
        return {
            "filename": self.filename,
            "original_canonical": self.original_canonical,
            "size_bytes": self.size_bytes,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class SnapshotCatalog:
    root: pathlib.Path
    routes: dict[str, RouteEntry]
    html_routes: tuple[str, ...]
    pdf_routes: tuple[str, ...]

    def manifest(self) -> dict[str, dict]:
        return {route: self.routes[route].to_manifest_dict() for route in sorted(self.routes)}


def slugify(text: str, fallback: str = "item") -> str:
    """Convert an arbitrary filename stem into a clean, deterministic URL-safe ASCII slug."""
    norm = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = _NON_SLUG_RE.sub("-", norm.lower()).strip("-")
    return slug or fallback


def _parse_attrs(tag_html: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for m in _ATTR_RE.finditer(tag_html):
        name = m.group(1).lower()
        val = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else m.group(4))
        attrs[name] = html_lib.unescape(val or "").strip()
    return attrs


def _is_canonical_link_tag(tag_html: str) -> tuple[bool, str | None]:
    attrs = _parse_attrs(tag_html)
    rel_tokens = {tok.lower() for tok in attrs.get("rel", "").split()}
    if "canonical" not in rel_tokens:
        return False, None
    href = attrs.get("href", "").strip()
    return True, href or None


def _is_au_canonical(href: str | None) -> bool:
    if not href:
        return False
    try:
        parts = urlsplit(href)
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    return parts.scheme.lower() in ("http", "https") and host in AU_CANONICAL_HOSTS


def extract_canonical(raw_bytes: bytes) -> str | None:
    """Extract the first valid AU Bank <link rel="canonical" href="..."> URL from raw HTML bytes."""
    text = raw_bytes.decode("utf-8", errors="replace")
    for m in _LINK_TAG_RE.finditer(text):
        is_canon, href = _is_canonical_link_tag(m.group(0))
        if is_canon and _is_au_canonical(href):
            return href
    return None


def _normalize_canonical_path(href: str) -> str:
    parts = urlsplit(href)
    path = _MULTI_SLASH_RE.sub("/", parts.path or "/")
    if not path.startswith("/"):
        path = "/" + path
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    return path


def _dedupe_route(candidate: str, taken: set[str], suffix_ext: str = "") -> str:
    """Ensure ``candidate`` is not in ``taken`` or RESERVED_ROUTES by adding a clean numeric suffix."""
    if candidate not in taken and candidate not in RESERVED_ROUTES:
        return candidate

    trailing_slash = candidate.endswith("/") and candidate != "/"
    if candidate == "/":
        base = "/page"
    elif suffix_ext and candidate.endswith(suffix_ext):
        base = candidate[: -len(suffix_ext)]
    elif trailing_slash:
        base = candidate[:-1]
    else:
        base = candidate

    idx = 2
    while True:
        if suffix_ext:
            alt = f"{base}-{idx}{suffix_ext}"
        elif trailing_slash:
            alt = f"{base}-{idx}/"
        else:
            alt = f"{base}-{idx}"
        if alt not in taken and alt not in RESERVED_ROUTES:
            return alt
        idx += 1


def build_route_map(root: pathlib.Path) -> SnapshotCatalog:
    """Scan ``root`` read-only and build a deterministic route map for all HTML and PDF files."""
    resolved_root = pathlib.Path(root).resolve()
    if not resolved_root.is_dir():
        raise FileNotFoundError(f"Snapshot directory does not exist: {resolved_root}")

    all_files = sorted(
        (p for p in resolved_root.rglob("*") if p.is_file()),
        key=lambda p: (p.relative_to(resolved_root).as_posix().lower(), p.relative_to(resolved_root).as_posix()),
    )

    html_files = [p for p in all_files if p.suffix.lower() in (".html", ".htm")]
    pdf_files = [p for p in all_files if p.suffix.lower() == ".pdf"]

    routes: dict[str, RouteEntry] = {}
    taken: set[str] = set()
    html_routes: list[str] = []
    pdf_routes: list[str] = []

    # First pass: HTML files with valid AU Bank canonicals so they claim their exact paths first.
    with_canonical: list[tuple[pathlib.Path, str]] = []
    without_canonical: list[pathlib.Path] = []
    for path in html_files:
        canon = extract_canonical(path.read_bytes())
        if canon:
            with_canonical.append((path, canon))
        else:
            without_canonical.append(path)

    for path, canon in with_canonical:
        rel_name = path.relative_to(resolved_root).as_posix()
        candidate = _normalize_canonical_path(canon)
        route = _dedupe_route(candidate, taken)
        taken.add(route)
        entry = RouteEntry(
            route=route,
            filepath=path,
            filename=rel_name,
            kind="html",
            size_bytes=path.stat().st_size,
            original_canonical=canon,
        )
        routes[route] = entry
        html_routes.append(route)

    for path in without_canonical:
        rel_name = path.relative_to(resolved_root).as_posix()
        stem = path.relative_to(resolved_root).with_suffix("").as_posix()
        candidate = f"/pages/{slugify(stem, fallback='page')}/"
        route = _dedupe_route(candidate, taken)
        taken.add(route)
        entry = RouteEntry(
            route=route,
            filepath=path,
            filename=rel_name,
            kind="html",
            size_bytes=path.stat().st_size,
            original_canonical=None,
        )
        routes[route] = entry
        html_routes.append(route)

    for path in pdf_files:
        rel_name = path.relative_to(resolved_root).as_posix()
        stem = path.relative_to(resolved_root).with_suffix("").as_posix()
        candidate = f"/docs/{slugify(stem, fallback='document')}.pdf"
        route = _dedupe_route(candidate, taken, suffix_ext=".pdf")
        taken.add(route)
        entry = RouteEntry(
            route=route,
            filepath=path,
            filename=rel_name,
            kind="pdf",
            size_bytes=path.stat().st_size,
            original_canonical=None,
        )
        routes[route] = entry
        pdf_routes.append(route)

    html_routes.sort()
    pdf_routes.sort()
    return SnapshotCatalog(
        root=resolved_root,
        routes=routes,
        html_routes=tuple(html_routes),
        pdf_routes=tuple(pdf_routes),
    )


def rewrite_html_for_local(
    raw_bytes: bytes,
    *,
    origin: str,
    route: str,
    known_routes: set[str] | frozenset[str],
) -> bytes:
    """Rewrite served HTML in-memory:

    1. Rewrite any AU Bank <link rel="canonical" href="..."> to ``<origin><route>`` so
       crawler.fetcher resolves canonical_url on the local host and never contacts the live site.
    2. Rewrite relative <a href="*.pdf"> links whose resolved path is NOT served by this snapshot
       server to https://www.au.bank.in<path> so crawler.discover.extract_pdf_links skips
       uncaptured live-site PDFs instead of generating hundreds of 404 failures.
    """
    text = raw_bytes.decode("utf-8", errors="replace")
    local_canonical = f"{origin}{route}"

    def _rewrite_link(match: re.Match[str]) -> str:
        tag = match.group(0)
        is_canon, href = _is_canonical_link_tag(tag)
        if not is_canon or not _is_au_canonical(href):
            return tag
        escaped = html_lib.escape(local_canonical, quote=True)
        return _HREF_ATTR_RE.sub(lambda m: f'{m.group(1)}"{escaped}"', tag, count=1)

    def _rewrite_anchor(match: re.Match[str]) -> str:
        tag = match.group(0)
        hm = _HREF_ATTR_RE.search(tag)
        if not hm:
            return tag
        raw_href = hm.group(2) if hm.group(2) is not None else (hm.group(3) if hm.group(3) is not None else hm.group(4))
        href = html_lib.unescape(raw_href or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            return tag
        try:
            parts = urlsplit(href)
        except ValueError:
            return tag
        # Leave absolute / protocol-relative URLs untouched (crawler ignores off-host URLs).
        if parts.scheme or parts.netloc:
            return tag
        if not parts.path.lower().endswith(".pdf"):
            return tag
        resolved = urlsplit(urljoin(local_canonical, href))
        norm_path = _MULTI_SLASH_RE.sub("/", resolved.path or "/")
        if norm_path in known_routes:
            return tag
        external_href = urlunsplit(("https", "www.au.bank.in", norm_path, resolved.query, resolved.fragment))
        escaped = html_lib.escape(external_href, quote=True)
        return _HREF_ATTR_RE.sub(lambda m: f'{m.group(1)}"{escaped}"', tag, count=1)

    text = _LINK_TAG_RE.sub(_rewrite_link, text)
    text = _ANCHOR_TAG_RE.sub(_rewrite_anchor, text)
    return text.encode("utf-8")


def render_robots_txt(origin: str) -> bytes:
    return f"User-agent: *\nAllow: /\nSitemap: {origin}/sitemap.xml\n".encode("utf-8")


def render_sitemap_xml(origin: str, catalog: SnapshotCatalog) -> bytes:
    urls: list[str] = list(catalog.html_routes)
    if "/docs-index/" not in urls:
        urls.append("/docs-index/")
    if "/" not in catalog.routes:
        urls.insert(0, "/")
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for route in urls:
        loc = xml_escape(f"{origin}{route}")
        lines.append(f"  <url><loc>{loc}</loc></url>")
    lines.append("</urlset>\n")
    return "\n".join(lines).encode("utf-8")


def render_docs_index_html(origin: str, catalog: SnapshotCatalog) -> bytes:
    items: list[str] = []
    for route in catalog.pdf_routes:
        entry = catalog.routes[route]
        size_kb = max(1, round(entry.size_bytes / 1024))
        label = html_lib.escape(entry.filename)
        href = html_lib.escape(route, quote=True)
        items.append(f'      <li><a href="{href}">{label}</a> ({size_kb:,} KB)</li>')
    list_html = "\n".join(items)
    canonical = html_lib.escape(f"{origin}/docs-index/", quote=True)
    body = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>AU Small Finance Bank — Snapshot PDF Document Index</title>
  <link rel="canonical" href="{canonical}">
</head>
<body>
  <main>
    <h1>AU Small Finance Bank — Official Snapshot Documents and Forms</h1>
    <p>This index lists all {len(catalog.pdf_routes)} official AU Small Finance Bank PDF documents
    captured in the local real snapshot archive, including schedules of charges, annual reports,
    policy documents, press releases, investor intimations, and customer service forms.</p>
    <ul>
{list_html}
    </ul>
  </main>
</body>
</html>
"""
    return body.encode("utf-8")


def render_fallback_home_html(origin: str, catalog: SnapshotCatalog) -> bytes:
    canonical = html_lib.escape(f"{origin}/", quote=True)
    page_items = [
        f'      <li><a href="{html_lib.escape(r, quote=True)}">{html_lib.escape(catalog.routes[r].filename)}</a></li>'
        for r in catalog.html_routes
    ]
    body = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>AU Small Finance Bank — Local Snapshot Index</title>
  <link rel="canonical" href="{canonical}">
</head>
<body>
  <main>
    <h1>AU Small Finance Bank — Local Snapshot</h1>
    <p>Local offline mirror serving {len(catalog.html_routes)} HTML pages and {len(catalog.pdf_routes)}
    PDF documents from the captured AU Small Finance Bank snapshot directory.</p>
    <p><a href="/docs-index/">Browse all captured PDF documents</a></p>
    <ul>
{chr(10).join(page_items)}
    </ul>
  </main>
</body>
</html>
"""
    return body.encode("utf-8")


def _not_after(mtime: int, ims: str) -> bool:
    try:
        return mtime <= email.utils.parsedate_to_datetime(ims).timestamp()
    except (TypeError, ValueError):
        return False


class RealSnapshotHandler(BaseHTTPRequestHandler):
    server_version = "AURealSnapshot/1.0"

    def log_message(self, fmt: str, *args) -> None:
        if not getattr(self.server, "quiet", False):
            super().log_message(fmt, *args)

    def do_HEAD(self) -> None:
        self._serve(head=True)

    def do_GET(self) -> None:
        self._serve(head=False)

    def _send(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None, head: bool = False) -> None:
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and not head:
            self.wfile.write(body)

    def _send_with_cache(self, body: bytes, content_type: str, mtime: float, head: bool) -> None:
        etag = '"' + hashlib.sha1(body).hexdigest()[:16] + '"'
        mtime_int = int(mtime)
        last_mod = email.utils.formatdate(mtime_int, usegmt=True)
        inm = self.headers.get("If-None-Match")
        ims = self.headers.get("If-Modified-Since")
        if inm == etag or (inm is None and ims and _not_after(mtime_int, ims)):
            self._send(304, b"", {"ETag": etag, "Last-Modified": last_mod}, head)
            return
        self._send(
            200,
            body,
            {"Content-Type": content_type, "ETag": etag, "Last-Modified": last_mod},
            head,
        )

    def _serve(self, head: bool) -> None:
        srv: RealSnapshotHTTPServer = self.server  # type: ignore[assignment]
        raw_path = unquote(urlsplit(self.path).path)
        norm_path = posixpath.normpath(raw_path) if raw_path else "/"
        if raw_path.endswith("/") and norm_path != "/":
            norm_path += "/"
        if not norm_path.startswith("/"):
            norm_path = "/" + norm_path

        if norm_path == "/robots.txt":
            self._send_with_cache(render_robots_txt(srv.origin), "text/plain; charset=utf-8", srv.started_at, head)
            return
        if norm_path == "/sitemap.xml":
            self._send_with_cache(
                render_sitemap_xml(srv.origin, srv.catalog),
                "application/xml; charset=utf-8",
                srv.started_at,
                head,
            )
            return
        if norm_path == "/docs-index":
            self._send(301, b"", {"Location": "/docs-index/"}, head)
            return
        if norm_path == "/docs-index/":
            self._send_with_cache(
                render_docs_index_html(srv.origin, srv.catalog),
                "text/html; charset=utf-8",
                srv.started_at,
                head,
            )
            return
        if norm_path == "/_manifest.json":
            payload = json.dumps(srv.catalog.manifest(), indent=2, sort_keys=True).encode("utf-8")
            self._send_with_cache(payload, "application/json; charset=utf-8", srv.started_at, head)
            return

        entry = srv.catalog.routes.get(norm_path)
        if entry is None:
            # Handle trailing-slash mismatch cleanly via 301 redirect if the alternate exists.
            alt = norm_path.rstrip("/") if norm_path.endswith("/") and norm_path != "/" else f"{norm_path}/"
            if alt in srv.catalog.routes:
                self._send(301, b"", {"Location": alt}, head)
                return
            if norm_path == "/":
                self._send_with_cache(
                    render_fallback_home_html(srv.origin, srv.catalog),
                    "text/html; charset=utf-8",
                    srv.started_at,
                    head,
                )
                return
            self._send(
                404,
                b"<html><body><h1>Not found</h1></body></html>",
                {"Content-Type": "text/html; charset=utf-8"},
                head,
            )
            return

        raw = entry.filepath.read_bytes()
        mtime = entry.filepath.stat().st_mtime
        if entry.kind == "pdf":
            self._send_with_cache(raw, "application/pdf", mtime, head)
            return

        rewritten = rewrite_html_for_local(
            raw,
            origin=srv.origin,
            route=entry.route,
            known_routes=srv.known_routes,
        )
        self._send_with_cache(rewritten, "text/html; charset=utf-8", mtime, head)


class RealSnapshotHTTPServer(ThreadingHTTPServer):
    catalog: SnapshotCatalog
    known_routes: frozenset[str]
    origin: str
    started_at: float
    quiet: bool


def start_server(
    port: int = 8766,
    root: pathlib.Path | str | None = None,
    host: str = "127.0.0.1",
    *,
    quiet: bool = False,
) -> tuple[RealSnapshotHTTPServer, threading.Thread]:
    """Start the real snapshot server in a daemon thread; returns (server, thread). Use port=0 for a free port."""
    snapshot_dir = pathlib.Path(root) if root is not None else DEFAULT_SNAPSHOT_DIR
    catalog = build_route_map(snapshot_dir)
    srv = RealSnapshotHTTPServer((host, port), RealSnapshotHandler)
    srv.daemon_threads = True
    srv.catalog = catalog
    srv.known_routes = frozenset(catalog.routes.keys())
    srv.origin = f"http://{host}:{srv.server_address[1]}"
    srv.started_at = time.time()
    srv.quiet = quiet
    thread = threading.Thread(target=srv.serve_forever, name="real-snapshot-server", daemon=True)
    thread.start()
    return srv, thread


def print_dry_run_summary(catalog: SnapshotCatalog, origin: str) -> None:
    with_canon = sum(1 for r in catalog.html_routes if catalog.routes[r].original_canonical)
    without_canon = len(catalog.html_routes) - with_canon
    total_html_bytes = sum(catalog.routes[r].size_bytes for r in catalog.html_routes)
    total_pdf_bytes = sum(catalog.routes[r].size_bytes for r in catalog.pdf_routes)

    print(f"Snapshot root : {catalog.root}")
    print(f"Origin        : {origin}")
    print(f"Total routes  : {len(catalog.routes)} ({len(catalog.html_routes)} HTML + {len(catalog.pdf_routes)} PDF)")
    print(f"  HTML        : {with_canon} canonical-routed, {without_canon} slug-routed (/pages/...) "
          f"({total_html_bytes / (1024 * 1024):.2f} MB)")
    print(f"  PDF         : {len(catalog.pdf_routes)} routes under /docs/*.pdf "
          f"({total_pdf_bytes / (1024 * 1024):.2f} MB)")
    print(f"  Sitemap URLs: {len(catalog.html_routes) + 1} (all HTML routes + /docs-index/)")

    largest_pdfs = sorted(
        (catalog.routes[r] for r in catalog.pdf_routes),
        key=lambda e: e.size_bytes,
        reverse=True,
    )[:5]
    print("\nLargest PDFs:")
    for e in largest_pdfs:
        print(f"  {e.size_bytes / (1024 * 1024):6.2f} MB  {e.route}  <- {e.filename}")

    print("\nHTML routes without canonical (/pages/...):")
    for r in catalog.html_routes:
        e = catalog.routes[r]
        if e.original_canonical is None:
            print(f"  {e.route}  <- {e.filename}")

    print("\nSample canonical-routed HTML (first 10):")
    shown = 0
    for r in catalog.html_routes:
        e = catalog.routes[r]
        if e.original_canonical is not None:
            print(f"  {e.route}  <- {e.filename}")
            shown += 1
            if shown >= 10:
                break


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Serve real_snapshot/ locally for offline AU-Guide crawling.")
    ap.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8766, help="Bind port (default: 8766; 0 for ephemeral)")
    ap.add_argument("--dir", dest="snapshot_dir", default=str(DEFAULT_SNAPSHOT_DIR),
                    help="Snapshot directory to serve (default: real_snapshot/)")
    ap.add_argument("--quiet", action="store_true", help="Suppress per-request HTTP logs")
    ap.add_argument("--dry-run", action="store_true", help="Build route map, print summary, and exit without serving")
    args = ap.parse_args(argv)

    if args.dry_run:
        catalog = build_route_map(pathlib.Path(args.snapshot_dir))
        print_dry_run_summary(catalog, f"http://{args.host}:{args.port}")
        return 0

    srv, _ = start_server(port=args.port, root=args.snapshot_dir, host=args.host, quiet=args.quiet)
    print(
        f"Serving {srv.catalog.root} at {srv.origin}/ "
        f"({len(srv.catalog.html_routes)} HTML, {len(srv.catalog.pdf_routes)} PDF) — Ctrl+C to stop"
    )
    print(f"  robots.txt : {srv.origin}/robots.txt")
    print(f"  sitemap    : {srv.origin}/sitemap.xml")
    print(f"  docs index : {srv.origin}/docs-index/")
    print(f"  manifest   : {srv.origin}/_manifest.json")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
