"""Polite async fetcher: rate limiting, conditional GET, redirects and rel=canonical resolution,
with an optional headless-browser fallback for JS-hydrated pages."""
from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from .config import CrawlerConfig
from .discover import (
    is_excluded,
    is_pdf_url,
    normalize_url,
    resolve_public_ip,
    validate_redirect_target,
)
from .parser_html import visible_text_length

log = logging.getLogger(__name__)
MAX_HTML_BYTES = 5 * 1024 * 1024
_ACTIVE_CFG: contextvars.ContextVar[CrawlerConfig | None] = contextvars.ContextVar("active_crawl_cfg", default=None)


@dataclass
class FetchResult:
    url: str  # requested (normalized) URL
    final_url: str
    canonical_url: str
    status: int
    doc_type: str | None = None  # "html" | "pdf" | None (unsupported)
    content: bytes = b""
    text: str = ""
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False
    rendered_with_js: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.status == 200 and self.doc_type is not None

    @property
    def gone(self) -> bool:
        return self.status in (404, 410)


class RateLimiter:
    def __init__(self, rate_per_sec: float):
        self.interval = 1.0 / rate_per_sec if rate_per_sec > 0 else 0.0
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def wait(self) -> None:
        if not self.interval:
            return
        async with self._lock:
            now = time.monotonic()
            if self._next > now:
                await asyncio.sleep(self._next - now)
            self._next = max(now, self._next) + self.interval


def _doc_type(content_type: str, url: str, content: bytes) -> str | None:
    ct = content_type.lower()
    if "pdf" in ct or content[:5] == b"%PDF-" or (is_pdf_url(url) and "octet-stream" in ct):
        return "pdf"
    if "html" in ct or "xml" in ct and content.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html")):
        return "html"
    if not ct and content.lstrip()[:1] == b"<":
        return "html"
    return None


async def _guard_playwright_route(route, cfg: CrawlerConfig) -> None:
    req_url = route.request.url
    parts = urlsplit(req_url)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or (cfg.canonical_scheme == "https" and scheme != "https"):
        await route.abort()
        return
    if normalize_url(req_url, cfg) is None:
        await route.abort()
        return
    try:
        port = parts.port or (443 if scheme == "https" else 80)
        await resolve_public_ip(parts.hostname or "", port, cfg)
    except Exception:
        await route.abort()
        return
    await route.continue_()


async def render_with_playwright(url: str, user_agent: str, timeout_s: float) -> str | None:
    """Untested in this environment: Playwright is not installed; returns None when unavailable."""
    try:
        from playwright.async_api import async_playwright  # type: ignore
    except ImportError:
        return None
    cfg = _ACTIVE_CFG.get()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                context = await browser.new_context(user_agent=user_agent)
                if cfg is not None and callable(getattr(context, "route", None)):
                    await context.route("**/*", lambda route: _guard_playwright_route(route, cfg))
                page = await context.new_page()
                await page.goto(url, wait_until="networkidle", timeout=int(timeout_s * 1000))
                return await page.content()
            finally:
                await browser.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("playwright render failed for %s: %s", url, exc)
        return None


