"""Shared parsed-document structures."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date


@dataclass
class Block:
    heading_path: list[str]
    kind: str  # "text" | "table"
    content: str


@dataclass
class ParsedDocument:
    url: str
    doc_type: str  # "html" | "pdf"
    title: str
    blocks: list[Block]
    product_line: str | None = None
    product_status: str = "active"  # "active" | "legacy"
    effective_date: date | None = None
    language: str | None = None
    pdf_links: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        """Cleaned, structure-preserving content used for hashing."""
        out, last = [], None
        for b in self.blocks:
            hp = " > ".join(b.heading_path)
            if hp != last:
                out.append(f"## {hp}" if hp else "")
                last = hp
            out.append(b.content)
        return "\n\n".join(x for x in out if x).strip()
