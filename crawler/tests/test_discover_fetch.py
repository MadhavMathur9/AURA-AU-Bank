import gzip

import httpx
import pytest
import respx

from crawler.config import get_config
from crawler.discover import (
    RobotsPolicy, discover_urls, extract_pdf_links, filter_urls, is_excluded, normalize_url, parse_sitemap,
)
from crawler.fetcher import Fetcher, make_client, render_with_playwright

BASE = "https://www.au.bank.in"


def test_normalize_canonical_host_tracking_and_fragment(prod_env):
    cfg = get_config()
    assert normalize_url("http://aubank.in/personal-banking/fd?utm_source=x&b=2&a=1&gclid=1#rates", cfg) == \
        f"{BASE}/personal-banking/fd?a=1&b=2"
    assert normalize_url("HTTPS://AU.BANK.IN:443/x;jsessionid=ABC?fbclid=1&sessionid=9", cfg) == f"{BASE}/x"
    assert normalize_url("/docs/a.pdf", cfg, base="https://www.aubank.in/p/") == f"{BASE}/docs/a.pdf"
    assert normalize_url("https://evil.example.com/x", cfg) is None
    assert normalize_url("mailto:care@au.bank.in", cfg) is None
    assert normalize_url("https://www.au.bank.in", cfg) == f"{BASE}/"


def test_exclude_regexes(prod_env, monkeypatch):
    cfg = get_config()
    assert is_excluded(f"{BASE}/login", cfg)
    assert is_excluded(f"{BASE}/netbanking/home", cfg)
    assert is_excluded(f"{BASE}/careers/", cfg)
    assert not is_excluded(f"{BASE}/personal-banking/savings-account/", cfg)
    monkeypatch.setenv("CRAWL_EXCLUDE_REGEXES", r"/foo||/bar$")
    cfg = get_config()
    assert is_excluded(f"{BASE}/foo/x", cfg) and is_excluded(f"{BASE}/bar", cfg)
    assert not is_excluded(f"{BASE}/login", cfg)


def test_robots_policy_and_multiple_sitemaps():
    text = "User-agent: *\nDisallow: /internal/\nCrawl-delay: 2\nSitemap: https://a/s1.xml\nsitemap: https://a/s2.xml\n"
    rp = RobotsPolicy.from_text(text, "AU-Guide-Crawler/1.0")
    assert rp.sitemaps == ["https://a/s1.xml", "https://a/s2.xml"]
    assert not rp.allowed(f"{BASE}/internal/x")
    assert rp.allowed(f"{BASE}/personal-banking/")
    assert rp.crawl_delay() == 2
    assert RobotsPolicy.from_text("", "ua", 404).allowed(f"{BASE}/anything")
    assert not RobotsPolicy.from_text("", "ua", 403).allowed(f"{BASE}/anything")


def test_parse_sitemap_index_urlset_and_gzip():
    idx = b'<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' \
          b'<sitemap><loc> https://www.au.bank.in/s1.xml </loc></sitemap></sitemapindex>'
    assert parse_sitemap(idx) == ("index", ["https://www.au.bank.in/s1.xml"])
    urlset = b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>/a/</loc></url></urlset>'
    assert parse_sitemap(gzip.compress(urlset), "https://www.au.bank.in/s.xml") == ("urlset", ["https://www.au.bank.in/a/"])
    assert parse_sitemap(b"not xml") == ("urlset", [])


