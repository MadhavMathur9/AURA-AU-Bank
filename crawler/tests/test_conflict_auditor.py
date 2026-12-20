from datetime import date, timedelta

from crawler.conflict_auditor import (
    _product_context, extract_facts, find_numeric_conflicts, find_outdated_tariffs, find_stale_404,
    is_tariff_pdf, norm_label, run_audit,
)


class _FakeConn:
    def __init__(self, numeric_rows=None, tariff_rows=None, stale_rows=None, existing_alerts=None):
        self.numeric_rows = numeric_rows or []
        self.tariff_rows = tariff_rows or []
        self.stale_rows = stale_rows or []
        self.existing_alerts = set(existing_alerts or [])
        self.inserted = []

    async def fetch(self, sql, *args):
        if "FROM chunks c JOIN documents d" in sql:
            return self.numeric_rows
        if "doc_type = 'pdf'" in sql:
            return self.tariff_rows
        if "canonical_url = ANY" in sql:
            return self.stale_rows
        return []

    async def fetchval(self, sql, *args):
        if "FROM conflict_alerts" in sql:
            return 1 if (args[1], args[2]) in self.existing_alerts else None
        return None

    async def execute(self, sql, *args):
        if "INSERT INTO conflict_alerts" in sql:
            self.inserted.append(args)


def test_norm_label_and_extract_facts():
    assert norm_label("Regular (% p.a.) [Updated]") == "regular"
    content = (
        "| Particulars | Charges |\n|---|---|\n"
        "| Minimum AMB | ₹ 10,000 |\n"
        "| Cash deposit | Free |\n\n"
        "Processing fee: Rs. 1,500\n"
        "Interest rate: 7.25 per cent\n"
    )
    facts = {(f.label, f.column, f.kind, f.value) for f in extract_facts(content)}
    assert facts == {
        ("minimum amb", "charges", "fee", "10000"),
        ("processing fee", "", "fee", "1500"),
        ("interest rate", "", "rate", "7.25"),
    }


async def test_find_numeric_conflicts_avoids_false_conflict_across_distinct_products():
    conn = _FakeConn(
        numeric_rows=[
            {
                "canonical_url": "https://www.au.bank.in/personal-banking/savings-account/au-royale/",
                "product_line": "Savings Account",
                "title": "AU Royale Savings Account | AU Demo Bank",
                "heading_path": "AU Royale Savings Account > Schedule of Charges",
                "content": "| Particulars | Charges |\n|---|---|\n| Minimum AMB | ₹ 1,00,000 |\n",
            },
            {
                "canonical_url": "https://www.au.bank.in/personal-banking/savings-account/au-smart/",
                "product_line": "Savings Account",
                "title": "AU Smart Savings Account | AU Demo Bank",
                "heading_path": "AU Smart Savings Account > Schedule of Charges",
                "content": "| Particulars | Charges |\n|---|---|\n| Minimum AMB | ₹ 10,000 |\n",
            },
            {
                "canonical_url": "https://www.au.bank.in/personal-banking/credit-cards/au-altura/",
                "product_line": "Credit Card",
                "title": "AU Altura Credit Card | AU Demo Bank",
                "heading_path": "AU Altura Credit Card > Fees",
                "content": "| Fee type | Charges |\n|---|---|\n| Annual fee | ₹ 199 |\n",
            },
            {
                "canonical_url": "https://www.au.bank.in/personal-banking/credit-cards/au-zenith/",
                "product_line": "Credit Card",
                "title": "AU Zenith Credit Card | AU Demo Bank",
                "heading_path": "AU Zenith Credit Card > Fees",
                "content": "| Fee type | Charges |\n|---|---|\n| Annual fee | ₹ 7,999 |\n",
            },
        ]
    )
    alerts = await find_numeric_conflicts(conn, version=1)
    assert alerts == []


async def test_find_numeric_conflicts_detects_same_product_and_generic_conflicts():
    conn = _FakeConn(
        numeric_rows=[
            {
                "canonical_url": "https://www.au.bank.in/personal-banking/savings-account/au-royale/",
                "product_line": "Savings Account",
                "title": "AU Royale Savings Account | AU Demo Bank",
                "heading_path": "AU Royale Savings Account > Schedule of Charges",
                "content": "| Particulars | Charges |\n|---|---|\n| Minimum AMB | ₹ 1,00,000 |\n",
            },
            {
                "canonical_url": "https://www.au.bank.in/personal-banking/savings-account/au-royale-tariff/",
                "product_line": "Savings Account",
                "title": "AU Royale Savings Account - Tariff & Charges | AU Demo Bank",
                "heading_path": "AU Royale Savings Account > Tariff",
                "content": "| Particulars | Charges |\n|---|---|\n| Minimum AMB | ₹ 50,000 |\n",
            },
            {
                "canonical_url": "https://www.au.bank.in/personal-banking/fixed-deposit/",
                "product_line": "Fixed Deposit",
                "title": "Fixed Deposits | AU Demo Bank",
                "heading_path": "Fixed Deposits > Fixed Deposit Interest Rates",
                "content": "| Tenure | Regular (% p.a.) |\n|---|---|\n| 1 year | 7.25% |\n",
            },
            {
                "canonical_url": "https://www.au.bank.in/personal-banking/fixed-deposit/fd-offers/",
                "product_line": "Fixed Deposit",
                "title": "Festive Fixed Deposit Offer | AU Demo Bank",
                "heading_path": "Festive Fixed Deposit Offer > Offer rates",
                "content": "| Tenure | Regular (% p.a.) |\n|---|---|\n| 1 year | 7.50% |\n",
            },
        ]
    )
    alerts = await find_numeric_conflicts(conn, version=1)
    assert len(alerts) == 2
    by_pl = {a["product_line"]: a for a in alerts}
    assert "[royale]" in by_pl["Savings Account"]["description"]
    assert "'1 year / regular' (rate): 7.25%" in by_pl["Fixed Deposit"]["description"]


