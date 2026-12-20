"""Crawler configuration, read from the environment at call time (so tests/scripts can override)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

DEFAULT_EXCLUDES = (
    r"/login",
    r"/logout",
    r"/net-?banking",
    r"/internet-banking",
    r"/careers?(/|$)",
    r"/register",
    r"/apply-?now",
    r"/otp",
    r"/search(/|\?|$)",
    r"/cart",
    r"\.(?:jpe?g|png|gif|svg|webp|ico|css|js|zip|mp4|mp3|woff2?)(?:$|\?)",
)


def _csv(value: str) -> tuple[str, ...]:
    return tuple(v.strip().lower() for v in value.split(",") if v.strip())


@dataclass(frozen=True)
class CrawlerConfig:
    seed_url: str
    allowed_hosts: tuple[str, ...]
    canonical_host: str
    exclude_patterns: tuple[re.Pattern, ...] = field(repr=False)
    rate_per_sec: float
    concurrency: int
    user_agent: str
    timeout_s: float
    min_body_text_len: int
    tariff_stale_days: int
    max_pdf_bytes: int
    min_activate_ratio: float
    database_url_rw: str

    @property
    def canonical_scheme(self) -> str:
        return "http" if self.seed_url.lower().startswith("http://") else "https"


def get_config() -> CrawlerConfig:
    excludes = os.getenv("CRAWL_EXCLUDE_REGEXES")
    patterns = [p for p in (excludes.split("||") if excludes else DEFAULT_EXCLUDES) if p.strip()]
    return CrawlerConfig(
        seed_url=os.getenv("CRAWL_SEED_URL", "https://www.au.bank.in/"),
        allowed_hosts=_csv(
            os.getenv("CRAWL_ALLOWED_HOSTS", "www.au.bank.in,au.bank.in,aubank.in,www.aubank.in")
        ),
        canonical_host=os.getenv("CANONICAL_HOST", "www.au.bank.in").strip().lower(),
        exclude_patterns=tuple(re.compile(p.strip(), re.I) for p in patterns),
        rate_per_sec=float(os.getenv("CRAWL_RATE_PER_SEC", "2")),
        concurrency=int(os.getenv("CRAWL_CONCURRENCY", "4")),
        user_agent=os.getenv(
            "CRAWL_USER_AGENT", "AU-Guide-Crawler/1.0 (+content indexing for AU-Guide assistant)"
        ),
        timeout_s=float(os.getenv("CRAWL_TIMEOUT_S", "30")),
        min_body_text_len=int(os.getenv("MIN_BODY_TEXT_LEN", "200")),
        tariff_stale_days=int(os.getenv("TARIFF_STALE_DAYS", "365")),
        max_pdf_bytes=int(os.getenv("CRAWL_MAX_PDF_BYTES", str(25 * 1024 * 1024))),
        min_activate_ratio=float(os.getenv("CRAWL_MIN_ACTIVATE_RATIO", "0.5")),
        database_url_rw=os.getenv(
            "DATABASE_URL_RW", "postgresql://au_crawler_rw:crawler_dev@localhost:5433/au_guide"
        ),
    )
