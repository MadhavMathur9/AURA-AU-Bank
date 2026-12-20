import io
import pathlib
import sys
import types
from datetime import date

from bs4 import BeautifulSoup
from pypdf import PdfWriter

from crawler.metadata import extract_effective_date, infer_product_line, is_legacy
from crawler.parser_html import parse_html, table_to_markdown
from crawler.parser_pdf import markdown_to_blocks, page_text_to_blocks, parse_pdf

DEMO = pathlib.Path(__file__).resolve().parents[2] / "demo_site"
URL = "https://www.au.bank.in/personal-banking/savings-account/au-royale/"

PAGE = """<!-- SYNTHETIC -->
<html><head><title>AU Royale | Bank</title><script>var tracking = "SECRET_SCRIPT";</script>
<style>.x{color:red}</style></head><body>
<header><div>HEADER_NOISE</div></header>
<nav><a href="/">NAV_NOISE</a></nav>
<div id="onetrust-banner" class="cookie-consent">COOKIE_NOISE <button>Accept</button></div>
<main>
<h1>Savings Accounts</h1><p>Intro text.</p>
<h2>AU Royale</h2>
<h3>Schedule of Charges</h3>
<table>
 <tr><th>Particulars</th><th>Charges</th></tr>
 <tr><td>AMB non-maintenance</td><td>₹ 500 | per month</td></tr>
 <tr><td>Debit card</td><td>₹ 299*</td></tr>
</table>
<p>*Plus GST.</p>
<p><small>T&amp;C apply.</small></p>
<p>Not a footnote paragraph.</p>
<h3>Eligibility</h3><p>Residents only.</p>
<h2>Other</h2><p>Last updated: 5th March 2026</p>
<form><input name="q">FORM_NOISE</form>
<noscript>NOSCRIPT_NOISE</noscript>
</main>
<footer>SYNTHETIC SAMPLE DATA FOOTER_NOISE</footer>
</body></html>"""


def test_noise_stripping_and_heading_lineage():
    doc = parse_html(PAGE, URL)
    text = doc.text
    for noise in ("HEADER_NOISE", "NAV_NOISE", "COOKIE_NOISE", "SECRET_SCRIPT", "FORM_NOISE", "NOSCRIPT_NOISE",
                  "FOOTER_NOISE", "color:red"):
        assert noise not in text
    paths = [" > ".join(b.heading_path) for b in doc.blocks]
    assert "Savings Accounts > AU Royale > Schedule of Charges" in paths
    assert "Savings Accounts > AU Royale > Eligibility" in paths
    assert "Savings Accounts > Other" in paths  # H2 resets the H3 level
    assert doc.title == "AU Royale | Bank"
    assert doc.product_line == "Savings Account"
    assert doc.effective_date == date(2026, 3, 5)
    assert doc.product_status == "active"


def test_atomic_table_with_footnote_binding_and_pipe_escaping():
    doc = parse_html(PAGE, URL)
    tables = [b for b in doc.blocks if b.kind == "table"]
    assert len(tables) == 1
    t = tables[0].content
    assert t.startswith("| Particulars | Charges |\n|---|---|\n")
    assert r"| AMB non-maintenance | ₹ 500 \| per month |" in t
    assert t.endswith("*Plus GST.\n\nT&C apply.")
    assert any(b.content == "Not a footnote paragraph." and b.kind == "text" for b in doc.blocks)


def test_colspan_rowspan_and_multirow_header():
    html = """<table><thead><tr><th rowspan="2">Mode</th><th colspan="2">Charges</th></tr>
      <tr><th>Branch</th><th>Digital</th></tr></thead>
      <tbody><tr><td rowspan="2">NEFT</td><td>₹ 2.50</td><td>Free</td></tr><tr><td>₹ 5</td><td>Free</td></tr>
      <tr><td>Note</td><td colspan="2">Applies to all</td></tr></tbody></table>"""
    md = table_to_markdown(BeautifulSoup(html, "lxml").table)
    assert md.splitlines() == [
        "| Mode | Charges / Branch | Charges / Digital |",
        "|---|---|---|",
        "| NEFT | ₹ 2.50 | Free |",
        "| NEFT | ₹ 5 | Free |",
        "| Note | Applies to all | Applies to all |",
    ]


