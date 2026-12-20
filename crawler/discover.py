"""URL discovery: robots.txt, (recursive) sitemaps, URL normalization and 1-hop PDF links."""
from __future__ import annotations

import asyncio
import gzip
import ipaddress
import logging
import re
import socket
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from .config import CrawlerConfig

log = logging.getLogger(__name__)

_TRACKING_PARAMS = re.compile(
    r"^(utm_.*|gclid|fbclid|msclkid|dclid|yclid|mc_cid|mc_eid|_ga|_gl|igshid|"
    r"session|sessionid|session_id|sid|jsessionid|phpsessid|aspsessionid.*|cfid|cftoken)$",
    re.I,
)
_PATH_SESSION = re.compile(r";(jsessionid|sessionid|phpsessid)=[^/?#]*", re.I)
MAX_SITEMAP_DEPTH = 4
MAX_SITEMAPS = 200
MAX_SITEMAP_URLS = 10_000
MAX_SITEMAP_BYTES = 10 * 1024 * 1024
MAX_DISCOVERY_BYTES = 10 * 1024 * 1024
MAX_PDF_LINKS_PER_PAGE = 50
MAX_REDIRECTS = 10
_REDIRECT_CODES = (301, 302, 303, 307, 308)


def _is_explicit_loopback_host(host: str, cfg: CrawlerConfig) -> bool:
    h = host.lower().rstrip(".")
    return h in ("localhost", "127.0.0.1", "::1") and any(
        a == h or a.startswith(f"{h}:") for a in cfg.allowed_hosts
    )


def _is_public_ip(ip_str: str) -> bool:
    addr = ipaddress.ip_address(ip_str)
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


async def resolve_public_ip(host: str, port: int, cfg: CrawlerConfig) -> str | None:
    """Resolve ``host`` and reject private/loopback/link-local IPs unless explicitly configured for local dev."""
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        raise ValueError("empty host")
    if _is_explicit_loopback_host(h, cfg):
        return None
    try:
        ipaddress.ip_address(h)
        if not _is_public_ip(h):
            raise ValueError(f"disallowed non-public IP: {h}")
        return h
    except ValueError as exc:
        if "disallowed non-public IP" in str(exc):
            raise
    infos = await asyncio.to_thread(socket.getaddrinfo, h, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        ip = info[4][0].split("%", 1)[0]
        if not _is_public_ip(ip):
            raise ValueError(f"hostname {h} resolved to non-public IP {ip}")
        if ip not in ips:
            ips.append(ip)
    if not ips:
        raise ValueError(f"no address resolved for {h}")
    return ips[0]


def validate_redirect_target(nxt: str, cfg: CrawlerConfig) -> str | None:
    """Reject off-host redirects, embedded userinfo credentials, and https->http downgrades."""
    try:
        parts = urlsplit(nxt)
    except ValueError:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if cfg.canonical_scheme == "https" and scheme != "https":
        return None
    if normalize_url(nxt, cfg) is None:
        return None
    return urlunsplit((scheme, parts.netloc.lower(), parts.path or "/", parts.query, ""))


async def _stream_response(client: httpx.AsyncClient, url: str, max_bytes: int, headers: dict | None = None) -> httpx.Response:
    async with client.stream("GET", url, headers=headers, follow_redirects=False) as resp:
        cl = resp.headers.get("content-length")
        if cl:
            try:
                if int(cl) > max_bytes:
                    raise httpx.HTTPError(f"response exceeds {max_bytes} bytes")
            except ValueError:
                pass
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise httpx.HTTPError(f"response exceeds {max_bytes} bytes")
        return httpx.Response(
            status_code=resp.status_code,
            headers=resp.headers,
            content=bytes(buf),
            request=resp.request,
        )


async def _get_safe(
    client: httpx.AsyncClient, url: str, cfg: CrawlerConfig, max_redirects: int = MAX_REDIRECTS
) -> httpx.Response:
    """Fetch ``url`` with redirects disabled and validate every redirect hop against ``cfg.allowed_hosts``."""
    current = url
    for _ in range(max_redirects):
        resp = await _stream_response(client, current, MAX_DISCOVERY_BYTES)
        location = resp.headers.get("location", "").strip()
        if resp.status_code not in _REDIRECT_CODES or not location:
            return resp
        nxt = urljoin(current, location)
        safe_nxt = validate_redirect_target(nxt, cfg)
        if safe_nxt is None:
            raise httpx.HTTPError(f"redirected off allowed hosts to {nxt}")
        current = safe_nxt
    raise httpx.TooManyRedirects("too many redirects", request=resp.request)


def _host_port(parts) -> str:
    host = (parts.hostname or "").lower().rstrip(".")
    port = parts.port
    if port and not ((parts.scheme == "http" and port == 80) or (parts.scheme == "https" and port == 443)):
        return f"{host}:{port}"
    return host


def normalize_url(url: str, cfg: CrawlerConfig, base: str | None = None) -> str | None:
    """Return the canonical form of ``url`` or None if it is outside the allowed hosts.

    Legacy/alias hosts (e.g. aubank.in) are mapped to CANONICAL_HOST with the seed's scheme,
    fragments and tracking/session parameters are dropped, remaining params are sorted.
    """
    if not url:
        return None
    url = url.strip()
    if base:
        url = urljoin(base, url)
    try:
        parts = urlsplit(url)
        host = _host_port(parts)
    except ValueError:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.scheme.lower() not in ("http", "https") or host not in cfg.allowed_hosts:
        return None
    path = _PATH_SESSION.sub("", parts.path) or "/"
    path = re.sub(r"/{2,}", "/", path)
    query = urlencode(
        sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING_PARAMS.match(k))
    )
    return urlunsplit((cfg.canonical_scheme, cfg.canonical_host, path, query, ""))