async def test_outdated_tariffs_stale_404_and_run_audit_dedup():
    old_date = date.today() - timedelta(days=400)
    conn = _FakeConn(
        tariff_rows=[
            {
                "canonical_url": "https://www.au.bank.in/docs/old.pdf",
                "product_line": "Savings Account",
                "effective_date": old_date,
                "title": "Old Schedule",
            }
        ],
        stale_rows=[
            {"canonical_url": "https://www.au.bank.in/gone/", "product_line": "Personal Loan"}
        ],
        existing_alerts={
            ("stale_404", "Previously indexed URL now returns 404/410: https://www.au.bank.in/gone/")
        },
    )
    tariffs = await find_outdated_tariffs(conn, 2, 365)
    assert len(tariffs) == 1 and tariffs[0]["alert_type"] == "outdated_tariff"
    assert await find_stale_404(conn, None, ["https://www.au.bank.in/gone/"]) == []
    assert len(await find_stale_404(conn, 1, ["https://www.au.bank.in/gone/"])) == 1

    inserted = await run_audit(conn, version=2, previous_version=1, gone_urls=["https://www.au.bank.in/gone/"])
    assert len(inserted) == 1
    assert inserted[0]["alert_type"] == "outdated_tariff"
    assert len(conn.inserted) == 1


async def test_find_outdated_tariffs_excludes_non_tariff_pdfs_and_keeps_soc():
    old_date = date.today() - timedelta(days=500)
    conn = _FakeConn(
        tariff_rows=[
            # True tariff/SOC PDFs -> MUST alert
            {
                "canonical_url": "https://www.au.bank.in/docs/savings-account-schedule-of-charges.pdf",
                "product_line": "Savings Account",
                "effective_date": old_date,
                "title": "AU Savings Account - Schedule of Charges",
            },
            {
                "canonical_url": "https://www.au.bank.in/pdfs/consolidated-SOC-Resident-Savings-Accounts-EN.pdf",
                "product_line": "Savings Account",
                "effective_date": old_date,
                "title": "Consolidated SOC English_Final",
            },
            {
                "canonical_url": "https://www.au.bank.in/pdfs/credit-card-mitc.pdf",
                "product_line": "Credit Card",
                "effective_date": old_date,
                "title": "Credit Card MITC",
            },
            # Non-tariff PDFs (forms, policies, presentations, press releases, investor filings) -> MUST NOT alert
            {
                "canonical_url": "https://www.au.bank.in/pdfs/Account%20Closure%20Form_May%202025_Malayalam.pdf",
                "product_line": "Customer Service",
                "effective_date": old_date,
                "title": "Account Closure Form",
            },
            {
                "canonical_url": "https://www.au.bank.in/pdfs/Anti-Bribery-and-Anti-Corruption-Policy-English.pdf",
                "product_line": "Governance & Policy",
                "effective_date": old_date,
                "title": "Anti Bribery and Anti Corruption Policy",
            },
            {
                "canonical_url": "https://www.au.bank.in/pdfs/au-insights-10-march-22.pdf",
                "product_line": "Investor Relations",
                "effective_date": old_date,
                "title": "AU Insights",
            },
            {
                "canonical_url": "https://www.au.bank.in/pdfs/sustainability-policy.pdf",
                "product_line": "Governance & Policy",
                "effective_date": old_date,
                "title": "Sustainability Policy",
            },
            {
                "canonical_url": "https://www.au.bank.in/pdfs/Customer-Updation-Re-KYC-Profile-Form.pdf",
                "product_line": "Customer Service",
                "effective_date": old_date,
                "title": "Re-KYC Form",
            },
            {
                "canonical_url": "https://www.au.bank.in/pdfs/Press-Note_AU-Small-Finance-Bank-raises-FD-and-RD-interest-rates.pdf",
                "product_line": "Investor Relations",
                "effective_date": old_date,
                "title": "Press Note AU Bank raises FD and RD interest rates",
            },
        ]
    )
    alerts = await find_outdated_tariffs(conn, version=1, stale_days=365)
    urls = {a["affected_urls"][0] for a in alerts}
    assert urls == {
        "https://www.au.bank.in/docs/savings-account-schedule-of-charges.pdf",
        "https://www.au.bank.in/pdfs/consolidated-SOC-Resident-Savings-Accounts-EN.pdf",
        "https://www.au.bank.in/pdfs/credit-card-mitc.pdf",
    }
    assert not is_tariff_pdf("https://www.au.bank.in/pdfs/English.pdf", "Consumer Education", "English")


def test_product_context_ignores_real_au_marketing_noise():
    assert _product_context(
        "Service Charges",
        "https://www.au.bank.in/service-fee",
        "Service Fees, Charges & Bank Tarrifs Details – AU Small Finance Bank",
    ) == ""
    assert _product_context(
        "Savings Account",
        "https://www.au.bank.in/personal-banking/savings-account",
        "Savings Account - Open Bank Account Online Instantly | AU Small Finance Bank",
    ) == ""
    assert _product_context(
        "Savings Account",
        "https://www.au.bank.in/pdfs/consolidated-SOC-Resident-Savings-Accounts-EN.pdf",
        "Consolidated SOC English Final Resident",
    ) == ""