def test_legacy_tagging_and_metadata_helpers():
    legacy = parse_html((DEMO / "personal-banking/savings-account/au-classic/index.html").read_text("utf-8"),
                        "http://h/personal-banking/savings-account/au-classic/")
    assert legacy.product_status == "legacy"
    for marker in ("This card is Discontinued", "no longer offered", "Existing customers only", "closed for new accounts"):
        assert is_legacy(marker)
    assert not is_legacy("Open a new account today")
    assert extract_effective_date("Rates w.e.f. 01-04-2025 apply") == date(2025, 4, 1)
    assert extract_effective_date("Effective from April 1, 2025.") == date(2025, 4, 1)
    assert extract_effective_date("Last updated on 2026-11-30") == date(2026, 11, 30)
    assert extract_effective_date("Effective date: 15-Jan-2024") == date(2024, 1, 15)
    assert extract_effective_date("no dates here 01-01-2020") is None
    assert infer_product_line("https://www.au.bank.in/personal-banking/fixed-deposit/") == "Fixed Deposit"
    assert infer_product_line("https://www.au.bank.in/x/", h1="होम लोन") == "Home Loan"
    assert infer_product_line("https://www.au.bank.in/wealth/insurance/") == "Wealth"


def test_demo_pages_fd_and_hindi():
    fd = parse_html((DEMO / "personal-banking/fixed-deposit/index.html").read_text("utf-8"),
                    "http://h/personal-banking/fixed-deposit/")
    table = next(b for b in fd.blocks if b.kind == "table")
    assert "**Domestic fixed deposits below ₹ 3 crore**" in table.content
    assert "| 1 year | 7.25% | 7.75% |" in table.content
    assert "Senior citizen rates apply" in table.content and "T&C apply" in table.content
    assert fd.effective_date == date(2026, 12, 1)
    hi = parse_html((DEMO / "hi/fixed-deposit/index.html").read_text("utf-8"), "http://h/hi/fixed-deposit/")
    assert hi.language == "hi" and hi.product_line == "Fixed Deposit"
    assert "*नियम एवं शर्तें लागू।" in next(b for b in hi.blocks if b.kind == "table").content


def test_pdf_parser_pages_tables_and_dates():
    doc = parse_pdf((DEMO / "docs/savings-account-schedule-of-charges.pdf").read_bytes(),
                    "http://h/docs/savings-account-schedule-of-charges.pdf")
    assert doc.doc_type == "pdf" and doc.effective_date == date(2025, 4, 1)
    assert doc.product_line == "Savings Account"
    assert "[page 1]" in doc.text and "[page 2]" in doc.text
    tables = [b for b in doc.blocks if b.kind == "table"]
    assert len(tables) == 3
    assert "| AMB non-maintenance charge | Rs. 500 per month | Rs. 250 per month |" in tables[0].content
    assert tables[0].content.rstrip().endswith("T&C apply.")
    assert tables[0].heading_path[-1] == "Account Maintenance"


def test_html_preserves_collapsed_accordions_and_strips_hidden_noise():
    html = """<html><body><main>
      <h1>Savings FAQ</h1>
      <div class="accordion-item">
        <h3>What is the interest rate?<span class="icon" aria-hidden="true">▼</span></h3>
        <div class="faq-answer" aria-hidden="true"><p>Savings interest starts at 3.50% p.a.</p></div>
      </div>
      <div role="tabpanel" hidden>
        <table><tr><th>Slab</th><th>Rate</th></tr><tr><td>Up to 1L</td><td>3.50%</td></tr></table>
      </div>
      <div style="display:none"><p>Collapsed rate panel: Senior citizen bonus 0.50%.</p></div>
      <div class="modal" style="display:none"><p>MODAL_HIDDEN_NOISE</p></div>
      <div role="dialog" aria-hidden="true"><p>DIALOG_NOISE</p></div>
      <div class="cookie-banner" hidden><p>COOKIE_HIDDEN_NOISE</p></div>
      <div style="display:none"></div>
      <span aria-hidden="true">DECORATIVE_ICON</span>
    </main></body></html>"""
    doc = parse_html(html, URL)
    assert "Savings interest starts at 3.50% p.a." in doc.text
    assert "| Up to 1L | 3.50% |" in doc.text
    assert "Collapsed rate panel: Senior citizen bonus 0.50%." in doc.text
    for noise in ("▼", "MODAL_HIDDEN_NOISE", "DIALOG_NOISE", "COOKIE_HIDDEN_NOISE", "DECORATIVE_ICON"):
        assert noise not in doc.text