def is_excluded(url: str, cfg: CrawlerConfig) -> bool:
    return any(p.search(url) for p in cfg.exclude_patterns)


def is_pdf_url(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(".pdf")


@dataclass
class RobotsPolicy:
    parser: RobotFileParser
    user_agent: str
    sitemaps: list[str] = field(default_factory=list)

    @classmethod
    def from_text(cls, text: str, user_agent: str, status: int = 200) -> "RobotsPolicy":
        rp = RobotFileParser()
        if status in (401, 403):
            rp.disallow_all = True
        elif status >= 400:
            rp.allow_all = True
        else:
            rp.parse(text.splitlines())
        rp.modified()
        sitemaps = [] if status >= 400 else re.findall(r"(?im)^\s*sitemap\s*:\s*(\S+)", text)
        return cls(rp, user_agent, sitemaps)

    def allowed(self, url: str) -> bool:
        return self.parser.can_fetch(self.user_agent, url)

    def crawl_delay(self) -> float | None:
        delay = self.parser.crawl_delay(self.user_agent)
        return float(delay) if delay else None


def _root_url(cfg: CrawlerConfig) -> str:
    return f"{cfg.canonical_scheme}://{cfg.canonical_host}/"


async def fetch_robots(client: httpx.AsyncClient, cfg: CrawlerConfig) -> RobotsPolicy:
    url = urljoin(_root_url(cfg), "/robots.txt")
    try:
        resp = await _get_safe(client, url, cfg)
        return RobotsPolicy.from_text(resp.text, cfg.user_agent, resp.status_code)
    except httpx.HTTPError as exc:
        log.warning("robots.txt fetch failed (%s); allowing all", exc)
        return RobotsPolicy.from_text("", cfg.user_agent, 404)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _gunzip_bounded(content: bytes, max_bytes: int = MAX_SITEMAP_BYTES) -> bytes | None:
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    for i in range(0, len(content), 65536):
        chunk = dec.decompress(content[i : i + 65536], max_bytes - len(out) + 1)
        out.extend(chunk)
        if len(out) > max_bytes or dec.unconsumed_tail:
            return None
    tail = dec.flush(max_bytes - len(out) + 1)
    out.extend(tail)
    if len(out) > max_bytes:
        return None
    return bytes(out)


def parse_sitemap(content: bytes, base_url: str = "") -> tuple[str, list[str]]:
    """Parse a sitemap or sitemap index. Returns (kind, locs) with kind 'index' | 'urlset'."""
    if content[:2] == b"\x1f\x8b":
        decompressed = _gunzip_bounded(content, MAX_SITEMAP_BYTES)
        if decompressed is None:
            log.warning("dropping oversized gzip sitemap (>%d bytes uncompressed)", MAX_SITEMAP_BYTES)
            return "urlset", []
        content = decompressed
    if len(content) > MAX_SITEMAP_BYTES:
        return "urlset", []
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return "urlset", []
    kind = "index" if _local(root.tag) == "sitemapindex" else "urlset"
    locs = [
        urljoin(base_url, el.text.strip())
        for el in root.iter()
        if _local(el.tag) == "loc" and el.text and el.text.strip()
    ]
    return kind, locs


async def collect_sitemap_urls(
    client: httpx.AsyncClient, sitemap_urls: list[str], cfg: CrawlerConfig
) -> list[str]:
    seen_maps: set[str] = set()
    pages: list[str] = []
    stack = [(u, 0) for u in sitemap_urls]
    while stack and len(seen_maps) < MAX_SITEMAPS and len(pages) < MAX_SITEMAP_URLS:
        sm_url, depth = stack.pop(0)
        sm_norm = normalize_url(sm_url, cfg) or sm_url
        if sm_norm in seen_maps or depth > MAX_SITEMAP_DEPTH:
            continue
        seen_maps.add(sm_norm)
        if normalize_url(sm_url, cfg) is None:
            log.info("skipping off-domain sitemap %s", sm_url)
            continue
        try:
            resp = await _get_safe(client, sm_norm, cfg)
        except httpx.HTTPError as exc:
            log.warning("sitemap fetch failed %s: %s", sm_norm, exc)
            continue
        if resp.status_code != 200:
            continue
        kind, locs = parse_sitemap(resp.content, str(resp.url))
        if kind == "index":
            stack.extend((loc, depth + 1) for loc in locs[: MAX_SITEMAPS - len(seen_maps)])
        else:
            pages.extend(locs[: MAX_SITEMAP_URLS - len(pages)])
    return pages


def filter_urls(urls, cfg: CrawlerConfig, robots: RobotsPolicy | None = None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        url = normalize_url(raw, cfg)
        if not url or url in seen or is_excluded(url, cfg):
            continue
        if robots is not None and not robots.allowed(url):
            continue
        seen.add(url)
        out.append(url)
    return out


@dataclass
class DiscoveryResult:
    urls: list[str]
    robots: RobotsPolicy


async def discover_urls(client: httpx.AsyncClient, cfg: CrawlerConfig) -> DiscoveryResult:
    robots = await fetch_robots(client, cfg)
    sitemaps = robots.sitemaps or [urljoin(_root_url(cfg), "/sitemap.xml")]
    pages = await collect_sitemap_urls(client, sitemaps, cfg)
    urls = filter_urls([cfg.seed_url, *pages], cfg, robots)
    log.info("discovered %d urls from %d sitemap roots", len(urls), len(sitemaps))
    return DiscoveryResult(urls, robots)


def extract_pdf_links(html: str | BeautifulSoup, base_url: str, cfg: CrawlerConfig) -> list[str]:
    """1-hop PDF discovery: ``<a href=*.pdf>`` restricted to allowed hosts and not excluded."""
    soup = html if isinstance(html, BeautifulSoup) else BeautifulSoup(html, "lxml")
    out: list[str] = []
    for a in soup.find_all("a", href=True):
        url = normalize_url(a["href"], cfg, base=base_url)
        if url and is_pdf_url(url) and not is_excluded(url, cfg) and url not in out:
            out.append(url)
            if len(out) >= MAX_PDF_LINKS_PER_PAGE:
                break
    return out
