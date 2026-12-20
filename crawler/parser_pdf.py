"""PDF parser. Default: pypdf text extraction per page with ``[page N]`` markers and heuristic
table detection. Optional (untested in this environment): Docling (PDF_PARSER=docling) and
AWS Textract (PDF_PARSER=textract); both fall back to pypdf on any error."""
from __future__ import annotations

import io
import logging
import os
import re
from datetime import date
from urllib.parse import unquote, urlsplit

from .metadata import extract_effective_date, infer_product_line, is_legacy
from .models import Block, ParsedDocument

log = logging.getLogger(__name__)
LAYOUT_MAX_PAGES = 40
MAX_PDF_PAGES = 400
MAX_PDF_TEXT_CHARS = 1_500_000
GARBLE_REPLACEMENT_RATIO = 0.15
_COL_SPLIT = re.compile(r"\s{3,}|\t+")
_LIST_MARKER_RE = re.compile(r"^(?:[•●○▪▫*-]|\(?\d{1,3}[.)]|\(?[ivxlcdm]{1,5}[.)]|\(?[a-zA-Z][.)])$", re.I)
_TABLE_VAL_RE = re.compile(r"\d|%|₹|\brs\.?\b|\binr\b|\b(?:nil|free|na|n/a|yes|no)\b", re.I)
_FOOTNOTE_RE = re.compile(r"^([*†‡#^]|notes?\b|t\s*&\s*c|.*conditions apply)", re.I)
_HEADING_RE = re.compile(r"^(?:\d+(?:\.\d+)*\.?\s+)?[A-Z][A-Za-z0-9&/,()' -]{2,70}$")
_MOJIBAKE_RE = re.compile(r"â[•€™œ“”˜¢]|Ã[\x80-\xbf]|Â[\x80-\xbf]")
_GARBAGE_TITLE_PREFIX_RE = re.compile(
    r"^(?:microsoft\s+(?:word|excel|powerpoint)|powerpoint\s+presentation|adobe\s+indesign"
    r"|untitled|document\s*\d*|slide\s*\d*)(?:\s*[-–:]|\s*$)",
    re.I,
)
_GARBAGE_TITLE_EXT_RE = re.compile(r"\.(?:cdr|docx?|xlsx?|pptx?|indd|ai|psd|eps|pdf|rtf|txt)$", re.I)
_BOILERPLATE_LINE_RE = re.compile(
    r"^(?:page\s*\d+(?:\s*of\s*\d+)?|contents?|table\s+of\s+contents|index|confidential)$", re.I
)


def _strip_nul(text: str) -> str:
    return text.replace("\x00", "")


def _replacement_ratio(text: str) -> float:
    non_ws = re.sub(r"\s+", "", text)
    if not non_ws:
        return 0.0
    return non_ws.count("\ufffd") / len(non_ws)


def _is_garbage_title(title: str) -> bool:
    t = _strip_nul(title).strip()
    if not t:
        return True
    if "\ufffd" in t or _MOJIBAKE_RE.search(t):
        return True
    if _GARBAGE_TITLE_PREFIX_RE.match(t) or _GARBAGE_TITLE_EXT_RE.search(t):
        return True
    if not any(c.isalpha() for c in t):
        return True
    return False


def _title_from_url(url: str) -> str:
    path = unquote(urlsplit(url).path).rstrip("/")
    stem = path.rsplit("/", 1)[-1] if path else ""
    stem = re.sub(r"\.pdf$", "", stem, flags=re.I)
    stem = re.sub(r"[-_+]+", " ", stem)
    stem = re.sub(r"\s+", " ", stem).strip()
    if not stem:
        return url
    return stem.title() if stem.islower() else stem


def _first_clean_heading(pages: list[str]) -> str:
    for text in pages[:2]:
        if _replacement_ratio(text) > GARBLE_REPLACEMENT_RATIO:
            continue
        for raw in text.splitlines():
            line = re.sub(r"\s+", " ", _strip_nul(raw)).strip()
            if not (4 <= len(line) <= 160):
                continue
            if line.lower().startswith(("http://", "https://", "www.")):
                continue
            if _BOILERPLATE_LINE_RE.match(line) or _is_garbage_title(line):
                continue
            return line
    return ""


def _resolve_pdf_title(raw_title: str, pages: list[str], url: str) -> str:
    cleaned = re.sub(r"\s+", " ", _strip_nul(raw_title)).strip()
    if cleaned and not _is_garbage_title(cleaned):
        return cleaned[:200]
    heading = _first_clean_heading(pages)
    if heading:
        return heading[:200]
    return _title_from_url(url)[:200]


def _esc(cell: str) -> str:
    return re.sub(r"\s+", " ", cell).strip().replace("|", r"\|")


