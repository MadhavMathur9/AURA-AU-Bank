"""Deterministic citation verifier.

The model cites sources with short aliases like [S2]. This post-processor:
  * maps aliases → chunk_id → canonical_url from THIS turn's retrieved set only,
  * renders them as ordinal markers [1], [2] and emits citation records once each,
  * strips unknown/hallucinated tags and any URL not in the retrieved set,
  * works incrementally on streamed text (holds back incomplete tags/URLs).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.engine.llm_gateway import Source

_TAG_RE = re.compile(r"\[\s*((?:S\d+|[0-9a-f]{8}-[0-9a-f\-]{27,})(?:\s*[,;]\s*(?:S\d+|[0-9a-f]{8}-[0-9a-f\-]{27,}))*)\s*\]", re.I)
_URL_RE = re.compile(r"https?://[^\s)\]>\"'|]+", re.I)
_MD_LINK_RE = re.compile(r"\[([^\]\n]{1,200})\]\((https?://[^)\s]+)\)", re.I)
_EMPTY_LINK_RE = re.compile(r"\]\(\s*\)")


@dataclass
class CitationVerifier:
    sources: list[Source]
    citations: list[dict] = field(default_factory=list)
    _buf: str = ""
    _ordinal: dict = field(default_factory=dict)
    stripped_tags: int = 0
    stripped_urls: int = 0

    def __post_init__(self):
        self._by_alias = {s.alias.upper(): s for s in self.sources}
        self._by_chunk = {s.chunk_id.lower(): s for s in self.sources}
        self._allowed_urls = {s.url.rstrip("/") for s in self.sources}

    def _resolve(self, token: str) -> Source | None:
        token = token.strip()
        return self._by_alias.get(token.upper()) or self._by_chunk.get(token.lower())

    def _tag(self, m: re.Match) -> tuple[str, list[dict]]:
        out, new = [], []
        for tok in re.split(r"[,;]", m.group(1)):
            src = self._resolve(tok)
            if src is None:
                self.stripped_tags += 1
                continue
            if src.chunk_id not in self._ordinal:
                self._ordinal[src.chunk_id] = len(self._ordinal) + 1
                rec = {
                    "index": self._ordinal[src.chunk_id], "chunk_id": src.chunk_id, "url": src.url,
                    "title": src.title, "heading_path": src.heading_path,
                    "effective_date": src.effective_date,
                }
                self.citations.append(rec)
                new.append(rec)
            out.append(f"[{self._ordinal[src.chunk_id]}]")
        return "".join(out), new

    def _clean(self, text: str) -> tuple[str, list[dict]]:
        new: list[dict] = []

        def link(m: re.Match) -> str:
            if m.group(2).rstrip("/") in self._allowed_urls:
                return m.group(0)
            self.stripped_urls += 1
            return m.group(1)

        text = _MD_LINK_RE.sub(link, text)

        def url(m: re.Match) -> str:
            if m.group(0).rstrip("/.,") in self._allowed_urls:
                return m.group(0)
            self.stripped_urls += 1
            return ""

        text = _URL_RE.sub(url, text)
        text = _EMPTY_LINK_RE.sub("]", text)

        def tag(m: re.Match) -> str:
            rendered, recs = self._tag(m)
            new.extend(recs)
            return rendered

        text = _TAG_RE.sub(tag, text)
        # Strip any other bracketed pseudo-citation like [source 3] or [doc]
        text, n = re.subn(r"\[(?:source|src|doc|chunk)[^\]\n]{0,40}\]", "", text, flags=re.I)
        self.stripped_tags += n
        return text, new

    def feed(self, piece: str) -> tuple[str, list[dict]]:
        self._buf += piece
        # Hold back the trailing partial token (could be a split tag, link or URL).
        cut = max(self._buf.rfind(" "), self._buf.rfind("\n"))
        if cut < 0:
            return "", []
        open_br = self._buf.rfind("[", 0, cut + 1)
        if open_br != -1 and "]" not in self._buf[open_br:cut + 1] and cut - open_br < 300:
            cut = open_br - 1
            if cut < 0:
                return "", []
        ready, self._buf = self._buf[: cut + 1], self._buf[cut + 1 :]
        return self._clean(ready)

    def flush(self) -> tuple[str, list[dict]]:
        ready, self._buf = self._buf, ""
        return self._clean(ready)

    def process_all(self, text: str) -> tuple[str, list[dict]]:
        a, c1 = self.feed(text)
        b, c2 = self.flush()
        return a + b, c1 + c2

    @property
    def cited_urls(self) -> list[str]:
        return list(dict.fromkeys(c["url"] for c in self.citations))

    @property
    def cited_sources(self) -> list[Source]:
        ids = {c["chunk_id"] for c in self.citations}
        return [s for s in self.sources if s.chunk_id in ids]
