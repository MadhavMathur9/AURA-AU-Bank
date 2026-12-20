"""Structure-preserving HTML parser: noise stripping, heading lineage, atomic Markdown tables,
footnote binding, legacy tagging, product line and effective-date extraction."""
from __future__ import annotations

import re

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from .metadata import extract_effective_date, infer_product_line, is_legacy
from .models import Block, ParsedDocument

NOISE_TAGS = ("script", "style", "noscript", "template", "svg", "iframe", "form", "nav", "footer",
              "header", "aside", "button", "select", "input", "textarea", "canvas", "video", "audio")
NOISE_ROLES = {"navigation", "banner", "contentinfo", "search", "dialog", "alertdialog"}
NOISE_ATTR_RE = re.compile(
    r"cookie|consent|gdpr|onetrust|newsletter|popup|modal|breadcrumb|skip-link|social-share|chat-widget",
    re.I,
)
_GLOBAL_FOOTER_RE = re.compile(
    r"(?:^|\s)(?:site|global|page|main|au|aem)[-_]?footer(?:[-_a-z0-9]*)?(?=\s|$)"
    r"|experiencefragment--footer"
    r"|(?:^|\s)footer(?=\s|$)",
    re.I,
)
_FOOTER_BOILERPLATE_RE = re.compile(
    r"^(?:©?\s*copyright\s+au\s+small\s+finance\s+bank(?:\s+limited)?\.?"
    r"|pci\s+dss\s+security\s+compliant"
    r"|registered\s+with\s+dicgc"
    r"|download\s+au\s+0101\s*[-–]\s*digital\s+banking\s+app"
    r"|disclaimer\s+privacy\s+policy)$",
    re.I,
)
_LEGACY_BANNER_RE = re.compile(r"(?:legacy|discontinued|deprecated)[-_]?(?:banner|notice|alert)", re.I)
_KEEP_HIDDEN_ROLES = {"tabpanel", "region"}
_COLLAPSE_ATTR_RE = re.compile(
    r"accordion|collapse|tab[-_]?(?:panel|content|pane)|faq|answer|panel[-_]body|expand(?:able|ed)",
    re.I,
)
_CONTENT_PANEL_TAGS = {"div", "section", "article", "dd", "ul", "ol", "dl", "table", "tbody", "p"}
_CONTENT_DESCENDANTS = ["p", "table", "ul", "ol", "dl", "h1", "h2", "h3", "h4", "h5", "h6"]
BREADCRUMB_RE = re.compile(r"breadcrumb", re.I)
BLOCK_TAGS = {"p", "div", "section", "article", "main", "ul", "ol", "li", "dl", "dt", "dd", "table",
              "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "figure", "figcaption",
              "details", "summary", "hr", "address", "center"}
HEADING_LEVELS = {"h1": 1, "h2": 2, "h3": 3}
FOOTNOTE_RE = re.compile(
    r"^\s*(?:[*†‡#^¹²³]|\(\*\)|\[\d+\]|notes?\b|footnotes?\b|disclaimer\b)"
    r"|t\s*&\s*c\s*apply|terms (?:and|&) conditions apply|conditions apply|"
    r"\b(?:minimum|average monthly|average quarterly) balance\b.*\b(?:not maintained|non[- ]maintenance|"
    r"applicable|charges?)\b",
    re.I,
)


def _clean(text: str) -> str:
    text = re.sub(r"\s+", " ", text.replace("\x00", "").replace("\xa0", " ")).strip()
    return re.sub(r" ([.,;:!?)])(?=\s|$)", r"\1", text)


def _cell(text: str) -> str:
    return _clean(text).replace("|", r"\|")


def _span(cell: Tag, attr: str, cap: int) -> int:
    value = str(cell.get(attr, "1")).strip()
    return max(1, min(int(value), cap)) if value.isdigit() else 1


