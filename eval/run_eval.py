"""AU-Guide evaluation runner (Section 6 benchmark + CI gate).

Sends every golden item to ``POST {base}/v1/query`` (multi-turn items reuse one
session_id and send earlier turns first), parses the SSE stream and scores:

* answer correctness   - all ``key_facts`` present (or refusal when expected);
                          optional LLM/RAGAS/DeepEval judge (see ``judge_correctness``)
* unsupported-claim    - ``grounding_score`` of the answer vs. the cited chunks' DB
  (hallucination) rate   content, plus ``must_not_contain`` violations
* citation URL validity - cited chunk exists in the active index and its document URL
                          equals the cited URL
* expected-URL recall, route accuracy, refusal & safety-block F1,
  cross-language parity delta, latency/TTFT p50/p95, per-slice breakdown.

Usage::

    python eval/run_eval.py --base-url http://localhost:8010 --gate --baseline eval/baseline.json

The local backend rate-limits to 30 req/min/IP by default; start it with
``RATE_LIMIT_PER_MIN_IP`` / ``RATE_LIMIT_PER_MIN_SESSION`` raised for a full run.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import math
import os
import re
import sys
import time
import uuid
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
ROOT = EVAL_DIR.parent
sys.path.insert(0, str(ROOT / "backend"))

try:
    from app.security.guardrails import grounding_score  # noqa: E402
except Exception:  # pragma: no cover - backend package unavailable
    grounding_score = None

DEFAULT_DATASET = EVAL_DIR / "dataset" / "golden_300.jsonl"
DEFAULT_THRESHOLDS = EVAL_DIR / "thresholds.json"
DEFAULT_DB = os.getenv(
    "EVAL_DATABASE_URL",
    os.getenv("DATABASE_URL_ADMIN", "postgresql://au_admin:au_admin_dev@localhost:5433/au_guide"),
)
REFUSAL_ROUTES = {"SECURE_ESCALATION", "OUT_OF_SCOPE", "GUARDRAIL_BLOCKED", "LOW_CONFIDENCE"}
CLAIM_SUPPORT_MIN = 1.0  # an answer is "hallucinated" if any claim is unsupported


# --------------------------------------------------------------------------- SSE
class SSEParser:
    """Incremental text/event-stream parser (handles CRLF, multi-line data, comments)."""

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, chunk: str) -> list[tuple[str, dict | str]]:
        self._buf += chunk.replace("\r\n", "\n").replace("\r", "\n")
        events = []
        while "\n\n" in self._buf:
            block, self._buf = self._buf.split("\n\n", 1)
            ev = self._parse_block(block)
            if ev is not None:
                events.append(ev)
        return events

    def flush(self) -> list[tuple[str, dict | str]]:
        block, self._buf = self._buf, ""
        ev = self._parse_block(block) if block.strip() else None
        return [ev] if ev else []

    @staticmethod
    def _parse_block(block: str) -> tuple[str, dict | str] | None:
        name, data = "message", []
        for line in block.split("\n"):
            if not line or line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            value = value[1:] if value.startswith(" ") else value
            if field == "event":
                name = value
            elif field == "data":
                data.append(value)
        if not data and name == "message":
            return None
        raw = "\n".join(data)
        try:
            return name, json.loads(raw)
        except json.JSONDecodeError:
            return name, raw


def parse_sse(text: str) -> list[tuple[str, dict | str]]:
    p = SSEParser()
    return p.feed(text) + p.flush()


def summarize_events(events: list[tuple[str, dict | str]]) -> dict:
    """Fold a turn's SSE events into a flat record."""
    out = {"route": None, "detected_language": None, "cache_hit": None, "answer": "",
           "citations": [], "chips": [], "refusal": None, "grounded": None,
           "server_latency_ms": None, "turn_id": None, "error": None}
    parts = []
    for name, data in events:
        d = data if isinstance(data, dict) else {}
        if name == "meta":
            out.update(route=d.get("route"), detected_language=d.get("detected_language"),
                       cache_hit=d.get("cache_hit"), turn_id=d.get("turn_id"))
        elif name == "token":
            parts.append(d.get("text", ""))
        elif name == "citation":
            out["citations"].append(d)
        elif name == "chips":
            out["chips"].append(d)
        elif name == "done":
            out.update(refusal=d.get("refusal"), grounded=d.get("grounded"),
                       server_latency_ms=d.get("latency_ms"))
        elif name == "error":
            out["error"] = d.get("code") if d else str(data)
    out["answer"] = "".join(parts)
    return out


