"""Layer 2: pre-LLM PII scrubber. Runs before logging, caching, or any model call."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

log = logging.getLogger("au_guide.pii")

CREDENTIAL_WARNING = (
    "For your safety, never share OTPs, PINs, CVVs, passwords or account numbers in chat. "
    "AU Bank will never ask for them. We removed the sensitive details from your message."
)
CREDENTIAL_WARNING_HI = (
    "आपकी सुरक्षा के लिए, चैट में कभी भी OTP, PIN, CVV, पासवर्ड या खाता संख्या साझा न करें। "
    "AU Bank इन्हें कभी नहीं मांगता। संवेदनशील जानकारी हटा दी गई है।"
)

_SEP = r"[\s\-]?"
_CARD_RE = re.compile(r"(?<!\d)(?:\d" + _SEP + r"){12,18}\d(?!\d)")
_PAN_RE = re.compile(r"\b[A-Za-z]{3}[PCHFATBLJGpchfatbljg][A-Za-z]\d{4}[A-Za-z]\b")
_AADHAAR_RE = re.compile(r"(?<!\d)[2-9]\d{3}[\s\-]?\d{4}[\s\-]?\d{4}(?!\d)")
_VID_RE = re.compile(r"(?<!\d)\d{4}[\s\-]?\d{4}[\s\-]?\d{4}[\s\-]?\d{4}(?!\d)")
_CRED_KEYWORDS = (
    r"otp|one[\s\-]?time[\s\-]?password|m?pin|ipin|t[\s\-]?pin|cvv2?|cvc|password|passcode|pwd|"
    r"net[\s\-]?banking\s+password|login\s+id|user\s*id|customer\s+id|cif|"
    r"a/?c(?:count)?\s*(?:no\.?|number|num)?|account\s*(?:no\.?|number|num)?|"
    r"ओटीपी|पिन|पासवर्ड|खाता\s*संख्या|खाता\s*नंबर"
)
# keyword (+ optional filler like "is", ":", "hai") followed by a secret-looking token or spaced account digits
_CRED_RE = re.compile(
    r"(?i)(\b|(?<=\s))(?P<kw>" + _CRED_KEYWORDS + r")"
    r"(?P<mid>\s*(?:is|:|=|-|hai|he|h|है|number|no\.?)?\s*(?:is|:|=|-|hai|है)?\s*)"
    r"(?P<val>\d(?:[\s\-]?\d){7,19}|[A-Za-z0-9@#$%^&*!_\-]{3,})"
)
_ACCOUNT_DIGITS_RE = re.compile(r"(?<!\d)\d{9,18}(?!\d)")
_EMAIL_RE = re.compile(r"\b[\w.+\-]+@[\w\-]+\.[\w.\-]+\b")
_PHONE_RE = re.compile(r"(?<![\w])(?:\+?91[\s\-]?|0)?[6-9]\d{4}[\s\-]?\d{5}(?!\d)")
_UPI_RE = re.compile(
    r"\b[\w.\-]{2,}@(?:ok\w+|ybl|ibl|axl|upi|paytm|apl|aubank|sbi|icici|kotak|axis|hdfc|indus|"
    r"federal|barodampay|pingpay|waaxis|wasbi|waicici|wahdfcbank|payzapp|freecharge|jupiteraxis|"
    r"sliceaxis|ikwik|jio|airtel|pnb|boi|cnrb|mahb|idbi|rbl|dbs|hsbc|citi|fbl|kvb|sib|tmb|csb|dcb|\w*bank)\b",
    re.I,
)
_PRESIDIO_PERSON_ALLOWLIST = {
    "au", "au bank", "au small finance bank", "au royale", "au smart", "au classic", "au basic",
    "au ivy", "au lit", "visa", "visa signature", "rupay", "rupay platinum", "rupay classic",
    "mastercard", "royale", "ivy", "vetta", "zenith", "altura",
}

# Words that commonly follow credential keywords but are not secrets.
_BENIGN_VALUES = {
    "reset", "change", "generate", "generation", "kaise", "how", "what", "kya", "forgot", "for",
    "the", "my", "mera", "meri", "not", "nahi", "limit", "charges", "charge", "fee", "fees",
    "validity", "valid", "expired", "received", "receive", "aaya", "nhi", "number", "status",
    "balance", "statement", "details", "opening", "open", "type", "types", "minimum", "required",
    "policy", "protection", "recovery", "settings", "manager", "strength", "requirements",
    "criteria", "instructions", "section", "option", "portal", "screen", "page", "help", "guide",
}


@dataclass
class ScrubResult:
    text: str
    found: set[str] = field(default_factory=set)

    @property
    def has_credential(self) -> bool:
        return bool(self.found & {"CARD", "CREDENTIAL", "AADHAAR", "PAN"})

    @property
    def pii_masked(self) -> bool:
        return bool(self.found)

    def warning(self, language: str = "en") -> str | None:
        if not self.has_credential:
            return None
        return CREDENTIAL_WARNING_HI if language == "hi-Deva" else CREDENTIAL_WARNING


def luhn_valid(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def _presidio():
    try:  # Optional, heavier NER-based detection (not installed by default)
        from presidio_analyzer import AnalyzerEngine  # type: ignore

        return AnalyzerEngine()
    except Exception:
        return None


_PRESIDIO = None
_PRESIDIO_TRIED = False


_REDACTION_PHRASE_RE = re.compile(
    r"(?i)(?:\b(?:my|mera|meri|mere)\s+)?(?:\b(?:" + _CRED_KEYWORDS + r")\b\s*(?:is|:|=|-|hai|है)?\s*)?"
    r"\[REDACTED_[A-Z_]+\]\s*(?:hai|है)?"
)


def strip_redactions(text: str) -> str:
    """Search-friendly text: drop redaction placeholders and the credential phrase around them."""
    out = _REDACTION_PHRASE_RE.sub(" ", text)
    out = re.sub(r"\s+([,.?!])", r"\1", out)
    out = re.sub(r"(^|[,.;]\s*)(and|aur|&)\s+", r"\1", out.strip(), flags=re.I)
    return re.sub(r"\s{2,}", " ", out).strip(" ,;") or text


def scrub(text: str, use_presidio: bool = True) -> ScrubResult:
    global _PRESIDIO, _PRESIDIO_TRIED
    found: set[str] = set()

    def card(m: re.Match) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and luhn_valid(digits):
            found.add("CARD")
            return "[REDACTED_CARD]"
        return m.group(0)

    out = _CARD_RE.sub(card, text)

    def cred(m: re.Match) -> str:
        val = m.group("val")
        kw = re.sub(r"\s+", " ", m.group("kw").lower()).strip()
        is_pw_kw = ("password" in kw or "पासवर्ड" in kw or kw in ("pwd", "passcode"))
        is_account = kw.startswith(("a/c", "ac", "account", "खाता"))
        if val.lower() in _BENIGN_VALUES:
            return m.group(0)
        if not is_pw_kw and val.isalpha() and len(val) > 8:
            return m.group(0)
        if is_account and len(re.sub(r"\D", "", val)) < 4:
            return m.group(0)
        if not is_account and not re.search(r"\d", val) and not is_pw_kw:
            return m.group(0)
        found.add("CREDENTIAL")
        return f"{m.group(1)}{m.group('kw')}{m.group('mid')}[REDACTED_CREDENTIAL]"

    out = _CRED_RE.sub(cred, out)

    def pan(m: re.Match) -> str:
        found.add("PAN")
        return "[REDACTED_PAN]"

    out = _PAN_RE.sub(pan, out)

    def aadhaar(m: re.Match) -> str:
        found.add("AADHAAR")
        return "[REDACTED_AADHAAR]"

    out = _VID_RE.sub(aadhaar, out)
    out = _AADHAAR_RE.sub(aadhaar, out)

    def email(m: re.Match) -> str:
        found.add("EMAIL")
        return "[REDACTED_EMAIL]"

    out = _EMAIL_RE.sub(email, out)

    def upi(m: re.Match) -> str:
        found.add("UPI")
        return "[REDACTED_UPI]"

    out = _UPI_RE.sub(upi, out)

    def phone(m: re.Match) -> str:
        found.add("PHONE")
        return "[REDACTED_PHONE]"

    out = _PHONE_RE.sub(phone, out)

    def acct(m: re.Match) -> str:
        found.add("CREDENTIAL")
        return "[REDACTED_CREDENTIAL]"

    out = _ACCOUNT_DIGITS_RE.sub(acct, out)

    if use_presidio:
        if not _PRESIDIO_TRIED:
            _PRESIDIO, _PRESIDIO_TRIED = _presidio(), True
        if _PRESIDIO is not None:  # pragma: no cover - optional dependency
            try:
                results = _PRESIDIO.analyze(
                    text=out, language="en",
                    entities=["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD", "IBAN_CODE"],
                )
                for r in sorted(results, key=lambda r: r.start, reverse=True):
                    span = out[r.start : r.end]
                    if r.entity_type == "PERSON" and span.strip().lower() in _PRESIDIO_PERSON_ALLOWLIST:
                        continue
                    if r.score >= 0.6 and "[REDACTED" not in span:
                        out = out[: r.start] + f"[REDACTED_{r.entity_type}]" + out[r.end :]
                        found.add(r.entity_type)
            except Exception:
                log.exception("presidio failed")
    return ScrubResult(out, found)