def table_to_markdown(table: Tag) -> str:
    """Convert a <table> into an atomic Markdown table, expanding colspan/rowspan."""
    rows = [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]
    grid: list[list[str]] = []
    header_flags: list[bool] = []
    pending: dict[int, tuple[str, int]] = {}  # col -> (text, remaining rows) for rowspans
    for tr in rows:
        cells = [c for c in tr.find_all(["th", "td"]) if c.find_parent("tr") is tr]
        row: list[str] = []
        col = 0
        it = iter(cells)
        cell = next(it, None)
        while cell is not None or col in pending:
            if col in pending:
                text, left = pending.pop(col)
                row.append(text)
                if left > 1:
                    pending[col] = (text, left - 1)
                col += 1
                continue
            text = _cell(cell.get_text(" "))
            colspan, rowspan = _span(cell, "colspan", 50), _span(cell, "rowspan", 500)
            for _ in range(colspan):
                row.append(text)
                if rowspan > 1:
                    pending[col] = (text, rowspan - 1)
                col += 1
            cell = next(it, None)
        if any(c for c in row):
            grid.append(row)
            header_flags.append(
                bool(tr.find_parent("thead")) or all(c.name == "th" for c in cells) and bool(cells)
            )
    if not grid:
        return ""
    width = max(len(r) for r in grid)
    grid = [r + [""] * (width - len(r)) for r in grid]
    n_header = 0
    while n_header < len(grid) and header_flags[n_header]:
        n_header += 1
    if n_header == 0:
        n_header = 1
    if n_header > 1:  # collapse multi-row headers into one row ("Group / Sub")
        header = []
        for c in range(width):
            parts: list[str] = []
            for r in grid[:n_header]:
                if r[c] and r[c] not in parts:
                    parts.append(r[c])
            header.append(" / ".join(parts))
    else:
        header = grid[0]
    body = grid[n_header:]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * width]
    lines += ["| " + " | ".join(r) + " |" for r in body]
    caption = table.find("caption")
    md = "\n".join(lines)
    return f"**{_clean(caption.get_text(' '))}**\n\n{md}" if caption and _clean(caption.get_text()) else md


def _is_collapsible_content(tag: Tag, attrs: dict, role: str, ident: str) -> bool:
    """Return True if a hidden/collapsed element looks like a legitimate FAQ/tab/rate panel."""
    if role in _KEEP_HIDDEN_ROLES or "aria-labelledby" in attrs:
        return True
    if ident.strip() and _COLLAPSE_ATTR_RE.search(ident):
        return True
    return tag.name in _CONTENT_PANEL_TAGS and bool(tag.find(_CONTENT_DESCENDANTS))


def _strip_noise(soup: BeautifulSoup) -> None:
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    for tag in soup.find_all(NOISE_TAGS):
        tag.decompose()
    for tag in soup.find_all(True):
        if tag.decomposed or not tag.attrs:
            continue
        attrs = tag.attrs
        role = str(attrs.get("role", "")).lower()
        cls = attrs.get("class")
        cls_str = " ".join(cls) if isinstance(cls, (list, tuple)) else str(cls or "")
        ident = f"{attrs.get('id', '')} {cls_str}"
        if role in NOISE_ROLES or (ident.strip() and (NOISE_ATTR_RE.search(ident) or _GLOBAL_FOOTER_RE.search(ident))):
            tag.decompose()
            continue
        is_hidden = (
            attrs.get("aria-hidden") == "true"
            or "hidden" in attrs
            or bool(re.search(r"display\s*:\s*none", str(attrs.get("style", "")), re.I))
        )
        if is_hidden and not _is_collapsible_content(tag, attrs, role, ident):
            tag.decompose()