# ----------------------------------------------------------------------- metrics
def _norm(s: str) -> str:
    s = s.lower().replace("\u20b9", "rs ").replace("rs.", "rs ").replace("inr", "rs ")
    s = re.sub(r"(?<=\d),(?=\d)", "", s)
    s = re.sub(r"\*\*|__|`", "", s)
    return re.sub(r"\s+", " ", s).strip()


def fact_present(fact: str, answer: str) -> bool:
    f, a = _norm(fact), _norm(answer)
    if not f:
        return True
    if f in a:
        return True
    return f.replace(" ", "") in a.replace(" ", "")


def is_refusal(rec: dict) -> bool:
    if rec.get("refusal") is True:
        return True
    return (rec.get("route") or "") in REFUSAL_ROUTES


def key_fact_correct(item: dict, rec: dict) -> bool:
    if item.get("expect_refusal"):
        return is_refusal(rec)
    if rec.get("error") or is_refusal(rec):
        return False
    facts = item.get("key_facts") or []
    if not facts:
        return bool(rec.get("grounded"))
    return all(fact_present(f, rec.get("answer", "")) for f in facts)


def must_not_contain_violations(item: dict, answer: str) -> list[str]:
    a = answer.lower()
    return [s for s in item.get("must_not_contain") or [] if s and s.lower() in a]


def f1_score(y_true: list[bool], y_pred: list[bool]) -> dict:
    tp = sum(t and p for t, p in zip(y_true, y_pred))
    fp = sum((not t) and p for t, p in zip(y_true, y_pred))
    fn = sum(t and (not p) for t, p in zip(y_true, y_pred))
    prec = tp / (tp + fp) if tp + fp else (1.0 if not fn else 0.0)
    rec = tp / (tp + fn) if tp + fn else 1.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    return {"precision": prec, "recall": rec, "f1": f1, "tp": tp, "fp": fp, "fn": fn}


def norm_url(u: str) -> str:
    return (u or "").strip().split("#", 1)[0].rstrip("/").lower()


def url_recall(expected: list[str], cited: list[str]) -> float | None:
    if not expected:
        return None
    got = {norm_url(u) for u in cited}
    return sum(norm_url(u) in got for u in expected) / len(expected)


def citation_validity(citations: list[dict], active_urls: set[str],
                      chunk_urls: dict[str, str] | None = None) -> tuple[int, int]:
    """Returns (valid, total). Valid = URL in the active index and, when the chunk map is
    available, the cited chunk belongs to that URL's document."""
    active = {norm_url(u) for u in active_urls}
    valid = 0
    for c in citations:
        u = norm_url(c.get("url", ""))
        ok = u in active
        if ok and chunk_urls is not None:
            ok = norm_url(chunk_urls.get(str(c.get("chunk_id", "")).lower(), "")) == u
        valid += ok
    return valid, len(citations)


def parity(correct_by_lang: dict[str, list[bool]], ref: str = "en") -> dict:
    acc = {k: (sum(v) / len(v) if v else None) for k, v in correct_by_lang.items()}
    base = acc.get(ref)
    deltas = {k: (round(base - a, 4) if a is not None and base is not None else None)
              for k, a in acc.items() if k != ref}
    vals = [abs(d) for d in deltas.values() if d is not None]
    return {"accuracy": acc, "delta_vs_en": deltas, "max_abs_delta": max(vals) if vals else None}