class Fetcher:
    def __init__(self, cfg: CrawlerConfig, client: httpx.AsyncClient | None = None, rate_per_sec: float | None = None):
        self.cfg = cfg
        self._own_client = client is None
        self.client = client or make_client(cfg)
        self.limiter = RateLimiter(cfg.rate_per_sec if rate_per_sec is None else rate_per_sec)

    async def __aenter__(self) -> "Fetcher":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._own_client:
            await self.client.aclose()

    async def fetch(self, url: str, etag: str | None = None, last_modified: str | None = None) -> FetchResult:
        headers = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        await self.limiter.wait()
        current = url
        stream_limit = max(self.cfg.max_pdf_bytes, MAX_HTML_BYTES)
        try:
            for _ in range(10):
                async with self.client.stream("GET", current, headers=headers, follow_redirects=False) as resp:
                    status = resp.status_code
                    hdrs = resp.headers
                    if status in (301, 302, 303, 307, 308) and "location" in hdrs:
                        nxt = urljoin(current, hdrs.get("location", ""))
                        safe_nxt = validate_redirect_target(nxt, self.cfg)
                        if safe_nxt is None:  # never follow redirects off allowed hosts / http downgrade / userinfo
                            return FetchResult(url, nxt, nxt, status, error=f"redirected off allowed hosts to {nxt}")
                        current = safe_nxt
                        continue
                    final = normalize_url(str(resp.url), self.cfg) or url
                    ct_hdr = hdrs.get("content-type", "")
                    is_pdf_hint = "pdf" in ct_hdr.lower() or is_pdf_url(final)
                    per_req_limit = self.cfg.max_pdf_bytes if is_pdf_hint else MAX_HTML_BYTES
                    cl = hdrs.get("content-length")
                    if cl:
                        try:
                            if int(cl) > per_req_limit:
                                return FetchResult(
                                    url, final, final, status,
                                    error="pdf too large" if is_pdf_hint else "response too large",
                                )
                        except ValueError:
                            pass
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > min(stream_limit, per_req_limit):
                            if len(buf) > self.cfg.max_pdf_bytes and ("pdf" in ct_hdr.lower() or bytes(buf[:5]) == b"%PDF-" or is_pdf_hint):
                                return FetchResult(url, final, final, status, error="pdf too large")
                            return FetchResult(url, final, final, status, error="response too large")
                    raw_content = bytes(buf)
                    resp = httpx.Response(status_code=status, headers=hdrs, content=raw_content, request=resp.request)
                    break
            else:
                return FetchResult(url, current, current, status, error="too many redirects")
        except httpx.HTTPError as exc:
            return FetchResult(url, url, url, 0, error=f"{type(exc).__name__}: {exc}")

        final = normalize_url(str(resp.url), self.cfg) or url
        res = FetchResult(
            url=url, final_url=final, canonical_url=final, status=resp.status_code,
            etag=resp.headers.get("etag"), last_modified=resp.headers.get("last-modified"),
        )
        if resp.status_code == 304:
            res.not_modified = True
            return res
        if resp.status_code != 200:
            res.error = f"HTTP {resp.status_code}"
            return res
        res.content = resp.content
        res.doc_type = _doc_type(resp.headers.get("content-type", ""), final, resp.content)
        if res.doc_type is None:
            res.error = f"unsupported content-type {resp.headers.get('content-type')}"
            return res
        if res.doc_type == "pdf" and len(res.content) > self.cfg.max_pdf_bytes:
            res.error, res.doc_type = "pdf too large", None
            return res
        if res.doc_type == "html":
            res.text = resp.text
            if visible_text_length(res.text) < self.cfg.min_body_text_len:
                tok = _ACTIVE_CFG.set(self.cfg)
                try:
                    rendered = await render_with_playwright(final, self.cfg.user_agent, self.cfg.timeout_s)
                finally:
                    _ACTIVE_CFG.reset(tok)
                if rendered:
                    res.text, res.rendered_with_js = rendered, True
            res.canonical_url = self._canonical(res.text, final)
        return res

    def _canonical(self, html: str, final_url: str) -> str:
        link = BeautifulSoup(html, "lxml").find("link", rel=lambda v: v and "canonical" in v, href=True)
        if link:
            canon = normalize_url(link["href"], self.cfg, base=final_url)
            if canon and not is_excluded(canon, self.cfg):
                return canon
        return final_url


class _PinnedNetworkBackend:
    """httpcore AutoBackend wrapper that blocks non-public IPs and pins validated IP on connect."""

    def __init__(self, cfg: CrawlerConfig, inner=None):
        self.cfg = cfg
        if inner is None:
            from httpcore._backends.auto import AutoBackend

            inner = AutoBackend()
        self._inner = inner

    async def connect_tcp(self, host: str, port: int, timeout=None, local_address=None, socket_options=None):
        import httpcore

        try:
            pinned_ip = await resolve_public_ip(host, port, self.cfg)
        except Exception as exc:
            raise httpcore.ConnectError(f"blocked target address for {host}: {exc}") from exc
        return await self._inner.connect_tcp(
            pinned_ip or host,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(self, path: str, timeout=None, socket_options=None):
        import httpcore

        raise httpcore.ConnectError("unix sockets disabled for crawler")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def make_client(cfg: CrawlerConfig) -> httpx.AsyncClient:
    transport = httpx.AsyncHTTPTransport()
    transport._pool._network_backend = _PinnedNetworkBackend(cfg, transport._pool._network_backend)
    return httpx.AsyncClient(
        follow_redirects=False,
        max_redirects=10,
        timeout=cfg.timeout_s,
        transport=transport,
        headers={"User-Agent": cfg.user_agent, "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.5"},
    )