class _Walker:
    def __init__(self) -> None:
        self.blocks: list[Block] = []
        self.headings: list[tuple[int, str]] = []
        self.inline: list[str] = []
        self.after_table = False  # True while paragraphs may still bind as table footnotes

    @property
    def path(self) -> list[str]:
        return [t for _, t in self.headings]

    def _emit_text(self, text: str, prefix: str = "") -> None:
        text = _clean(text)
        if not text or _FOOTER_BOILERPLATE_RE.match(text):
            return
        if self.after_table and self.blocks and self.blocks[-1].kind == "table" and FOOTNOTE_RE.search(text):
            self.blocks[-1].content += "\n\n" + prefix + text
            return
        self.after_table = False
        self.blocks.append(Block(self.path, "text", prefix + text))

    def flush(self, prefix: str = "") -> None:
        if self.inline:
            self._emit_text("".join(self.inline), prefix)
            self.inline = []

    def walk(self, node: Tag) -> None:
        for child in node.children:
            if isinstance(child, NavigableString):
                if not isinstance(child, Comment) and child.strip():
                    self.inline.append(str(child))
                continue
            if not isinstance(child, Tag):
                continue
            name = child.name
            if name == "br":
                self.inline.append(" ")
            elif name in ("h1", "h2", "h3", "h4", "h5", "h6"):
                self.flush()
                text = _clean(child.get_text(" "))
                if not text:
                    continue
                if name in HEADING_LEVELS:
                    lvl = HEADING_LEVELS[name]
                    self.headings = [(l, t) for l, t in self.headings if l < lvl] + [(lvl, text)]
                    self.after_table = False
                else:
                    self._emit_text(f"**{text}**")
            elif name == "table":
                self.flush()
                md = table_to_markdown(child)
                if md:
                    self.blocks.append(Block(self.path, "table", md))
                    self.after_table = True
            elif name == "li":
                self.flush()
                if child.find(list(BLOCK_TAGS - {"li"})):
                    self.walk(child)
                    self.flush(prefix="- ")
                else:
                    self._emit_text(child.get_text(" "), prefix="- ")
            elif name == "dt":
                self.flush()
                if text := _clean(child.get_text(" ")):
                    self._emit_text(f"**{text}**")
            elif name in BLOCK_TAGS:
                self.flush()
                self.walk(child)
                self.flush()
            elif child.find(list(BLOCK_TAGS)):  # inline wrapper containing blocks
                self.walk(child)
            else:
                self.inline.append(child.get_text())


def parse_html(html: str | bytes, url: str, pdf_links: list[str] | None = None) -> ParsedDocument:
    soup = BeautifulSoup(html, "lxml")
    title = _clean(soup.title.get_text()) if soup.title else ""
    lang = (soup.html.get("lang") if soup.html else None) or None
    crumb_el = soup.find(attrs={"class": BREADCRUMB_RE}) or soup.find(attrs={"id": BREADCRUMB_RE}) \
        or soup.find(attrs={"aria-label": BREADCRUMB_RE})
    breadcrumb = _clean(crumb_el.get_text(" > ")) if crumb_el else ""
    _strip_noise(soup)
    root = soup.find("main") or soup.find(attrs={"role": "main"}) or soup.find("article") or soup.body or soup
    h1_el = root.find("h1") or soup.find("h1")
    h1 = _clean(h1_el.get_text(" ")) if h1_el else ""
    legacy_banners = [
        _clean(el.get_text(" "))
        for el in root.find_all(attrs={"class": _LEGACY_BANNER_RE}) + root.find_all(attrs={"id": _LEGACY_BANNER_RE})
    ]

    walker = _Walker()
    walker.walk(root)
    walker.flush()
    blocks = [b for b in walker.blocks if b.content.strip()]
    if not title:
        title = h1 or url
    body_text = "\n".join(b.content for b in blocks)
    doc = ParsedDocument(
        url=url,
        doc_type="html",
        title=title,
        blocks=blocks,
        product_line=infer_product_line(url, breadcrumb, h1, title),
        product_status="legacy" if is_legacy(title, h1, *legacy_banners, body=body_text) else "active",
        effective_date=extract_effective_date(body_text),
        language=lang,
        pdf_links=list(pdf_links or []),
    )
    return doc


def visible_text_length(html: str | bytes) -> int:
    """Length of visible body text, used to decide whether a JS-rendering fallback is needed."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup.find_all(("script", "style", "noscript", "template")):
        tag.decompose()
    body = soup.body or soup
    return len(_clean(body.get_text(" ")))