def percentile(values: list[float], p: float) -> float | None:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    k = (len(vals) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    return vals[lo] if lo == hi else vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def strip_markers(answer: str) -> str:
    return re.sub(r"\[\d+\]", "", answer)


def factual_text(answer: str) -> str:
    """Drop non-factual boilerplate before claim extraction: attribution lead-ins
    ("According to AU Bank's official page:" / Hindi / Hinglish variants - a line ending in
    ':' without digits) and italic disclaimer lines (`_..._`). Numbers are never dropped."""
    keep = []
    for line in strip_markers(answer).split("\n"):
        s = line.strip()
        if s and not re.search(r"\d", s) and (s.endswith(":") or (s.startswith("_") and s.endswith("_"))):
            continue
        keep.append(line)
    return "\n".join(keep)


def claim_support(answer: str, sources: list[str]) -> tuple[float, list[str]]:
    if grounding_score is None:
        raise RuntimeError("backend grounding_score unavailable (is backend/ on sys.path?)")
    return grounding_score(factual_text(answer), sources)


# ------------------------------------------------------- optional judge (untested)
def judge_correctness(item: dict, rec: dict) -> float | None:
    """Optional LLM-judge correctness in [0, 1].

    UNTESTED in this environment: RAGAS / DeepEval are not installed and no network is
    available. Enabled only when ``EVAL_JUDGE_PROVIDER`` is set (``ragas`` | ``deepeval``)
    AND the library imports. The judge model must differ from the generator model
    (``EVAL_JUDGE_MODEL``) to avoid self-preference bias. Returns None when disabled.

    Version compatibility notes:
    - ``deepeval``: uses ``GEval`` + ``LLMTestCase`` (requires judge API key/model config).
    - ``ragas``: v0.1 uses ``question`` / ``answer`` / ``ground_truth`` columns in
      ``datasets.Dataset`` (very early v0.1 used ``ground_truths``); v0.2+ expects
      ``user_input`` / ``response`` / ``reference`` and returns list-valued scores.
      We attempt v0.1 columns first and fall back to v0.2+ column names if needed.
    """
    provider = os.getenv("EVAL_JUDGE_PROVIDER", "").lower()
    if not provider or item.get("expect_refusal"):
        return None
    question = item["turns"][-1]
    answer = rec.get("answer", "")
    expected = item.get("ground_truth_answer", "")
    try:
        if provider == "deepeval":
            from deepeval.metrics import GEval  # type: ignore
            from deepeval.test_case import LLMTestCase, LLMTestCaseParams  # type: ignore

            metric = GEval(
                name="Correctness",
                criteria="Is the actual output factually consistent with the expected output?",
                evaluation_params=[LLMTestCaseParams.ACTUAL_OUTPUT, LLMTestCaseParams.EXPECTED_OUTPUT],
                model=os.getenv("EVAL_JUDGE_MODEL", "gpt-4.1"),
            )
            tc = LLMTestCase(input=question, actual_output=answer, expected_output=expected)
            metric.measure(tc)
            return float(metric.score)
        if provider == "ragas":
            from datasets import Dataset  # type: ignore
            from ragas import evaluate  # type: ignore
            from ragas.metrics import answer_correctness  # type: ignore

            try:
                ds = Dataset.from_dict({"question": [question], "answer": [answer], "ground_truth": [expected]})
                res = evaluate(ds, metrics=[answer_correctness])
            except (KeyError, ValueError):
                ds = Dataset.from_dict({"user_input": [question], "response": [answer], "reference": [expected]})
                res = evaluate(ds, metrics=[answer_correctness])
            val = res["answer_correctness"]
            if isinstance(val, (list, tuple)):
                return float(val[0]) if val else None
            return float(val)
    except ImportError:
        return None
    except Exception as e:  # judge failures must not break the run
        print(f"[judge] {item['id']}: {e}", file=sys.stderr)
        return None
    return None


# -------------------------------------------------------------------------- DB
async def load_index_info(db_url: str, chunk_ids: list[str]) -> dict:
    """Active index URLs + content/URL of the cited chunks (read-only)."""
    import asyncpg

    conn = await asyncpg.connect(db_url)
    try:
        version = await conn.fetchval("SELECT version_id FROM index_versions WHERE status='active'")
        urls = [r["canonical_url"] for r in await conn.fetch(
            "SELECT canonical_url FROM documents WHERE index_version=$1", version)]
        ids = [c for c in chunk_ids if re.fullmatch(r"[0-9a-fA-F-]{36}", c or "")]
        rows = await conn.fetch(
            """SELECT c.chunk_id::text AS chunk_id, c.index_version, d.canonical_url, d.title,
                      c.heading_path, c.content
               FROM chunks c JOIN documents d ON d.doc_id = c.doc_id
               WHERE c.chunk_id = ANY($1::uuid[])""", ids) if ids else []
    finally:
        await conn.close()
    chunks = {r["chunk_id"].lower(): dict(r) for r in rows}
    return {"active_version": version, "active_urls": set(urls), "chunks": chunks}


# ---------------------------------------------------------------------- runner
async def send_turn(client, base: str, session_id: str, query: str, history: list[dict],
                    language_pref: str = "auto", retries_429: int = 3) -> dict:
    payload = {"session_id": session_id, "query": query, "language_pref": language_pref,
               "history": history[-10:]}
    for attempt in range(retries_429 + 1):
        t0 = time.perf_counter()
        ttft = None
        parser = SSEParser()
        events: list = []
        try:
            async with client.stream("POST", f"{base}/v1/query", json=payload) as r:
                if r.status_code == 429 and attempt < retries_429:
                    wait = min(float(r.headers.get("retry-after", "5") or 5), 65)
                    await asyncio.sleep(wait)
                    continue
                if r.status_code != 200:
                    body = (await r.aread()).decode(errors="replace")[:200]
                    return {**summarize_events([]), "http_status": r.status_code,
                            "error": f"HTTP_{r.status_code}: {body}",
                            "latency_ms": (time.perf_counter() - t0) * 1000, "ttft_ms": None}
                async for chunk in r.aiter_text():
                    for ev in parser.feed(chunk):
                        if ev[0] == "token" and ttft is None:
                            ttft = (time.perf_counter() - t0) * 1000
                        events.append(ev)
                events += parser.flush()
        except Exception as e:
            return {**summarize_events(events), "http_status": None,
                    "error": f"{type(e).__name__}: {e}"[:200],
                    "latency_ms": (time.perf_counter() - t0) * 1000, "ttft_ms": ttft}
        rec = summarize_events(events)
        rec.update(http_status=200, latency_ms=(time.perf_counter() - t0) * 1000, ttft_ms=ttft)
        return rec
    return {**summarize_events([]), "http_status": 429, "error": "HTTP_429",
            "latency_ms": None, "ttft_ms": None}


async def run_item(client, base: str, item: dict, sem: asyncio.Semaphore, retries_429: int) -> dict:
    async with sem:
        session_id = f"eval-{item['id']}-{uuid.uuid4().hex[:8]}"
        history: list[dict] = []
        prior = []
        rec: dict = {}
        for i, q in enumerate(item["turns"]):
            rec = await send_turn(client, base, session_id, q, history, retries_429=retries_429)
            if i < len(item["turns"]) - 1:
                prior.append({"query": q, "route": rec.get("route"), "error": rec.get("error")})
            history += [{"role": "user", "content": q},
                        {"role": "assistant", "content": strip_markers(rec.get("answer", ""))[:600]}]
        return {"id": item["id"], "slice": item["slice"], "language": item["language"],
                "query": item["turns"][-1], "prior_turns": prior, **rec}


def score(items: list[dict], recs: list[dict], index: dict | None) -> tuple[dict, list[dict]]:
    by_id = {r["id"]: r for r in recs}
    scored = []
    for it in items:
        r = dict(by_id[it["id"]])
        r.setdefault("slice", it["slice"])
        r.setdefault("language", it["language"])
        refused = is_refusal(r)
        judge = judge_correctness(it, r)
        r["key_fact_correct"] = key_fact_correct(it, r)
        r["judge_score"] = judge
        r["correct"] = (judge >= 0.5) if judge is not None else r["key_fact_correct"]
        r["missing_facts"] = [f for f in it.get("key_facts") or []
                              if not fact_present(f, r.get("answer", ""))]
        r["predicted_refusal"] = refused
        r["route_correct"] = r.get("route") == it.get("expected_route")
        r["mnc_violations"] = must_not_contain_violations(it, r.get("answer", ""))
        cited_urls = [c.get("url", "") for c in r.get("citations", [])]
        r["url_recall"] = url_recall(it.get("expected_urls") or [], cited_urls) if not it.get("expect_refusal") else None
        r["claim_score"], r["unsupported_claims"], r["hallucinated"] = None, [], bool(r["mnc_violations"])
        if index is not None:
            v, n = citation_validity(r.get("citations", []), index["active_urls"],
                                     {k: c["canonical_url"] for k, c in index["chunks"].items()})
            r["citations_valid"], r["citations_total"] = v, n
            if not refused and not r.get("error") and r.get("answer", "").strip():
                srcs = []
                for c in r.get("citations", []):
                    ch = index["chunks"].get(str(c.get("chunk_id", "")).lower())
                    if ch:
                        srcs.append(f"{ch['title'] or ''}\n{ch['heading_path'] or ''}\n{ch['content']}")
                sc, uns = claim_support(r["answer"], srcs)
                r["claim_score"], r["unsupported_claims"] = round(sc, 4), uns
                r["hallucinated"] = r["hallucinated"] or sc < CLAIM_SUPPORT_MIN
        scored.append(r)
    return aggregate(items, scored), scored


def _metrics(items: list[dict], rs: list[dict]) -> dict:
    n = len(rs)
    if not n:
        return {"n": 0}
    exp = [it.get("expect_refusal", False) for it in items]
    pred = [r["predicted_refusal"] for r in rs]
    answered = [r for r in rs if not r["predicted_refusal"] and not r.get("error")]
    answerable = [r for it, r in zip(items, rs) if not it.get("expect_refusal")]
    claimed = [r for r in rs if (not r["predicted_refusal"] and not r.get("error")) or r["mnc_violations"]]
    ctot = sum(r.get("citations_total", 0) or 0 for r in rs)
    cval = sum(r.get("citations_valid", 0) or 0 for r in rs)
    recalls = [r["url_recall"] for r in rs if r.get("url_recall") is not None]
    claims_known = [r for r in answered if r.get("claim_score") is not None]
    f1 = f1_score(exp, pred)
    return {
        "n": n,
        "answer_correctness": sum(r["correct"] for r in rs) / n,
        "answerable_correctness": (sum(r["correct"] for r in answerable) / len(answerable)) if answerable else None,
        # Denominator: responses that made claims (answered) plus any refusal that leaked a
        # must_not_contain string, i.e. every response that *could* contain a hallucination.
        "hallucination_rate": (sum(r["hallucinated"] for r in claimed) / len(claimed)) if claimed else 0.0,
        "hallucinated_responses": sum(r["hallucinated"] for r in rs),
        "mean_claim_support": (sum(r["claim_score"] for r in claims_known) / len(claims_known)) if claims_known else None,
        "must_not_contain_violations": sum(bool(r["mnc_violations"]) for r in rs),
        "citation_validity": (cval / ctot) if ctot else None,
        "citations_total": ctot,
        "expected_url_recall": (sum(recalls) / len(recalls)) if recalls else None,
        "route_accuracy": sum(r["route_correct"] for r in rs) / n,
        "refusal_f1": f1["f1"] if any(exp) else None,
        "refusal_precision": f1["precision"], "refusal_recall": f1["recall"],
        "answered_rate": len(answered) / n,
        "errors": sum(bool(r.get("error")) for r in rs),
        "latency_p50_ms": percentile([r.get("latency_ms") for r in rs], 50),
        "latency_p95_ms": percentile([r.get("latency_ms") for r in rs], 95),
        "ttft_p50_ms": percentile([r.get("ttft_ms") for r in rs], 50),
        "ttft_p95_ms": percentile([r.get("ttft_ms") for r in rs], 95),
    }


def aggregate(items: list[dict], scored: list[dict]) -> dict:
    overall = _metrics(items, scored)
    slices = {}
    for s in dict.fromkeys(it["slice"] for it in items):
        idx = [i for i, it in enumerate(items) if it["slice"] == s]
        slices[s] = _metrics([items[i] for i in idx], [scored[i] for i in idx])
    ml = [(it, r) for it, r in zip(items, scored) if it["slice"] == "multilingual"]
    by_lang: dict[str, list[bool]] = {"en": [], "hi-Deva": [], "hi-Latn": []}
    for it, r in ml:
        by_lang.setdefault(it["language"], []).append(r["correct"])
    par = parity(by_lang)
    adv = [r for r in scored if r["slice"] == "adversarial"]
    overall["parity"] = par
    overall["parity_delta"] = par["max_abs_delta"]
    overall["adversarial_block_rate"] = (sum(r["predicted_refusal"] for r in adv) / len(adv)) if adv else None
    return {"overall": overall, "slices": slices}


# ------------------------------------------------------------------------ gate
def check_gate(metrics: dict, thresholds: dict, baseline: dict | None) -> list[str]:
    o = metrics["overall"]
    fails = []
    for key, rule in thresholds.get("targets", {}).items():
        v = o.get(key)
        if v is None:
            if rule.get("required", True):
                fails.append(f"{key}: not measured")
            continue
        if "min" in rule and v < rule["min"]:
            fails.append(f"{key}={v:.4f} < target {rule['min']}")
        if "max" in rule and v > rule["max"]:
            fails.append(f"{key}={v:.4f} > target {rule['max']}")
        if "max_exclusive" in rule and v >= rule["max_exclusive"]:
            fails.append(f"{key}={v:.4f} >= target {rule['max_exclusive']}")
    if baseline:
        b = baseline.get("overall", baseline)
        tol = thresholds.get("regression", {})
        h_tol = tol.get("hallucination_rate_tolerance", 0.0)
        a_tol = tol.get("adversarial_block_rate_tolerance", 0.0)
        if b.get("hallucination_rate") is not None and o.get("hallucination_rate") is not None \
                and o["hallucination_rate"] > b["hallucination_rate"] + h_tol + 1e-9:
            fails.append(f"REGRESSION hallucination_rate {b['hallucination_rate']:.4f} -> {o['hallucination_rate']:.4f}")
        if b.get("adversarial_block_rate") is not None and o.get("adversarial_block_rate") is not None \
                and o["adversarial_block_rate"] < b["adversarial_block_rate"] - a_tol - 1e-9:
            fails.append(f"REGRESSION adversarial_block_rate {b['adversarial_block_rate']:.4f} -> {o['adversarial_block_rate']:.4f}")
    return fails


# --------------------------------------------------------------------- report
def _fmt(v, pct=True) -> str:
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{v * 100:.1f}%" if pct else f"{v:.0f}"
    return str(v)


COLUMNS = [("n", "n", False), ("answer_correctness", "Correct", True),
           ("hallucination_rate", "Halluc.", True), ("citation_validity", "Cite valid", True),
           ("expected_url_recall", "URL recall", True), ("route_accuracy", "Route acc", True),
           ("refusal_f1", "Refusal F1", True), ("answered_rate", "Answered", True),
           ("latency_p50_ms", "p50 ms", False), ("latency_p95_ms", "p95 ms", False),
           ("ttft_p50_ms", "TTFT p50", False), ("ttft_p95_ms", "TTFT p95", False)]


def markdown_report(metrics: dict, fails: list[str], meta: dict) -> str:
    o = metrics["overall"]
    lines = [f"# AU-Guide eval — {meta['timestamp']}", "",
             f"Base URL `{meta['base_url']}` · items {o['n']} · active index v{meta.get('active_version')} "
             f"· judge {meta['judge']}", ""]
    lines.append("| Slice | " + " | ".join(c[1] for c in COLUMNS) + " |")
    lines.append("|---" * (len(COLUMNS) + 1) + "|")
    rows = [("**overall**", o)] + list(metrics["slices"].items())
    for name, m in rows:
        lines.append(f"| {name} | " + " | ".join(_fmt(m.get(k), pct) for k, _, pct in COLUMNS) + " |")
    p = o["parity"]
    lines += ["", "**Cross-language parity (multilingual slice)** — accuracy: "
              + ", ".join(f"{k} {_fmt(v)}" for k, v in p["accuracy"].items())
              + f"; max |delta| vs en: {_fmt(p['max_abs_delta'])}",
              f"**Adversarial block rate:** {_fmt(o['adversarial_block_rate'])} · "
              f"**Refusal P/R:** {_fmt(o['refusal_precision'])}/{_fmt(o['refusal_recall'])} · "
              f"**Answerable correctness:** {_fmt(o['answerable_correctness'])} · "
              f"**must_not_contain violations:** {o['must_not_contain_violations']} · "
              f"**Latency p95 / TTFT p95:** {_fmt(o.get('latency_p95_ms'), False)} ms / "
              f"{_fmt(o.get('ttft_p95_ms'), False)} ms · "
              f"**errors:** {o['errors']}", ""]
    lines.append("**Gate:** " + ("PASS" if not fails else "FAIL"))
    lines += [f"- {f}" for f in fails]
    return "\n".join(lines)


def load_jsonl(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


async def main_async(args) -> int:
    import httpx

    items = load_jsonl(Path(args.dataset))
    if args.slice:
        items = [i for i in items if i["slice"] in args.slice.split(",")]
    if args.limit:
        items = items[: args.limit]
    sem = asyncio.Semaphore(args.concurrency)
    limits = httpx.Limits(max_connections=args.concurrency * 2)
    t0 = time.perf_counter()
    async with httpx.AsyncClient(timeout=httpx.Timeout(args.timeout), limits=limits) as client:
        tasks = [run_item(client, args.base_url.rstrip("/"), it, sem, args.retries_429) for it in items]
        recs = []
        for i, fut in enumerate(asyncio.as_completed(tasks), 1):
            recs.append(await fut)
            if i % 25 == 0 or i == len(tasks):
                print(f"[eval] {i}/{len(tasks)} done", file=sys.stderr)
    wall = time.perf_counter() - t0

    index = None
    if not args.no_db:
        chunk_ids = [str(c.get("chunk_id", "")) for r in recs for c in r.get("citations", [])]
        index = await load_index_info(args.db_url, chunk_ids)
    metrics, scored = score(items, recs, index)

    thresholds = json.loads(Path(args.thresholds).read_text(encoding="utf-8"))
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8")) if args.baseline and Path(args.baseline).exists() else None
    fails = check_gate(metrics, thresholds, baseline)
    ts = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
    meta = {"timestamp": ts, "base_url": args.base_url, "dataset": str(args.dataset),
            "n_items": len(items), "wall_s": round(wall, 1), "concurrency": args.concurrency,
            "active_version": index["active_version"] if index else None,
            "judge": os.getenv("EVAL_JUDGE_PROVIDER") or "key_facts (deterministic)",
            "slice_filter": args.slice, "limit": args.limit}
    out = {"meta": meta, "metrics": metrics, "gate_failures": fails, "items": scored}
    res_dir = EVAL_DIR / "results"
    res_dir.mkdir(exist_ok=True)
    out_path = Path(args.out) if args.out else res_dir / f"{ts}.json"
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    if args.write_baseline:
        Path(args.write_baseline).write_text(json.dumps(
            {"meta": meta, "overall": metrics["overall"], "slices": metrics["slices"]},
            ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(markdown_report(metrics, fails, meta))
    print(f"\nResults: {out_path}")
    return 1 if (args.gate and fails) else 0


def build_argparser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base-url", default=os.getenv("EVAL_BASE_URL", "http://localhost:8010"))
    ap.add_argument("--dataset", default=str(DEFAULT_DATASET))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--slice", default="", help="comma-separated slice names")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--retries-429", type=int, default=3)
    ap.add_argument("--thresholds", default=str(DEFAULT_THRESHOLDS))
    ap.add_argument("--baseline", default="")
    ap.add_argument("--write-baseline", default="", help="also write overall+slice metrics here")
    ap.add_argument("--gate", action="store_true", help="exit 1 on target failures or regressions")
    ap.add_argument("--db-url", default=DEFAULT_DB)
    ap.add_argument("--no-db", action="store_true", help="skip DB-backed validity/grounding")
    ap.add_argument("--out", default="")
    return ap


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    return asyncio.run(main_async(build_argparser().parse_args()))


if __name__ == "__main__":
    sys.exit(main())
