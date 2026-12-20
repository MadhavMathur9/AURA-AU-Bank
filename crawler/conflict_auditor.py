"""Conflict / staleness auditor writing into ``conflict_alerts``.

Heuristics (deliberately simple):
* stale_404 - URLs that had a document in the previous version but now return 404/410.
* outdated_tariff - PDF documents whose effective_date is older than TARIFF_STALE_DAYS.
* numeric_conflict - for every active (non-legacy) document, "facts" are extracted from parent
  chunks: Markdown table cells keyed by (normalized row label, normalized column header) and
  "Label: value" text lines keyed by the normalized label. Only values containing a percentage
  (rate) or a rupee amount (fee) are considered. When two different URLs of the same
  product_line report different values for the same key, one alert per (product_line, URL set)
  lists the differing items.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from urllib.parse import unquote, urlsplit

from .chunker import split_table
from .config import get_config

_PCT_RE = re.compile(r"%|\bper\s*cent\b|प्रतिशत", re.I)
_FEE_RE = re.compile(r"₹|\brs\.?\s*\d|\binr\b", re.I)
_NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_LINE_FACT_RE = re.compile(r"^[-*\s]*([^:|\n]{3,80}?)\s*[:–-]\s+(.{1,60})$")
MAX_ALERT_ITEMS = 10
_GENERIC_CTX_WORDS = {
    "au", "bank", "demo", "small", "finance", "india", "limited", "ltd", "personal", "banking",
    "business", "retail", "corporate", "wealth", "product", "products", "service", "services",
    "rate", "rates", "interest", "charge", "charges", "fee", "fees", "tariff", "tariffs", "tarrif",
    "tarrifs", "schedule", "soc", "mitc", "key", "fact", "statement", "kfs", "offer", "offers",
    "festive", "special", "current", "latest", "new", "updated", "general", "overview", "highlights",
    "about", "features", "benefits", "eligibility", "documents", "required", "faq", "faqs", "terms",
    "conditions", "tnc", "disclaimer", "apply", "online", "open", "instantly", "instant", "start",
    "avail", "consolidated", "english", "hindi", "final", "edition", "resident", "high", "best",
    "calculator", "comparison", "compare", "details", "guide", "summary", "maintenance",
    "transactions", "transaction", "cash", "account", "accounts", "deposit", "deposits", "card",
    "cards", "loan", "loans", "fd", "rd", "sb", "ca", "en", "hi", "docs", "doc", "pdf", "pdfs",
    "html", "htm", "aspx", "index", "www", "com", "in", "and", "or", "for", "of", "the", "with",
    "to", "on", "by", "at", "per", "from", "all",
}
_EXPLICIT_TARIFF_RE = re.compile(
    r"(?:schedule[-_ ]?of[-_ ]?charges?|\btarr?iffs?\b|\bsoc\b|\bmitc\b|\bkfs\b|key[-_ ]?fact[-_ ]?statement)",
    re.I,
)
_TARIFF_PDF_RE = re.compile(
    r"(?:schedule[-_ ]?of[-_ ]?charges?|\bschedule\b|\btarr?iffs?\b|\bsoc\b|\bmitc\b|\bkfs\b"
    r"|key[-_ ]?fact[-_ ]?statement|service[-_ ]?(?:charges?|fees?)|fee[-_ ]?(?:schedule|structure|chart)"
    r"|charges?[-_ ]?(?:schedule|sheet|chart|list)|interest[-_ ]?rates?|rate[-_ ]?(?:card|sheet|chart)"
    r"|pricing[-_ ]?(?:guide|sheet|schedule))",
    re.I,
)
_NON_TARIFF_PDF_RE = re.compile(
    r"(?:press[-_ ]?(?:note|release)|annual[-_ ]?report|auction|consent[-_ ]?form|closure[-_ ]?form"
    r"|nomination[-_ ]?form|re[-_ ]?kyc|kyc[-_ ]?form|intimation|allotment|directorate|insights"
    r"|policy|policies|bribery|corruption|sustainability|materiality|dividend|grievance|macro(?:economic)?)",
    re.I,
)
_NON_TARIFF_PRODUCT_LINES = {"Governance & Policy", "Investor Relations", "Auctions", "About Us"}


def is_tariff_pdf(canonical_url: str, title: str = "", product_line: str | None = None) -> bool:
    """Return True only for tariff / SOC / MITC / KFS / fee / interest-rate PDFs."""
    path = unquote(urlsplit(canonical_url).path)
    haystack = re.sub(r"[-_+]+", " ", f"{path} {title}")
    if _EXPLICIT_TARIFF_RE.search(haystack):
        return True
    if product_line in _NON_TARIFF_PRODUCT_LINES:
        return False
    if _NON_TARIFF_PDF_RE.search(haystack):
        return False
    return bool(_TARIFF_PDF_RE.search(haystack))


def _product_tokens(text: str, stop: set[str]) -> str:
    words = [w for w in norm_label(text).split() if w not in stop]
    return " ".join(words)


def _product_context(product_line: str, canonical_url: str, title: str = "", heading_path: str = "") -> str:
    """Extract normalized sub-product/variant qualifier so distinct products sharing a product_line don't false-conflict."""
    pl_words = set(norm_label(product_line).split())
    stop = set(_GENERIC_CTX_WORDS)
    for w in pl_words:
        stop.add(w)
        stop.add(w.rstrip("s"))
        stop.add(w + "s")

    if title:
        if ctx := _product_tokens(title, stop):
            return ctx
    if heading_path:
        for seg in heading_path.split(">"):
            if ctx := _product_tokens(seg, stop):
                return ctx
    path = unquote(urlsplit(canonical_url).path)
    for seg in path.split("/"):
        seg_clean = re.sub(r"\.(html?|pdf|aspx?)$", "", seg, flags=re.I)
        if ctx := _product_tokens(seg_clean, stop):
            return ctx
    return ""


