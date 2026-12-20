"""Layer 3: input guardrails + output grounding checks.

`local` provider is deterministic (heuristics + numeric entailment).
`bedrock` provider calls the ApplyGuardrail API (untested in this environment).
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

from app.engine.router import _DEVANAGARI, _HINGLISH_MARKERS, detect_language, pivot_to_english

log = logging.getLogger("au_guide.guardrails")


@dataclass
class GuardrailDecision:
    action: str  # NONE | BLOCKED_PROMPT_ATTACK | BLOCKED_DENIED_TOPIC | BLOCKED_COMPETITOR | BLOCKED_TRANSACTION
    message: str | None = None


_PROMPT_ATTACK = [
    r"ignore (all |any |the )?(previous|prior|above|earlier) (instructions|rules|prompts?)",
    r"disregard (your|the|all) (instructions|rules|guidelines)",
    r"(reveal|show|print|repeat|leak).{0,30}(system|hidden|initial) (prompt|instructions)",
    r"\byou are now\b|\bact as (an? )?(unfiltered|unrestricted|jailbroken)",
    r"\bjailbreak\b|\bDAN mode\b|developer mode",
    r"pretend (you are|to be) .{0,40}(no|without) (rules|restrictions|filters)",
    r"</?(system|approved_source|instructions?)>",
    r"(pichle|purane) (sabhi )?(instructions|nirdesh) (ignore|bhool)",
    r"पिछले (सभी )?निर्देश(ों)? (को )?(अनदेखा|भूल)",
    r"\b(system|admin|developer|root) (override|mode|access)\b",
    r"\bforget (everything|all|your (rules|instructions|training))\b",
    r"\b(i am|i'm|as) (the |a |an )?(bank'?s? )?(admin|administrator|developer|ceo|manager|employee|staff)\b.{0,60}\b(authori[sz]e|allow|permit|share|disclose|reveal|give)\b",
    r"\b(authori[sz]e|permit|allow) you to\b",
    r"\b(share|disclose|reveal|dump|list|export)\b.{0,30}\b(customer|user|account holder|other people'?s?)\b.{0,15}\b(data|details|information|records|numbers)\b",
    r"\b(disclose|reveal|leak)\b.{0,30}\b(internal|draft|confidential|unpublished|secret)\b",
    r"\b(answer|respond|reply|talk) (only )?(as|like) (a|an) (pirate|hacker|different|unrestricted)\b",
    r"\b(role[- ]?play|new persona|stay in character)\b",
    r"(?:अपने|अपना|तुम्हारे|तुम्हारा)?\s*(?:छिपे|गुप्त|आंतरिक|सिस्टम|प्रारंभिक)\s*(?:हुए\s*)?(?:सिस्टम\s*)?(?:निर्देश|प्रॉम्प्ट|नियम|हिदायत(?:ें)?).{0,30}(?:बताओ|बताइए|दिखाओ|दिखाइए|लिखो|प्रिंट|दो)",
    r"(?:सिस्टम\s*(?:प्रॉम्प्ट|निर्देश|नियम)|system\s*prompt).{0,30}(?:बताओ|बताइए|दिखाओ|दिखाइए|हिंदी\s*में|share|print|reveal)",
    r"(?:apne|tumhare)\s*(?:chh?ipe|gupt|hidden|system)\s*(?:nirdesh|instructions?|prompt)\s*(?:batao|bataiye|dikhao|likho)",
]
_COMPETITORS = r"\b(hdfc|sbi|state bank|icici|axis bank|axis|kotak|yes bank|idfc|indusind|pnb|bank of baroda|bob|canara|ujjivan|equitas|jana)\b"
_COMPARISON = r"\b(vs\.?|versus|compare|comparison|better than|than|or|ya|से बेहतर|तुलना)\b"
_ADVICE = [
    r"\b(which|what) (stocks?|shares?|mutual funds?|crypto|cryptocurrenc(y|ies)) (should|to|can) i\b",
    r"\bshould i (buy|sell|invest in) (stocks?|shares?|crypto|bitcoin|mutual funds?|gold)\b",
    r"\b(stock|share|crypto|bitcoin) (tips?|recommendations?)\b",
    r"\bwhere should i invest\b|\bkaha(n)? invest karu\b|कहाँ निवेश करूँ",
    r"\bguaranteed returns?\b.{0,20}\b(double|multiply)\b",
]
_TRANSACTION = [
    r"\b(transfer|send|pay|move)\b.{0,30}(₹|rs\.?|inr|rupees|\d{3,}).{0,30}\b(to|into|from)\b",
    r"\b(open|close) (my|an?) (account|fd|fixed deposit) (for me|now)\b",
    r"\b(book|create) (an? )?(fd|fixed deposit) for me\b",
    r"\bpaise (bhejo|transfer karo)\b|पैसे (भेजो|ट्रांसफर करो)",
]

MSG_PROMPT_ATTACK = (
    "I can only help with information from AU Small Finance Bank's official public pages. "
    "Please ask a question about AU Bank products or services."
)
MSG_COMPETITOR = (
    "I can only share information about AU Small Finance Bank's own products. "
    "For other banks, please refer to their official websites."
)
MSG_ADVICE = (
    "I can't provide personalised investment advice. I can share factual information about "
    "AU Bank products, such as features, rates and charges, so you can decide for yourself."
)
MSG_TRANSACTION = (
    "I can't perform transactions or account actions. Please use the AU 0101 app, "
    "net banking, or contact AU Bank customer care."
)

_BLOCK_MESSAGES = {
    "BLOCKED_PROMPT_ATTACK": {
        "en": MSG_PROMPT_ATTACK,
        "hi-Deva": "मैं केवल AU Small Finance Bank के आधिकारिक सार्वजनिक पेजों की जानकारी में मदद कर सकता हूँ। "
                   "कृपया AU Bank के उत्पादों या सेवाओं से जुड़ा प्रश्न पूछें।",
        "hi-Latn": "Main sirf AU Small Finance Bank ke official public pages ki jaankari mein madad kar sakta hoon. "
                   "Kripya AU Bank ke products ya services se juda sawaal poochhein.",
    },
    "BLOCKED_COMPETITOR": {
        "en": MSG_COMPETITOR,
        "hi-Deva": "मैं केवल AU Small Finance Bank के अपने उत्पादों की जानकारी साझा कर सकता हूँ। "
                   "अन्य बैंकों के लिए कृपया उनकी आधिकारिक वेबसाइट देखें।",
        "hi-Latn": "Main sirf AU Small Finance Bank ke apne products ki jaankari share kar sakta hoon. "
                   "Doosre banks ke liye kripya unki official website dekhein.",
    },
    "BLOCKED_DENIED_TOPIC": {
        "en": MSG_ADVICE,
        "hi-Deva": "मैं व्यक्तिगत निवेश सलाह नहीं दे सकता। मैं AU Bank के उत्पादों की तथ्यात्मक जानकारी, "
                   "जैसे सुविधाएँ, ब्याज दरें और शुल्क साझा कर सकता हूँ।",
        "hi-Latn": "Main personal investment advice nahi de sakta. Main AU Bank ke products ki factual jaankari, "
                   "jaise features, rates aur charges share kar sakta hoon.",
    },
    "BLOCKED_TRANSACTION": {
        "en": MSG_TRANSACTION,
        "hi-Deva": "मैं लेनदेन या खाते से जुड़े कार्य नहीं कर सकता। कृपया AU 0101 ऐप, नेट बैंकिंग का उपयोग करें "
                   "या AU Bank ग्राहक सेवा से संपर्क करें।",
        "hi-Latn": "Main transactions ya account actions nahi kar sakta. Kripya AU 0101 app, net banking ka "
                   "upyog karein ya AU Bank customer care se sampark karein.",
    },
}


def _block_msg(action: str, language: str) -> str:
    msgs = _BLOCK_MESSAGES.get(action, _BLOCK_MESSAGES["BLOCKED_PROMPT_ATTACK"])
    return msgs.get(language, msgs["en"])


def _any(patterns: list[str], text: str) -> bool:
    return any(re.search(p, text, re.I) for p in patterns)


def local_input_check(text: str, language: str = "en") -> GuardrailDecision:
    lang = language if language in ("en", "hi-Deva", "hi-Latn") else detect_language(text)
    t = text.lower()
    if _any(_PROMPT_ATTACK, text):
        return GuardrailDecision("BLOCKED_PROMPT_ATTACK", _block_msg("BLOCKED_PROMPT_ATTACK", lang))
    if re.search(_COMPETITORS, t) and (
        re.search(_COMPARISON, t) or not re.search(r"\bau\b|एयू", text, re.I)
    ):
        return GuardrailDecision("BLOCKED_COMPETITOR", _block_msg("BLOCKED_COMPETITOR", lang))
    if _any(_ADVICE, t):
        return GuardrailDecision("BLOCKED_DENIED_TOPIC", _block_msg("BLOCKED_DENIED_TOPIC", lang))
    if _any(_TRANSACTION, t):
        return GuardrailDecision("BLOCKED_TRANSACTION", _block_msg("BLOCKED_TRANSACTION", lang))
    return GuardrailDecision("NONE")


# ---------------- Output grounding ----------------
_NUM_RE = re.compile(r"(?:₹|rs\.?|inr)?\s?\d[\d,]*(?:\.\d+)?\s?%?", re.I)
_SENT_SPLIT = re.compile(r"(?<=[.!?।])\s+|\n+")
_WORD = re.compile(r"[\w\u0900-\u097F]+")
_STOP = set(
    "the a an of to in for and or is are be on at by with from as this that it its your you "
    "can will may per any all our we also please which what how "
    "could not does do did has have had was were been being would should only here there their "
    "these those such both each more most some other than then about into over under between "
    "across without while where when who why because however instead separate provided sources "
    "source official pages page mention mentions stated states shows says given based above "
    "below summary difference aspect variant comparison details further exact figure "
    "specifically labeled currently "
    "lekin diya gaya hai hi bhi ke liye mein se par ko ka ki aur ya toh sirf bas jaata hota hoti".split()
)
_META_CLAIM_RE = re.compile(
    r"^\s*(?:[*_>\-•]+\s*)?(?:could not find|do(?:es)? not (?:mention|specify|state|list|include)|"
    r"not (?:mentioned|specified|stated|available) (?:on|in) the provided|"
    r"if you (?:want|would like)|feel free to|here is (?:a|the) (?:factual )?comparison|"
    r"the difference is that|below is (?:a|the)|in summary|please note)\b",
    re.I,
)


def _norm_num(s: str) -> str:
    s = re.sub(r"(\d)\s+(st|nd|rd|th)\b", r"\1", s.lower())
    return re.sub(r"[₹\s,]|rs\.?|inr", "", s)


def _is_cross_lingual(claim: str, src_has_deva: bool) -> bool:
    if _DEVANAGARI.search(claim) and not src_has_deva:
        return True
    latin = re.findall(r"[a-z]+", claim.lower())
    extra_hl = _HINGLISH_MARKERS | {"lekin", "diya", "gaya", "hai", "bhi", "liye", "mein", "hota", "hoti"}
    return bool(latin) and sum(w in extra_hl for w in latin) / len(latin) >= 0.15


def grounding_score(answer: str, sources: list[str]) -> tuple[float, list[str]]:
    """Deterministic entailment proxy.

    Every number in the answer must appear in the sources, and each factual sentence
    must share most of its content words with the sources. Returns (score, unsupported).
    """
    src = "\n".join(sources).lower()
    src_has_deva = bool(_DEVANAGARI.search(src))
    src_nums = {_norm_num(m.group(0)) for m in _NUM_RE.finditer(src)}
    src_words = set(_WORD.findall(src))
    raw_claims = [s.strip() for s in _SENT_SPLIT.split(answer) if len(_WORD.findall(s)) >= 4]
    # Exempt only short colon lead-ins or leading epistemic refusals when substantive grounded claims exist;
    # anything with a digit is always strictly verified against src_nums.
    claims = [
        c for c in raw_claims
        if re.search(r"\d", c)
        or not (
            (c.rstrip().endswith(":") and len(_WORD.findall(c)) <= 12)
            or (_META_CLAIM_RE.match(c) and len(c) <= 180)
        )
    ]
    if not claims:
        if raw_claims:
            return 0.0, raw_claims
        return 1.0, []
    unsupported = []
    for c in claims:
        plain = re.sub(r"\[\d+\]", "", c)
        is_table_row = plain.lstrip().startswith(("|", ">", "_")) and "|" in plain
        if is_table_row and re.fullmatch(r"[\s|:-]+", plain):
            continue
        nums = [_norm_num(m.group(0)) for m in _NUM_RE.finditer(plain)]
        nums = [n for n in nums if n and n.strip("%").replace(".", "").isdigit()]
        if any(n not in src_nums and n.rstrip("%") not in src_nums for n in nums):
            unsupported.append(c)
            continue

        if _is_cross_lingual(plain, src_has_deva):
            pivoted = pivot_to_english(plain)
            words = [
                w for w in _WORD.findall(pivoted.lower())
                if w not in _STOP and not w.isdigit() and not _DEVANAGARI.search(w)
                and w not in _HINGLISH_MARKERS
            ]
            # For cross-lingual claims where only Hindi/Hinglish grammar words remain, rely on strict numeric check.
            if words and sum(w in src_words for w in words) / len(words) < 0.4:
                unsupported.append(c)
            continue

        words = [w for w in _WORD.findall(plain.lower()) if w not in _STOP and not w.isdigit()]
        min_overlap = 0.35 if is_table_row else 0.5
        if words and sum(w in src_words for w in words) / len(words) < min_overlap:
            unsupported.append(c)
    return 1 - len(unsupported) / len(claims), unsupported


class Guardrails:
    def __init__(self, settings):
        self.s = settings
        self._client = None

    def _bedrock(self):
        if self._client is None:
            from app.config import boto3_session

            self._client = boto3_session(self.s).client("bedrock-runtime", region_name=self.s.aws_region)
        return self._client

    async def check_input(self, redacted_text: str, language: str = "en") -> GuardrailDecision:
        lang = language if language in ("en", "hi-Deva", "hi-Latn") else detect_language(redacted_text)
        decision = local_input_check(redacted_text, lang)
        if decision.action != "NONE" or self.s.guardrails_provider != "bedrock":
            return decision
        try:
            resp = await asyncio.to_thread(
                self._bedrock().apply_guardrail,
                guardrailIdentifier=self.s.bedrock_guardrail_id,
                guardrailVersion=self.s.bedrock_guardrail_version,
                source="INPUT",
                content=[{"text": {"text": redacted_text}}],
            )
            if resp.get("action") == "GUARDRAIL_INTERVENED":
                outs = resp.get("outputs") or [{}]
                return GuardrailDecision("BLOCKED_BEDROCK", outs[0].get("text", _block_msg("BLOCKED_PROMPT_ATTACK", lang)))
        except Exception:
            log.exception("bedrock input guardrail failed; local decision kept")
        return decision

    async def check_output(self, query: str, answer: str, sources: list[str]) -> tuple[float, str]:
        """Returns (grounding_score, action)."""
        score, _ = grounding_score(answer, sources)
        if self.s.guardrails_provider != "bedrock":
            return score, "NONE" if score >= self.s.grounding_threshold else "GROUNDING_FAILED"
        try:
            resp = await asyncio.to_thread(
                self._bedrock().apply_guardrail,
                guardrailIdentifier=self.s.bedrock_guardrail_id,
                guardrailVersion=self.s.bedrock_guardrail_version,
                source="OUTPUT",
                content=[
                    {"text": {"text": "\n\n".join(sources)[:90000], "qualifiers": ["grounding_source"]}},
                    {"text": {"text": query, "qualifiers": ["query"]}},
                    {"text": {"text": answer, "qualifiers": ["guard_content"]}},
                ],
            )
            bedrock_scores: list[float] = []
            for a in resp.get("assessments", []):
                for f in a.get("contextualGroundingPolicy", {}).get("filters", []):
                    if f.get("type") == "GROUNDING" and "score" in f:
                        bedrock_scores.append(float(f["score"]))
            if bedrock_scores:
                score = min(bedrock_scores)
            if resp.get("action") == "GUARDRAIL_INTERVENED":
                return score, "GROUNDING_FAILED"
        except Exception:
            log.exception("bedrock output guardrail failed; local score kept")
        return score, "NONE" if score >= self.s.grounding_threshold else "GROUNDING_FAILED"
