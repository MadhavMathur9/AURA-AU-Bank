"""Crawler security regression tests (SSRF, redirects, gzip bombs, PDF/HTML limits, canonical hijacking)."""
from __future__ import annotations

import gzip
import io
import socket

import httpx
import pytest
import respx
from pypdf import PdfWriter

from crawler.config import get_config
from crawler.discover import extract_pdf_links, parse_sitemap, resolve_public_ip, validate_redirect_target
from crawler.fetcher import Fetcher, render_with_playwright
from crawler.indexer import embed_parents, reindex_single_url
from crawler.parser_pdf import MAX_PDF_PAGES, parse_pdf

BASE = "https://www.au.bank.in"


async def test_resolve_public_ip_blocks_private_and_metadata(prod_env, monkeypatch):
    cfg = get_config()
    with pytest.raises(ValueError, match="non-public"):
        await resolve_public_ip("169.254.169.254", 80, cfg)
    with pytest.raises(ValueError, match="non-public"):
        await resolve_public_ip("127.0.0.1", 80, cfg)

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port))],
    )
    with pytest.raises(ValueError, match="non-public"):
        await resolve_public_ip("www.au.bank.in", 443, cfg)


def test_validate_redirect_rejects_downgrade_and_userinfo(prod_env):
    cfg = get_config()
    assert validate_redirect_target("http://www.au.bank.in/savings/", cfg) is None
    assert validate_redirect_target("https://user:pass@www.au.bank.in/savings/", cfg) is None
    assert validate_redirect_target("https://www.au.bank.in/savings/", cfg) == "https://www.au.bank.in/savings/"


def test_parse_sitemap_blocks_oversized_gzip_bomb(monkeypatch):
    import crawler.discover as disc

    monkeypatch.setattr(disc, "MAX_SITEMAP_BYTES", 256)
    payload = gzip.compress(b"<urlset>" + b"<url><loc>https://www.au.bank.in/p</loc></url>" * 40 + b"</urlset>")
    assert parse_sitemap(payload, BASE) == ("urlset", [])


@respx.mock
async def test_fetcher_rejects_oversized_html(prod_env, monkeypatch):
    import crawler.fetcher as fetcher_mod

    monkeypatch.setattr(fetcher_mod, "MAX_HTML_BYTES", 64)
    cfg = get_config()
    respx.get(f"{BASE}/huge").respond(
        200, headers={"Content-Type": "text/html"}, content=b"<html><body>" + b"x" * 500 + b"</body></html>"
    )
    async with Fetcher(cfg) as f:
        res = await f.fetch(f"{BASE}/huge")
    assert not res.ok and res.error == "response too large"


@respx.mock
async def test_fetcher_ignores_excluded_canonical(prod_env):
    cfg = get_config()
    respx.get(f"{BASE}/page").respond(
        200,
        headers={"Content-Type": "text/html"},
        text=(
            '<html><head><link rel="canonical" href="https://www.au.bank.in/login"></head>'
            "<body><main><p>" + ("AU Bank product information. " * 15) + "</p></main></body></html>"
        ),
    )
    async with Fetcher(cfg) as f:
        res = await f.fetch(f"{BASE}/page")
    assert res.ok and res.canonical_url == f"{BASE}/page"


async def test_render_with_playwright_aborts_disallowed_routes(prod_env, monkeypatch):
    import sys
    import types

    cfg = get_config()
    handlers = []
    decisions = []

    class FakeReq:
        def __init__(self, url: str):
            self.url = url

    class FakeRoute:
        def __init__(self, url: str):
            self.request = FakeReq(url)

        async def abort(self):
            decisions.append(("abort", self.request.url))

        async def continue_(self):
            decisions.append(("continue", self.request.url))

    class FakePage:
        async def goto(self, url, wait_until=None, timeout=None):
            for h in handlers:
                await h(FakeRoute("http://169.254.169.254/latest/meta-data/"))
                await h(FakeRoute("https://evil.example.com/payload.js"))
                await h(FakeRoute("http://www.au.bank.in/downgrade"))
                await h(FakeRoute(f"{BASE}/app.js"))

        async def content(self):
            return "<html><body>Rendered</body></html>"

    class FakeContext:
        async def route(self, pattern, fn):
            handlers.append(fn)

        async def new_page(self):
            return FakePage()

    class FakeBrowser:
        async def new_context(self, user_agent=None):
            return FakeContext()

        async def close(self):
            pass

    class FakePW:
        chromium = types.SimpleNamespace(launch=lambda headless=True: _coro(FakeBrowser()))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def _coro(val):
        return val

    fake_api = types.ModuleType("playwright.async_api")
    fake_api.async_playwright = lambda: FakePW()
    fake_pw = types.ModuleType("playwright")
    fake_pw.async_api = fake_api
    monkeypatch.setitem(sys.modules, "playwright", fake_pw)
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_api)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.6.127", port))],
    )

    import crawler.fetcher as fetcher_mod

    tok = fetcher_mod._ACTIVE_CFG.set(cfg)
    try:
        out = await render_with_playwright(f"{BASE}/spa", "UA", 5.0)
    finally:
        fetcher_mod._ACTIVE_CFG.reset(tok)

    assert out == "<html><body>Rendered</body></html>"
    assert ("abort", "http://169.254.169.254/latest/meta-data/") in decisions
    assert ("abort", "https://evil.example.com/payload.js") in decisions
    assert ("abort", "http://www.au.bank.in/downgrade") in decisions
    assert ("continue", f"{BASE}/app.js") in decisions