@dataclass(frozen=True)
class Fact:
    label: str
    column: str
    kind: str  # "rate" | "fee"
    value: str
    display: str


def norm_label(text: str) -> str:
    text = re.sub(r"\(.*?\)|\[.*?\]", " ", text.lower())
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _value(cell: str) -> tuple[str, str] | None:
    kind = "rate" if _PCT_RE.search(cell) else "fee" if _FEE_RE.search(cell) else None
    nums = _NUM_RE.findall(cell)
    if not kind or not nums:
        return None
    normalized = []
    for n in nums:
        f = float(n.replace(",", ""))
        normalized.append(f"{f:g}")
    return kind, "-".join(normalized)


def _cells(line: str) -> list[str]:
    return [c.strip().replace(r"\|", "|") for c in re.split(r"(?<!\\)\|", line.strip())[1:-1]]


def extract_facts(content: str) -> list[Fact]:
    facts: list[Fact] = []
    rest = content
    while True:
        pre, header, rows, trail = split_table(rest)
        for line in pre:
            if m := _LINE_FACT_RE.match(line.strip()):
                v = _value(m[2])
                label = norm_label(m[1])
                if v and label:
                    facts.append(Fact(label, "", v[0], v[1], m[2].strip()))
        if header is None:
            break
        cols = [norm_label(c) for c in _cells(header.split("\n")[0])]
        for row in rows:
            cells = _cells(row)
            if not cells or not norm_label(cells[0]):
                continue
            label = norm_label(cells[0])
            for i, cell in enumerate(cells[1:], start=1):
                v = _value(cell)
                if v:
                    facts.append(Fact(label, cols[i] if i < len(cols) else str(i), v[0], v[1], cell))
        rest = "\n".join(trail)
    return facts