@respx.mock
async def test_discover_recursive_sitemaps_robots_and_filters(prod_env):
    respx.get(f"{BASE}/robots.txt").respond(200, text=(
        "User-agent: *\nDisallow: /private/\n"
        f"Sitemap: {BASE}/sitemap-index.xml\nSitemap: http://aubank.in/sitemap-extra.xml\n"
        "Sitemap: https://other.example.com/sitemap.xml\n"))
    respx.get(f"{BASE}/sitemap-index.xml").respond(200, content=(
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<sitemap><loc>{BASE}/sitemap-a.xml</loc></sitemap><sitemap><loc>{BASE}/sitemap-index.xml</loc></sitemap>"
        "</sitemapindex>").encode())
    respx.get(f"{BASE}/sitemap-a.xml").respond(200, content=(
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<url><loc>{BASE}/fd/?utm_campaign=z</loc></url><url><loc>{BASE}/login</loc></url>"
        f"<url><loc>{BASE}/private/x</loc></url><url><loc>http://aubank.in/fd/#top</loc></url>"
        "</urlset>").encode())
    respx.get(f"{BASE}/sitemap-extra.xml").respond(200, content=(
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<url><loc>{BASE}/home-loan/</loc></url><url><loc>https://other.example.com/x</loc></url></urlset>").encode())
    cfg = get_config()
    async with httpx.AsyncClient() as client:
        res = await discover_urls(client, cfg)
    assert sorted(res.urls) == [f"{BASE}/", f"{BASE}/fd/", f"{BASE}/home-loan/"]
    assert not any("other.example.com" in str(c.request.url) for c in respx.calls)


def test_pdf_one_hop_links_restricted_to_allowed_hosts(prod_env):
    html = """<a href="/docs/soc.pdf?utm_source=a">SoC</a> <a href="https://aubank.in/docs/soc.pdf">dup</a>
              <a href="https://cdn.example.com/x.pdf">ext</a> <a href="/page.html">page</a>
              <a href="https://www.au.bank.in/docs/Rates.PDF#p2">rates</a> <a href="/login/form.pdf">x</a>"""
    links = extract_pdf_links(html, f"{BASE}/personal-banking/", get_config())
    assert links == [f"{BASE}/docs/soc.pdf", f"{BASE}/docs/Rates.PDF"]


def test_filter_urls_dedupes(prod_env):
    cfg = get_config()
    assert filter_urls([f"{BASE}/a?utm_x=1", "http://aubank.in/a", f"{BASE}/careers/"], cfg) == [f"{BASE}/a"]


@respx.mock
async def test_fetcher_conditional_get_redirect_and_canonical(prod_env):
    cfg = get_config()
    respx.get(f"{BASE}/old").respond(301, headers={"Location": f"{BASE}/new/"})
    respx.get(f"{BASE}/new/").respond(200, headers={"ETag": '"v1"', "Content-Type": "text/html"}, text=(
        '<html><head><link rel="canonical" href="https://aubank.in/new/?utm_source=x"></head>'
        "<body><main><h1>New</h1><p>Some content here.</p></main></body></html>"))
    route = respx.get(f"{BASE}/same/").respond(304)
    async with Fetcher(cfg) as f:
        res = await f.fetch(f"{BASE}/old")
        assert res.ok and res.doc_type == "html" and res.etag == '"v1"'
        assert res.final_url == f"{BASE}/new/" and res.canonical_url == f"{BASE}/new/"
        res304 = await f.fetch(f"{BASE}/same/", etag='"v1"', last_modified="Mon, 01 Jan 2024 00:00:00 GMT")
    assert res304.not_modified and not res304.ok
    sent = route.calls.last.request.headers
    assert sent["If-None-Match"] == '"v1"' and "If-Modified-Since" in sent
    assert sent["User-Agent"].startswith("AU-Guide-Crawler/1.0")


@respx.mock
async def test_fetcher_gone_and_offsite_redirect(prod_env):
    respx.get(f"{BASE}/gone").respond(410)
    respx.get(f"{BASE}/away").respond(302, headers={"Location": "https://evil.example.com/"})
    evil = respx.get("https://evil.example.com/").respond(200, text="<html></html>")
    async with Fetcher(get_config()) as f:
        assert (await f.fetch(f"{BASE}/gone")).gone
        away = await f.fetch(f"{BASE}/away")
    assert not away.ok and "off allowed hosts" in away.error
    assert not evil.called


@respx.mock
async def test_discover_rejects_offhost_redirects_even_with_redirect_client(prod_env):
    cfg = get_config()
    respx.get(f"{BASE}/robots.txt").respond(302, headers={"Location": "https://evil.example.com/robots.txt"})
    evil_robots = respx.get("https://evil.example.com/robots.txt").respond(200, text="User-agent: *\nDisallow:\n")
    respx.get(f"{BASE}/sitemap.xml").respond(301, headers={"Location": "https://evil.example.com/sitemap.xml"})
    evil_sitemap = respx.get("https://evil.example.com/sitemap.xml").respond(
        200,
        content=b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://www.au.bank.in/secret/</loc></url></urlset>',
    )
    async with make_client(cfg) as client:
        res = await discover_urls(client, cfg)
    assert not evil_robots.called
    assert not evil_sitemap.called
    assert res.urls == [f"{BASE}/"]


@respx.mock
async def test_discover_follows_same_host_redirects(prod_env):
    cfg = get_config()
    respx.get(f"{BASE}/robots.txt").respond(302, headers={"Location": "/robots-v2.txt"})
    respx.get(f"{BASE}/robots-v2.txt").respond(200, text=f"User-agent: *\nSitemap: {BASE}/sitemap.xml\n")
    respx.get(f"{BASE}/sitemap.xml").respond(301, headers={"Location": f"{BASE}/sitemap-v2.xml"})
    respx.get(f"{BASE}/sitemap-v2.xml").respond(
        200,
        content=(
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            f"<url><loc>{BASE}/savings/</loc></url></urlset>"
        ).encode(),
    )
    async with make_client(cfg) as client:
        res = await discover_urls(client, cfg)
    assert sorted(res.urls) == [f"{BASE}/", f"{BASE}/savings/"]


@respx.mock
async def test_fetcher_rejects_oversized_pdf(prod_env, monkeypatch):
    monkeypatch.setenv("CRAWL_MAX_PDF_BYTES", "64")
    cfg = get_config()
    respx.get(f"{BASE}/big.pdf").respond(
        200, headers={"Content-Type": "application/pdf"}, content=b"%PDF-1.4\n" + b"0" * 200
    )
    async with Fetcher(cfg) as f:
        res = await f.fetch(f"{BASE}/big.pdf")
    assert not res.ok
    assert res.doc_type is None
    assert res.error == "pdf too large"


@respx.mock
async def test_fetcher_triggers_playwright_on_thin_html(prod_env, monkeypatch):
    cfg = get_config()
    respx.get(f"{BASE}/spa").respond(
        200, headers={"Content-Type": "text/html"}, text="<html><body><div id='root'></div></body></html>"
    )
    called = []

    async def fake_render(url, ua, timeout_s):
        called.append((url, ua, timeout_s))
        return (
            "<html><head><link rel='canonical' href='https://aubank.in/spa-rendered/'></head>"
            "<body><main><h1>Rendered SPA</h1><p>Full product details loaded via JS.</p></main></body></html>"
        )

    monkeypatch.setattr("crawler.fetcher.render_with_playwright", fake_render)
    async with Fetcher(cfg) as f:
        res = await f.fetch(f"{BASE}/spa")
    assert res.ok
    assert res.rendered_with_js is True
    assert "Rendered SPA" in res.text
    assert res.canonical_url == f"{BASE}/spa-rendered/"
    assert len(called) == 1 and called[0][0] == f"{BASE}/spa"


async def test_render_with_playwright_mocked_and_missing(monkeypatch):
    import sys
    import types

    # Missing playwright returns None
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.async_api", None)
    assert await render_with_playwright(f"{BASE}/x", "UA", 5.0) is None

    # Mocked playwright returns page.content()
    class FakePage:
        async def goto(self, url, wait_until=None, timeout=None):
            self.url = url

        async def content(self):
            return "<html><body>Hydrated</body></html>"

    class FakeContext:
        async def new_page(self):
            return FakePage()

    class FakeBrowser:
        def __init__(self):
            self.closed = False

        async def new_context(self, user_agent=None):
            return FakeContext()

        async def close(self):
            self.closed = True

    class FakeChromium:
        async def launch(self, headless=True):
            return FakeBrowser()

    class FakePW:
        chromium = FakeChromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    fake_api = types.ModuleType("playwright.async_api")
    fake_api.async_playwright = lambda: FakePW()
    fake_pw = types.ModuleType("playwright")
    fake_pw.async_api = fake_api
    monkeypatch.setitem(sys.modules, "playwright", fake_pw)
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_api)

    out = await render_with_playwright(f"{BASE}/x", "UA", 5.0)
    assert out == "<html><body>Hydrated</body></html>"
