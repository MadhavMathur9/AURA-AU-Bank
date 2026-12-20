import re

from au_common.tokens import count_tokens

from crawler.chunker import (
    CHILD_MAX_TOKENS, CHILD_MIN_TOKENS, PARENT_MAX_TOKENS, chunk_document, split_table,
)
from crawler.models import Block, ParsedDocument

WORDS = "savings deposit interest rate balance charges account premium customer branch digital".split()


def _text(n_words: int, seed: int = 0) -> str:
    return " ".join(f"{WORDS[(i + seed) % len(WORDS)]}{i}" for i in range(n_words)) + "."


def _table(n_rows: int, tag: str) -> str:
    lines = ["| Tenure | Regular (% p.a.) | Senior Citizen (% p.a.) |", "|---|---|---|"]
    lines += [f"| {tag} tenure {i} days | {i % 9}.25% | {i % 9}.75% |" for i in range(n_rows)]
    return "\n".join(lines) + "\n\n*T&C apply."


def _doc() -> ParsedDocument:
    hp = ["Savings Accounts", "AU Royale", "Schedule of Charges"]
    blocks = [
        Block(hp, "text", _text(500)),
        Block(hp, "table", _table(12, "small")),
        Block(hp, "text", _text(300, 3)),
        Block(hp, "table", _table(160, "huge")),  # > 1200 tokens on its own
        Block(hp, "text", _text(2000, 5)),  # long text must be split into several parents
        Block(["Savings Accounts", "FAQ"], "text", _text(40)),
    ]
    return ParsedDocument(url="https://www.au.bank.in/x", doc_type="html", title="T", blocks=blocks)


def test_parents_respect_limits_and_never_split_tables():
    doc = _doc()
    parents = chunk_document(doc)
    tables = [b.content for b in doc.blocks if b.kind == "table"]
    for t in tables:
        assert sum(t in p.content for p in parents) == 1, "table must appear whole in exactly one parent"
    for p in parents:
        if p.token_count > PARENT_MAX_TOKENS:
            assert p.content.strip() == tables[1].strip(), "only a single oversized table may exceed the limit"
    assert count_tokens(tables[1]) > PARENT_MAX_TOKENS
    assert parents[0].heading_path == "Savings Accounts > AU Royale > Schedule of Charges"
    assert parents[-1].heading_path == "Savings Accounts > FAQ"
    text_parents = [p for p in parents if not p.has_table]
    assert len(text_parents) >= 2


def test_children_sizes_overlap_and_linkage():
    parents = chunk_document(_doc())
    for p in parents:
        assert p.children, "every parent has at least one child"
        for i, c in enumerate(p.children):
            assert c.token_count <= CHILD_MAX_TOKENS
            if i < len(p.children) - 1:
                assert c.token_count >= CHILD_MIN_TOKENS
        for a, b in zip(p.children, p.children[1:]):
            if p.has_table:
                continue
            tail = a.content.split()[-5:]
            assert " ".join(tail) in b.content, "consecutive children overlap"
            overlap_words = 0
            words_b = b.content.split()
            for k in range(1, len(words_b)):
                if a.content.endswith(" ".join(words_b[:k])):
                    overlap_words = k
            assert count_tokens(" ".join(words_b[:overlap_words])) >= 40
        if p.token_count <= CHILD_MAX_TOKENS:
            assert len(p.children) == 1 and p.children[0].content == p.content.strip()


def test_table_children_split_on_rows_and_repeat_header():
    parents = chunk_document(_doc())
    huge = next(p for p in parents if "huge tenure" in p.content)
    _, header, rows, _ = split_table(next(b.content for b in _doc().blocks if "huge tenure" in b.content))
    assert len(huge.children) > 3
    row_set = set(rows)
    seen_rows = set()
    for c in huge.children:
        lines = c.content.split("\n")
        table_lines = [l for l in lines if l.startswith("|")]
        assert "\n".join(table_lines[:2]) == header, "each child repeats the header row"
        for l in table_lines[2:]:
            assert l in row_set, "rows are never split"
            seen_rows.add(l)
    assert seen_rows == row_set
    # footnote stays with the table (in the last child)
    assert huge.children[-1].content.rstrip().endswith("*T&C apply.")


def test_small_doc_single_child_and_mixed_text_table():
    doc = ParsedDocument(url="u", doc_type="html", title="Title", blocks=[
        Block([], "text", "Intro paragraph."),
        Block(["H"], "table", "| a | b |\n|---|---|\n| 1 | 2 |"),
    ])
    parents = chunk_document(doc)
    assert [p.heading_path for p in parents] == ["Title", "H"]
    assert parents[1].children[0].content == "| a | b |\n|---|---|\n| 1 | 2 |"
    assert re.match(r"^\| a \| b \|", parents[1].content)


def test_oversized_single_table_row_and_long_token_split_below_child_limit():
    # Single wide table row > 600 tokens (like real Indic SOC/Re-KYC PDF tables)
    wide_cell = " ".join(f"charge_detail_{i}" for i in range(260))
    table = (
        "| Particulars | AU Value | AU Royale |\n"
        "|---|---|---|\n"
        "| Normal row | Free | Free |\n"
        f"| Wide row | {wide_cell} | Rs. 500 |\n"
    )
    giant_token = "A" * 2400  # single whitespace-free token (~600 tokens)
    doc = ParsedDocument(url="u", doc_type="pdf", title="Tariff", blocks=[
        Block(["Tariff"], "table", table),
        Block(["Appendix"], "text", giant_token),
    ])
    parents = chunk_document(doc)
    assert len(parents) == 2
    for p in parents:
        assert p.children
        for c in p.children:
            assert c.token_count <= CHILD_MAX_TOKENS, f"child exceeded limit: {c.token_count}"
    # Table header is repeated on split table-row children
    table_children = parents[0].children
    assert len(table_children) >= 2
    assert all("| Particulars | AU Value | AU Royale |" in c.content for c in table_children)
    # Giant whitespace-free token is preserved across children without truncation
    assert "".join(c.content for c in parents[1].children) == giant_token


def test_large_document_chunks_in_linear_time():
    import time

    # ~15,000 words (~25k+ tokens) across multiple sections; would take many seconds under O(N^2)
    big_blocks = [Block([f"Section {k}"], "text", _text(3000, seed=k)) for k in range(5)]
    doc = ParsedDocument(url="u", doc_type="pdf", title="Annual Report", blocks=big_blocks)
    t0 = time.perf_counter()
    parents = chunk_document(doc)
    elapsed = time.perf_counter() - t0
    assert elapsed < 3.0, f"chunk_document too slow ({elapsed:.2f}s) - expected linear performance"
    assert len(parents) >= 10
    for p in parents:
        assert p.token_count <= PARENT_MAX_TOKENS
        for c in p.children:
            assert c.token_count <= CHILD_MAX_TOKENS
