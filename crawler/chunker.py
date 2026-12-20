"""Parent/child chunking.

* Parents: <= PARENT_MAX_TOKENS, grouped per heading section; a Markdown table is never split
  (a single table larger than the limit becomes its own oversized parent).
* Children: windows of <= CHILD_MAX_TOKENS (filled greedily, so non-final children are normally
  >= CHILD_MIN_TOKENS) with ~CHILD_OVERLAP_TOKENS overlap. Tables inside a parent are split only
  at row boundaries and every child repeats the table header row.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from au_common.tokens import count_tokens, split_tokens

from .models import Block, ParsedDocument

PARENT_MAX_TOKENS = 1200
CHILD_MAX_TOKENS = 400
CHILD_MIN_TOKENS = 250
CHILD_OVERLAP_TOKENS = 50
_SEP_RE = re.compile(r"^\|(\s*:?-{3,}:?\s*\|)+\s*$")


@dataclass
class ChildChunk:
    content: str
    token_count: int


@dataclass
class ParentChunk:
    heading_path: str
    content: str
    token_count: int
    has_table: bool
    children: list[ChildChunk] = field(default_factory=list)


@dataclass
class _Unit:
    text: str
    header: str | None = None  # table header (2 lines) for table-row units
    tokens: int = 0


def _make_unit(text: str, header: str | None = None) -> _Unit:
    return _Unit(text, header, count_tokens(text))


def _render(units: list[_Unit]) -> str:
    out: list[str] = []
    current = None
    for u in units:
        if u.header is not None:
            if current != u.header:
                if out and not out[-1].endswith("\n"):
                    out.append("\n")
                out.append(u.header + "\n")
                current = u.header
        else:
            current = None
        out.append(u.text)
    return "".join(out).strip()


def _slice_long_token(text: str, budget: int) -> list[str]:
    """Split a single whitespace-free oversized token into slices each <= budget tokens."""
    parts: list[str] = []
    s = text
    while s:
        if count_tokens(s) <= budget:
            parts.append(s)
            break
        lo, hi = 1, len(s)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if count_tokens(s[:mid]) <= budget:
                lo = mid
            else:
                hi = mid - 1
        parts.append(s[:lo])
        s = s[lo:]
    return parts


def _split_text_to_fit(text: str, budget: int) -> list[str]:
    """Split an oversized text string cleanly into pieces each <= budget tokens."""
    budget = max(1, budget)
    if count_tokens(text) <= budget:
        return [text]
    words = split_tokens(text)
    if len(words) <= 1:
        return _slice_long_token(text, budget)

    # First ensure every word itself fits in budget.
    safe_words: list[str] = []
    for w in words:
        if count_tokens(w) <= budget:
            safe_words.append(w)
        else:
            safe_words.extend(_slice_long_token(w, budget))

    out: list[str] = []
    buf: list[str] = []
    est = 0
    for w in safe_words:
        wt = count_tokens(w)
        if not buf:
            buf.append(w)
            est = wt
            continue
        if est + wt <= budget:
            buf.append(w)
            est += wt
            continue
        joined = "".join(buf) + w
        jt = count_tokens(joined.strip())
        if jt <= budget:
            buf.append(w)
            est = jt
        else:
            out.append("".join(buf).strip())
            buf = [w]
            est = wt
    if buf:
        piece = "".join(buf).strip()
        if piece:
            out.append(piece)
    return out


def _normalize_units(units: list[_Unit], max_tokens: int) -> list[_Unit]:
    """Ensure every individual unit (with its table header, if any) fits within max_tokens.

    Normal Markdown table rows that fit within max_tokens are untouched so normal tables split
    strictly at row boundaries with repeated headers.
    """
    header_toks: dict[str, int] = {}
    out: list[_Unit] = []
    for u in units:
        h_tok = 0
        if u.header is not None:
            h_tok = header_toks.get(u.header)
            if h_tok is None:
                h_tok = count_tokens(u.header)
                header_toks[u.header] = h_tok
        # Fast O(1) check: if upper-bound estimate fits, skip exact render check.
        if u.tokens + h_tok + 1 <= max_tokens:
            out.append(u)
            continue
        if count_tokens(_render([u])) <= max_tokens:
            out.append(u)
            continue

        # Single unit exceeds max_tokens: split safely.
        trailing_para = u.text.endswith("\n\n")
        raw = u.text.strip()
        if u.header is not None:
            row_budget = max_tokens - h_tok - 2
            if row_budget >= 40:
                parts = _split_text_to_fit(raw, row_budget)
                # Guard against edge case where header + part crosses max_tokens by 1-2 tokens.
                while any(count_tokens(u.header + "\n" + p) > max_tokens for p in parts) and row_budget > 20:
                    row_budget -= 8
                    parts = _split_text_to_fit(raw, row_budget)
                for idx, p in enumerate(parts):
                    suffix = "\n\n" if (trailing_para and idx == len(parts) - 1) else "\n"
                    out.append(_make_unit(p + suffix, u.header))
            else:
                # Header itself is too large to repeat in a child chunk; split row as plain text.
                parts = _split_text_to_fit(raw, max_tokens)
                for idx, p in enumerate(parts):
                    suffix = "\n\n" if (trailing_para and idx == len(parts) - 1) else "\n"
                    out.append(_make_unit(p + suffix, None))
        else:
            parts = _split_text_to_fit(raw, max_tokens)
            for idx, p in enumerate(parts):
                suffix = "\n\n" if (trailing_para and idx == len(parts) - 1) else " "
                out.append(_make_unit(p + suffix, None))
    return out


def _pack(units: list[_Unit], max_tokens: int, overlap: int) -> list[list[_Unit]]:
    """Pack units into windows of <= max_tokens with ~overlap tokens in linear time."""
    units = _normalize_units(units, max_tokens)
    header_toks: dict[str, int] = {}
    for u in units:
        if u.header is not None and u.header not in header_toks:
            header_toks[u.header] = count_tokens(u.header)

    windows: list[list[_Unit]] = []
    start, n = 0, len(units)
    while start < n:
        # 1. O(K) linear scan using precomputed per-unit token counts to estimate window end.
        est = 0
        cur_hdr: str | None = None
        cand = start
        while cand < n:
            u = units[cand]
            add = u.tokens
            if u.header is not None and u.header != cur_hdr:
                add += header_toks[u.header] + 1
            if cand > start and est + add > max_tokens:
                break
            est += add
            cur_hdr = u.header
            cand += 1
        if cand == start:
            cand = start + 1

        # 2. Exact refinement with O(1)-O(log K) count_tokens calls (never O(K)).
        tok = count_tokens(_render(units[start:cand]))
        if tok <= max_tokens:
            lo = cand
            if lo < n:
                # Expand with secant-guided jumps until we bracket the exact limit.
                hi = lo
                while hi < n:
                    avg = max(1.0, tok / (hi - start))
                    step = max(1, int((max_tokens - tok) / avg))
                    nxt = min(n, hi + step)
                    nxt_tok = count_tokens(_render(units[start:nxt]))
                    if nxt_tok <= max_tokens:
                        lo = nxt
                        hi = nxt
                        tok = nxt_tok
                        if lo == n:
                            break
                        # If we only moved 0 tokens or tiny remaining budget, probe +1 next.
                        if max_tokens - tok < avg:
                            probe = min(n, lo + 1)
                            if count_tokens(_render(units[start:probe])) > max_tokens:
                                hi = probe
                                break
                    else:
                        hi = nxt
                        break
                # Binary search exact boundary in [lo, hi - 1]
                while lo + 1 < hi:
                    mid = (lo + hi) // 2
                    if count_tokens(_render(units[start:mid])) <= max_tokens:
                        lo = mid
                    else:
                        hi = mid
            end = lo
        else:
            # Overshot (rare): binary search exact boundary in [start + 1, cand - 1]
            lo, hi = start + 1, cand
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if count_tokens(_render(units[start:mid])) <= max_tokens:
                    lo = mid
                else:
                    hi = mid - 1
            end = lo

        windows.append(units[start:end])
        if end >= n:
            break

        # 3. Linear overlap backtrack + exact verification.
        s = end
        if overlap > 0 and end > start + 1:
            acc = 0
            last_hdr: str | None = None
            while s > start + 1 and acc < overlap:
                s -= 1
                u = units[s]
                acc += u.tokens
                if u.header is not None and u.header != last_hdr:
                    acc += header_toks[u.header] + 1
                    last_hdr = u.header
            cur_ov = count_tokens(_render(units[s:end]))
            if cur_ov < overlap:
                while s > start + 1 and cur_ov < overlap:
                    avg = max(1.0, cur_ov / max(1, end - s))
                    step = max(1, int((overlap - cur_ov) / avg))
                    s = max(start + 1, s - step)
                    cur_ov = count_tokens(_render(units[s:end]))
            # Tighten forward to match exact smallest tail >= overlap (largest valid s).
            lo_s, hi_s = s, end
            while lo_s + 1 < hi_s:
                mid = (lo_s + hi_s) // 2
                if count_tokens(_render(units[mid:end])) >= overlap:
                    lo_s = mid
                else:
                    hi_s = mid
            s = lo_s
        start = s
    return windows


def split_table(content: str) -> tuple[list[str], str | None, list[str], list[str]]:
    """Split a table block into (preamble lines, header (2 lines), row lines, trailing lines)."""
    lines = content.split("\n")
    for i in range(len(lines) - 1):
        if lines[i].startswith("|") and _SEP_RE.match(lines[i + 1].strip()):
            j = i + 2
            while j < len(lines) and lines[j].startswith("|"):
                j += 1
            return lines[:i], lines[i] + "\n" + lines[i + 1], lines[i + 2 : j], lines[j:]
    return lines, None, [], []


def _text_units(text: str) -> list[_Unit]:
    raw = split_tokens(text)
    if not raw:
        return []
    raw[-1] = raw[-1].rstrip() + "\n\n"
    return [_make_unit(t) for t in raw]


def _piece_units(piece: str, is_table: bool) -> list[_Unit]:
    if not is_table:
        return _text_units(piece)
    pre, header, rows, trail = split_table(piece)
    if header is None or not rows:
        return _text_units(piece)
    units = _text_units("\n".join(pre).strip()) if any(l.strip() for l in pre) else []
    for idx, r in enumerate(rows):
        suffix = "\n\n" if idx == len(rows) - 1 else "\n"
        units.append(_make_unit(r + suffix, header))
    if any(l.strip() for l in trail):
        units += _text_units("\n".join(trail).strip())
    return units


def make_children(pieces: list[tuple[str, bool]]) -> list[ChildChunk]:
    units: list[_Unit] = []
    for text, is_table in pieces:
        units += _piece_units(text, is_table)
    out = []
    for w in _pack(units, CHILD_MAX_TOKENS, CHILD_OVERLAP_TOKENS):
        content = _render(w)
        if content:
            out.append(ChildChunk(content, count_tokens(content)))
    return out


def _split_long_text(text: str) -> list[str]:
    return [_render(w) for w in _pack(_text_units(text), PARENT_MAX_TOKENS, 0)]


def _sections(doc: ParsedDocument) -> list[tuple[str, list[Block]]]:
    out: list[tuple[str, list[Block]]] = []
    for b in doc.blocks:
        hp = " > ".join(b.heading_path) or doc.title
        if out and out[-1][0] == hp:
            out[-1][1].append(b)
        else:
            out.append((hp, [b]))
    return out


def chunk_document(doc: ParsedDocument) -> list[ParentChunk]:
    parents: list[ParentChunk] = []

    def emit(hp: str, pieces: list[tuple[str, bool]]) -> None:
        if not pieces:
            return
        content = "\n\n".join(t for t, _ in pieces)
        parents.append(
            ParentChunk(hp, content, count_tokens(content), any(t for _, t in pieces), make_children(pieces))
        )

    for hp, blocks in _sections(doc):
        current: list[tuple[str, bool]] = []
        current_tokens = 0
        for b in blocks:
            is_table = b.kind == "table"
            b_tokens = count_tokens(b.content)
            if is_table or b_tokens <= PARENT_MAX_TOKENS:
                pieces = [(b.content, b_tokens)]
            else:
                pieces = [(p, count_tokens(p)) for p in _split_long_text(b.content)]
            for piece, p_tokens in pieces:
                if current:
                    if current_tokens + p_tokens + 2 <= PARENT_MAX_TOKENS:
                        current.append((piece, is_table))
                        current_tokens += p_tokens + 1
                        continue
                    candidate = "\n\n".join([t for t, _ in current] + [piece])
                    cand_tokens = count_tokens(candidate)
                    if cand_tokens > PARENT_MAX_TOKENS:
                        emit(hp, current)
                        current = [(piece, is_table)]
                        current_tokens = p_tokens
                    else:
                        current.append((piece, is_table))
                        current_tokens = cand_tokens
                else:
                    current.append((piece, is_table))
                    current_tokens = p_tokens
        emit(hp, current)
    return parents