def rows_to_markdown(rows: list[list[str]]) -> str:
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    lines = ["| " + " | ".join(_esc(c) for c in rows[0]) + " |", "|" + "---|" * width]
    lines += ["| " + " | ".join(_esc(c) for c in r) + " |" for r in rows[1:]]
    return "\n".join(lines)


def _is_heading(line: str) -> bool:
    if len(line) > 70 or line.endswith((".", ":", ";", ",")) or not _HEADING_RE.match(line):
        return False
    letters = [c for c in line if c.isalpha()]
    return bool(letters) and (line.isupper() or bool(re.match(r"^\d+(\.\d+)*\.?\s", line)))


def page_text_to_blocks(text: str, page_no: int, title: str, heading: list[str]) -> list[Block]:
    """Split one page of (layout-preserving) text into text/table blocks.

    ``heading`` is a mutable single-item lineage carried across pages."""
    blocks: list[Block] = []
    para: list[str] = []
    table: list[list[str]] = []
    marker = f"[page {page_no}]"

    def path() -> list[str]:
        return [title, *heading] if title else list(heading)

    def flush_para() -> None:
        if para:
            blocks.append(Block(path(), "text", f"{marker} " + " ".join(para)))
            para.clear()

    def _looks_like_table(rows: list[list[str]]) -> bool:
        if len(rows) < 2:
            return False
        widths = {len(r) for r in rows}
        if len(widths) > 2:
            return False
        avg_words = sum(len(c.split()) for r in rows for c in r) / sum(len(r) for r in rows)
        has_values = any(_TABLE_VAL_RE.search(c) for r in rows[1:] for c in r)
        if avg_words > 6.5 and not has_values:
            return False
        return True

    def flush_table() -> None:
        if _looks_like_table(table):
            blocks.append(Block(path(), "table", f"{marker}\n{rows_to_markdown(table)}"))
        elif table:
            for r in table:
                para.append(" ".join(r))
        table.clear()

    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            flush_para()
            continue
        cells = [c for c in _COL_SPLIT.split(line.strip()) if c]
        is_list_item = len(cells) == 2 and bool(_LIST_MARKER_RE.match(cells[0]))
        if len(cells) >= 2 and not is_list_item:
            flush_para()
            table.append(cells)
            continue
        flush_table()
        stripped = re.sub(r"\s+", " ", line).strip()
        # Footnote lines directly after a table stay with the table block.
        if not para and blocks and blocks[-1].kind == "table" and _FOOTNOTE_RE.match(stripped):
            blocks[-1].content += "\n\n" + stripped
            continue
        if _is_heading(stripped):
            flush_para()
            heading[:] = [stripped.title() if stripped.isupper() else stripped]
            continue
        para.append(stripped)
    flush_table()
    flush_para()
    return blocks


def markdown_to_blocks(markdown: str, title: str = "") -> list[Block]:
    """Convert Markdown (e.g. Docling output) into heading-scoped text/table blocks."""
    blocks: list[Block] = []
    headings: list[tuple[int, str]] = []
    buf: list[str] = []
    in_table = False

    def flush() -> None:
        nonlocal in_table
        if buf:
            content = "\n".join(buf).strip()
            if content:
                blocks.append(Block([t for _, t in headings] or ([title] if title else []),
                                    "table" if in_table else "text", content))
        buf.clear()
        in_table = False

    for line in markdown.splitlines():
        if m := re.match(r"^(#{1,6})\s+(.*)", line):
            flush()
            lvl = len(m[1])
            headings = [(l, t) for l, t in headings if l < lvl] + [(lvl, m[2].strip())]
        elif line.strip().startswith("|"):
            if not in_table:
                flush()
                in_table = True
            buf.append(line.strip())
        elif not line.strip():
            if not in_table:
                flush()
        else:
            if in_table and not re.match(r"^\s*([*†#]|note)", line, re.I):
                flush()
            buf.append(line.strip())
    flush()
    return blocks


def _pdf_date(value) -> date | None:
    m = re.match(r"D?:?(\d{4})(\d{2})(\d{2})", str(value or ""))
    try:
        return date(int(m[1]), int(m[2]), int(m[3])) if m else None
    except ValueError:
        return None


def _parse_with_docling(data: bytes, title: str) -> list[Block] | None:
    # Untested in this environment (docling is not installed).
    try:
        from docling.datamodel.base_models import DocumentStream  # type: ignore
        from docling.document_converter import DocumentConverter  # type: ignore

        result = DocumentConverter().convert(DocumentStream(name="doc.pdf", stream=io.BytesIO(data)))
        return markdown_to_blocks(result.document.export_to_markdown(), title)
    except Exception as exc:  # noqa: BLE001
        log.warning("docling unavailable/failed (%s); falling back to pypdf", exc)
        return None


