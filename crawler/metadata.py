"""Metadata heuristics shared by the HTML and PDF parsers."""
from __future__ import annotations

import re
from datetime import date
from urllib.parse import unquote, urlsplit

LEGACY_RE = re.compile(
    r"\b(discontinued|no longer (?:offered|available)|existing customers only|closed for new)\b", re.I
)

_MONTHS = {
    m: i + 1
    for i, names in enumerate(
        [("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"), ("may",),
         ("jun", "june"), ("jul", "july"), ("aug", "august"), ("sep", "sept", "september"),
         ("oct", "october"), ("nov", "november"), ("dec", "december")]
    )
    for m in names
}
_MON = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_DATE = (
    rf"(\d{{4}}-\d{{1,2}}-\d{{1,2}}"  # ISO
    rf"|\d{{1,2}}[./-]\d{{1,2}}[./-]\d{{2,4}}"  # dd-mm-yyyy (Indian order)
    rf"|\d{{1,2}}(?:st|nd|rd|th)?[\s-]+{_MON}\.?,?[\s-]+\d{{4}}"  # 1st April 2025 / 01-Apr-2025
    rf"|{_MON}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}})"  # April 1, 2025
)
_EFFECTIVE_RE = re.compile(
    rf"(?:effective\s+(?:date|from)|with\s+effect\s+from|w\.?\s?e\.?\s?f\.?|last\s+updated(?:\s+on)?"
    rf"|updated\s+on|लागू\s+तिथि|प्रभावी\s+तिथि)\s*[:\-–]?\s*(?:on\s+)?{_DATE}",
    re.I,
)


def parse_date(text: str) -> date | None:
    t = text.strip().lower().replace(",", " ")
    try:
        if m := re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", t):
            return date(int(m[1]), int(m[2]), int(m[3]))
        if m := re.fullmatch(r"(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})", t):
            y = int(m[3])
            return date(y + 2000 if y < 100 else y, int(m[2]), int(m[1]))
        if m := re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?[\s-]+([a-z]+)\.?[\s-]+(\d{4})", t):
            return date(int(m[3]), _MONTHS[m[2][:3] if m[2] not in _MONTHS else m[2]], int(m[1]))
        if m := re.fullmatch(r"([a-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?\s+(\d{4})", t):
            return date(int(m[3]), _MONTHS[m[1][:3] if m[1] not in _MONTHS else m[1]], int(m[2]))
    except (ValueError, KeyError):
        return None
    return None


def extract_effective_date(text: str) -> date | None:
    for m in _EFFECTIVE_RE.finditer(text):
        d = parse_date(re.sub(r"\s+", " ", m.group(1)))
        if d:
            return d
    return None


LEGACY_LEAD_CHARS = 600


def is_legacy(*texts: str, body: str = "") -> bool:
    """Return True if title/heading/banner texts or the opening lead of ``body`` indicate a
    discontinued product. Only the opening lead window is inspected so footnotes deep inside
    an active product page mentioning older discontinued tiers do not trigger false positives."""
    for t in texts:
        if t and LEGACY_RE.search(t[:LEGACY_LEAD_CHARS]):
            return True
    if body and LEGACY_RE.search(body[:LEGACY_LEAD_CHARS]):
        return True
    return False