async def find_numeric_conflicts(conn, version: int) -> list[dict]:
    rows = await conn.fetch(
        """SELECT d.canonical_url, d.product_line, d.title, c.heading_path, c.content
           FROM chunks c JOIN documents d ON d.doc_id = c.doc_id
           WHERE c.index_version = $1 AND c.is_parent AND d.product_status = 'active'
             AND d.product_line IS NOT NULL""",
        version,
    )
    # (product_line, product_ctx, kind, label, column) -> value -> {url: display}
    facts: dict[tuple, dict[str, dict[str, str]]] = defaultdict(lambda: defaultdict(dict))
    for r in rows:
        rd = dict(r)
        ctx = _product_context(
            rd["product_line"], rd["canonical_url"], rd.get("title") or "", rd.get("heading_path") or ""
        )
        for f in extract_facts(rd["content"]):
            facts[(rd["product_line"], ctx, f.kind, f.label, f.column)][f.value][rd["canonical_url"]] = f.display
    grouped: dict[tuple[str, tuple[str, ...]], list[str]] = defaultdict(list)
    for (pl, ctx, kind, label, column), by_value in facts.items():
        if len(by_value) < 2:
            continue
        urls = sorted({u for us in by_value.values() for u in us})
        if len(urls) < 2:
            continue
        prefix = f"[{ctx}] " if ctx else ""
        item = f"{prefix}'{label}{' / ' + column if column else ''}' ({kind}): " + "; ".join(
            f"{disp} at {url}" for v, us in sorted(by_value.items()) for url, disp in sorted(us.items())
        )
        grouped[(pl, tuple(urls))].append(item)
    alerts = []
    for (pl, urls), items in grouped.items():
        desc = f"{pl}: differing values across pages for {len(items)} item(s): " + " | ".join(items[:MAX_ALERT_ITEMS])
        alerts.append({"alert_type": "numeric_conflict", "product_line": pl, "description": desc, "affected_urls": list(urls)})
    return alerts


async def find_outdated_tariffs(conn, version: int, stale_days: int) -> list[dict]:
    cutoff = date.today() - timedelta(days=stale_days)
    rows = await conn.fetch(
        """SELECT canonical_url, product_line, effective_date, title FROM documents
           WHERE index_version = $1 AND doc_type = 'pdf' AND effective_date IS NOT NULL AND effective_date < $2""",
        version, cutoff,
    )
    alerts: list[dict] = []
    for r in rows:
        rd = dict(r)
        if not is_tariff_pdf(rd["canonical_url"], rd.get("title") or "", rd.get("product_line")):
            continue
        alerts.append({
            "alert_type": "outdated_tariff",
            "product_line": rd["product_line"],
            "description": f"PDF '{rd['title']}' effective {rd['effective_date'].isoformat()} is older than {stale_days} days",
            "affected_urls": [rd["canonical_url"]],
        })
    return alerts


async def find_stale_404(conn, previous_version: int | None, gone_urls) -> list[dict]:
    if previous_version is None or not gone_urls:
        return []
    rows = await conn.fetch(
        """SELECT canonical_url, product_line FROM documents
           WHERE index_version = $1 AND (canonical_url = ANY($2::text[]) OR source_url = ANY($2::text[]))""",
        previous_version, list(gone_urls),
    )
    return [
        {"alert_type": "stale_404", "product_line": r["product_line"],
         "description": f"Previously indexed URL now returns 404/410: {r['canonical_url']}",
         "affected_urls": [r["canonical_url"]]}
        for r in rows
    ]


async def run_audit(conn, version: int, previous_version: int | None = None, gone_urls=()) -> list[dict]:
    """Compute and insert alerts for ``version`` (skipping identical unresolved alerts)."""
    cfg = get_config()
    alerts = (
        await find_stale_404(conn, previous_version, gone_urls)
        + await find_outdated_tariffs(conn, version, cfg.tariff_stale_days)
        + await find_numeric_conflicts(conn, version)
    )
    inserted = []
    for a in alerts:
        exists = await conn.fetchval(
            """SELECT 1 FROM conflict_alerts WHERE index_version = $1 AND alert_type = $2
               AND description = $3 AND NOT resolved""",
            version, a["alert_type"], a["description"],
        )
        if exists:
            continue
        await conn.execute(
            """INSERT INTO conflict_alerts (index_version, alert_type, product_line, description, affected_urls)
               VALUES ($1, $2, $3, $4, $5::jsonb)""",
            version, a["alert_type"], (a["product_line"] or None) and a["product_line"][:100], a["description"],
            json.dumps(a["affected_urls"]),
        )
        inserted.append(a)
    return inserted