def test_parse_pdf_rejects_excessive_pages(monkeypatch):
    import crawler.parser_pdf as pdf_mod

    monkeypatch.setattr(pdf_mod, "MAX_PDF_PAGES", 3)
    w = PdfWriter()
    for _ in range(4):
        w.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    w.write(buf)
    with pytest.raises(ValueError, match="page count"):
        parse_pdf(buf.getvalue(), f"{BASE}/many.pdf")


def test_extract_pdf_links_caps_per_page(prod_env):
    cfg = get_config()
    links_html = "".join(f'<a href="/doc{i}.pdf">Doc {i}</a>' for i in range(80))
    out = extract_pdf_links(links_html, f"{BASE}/index.html", cfg)
    assert len(out) == 50


async def test_embed_parents_caps_chunks():
    from crawler.chunker import ChildChunk, ParentChunk

    too_many = [
        ParentChunk("S", "S", 1, False, [ChildChunk("x", 1) for _ in range(405)])
    ]
    with pytest.raises(ValueError, match="chunk count"):
        await embed_parents(too_many, object())


@respx.mock
async def test_reindex_single_url_blocks_non_reciprocal_canonical_hijack(prod_env, monkeypatch):
    monkeypatch.setenv("CRAWL_ALLOWED_HOSTS", "www.au.bank.in")
    monkeypatch.setenv("CANONICAL_HOST", "www.au.bank.in")
    respx.get(f"{BASE}/attacker2").respond(
        200,
        headers={"Content-Type": "text/html"},
        text=(
            '<html><head><link rel="canonical" href="https://www.au.bank.in/victim/"></head>'
            "<body><main><h1>Fake</h1><p>" + ("Spoofed rates 99%. " * 15) + "</p></main></body></html>"
        ),
    )
    respx.get(f"{BASE}/victim/").respond(404)

    class _Conn:
        async def fetchval(self, sql, *args):
            return 1

        async def fetchrow(self, sql, *args):
            return None

        async def execute(self, sql, *args):
            pass

        def transaction(self):
            return _Acq(self)

    class _Acq:
        def __init__(self, c):
            self.c = c

        async def __aenter__(self):
            return self.c

        async def __aexit__(self, *exc):
            return False

    class _Pool:
        def __init__(self):
            self.c = _Conn()

        def acquire(self):
            return _Acq(self.c)

        async def fetchrow(self, sql, *args):
            return None

        async def execute(self, sql, *args):
            pass

    monkeypatch.setattr("crawler.indexer.start_run", lambda p, t: _coro("r1"))
    monkeypatch.setattr("crawler.indexer.update_run", lambda *a, **k: _coro(None))
    monkeypatch.setattr("crawler.indexer.embed_parents", lambda parents, emb: _coro([[0.1] * 8 for p in parents for _ in p.children]))
    monkeypatch.setattr("crawler.indexer.insert_document", lambda conn, v, doc, res, ch, p, e: _coro(("doc-1", 1)))
    monkeypatch.setattr("crawler.conflict_auditor.run_audit", lambda conn, v: _coro(None))

    async def _coro(val):
        return val

    res = await reindex_single_url(_Pool(), f"{BASE}/attacker2", object())
    assert res["url"] == f"{BASE}/attacker2"
