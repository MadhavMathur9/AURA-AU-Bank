"""Generate a minimal, valid multi-page text PDF using only the standard library.

Usage: python demo_site/make_pdf.py   (writes demo_site/docs/savings-account-schedule-of-charges.pdf)
All content is SYNTHETIC SAMPLE DATA - not real AU Small Finance Bank information.
"""
from __future__ import annotations

import pathlib

OUT = pathlib.Path(__file__).resolve().parent / "docs" / "savings-account-schedule-of-charges.pdf"
TITLE = "AU Demo Bank Schedule of Charges - Savings Accounts"

# Each page: list of (y, [(x, text), ...]) lines; several x positions form table columns.
PAGES = [
    [
        (780, [(72, "AU DEMO BANK SCHEDULE OF CHARGES")]),
        (762, [(72, "SYNTHETIC SAMPLE DATA - not real AU Small Finance Bank information")]),
        (744, [(72, "Effective date: 01-04-2025")]),
        (720, [(72, "This schedule applies to AU Royale and AU Smart savings accounts of the demo bank.")]),
        (696, [(72, "ACCOUNT MAINTENANCE")]),
        (676, [(72, "Particulars"), (300, "AU Royale"), (430, "AU Smart")]),
        (660, [(72, "Minimum AMB"), (300, "Rs. 1,00,000"), (430, "Rs. 10,000")]),
        (644, [(72, "AMB non-maintenance charge"), (300, "Rs. 500 per month"), (430, "Rs. 250 per month")]),
        (628, [(72, "Cheque leaf beyond free limit"), (300, "Rs. 4 per leaf"), (430, "Rs. 4 per leaf")]),
        (612, [(72, "Debit card annual fee"), (300, "Rs. 299"), (430, "Rs. 199")]),
        (594, [(72, "* All charges are exclusive of GST. T&C apply.")]),
        (570, [(72, "CASH TRANSACTIONS")]),
        (550, [(72, "Particulars"), (300, "AU Royale"), (430, "AU Smart")]),
        (534, [(72, "Free cash deposits per month"), (300, "10"), (430, "5")]),
        (518, [(72, "Charge beyond free limit"), (300, "Rs. 150 per txn"), (430, "Rs. 150 per txn")]),
    ],
    [
        (780, [(72, "DEBIT CARD AND OTHER CHARGES")]),
        (760, [(72, "Particulars"), (300, "Charge")]),
        (744, [(72, "Duplicate debit card"), (300, "Rs. 200")]),
        (728, [(72, "Duplicate statement"), (300, "Rs. 100")]),
        (712, [(72, "Account closure within 6 months"), (300, "Rs. 500")]),
        (688, [(72, "Charges are reviewed periodically. Please refer to the latest schedule on the website.")]),
        (664, [(72, "SYNTHETIC SAMPLE DATA - not real AU Small Finance Bank information")]),
    ],
]


def _esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build() -> bytes:
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    pages_id = len(objects) + 1 + 2 * len(PAGES)  # object number reserved after content/page objects
    page_ids = []
    for page in PAGES:
        ops = ["BT", "/F1 10 Tf"]
        for y, cells in page:
            for x, text in cells:
                ops.append(f"1 0 0 1 {x} {y} Tm ({_esc(text)}) Tj")
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1")
        content = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        page_ids.append(add(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 842] "
            f"/Resources << /Font << /F1 {font} 0 R >> >> /Contents {content} 0 R >>".encode()
        ))
    kids = " ".join(f"{p} 0 R" for p in page_ids)
    assert add(f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode()) == pages_id
    catalog = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode())
    info = add(f"<< /Title ({_esc(TITLE)}) /Producer (demo_site/make_pdf.py) "
               f"/CreationDate (D:20250401000000Z) /ModDate (D:20250401000000Z) >>".encode())

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root {catalog} 0 R /Info {info} 0 R >>\n".encode()
    out += f"startxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


if __name__ == "__main__":
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_bytes(build())
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")