def _parse_with_textract(data: bytes, title: str) -> list[Block] | None:
    # Untested in this environment. Synchronous AnalyzeDocument handles single-page PDFs/images;
    # multi-page PDFs require the async S3-based API (not implemented here).
    try:
        import boto3  # type: ignore

        client = boto3.client("textract", region_name=os.getenv("AWS_REGION", "ap-south-1"))
        resp = client.analyze_document(Document={"Bytes": data}, FeatureTypes=["TABLES"])
        raw_blocks = resp.get("Blocks", [])
        by_id = {b["Id"]: b for b in raw_blocks if "Id" in b}
        blocks: list[Block] = []
        for b in raw_blocks:
            btype = b.get("BlockType")
            if btype == "LINE":
                line_text = b.get("Text", "").strip()
                if line_text:
                    blocks.append(Block([title], "text", f"[page {b.get('Page', 1)}] {line_text}"))
            elif btype == "TABLE":
                grid: dict[tuple[int, int], str] = {}
                for rel in b.get("Relationships", []):
                    if rel.get("Type") != "CHILD":
                        continue
                    for cid in rel.get("Ids", []):
                        cell = by_id.get(cid)
                        if not cell or "RowIndex" not in cell or "ColumnIndex" not in cell:
                            continue
                        words = [
                            by_id[w].get("Text", "")
                            for r in cell.get("Relationships", [])
                            if r.get("Type") == "CHILD"
                            for w in r.get("Ids", [])
                            if w in by_id and by_id[w].get("BlockType") == "WORD" and by_id[w].get("Text")
                        ]
                        cell_text = " ".join(words)
                        r_idx = int(cell["RowIndex"])
                        c_idx = int(cell["ColumnIndex"])
                        r_span = max(1, int(cell.get("RowSpan") or 1))
                        c_span = max(1, int(cell.get("ColumnSpan") or 1))
                        for dr in range(r_span):
                            for dc in range(c_span):
                                grid.setdefault((r_idx + dr, c_idx + dc), cell_text)
                if grid:
                    nr, nc = max(k[0] for k in grid), max(k[1] for k in grid)
                    rows = [[grid.get((r, c), "") for c in range(1, nc + 1)] for r in range(1, nr + 1)]
                    blocks.append(Block([title], "table", f"[page {b.get('Page', 1)}]\n{rows_to_markdown(rows)}"))
        return blocks or None
    except Exception as exc:  # noqa: BLE001
        log.warning("textract unavailable/failed (%s); falling back to pypdf", exc)
        return None


def _extract_page(page, *, use_layout: bool = True) -> str:
    text = ""
    if use_layout:
        try:
            text = page.extract_text(extraction_mode="layout") or ""
        except Exception:  # noqa: BLE001 - older pypdf or odd layout
            text = page.extract_text() or ""
    else:
        try:
            text = page.extract_text() or ""
        except Exception:  # noqa: BLE001
            text = ""
    return _strip_nul(text)


def parse_pdf(data: bytes, url: str) -> ParsedDocument:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if len(reader.pages) > MAX_PDF_PAGES:
        raise ValueError(f"PDF page count {len(reader.pages)} exceeds limit {MAX_PDF_PAGES}")
    meta = reader.metadata or {}
    use_layout = len(reader.pages) <= LAYOUT_MAX_PAGES
    pages: list[str] = []
    total_chars = 0
    for p in reader.pages:
        txt = _extract_page(p, use_layout=use_layout)
        total_chars += len(txt)
        if total_chars > MAX_PDF_TEXT_CHARS:
            raise ValueError(f"PDF extracted text exceeds limit {MAX_PDF_TEXT_CHARS} chars")
        pages.append(txt)
    title = _resolve_pdf_title(str(meta.get("/Title") or ""), pages, url)

    blocks: list[Block] | None = None
    engine = os.getenv("PDF_PARSER", "pypdf").lower()
    if engine == "docling":
        blocks = _parse_with_docling(data, title)
    elif engine == "textract":
        blocks = _parse_with_textract(data, title)
    if not blocks:
        heading: list[str] = []
        blocks = []
        for i, text in enumerate(pages, start=1):
            ratio = _replacement_ratio(text)
            if ratio > GARBLE_REPLACEMENT_RATIO:
                log.warning(
                    "Skipping garbled PDF page %d of %s (%.1f%% replacement chars)",
                    i, url, ratio * 100,
                )
                continue
            blocks.extend(page_text_to_blocks(text, i, title, heading))
    else:
        for b in blocks:
            b.content = _strip_nul(b.content)
            b.heading_path = [_strip_nul(h) for h in b.heading_path]

    full_text = "\n".join(b.content for b in blocks)
    eff = extract_effective_date(full_text) or _pdf_date(meta.get("/ModDate"))
    return ParsedDocument(
        url=url,
        doc_type="pdf",
        title=title,
        blocks=blocks,
        product_line=infer_product_line(url, "", "", title),
        product_status="legacy" if is_legacy(title, body=full_text) else "active",
        effective_date=eff,
    )