def test_pdf_heuristic_rejects_indented_prose_and_keeps_tables():
    prose = (
        "  1.   Customer must submit valid KYC documents at the branch before activation.\n"
        "  2.   Interest is calculated on the daily balance and credited quarterly.\n"
        "  The bank  reserves the  right to  modify terms and conditions without prior notice.\n"
        "  Customers are  advised to  check the  latest schedule on the website.\n"
    )
    blocks = page_text_to_blocks(prose, 1, "Policy", [])
    assert all(b.kind == "text" for b in blocks)
    assert "Customer must submit valid KYC" in blocks[0].content

    table_text = (
        "Particulars                   AU Royale          AU Smart\n"
        "Minimum AMB                   Rs. 1,00,000       Rs. 10,000\n"
    )
    t_blocks = page_text_to_blocks(table_text, 1, "Tariff", [])
    assert len(t_blocks) == 1 and t_blocks[0].kind == "table"
    assert "| Minimum AMB | Rs. 1,00,000 | Rs. 10,000 |" in t_blocks[0].content


def test_markdown_to_blocks_hierarchy_tables_and_footnotes():
    md = (
        "# Fixed Deposits\n\n"
        "Intro paragraph.\n\n"
        "## Interest Rates\n\n"
        "| Tenure | Rate |\n|---|---|\n| 1 year | 7.25% |\n\n"
        "*T&C apply.\n\n"
        "### Premature Withdrawal\n\n"
        "Penalty of 1% applies.\n"
    )
    blocks = markdown_to_blocks(md, "Fallback")
    assert [(b.heading_path, b.kind) for b in blocks] == [
        (["Fixed Deposits"], "text"),
        (["Fixed Deposits", "Interest Rates"], "table"),
        (["Fixed Deposits", "Interest Rates", "Premature Withdrawal"], "text"),
    ]
    assert "*T&C apply." in blocks[1].content


def _blank_pdf_bytes() -> bytes:
    buf = io.BytesIO()
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.write(buf)
    return buf.getvalue()