# Ordered: more specific first. Keys are matched against URL path, breadcrumb, H1 and title (lowercased).
PRODUCT_LINES: list[tuple[str, str]] = [
    (r"savings?[-_ ]?accounts?|salary[-_ ]?accounts?|बचत खाता", "Savings Account"),
    (r"current[-_ ]?accounts?|चालू खाता", "Current Account"),
    (r"recurring[-_ ]?deposits?|\brd\b|आवर्ती जमा", "Recurring Deposit"),
    (r"fixed[-_ ]?deposits?|fcnr|\bfd\b|सावधि जमा|फिक्स्ड डिपॉज़िट", "Fixed Deposit"),
    (r"credit[-_ ]?cards?|क्रेडिट कार्ड", "Credit Card"),
    (r"debit[-_ ]?cards?|डेबिट कार्ड", "Debit Card"),
    (r"home[-_ ]?loans?|housing[-_ ]?loan|होम लोन|गृह ऋण", "Home Loan"),
    (r"personal[-_ ]?loans?|पर्सनल लोन|व्यक्तिगत ऋण", "Personal Loan"),
    (r"(?:car|vehicle|auto)[-_ ]?loans?|वाहन ऋण", "Vehicle Loan"),
    (r"gold[-_ ]?loans?", "Gold Loan"),
    (r"business[-_ ]?loans?|msme", "Business Loan"),
    (r"trade[-_ ]?(?:account|finance)|letter[-_ ]?of[-_ ]?credit|bank[-_ ]?guarantee|swift[-_ ]?(?:and|&)?[-_ ]?bic", "Trade Finance"),
    (r"neft|rtgs|imps|upi|fund[-_ ]?transfer|payments?|bbps|bill[-_ ]?pay|fastag|positive[-_ ]?pay", "Payments"),
    (r"nri[-_ ]?banking|\bnri\b|\bnre\b|\bnro\b|non[-_ ]?resident|send[-_ ]?money[-_ ]?abroad|outward[-_ ]?remittance|forex", "NRI Banking"),
    (r"digital[-_ ]?banking|au[-_ ]?0101|net[-_ ]?banking|mobile[-_ ]?banking|video[-_ ]?banking|whatsapp[-_ ]?banking|missed[-_ ]?call[-_ ]?banking|online[-_ ]?banking", "Digital Banking"),
    (r"premium[-_ ]?banking|wealth[-_ ]?management|au[-_ ]?(?:eternity|ivy)|exclusive[-_ ]?offerings|m[-_ ]?circle", "Wealth & Premium"),
    (r"locker", "Locker"),
    (r"service[-_ ]?fees?|service[-_ ]?charges?|schedule[-_ ]?of[-_ ]?charges?|\bsoc\b|tarr?iffs?|upfront[-_ ]?login[-_ ]?fees?|service[-_ ]?menu", "Service Charges"),
    (r"policy|policies|anti[-_ ]?bribery|anti[-_ ]?corruption|sustainability|materiality|dividend[-_ ]?distribution|\brpt\b|board[-_ ]?of[-_ ]?directors|directorate|\bcsr\b|governance|law[-_ ]?enforcement", "Governance & Policy"),
    (r"investors?|annual[-_ ]?report|reports?[-_ ]?and[-_ ]?presentation|\bqip\b|\besop\b|allotment|closure[-_ ]?of[-_ ]?issue|in[-_ ]?principle[-_ ]?approval|au[-_ ]?insights|macro(?:economic)?[-_ ]?(?:developments|and[-_ ]?matrices)|research|press[-_ ]?(?:release|note)|media[-_ ]?centre", "Investor Relations"),
    (r"contact[-_ ]?us|customer[-_ ]?care|customer[-_ ]?support|grievance|complaint|re[-_ ]?kyc|\bkyc\b|account[-_ ]?closure|branch[-_ ]?locator|ग्राहक सेवा", "Customer Service"),
    (r"auction", "Auctions"),
    (r"about[-_ ]?us|au[-_ ]?journey|brand[-_ ]?identity|financial[-_ ]?inclusion", "About Us"),
]
_GENERIC_SEGMENTS = {
    "", "en", "hi", "personal-banking", "business-banking", "personal", "business",
    "products", "docs", "documents", "pdf", "pdfs", "downloads", "index.html", "loans",
    "content", "dam", "pages", "assets", "docs-index", "au-bank", "aubank",
}


def infer_product_line(url: str, breadcrumb: str = "", h1: str = "", title: str = "") -> str | None:
    path = unquote(urlsplit(url).path).lower()
    for raw_source in (path, breadcrumb.lower(), h1.lower(), title.lower()):
        if not raw_source:
            continue
        source = raw_source.replace("_", " ")
        for pattern, label in PRODUCT_LINES:
            if re.search(pattern, source):
                return label
    segs = [s for s in path.split("/") if s not in _GENERIC_SEGMENTS]
    if segs:
        seg = re.sub(r"\.(html?|pdf|aspx?)$", "", segs[0])
        return re.sub(r"[-_]+", " ", seg).strip().title()[:100] or None
    return None