def test_parse_pdf_docling_mocked_and_fallback(monkeypatch):
    pdf_bytes = _blank_pdf_bytes()

    class FakeStream:
        def __init__(self, name, stream):
            self.name = name

    class FakeDoc:
        def export_to_markdown(self):
            return "# Docling Title\n\n| Fee | Amount |\n|---|---|\n| Annual | Rs. 299 |\n"

    class FakeResult:
        document = FakeDoc()

    class FakeConverter:
        def convert(self, ds):
            return FakeResult()

    mod_docling = types.ModuleType("docling")
    mod_dm = types.ModuleType("docling.datamodel")
    mod_bm = types.ModuleType("docling.datamodel.base_models")
    mod_bm.DocumentStream = FakeStream
    mod_dc = types.ModuleType("docling.document_converter")
    mod_dc.DocumentConverter = FakeConverter
    for name, mod in {
        "docling": mod_docling,
        "docling.datamodel": mod_dm,
        "docling.datamodel.base_models": mod_bm,
        "docling.document_converter": mod_dc,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.setenv("PDF_PARSER", "docling")

    doc = parse_pdf(pdf_bytes, "https://www.au.bank.in/docs/fees.pdf")
    assert any(b.kind == "table" and "| Annual | Rs. 299 |" in b.content for b in doc.blocks)

    # Error falls back to pypdf without crashing
    class BrokenConverter:
        def convert(self, ds):
            raise RuntimeError("boom")

    mod_dc.DocumentConverter = BrokenConverter
    fallback = parse_pdf(
        (DEMO / "docs/savings-account-schedule-of-charges.pdf").read_bytes(),
        "http://h/docs/savings-account-schedule-of-charges.pdf",
    )
    assert any(b.kind == "table" for b in fallback.blocks)


def test_parse_pdf_textract_mocked_with_spans_and_missing_ids(monkeypatch):
    pdf_bytes = _blank_pdf_bytes()

    blocks_resp = [
        {"Id": "l1", "BlockType": "LINE", "Page": 1, "Text": "Effective date: 01-05-2025"},
        {"Id": "w1", "BlockType": "WORD", "Text": "Particulars"},
        {"Id": "w2", "BlockType": "WORD", "Text": "Royale"},
        {"Id": "w3", "BlockType": "WORD", "Text": "Smart"},
        {"Id": "w4", "BlockType": "WORD", "Text": "AMB"},
        {"Id": "w5", "BlockType": "WORD", "Text": "Rs. 500"},
        {"Id": "sel1", "BlockType": "SELECTION_ELEMENT", "SelectionStatus": "SELECTED"},
        {
            "Id": "c1",
            "BlockType": "CELL",
            "RowIndex": 1,
            "ColumnIndex": 1,
            "RowSpan": 1,
            "ColumnSpan": 1,
            "Relationships": [{"Type": "CHILD", "Ids": ["w1", "missing-word-id", "sel1"]}],
        },
        {
            "Id": "c2",
            "BlockType": "CELL",
            "RowIndex": 1,
            "ColumnIndex": 2,
            "RowSpan": 1,
            "ColumnSpan": 2,
            "Relationships": [{"Type": "CHILD", "Ids": ["w2", "w3"]}],
        },
        {
            "Id": "c3",
            "BlockType": "CELL",
            "RowIndex": 2,
            "ColumnIndex": 1,
            "RowSpan": 1,
            "ColumnSpan": 1,
            "Relationships": [{"Type": "CHILD", "Ids": ["w4"]}],
        },
        {
            "Id": "c4",
            "BlockType": "CELL",
            "RowIndex": 2,
            "ColumnIndex": 2,
            "RowSpan": 1,
            "ColumnSpan": 1,
            "Relationships": [{"Type": "CHILD", "Ids": ["w5"]}],
        },
        {
            "Id": "t1",
            "BlockType": "TABLE",
            "Page": 1,
            "Relationships": [{"Type": "CHILD", "Ids": ["c1", "c2", "c3", "c4", "missing-cell-id"]}],
        },
    ]

    class FakeTextract:
        def analyze_document(self, Document, FeatureTypes):
            assert FeatureTypes == ["TABLES"]
            return {"Blocks": blocks_resp}

    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = lambda svc, region_name=None: FakeTextract()
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    monkeypatch.setenv("PDF_PARSER", "textract")

    doc = parse_pdf(pdf_bytes, "https://www.au.bank.in/docs/tariff.pdf")
    assert doc.effective_date == date(2025, 5, 1)
    tables = [b for b in doc.blocks if b.kind == "table"]
    assert len(tables) == 1
    assert "| Particulars | Royale Smart | Royale Smart |" in tables[0].content
    assert "| AMB | Rs. 500 |  |" in tables[0].content


def test_is_legacy_ignores_deep_footnotes_but_flags_lead_and_banners():
    filler = "Enjoy high interest rates and monthly interest payouts on your active savings account. " * 20
    html = f"""<html><head><title>High Interest Rate Savings Account Online | AU Small Finance Bank</title></head>
    <body><main>
      <h1>AU Value Savings Account</h1>
      <p>{filler}</p>
      <p class="footnote">W.e.f. 16th May 2022, Savings Account - Maximum and Exclusive are discontinued for new account opening.</p>
    </main></body></html>"""
    doc = parse_html(html, "https://www.au.bank.in/personal-banking/savings-account/savings-account-value")
    assert doc.product_status == "active"

    banner_html = f"""<html><head><title>Old Tier | AU Bank</title></head>
    <body><main>
      <h1>Old Tier</h1>
      <p>{filler}</p>
      <div class="legacy-banner">This product is no longer offered to new customers.</div>
    </main></body></html>"""
    assert parse_html(banner_html, URL).product_status == "legacy"

    assert not is_legacy("Active Account", "Active Account", body=filler + "Old tier discontinued.")
    assert is_legacy("Active Account", body="This product has been discontinued for new applicants.")


def test_infer_product_line_real_au_lines_and_generic_segments():
    assert infer_product_line("https://www.au.bank.in/content/dam/au-bank/pdfs/dividend_distribution_policy.pdf") == "Governance & Policy"
    assert infer_product_line("https://www.au.bank.in/pdfs/annual-report-2026.pdf") == "Investor Relations"
    assert infer_product_line("https://www.au.bank.in/service-fee", title="Service Fees & Bank Tarrifs") == "Service Charges"
    assert infer_product_line("https://www.au.bank.in/nri-banking") == "NRI Banking"
    assert infer_product_line("https://www.au.bank.in/personal-banking/trade-account/platinum-trade-account") == "Trade Finance"
    assert infer_product_line("https://www.au.bank.in/personal-banking/digital-banking/video-banking") == "Digital Banking"
    assert infer_product_line("https://www.au.bank.in/premium-banking/au-eternity") == "Wealth & Premium"
    # Generic segments like pdfs/content/dam/pages/assets/docs-index must not become the product_line
    assert infer_product_line("https://www.au.bank.in/content/dam/pdfs/assets/pages/docs-index/custom-guide.pdf") == "Custom Guide"


def test_html_strips_global_footer_inside_main_without_removing_product_content():
    html = """<html><head><title>AU 0101 Business Banking App | AU Small Finance Bank</title></head>
    <body><main>
      <h1>AU 0101 Business Banking App</h1>
      <p>Manage collections, UPI QR, and instant settlements in the AU 0101 Business Banking App.</p>
      <div class="card-footer"><p>Zero balance requirement for merchants.</p></div>
      <div class="cmp-experiencefragment cmp-experiencefragment--footer">
        <div class="au-footer-container-wrapper">
          <div class="au-footer__middle">
            <span>Download AU 0101 - Digital Banking app</span>
            <span>PCI DSS Security Compliant</span>
            <span>Registered with DICGC</span>
          </div>
          <div class="au-footer__bottom">
            <span>© Copyright AU Small Finance Bank Limited</span>
            <span>Disclaimer Privacy Policy</span>
          </div>
        </div>
      </div>
      <div id="footer" class="row"><p>Legacy global footer links</p></div>
      <div><p>PCI DSS Security Compliant</p><p>© Copyright AU Small Finance Bank Limited</p></div>
    </main></body></html>"""
    doc = parse_html(html, "https://www.au.bank.in/personal-banking/digital-banking/au-0101-business-banking-app")
    assert "Manage collections, UPI QR" in doc.text
    assert "Zero balance requirement for merchants." in doc.text
    for leaked in (
        "Download AU 0101 - Digital Banking app",
        "PCI DSS Security Compliant",
        "Registered with DICGC",
        "Copyright AU Small Finance Bank Limited",
        "Disclaimer Privacy Policy",
        "Legacy global footer links",
    ):
        assert leaked not in doc.text


def test_pdf_nul_stripping_garbage_title_fallback_and_garble_filter(monkeypatch, caplog):
    import pypdf

    class FakePage:
        def __init__(self, text):
            self._text = text
            self.calls = []

        def extract_text(self, **kwargs):
            self.calls.append(kwargs)
            return self._text

    class FakeReader:
        def __init__(self, pages, meta):
            self.pages = pages
            self.metadata = meta

    # 1. NUL bytes + garbage .cdr title + 1 garbled page (>15% \ufffd) + 1 clean page
    p1 = FakePage("SAVINGS ACCOUNT\x00 SCHEDULE\nMinimum balance\x00 is Rs. 10,000.")
    p2 = FakePage("\ufffd" * 40 + "abc" * 5)  # >70% replacement chars -> skipped
    monkeypatch.setattr(
        pypdf, "PdfReader",
        lambda stream: FakeReader([p1, p2], {"/Title": "ACCOUNT\x00 CLOSURE FORM_Artwork.cdr"}),
    )
    with caplog.at_level("WARNING"):
        doc = parse_pdf(b"%PDF-fake", "https://www.au.bank.in/pdfs/account-closure-form.pdf")
    assert "\x00" not in doc.title and "\x00" not in doc.text
    assert ".cdr" not in doc.title
    assert doc.title == "SAVINGS ACCOUNT SCHEDULE"
    assert "[page 1]" in doc.text
    assert "[page 2]" not in doc.text
    assert any("garbled" in r.message.lower() for r in caplog.records)

    # 2. Mojibake / Microsoft Word / punctuation-only title with empty pages -> URL stem fallback
    for bad_title in (
        "20260307_Update on RBIâ•Žs in-principle approval.pdf",
        "Microsoft Word - Macroeconomic Developments and Outlook",
        "--- ... ---",
    ):
        monkeypatch.setattr(pypdf, "PdfReader", lambda stream, bt=bad_title: FakeReader([FakePage("")], {"/Title": bt}))
        d = parse_pdf(b"%PDF-fake", "https://www.au.bank.in/pdfs/rbi-in-principle-approval.pdf")
        assert d.title == "Rbi In Principle Approval"

    # 3. Large PDF (>40 pages) skips extraction_mode="layout"
    many_pages = [FakePage(f"Page {i} content") for i in range(45)]
    monkeypatch.setattr(pypdf, "PdfReader", lambda stream: FakeReader(many_pages, {"/Title": "Annual Report 2026"}))
    big = parse_pdf(b"%PDF-fake", "https://www.au.bank.in/pdfs/annual-report-2026.pdf")
    assert big.title == "Annual Report 2026"
    assert all(pg.calls == [{}] for pg in many_pages)


async def test_indexer_strips_nul_bytes_before_postgres_insert():
    from crawler.chunker import ChildChunk, ParentChunk
    from crawler.fetcher import FetchResult
    from crawler.indexer import content_hash, embed_parents, insert_document
    from crawler.models import Block, ParsedDocument

    class CapturingConn:
        def __init__(self):
            self.exec_args = []
            self.many_args = []

        async def execute(self, sql, *args):
            self.exec_args.append(args)

        async def executemany(self, sql, rows):
            self.many_args.extend(rows)

    class EchoEmbedder:
        def __init__(self):
            self.seen = []

        async def embed(self, texts):
            self.seen.extend(texts)
            return [[0.1, 0.2] for _ in texts]

    doc = ParsedDocument(
        url="https://www.au.bank.in/pdfs/tamil.pdf",
        doc_type="pdf",
        title="Tamil\x00 Menu",
        blocks=[Block(["Menu\x00"], "text", "Hello\x00 World")],
        product_line="Service\x00 Charges",
    )
    parent = ParentChunk("Menu\x00", "Hello\x00 World", 2, False, [ChildChunk("Hello\x00 World", 2)])
    emb = EchoEmbedder()
    vecs = await embed_parents([parent], emb)
    assert all("\x00" not in t for t in emb.seen)
    conn = CapturingConn()
    res = FetchResult(
        url=doc.url, final_url=doc.url, canonical_url=doc.url, status=200,
        doc_type="pdf", content=b"",
    )
    await insert_document(conn, 1, doc, res, content_hash(doc), [parent], vecs)
    for args in conn.exec_args:
        for val in args:
            if isinstance(val, str):
                assert "\x00" not in val
    for row in conn.many_args:
        for val in row:
            if isinstance(val, str):
                assert "\x00" not in val
