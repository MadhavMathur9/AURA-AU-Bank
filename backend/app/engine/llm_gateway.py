"""Pluggable LLM gateway: Bedrock (primary) / OpenAI (fallback) / local (offline).

Interface (per spec):
  route_and_rewrite(query, history, language_pref) -> RouterOutput
  generate_stream(tier, system_prompt, sources, query, language, route) -> AsyncIterator[str]
  embed(texts) -> list[list[float]]
  rerank(query, docs) -> list[float]          # relevance in [0, 1], same order as docs

Bedrock/OpenAI code paths are written against the public SDKs but are UNTESTED in
this environment (no credentials / blocked egress).
"""
from __future__ import annotations

import asyncio
import difflib
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import AsyncIterator, Protocol
from urllib.parse import urlsplit

from au_common.embeddings import get_embedder

from app.config import boto3_session
from app.engine.router import ROUTER_SYSTEM_PROMPT, RouterOutput, parse_router_json, rule_route

log = logging.getLogger("au_guide.llm")


@dataclass
class Source:
    alias: str  # S1, S2 ... (short ids the model cites; mapped back to chunk_id by the verifier)
    chunk_id: str
    url: str
    title: str
    heading_path: str
    effective_date: str | None
    content: str
    score: float = 0.0
    product_status: str = "active"

    def as_xml(self) -> str:
        eff = self.effective_date or "unknown"
        return (
            f'<approved_source id="{self.alias}" chunk_id="{self.chunk_id}" url="{self.url}" '
            f'effective_date="{eff}" status="{self.product_status}">\n'
            f"# {self.title} — {self.heading_path}\n{self.content}\n</approved_source>"
        )

    def grounding_text(self) -> str:
        return f"{self.title}\n{self.heading_path}\n{self.content}"


class ProviderError(Exception):
    pass


class CircuitBreaker:
    def __init__(self, threshold: int = 3, reset_s: float = 30.0):
        self.threshold, self.reset_s = threshold, reset_s
        self.failures, self.opened_at = 0, 0.0

    @property
    def open(self) -> bool:
        if self.failures < self.threshold:
            return False
        if time.monotonic() - self.opened_at >= self.reset_s:
            self.failures = self.threshold - 1  # half-open: one trial request
            return False
        return True

    def success(self) -> None:
        self.failures = 0

    def failure(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold:
            self.opened_at = time.monotonic()


class Provider(Protocol):
    name: str

    def model_id(self, tier: str) -> str: ...
    async def route(self, query: str, history: list[dict], language_pref: str) -> RouterOutput: ...
    def stream(self, tier: str, system_prompt: str, sources: list[Source], query: str,
               language: str, route: str) -> AsyncIterator[str]: ...


def _compact_source_xml(s: Source, max_chars: int = 2600) -> str:
    if len(s.content) <= max_chars:
        return s.as_xml()
    trimmed = Source(
        alias=s.alias, chunk_id=s.chunk_id, url=s.url, title=s.title,
        heading_path=s.heading_path, effective_date=s.effective_date,
        content=s.content[:max_chars].rstrip() + "\n...",
        score=s.score, product_status=s.product_status,
    )
    return trimmed.as_xml()


def _user_message(sources: list[Source], query: str, language: str) -> str:
    ctx = "\n\n".join(_compact_source_xml(s) for s in sources)
    return (
        f"<sources>\n{ctx}\n</sources>\n\n<answer_language>{language}</answer_language>\n"
        f"<question>{query}</question>"
    )


def _escape_xml_delims(text: str) -> str:
    return text.replace("<", "&lt;").replace(">", "&gt;")


def _router_messages(query: str, history: list[dict]) -> str:
    hist = "\n".join(f"{h['role']}: {_escape_xml_delims(h['content'][:500])}" for h in history[-10:])
    return f"<history>\n{hist}\n</history>\n<latest>{_escape_xml_delims(query)}</latest>"


# ---------------------------------------------------------------- local (offline)
_STOP = set(
    "a an the of to in for and or is are was were be been being on at by with from as this that it its "
    "your you i me my we our what whats which who whom whose when where why how do does did doing "
    "can could should would will shall may might must if not don doesn didn won wouldn couldn shouldn "
    "t s m re ve ll d am have has had having much many any about tell please give list show there their "
    "than then also kya hai ka ki ke ko know want need get available current latest offer offered "
    "provide details detail information info explain mean meaning compare comparison versus vs "
    "difference differences between better best right suitable ideal good option options choose "
    "choosing recommend prefer still yet now currently exist exists anymore since without more less "
    "after before above below under over into onto only even just some each every both all no nor so "
    "too very minimum maximum min max else"
    .split()
)
# Common banking vocabulary: matches on these alone must not make an unrelated page look relevant.
_GENERIC = set(
    "au bank banking account rate interest fee charge annual card credit debit loan saving deposit "
    "fixed product service customer new apply month monthly average non year day per amount"
    .split()
)
_WORD = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?%?")


def _tokens(text: str) -> list[str]:
    norm = re.sub(r"(?<=\d),(?=\d)", "", text.lower())
    return _WORD.findall(norm)


def _stem(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    if len(w) > 7 and w.endswith(("ibility", "ability")):
        w = w[:-5]
    elif len(w) > 6 and w.endswith(("ible", "able")):
        w = w[:-2]
    elif len(w) > 7 and w.endswith("ment"):
        w = w[:-4]
    elif len(w) > 7 and w.endswith("al"):
        w = w[:-2]
    elif len(w) > 5 and w.endswith("ing"):
        w = w[:-3]
    elif len(w) > 5 and w.endswith("ed") and not w.endswith("eed"):
        w = w[:-2]
    return w


_CURRENT_ACCT_RE = re.compile(r"\bcurrent\s+(?:bank\s+)?(?:accounts?|a/c)\b", re.I)


def query_terms(q: str) -> list[str]:
    keep_current = bool(_CURRENT_ACCT_RE.search(q))
    return list(dict.fromkeys(
        _stem(w) for w in _tokens(q)
        if w not in _STOP or (keep_current and w == "current")
    ))


def _vocab(text: str) -> set[str]:
    vocab = {_stem(w) for w in _tokens(text)}
    if "amb" in vocab:
        vocab.update({"average", "monthly", "balance"})
    if "mab" in vocab:
        vocab.update({"monthly", "average", "balance"})
    if "qab" in vocab:
        vocab.update({"quarterly", "average", "balance"})
    if "repay" in vocab:
        vocab.add("tenure")
    elif "tenure" in vocab:
        vocab.add("repay")
    if "netbank" in vocab:
        vocab.update({"net", "bank", "internet"})
    elif {"net", "bank"} <= vocab or {"internet", "bank"} <= vocab:
        vocab.add("netbank")
    if "billpay" in vocab:
        vocab.update({"bill", "pay"})
    elif {"bill", "pay"} <= vocab:
        vocab.add("billpay")
    if "bbp" in vocab:
        vocab.update({"billpay", "bharat", "connect"})
    elif {"bharat", "connect"} <= vocab:
        vocab.add("bbp")
    if "soc" in vocab:
        vocab.update({"schedule", "charge", "fee", "tariff"})
    elif {"schedule", "charge"} <= vocab:
        vocab.add("soc")
    if "tarrif" in vocab:
        vocab.add("tariff")
    elif "tariff" in vocab:
        vocab.add("tarrif")
    if "fd" in vocab or "fds" in vocab:
        vocab.update({"fixed", "deposit"})
    if "rd" in vocab or "rds" in vocab:
        vocab.update({"recurr", "deposit"})
    return vocab


def _index_vocab(vocab: set[str]) -> dict[str, list[str]]:
    by_first: dict[str, list[str]] = defaultdict(list)
    for v in vocab:
        if v:
            by_first[v[0]].append(v)
    return by_first


def _term_match(t: str, vocab: set[str], by_first: dict[str, list[str]] | None = None) -> float:
    if t in vocab:
        return 1.0
    if len(t) >= 4:
        bucket = by_first.get(t[0], ()) if by_first is not None else vocab
        cands = [v for v in bucket if v[:1] == t[:1] and abs(len(v) - len(t)) <= 4]
        if not cands:
            return 0.0
        close = difflib.get_close_matches(t, cands, n=1, cutoff=0.78)
        if not close and len(t) >= 5:
            close = [
                v for v in cands
                if len(v) >= 5 and v[:5] == t[:5]
                and difflib.SequenceMatcher(None, t, v).ratio() >= 0.72
            ]
        return 0.7 if close else 0.0
    return 0.0


def _term_hits(terms: list[str], text: str) -> float:
    if not terms:
        return 0.0
    vocab = _vocab(text)
    by_first = _index_vocab(vocab)
    return sum(_term_match(t, vocab, by_first) for t in terms) / len(terms)


def local_rerank_many(queries_list: list[str], docs: list[tuple[str, str]]) -> list[list[float]]:
    """Score multiple queries against the same docs, tokenizing/indexing each doc only once."""
    if not docs:
        return [[] for _ in queries_list]
    prepared = []
    for heading, content in docs:
        hv = _vocab(heading)
        bv = hv | _vocab(content)
        prepared.append((hv, _index_vocab(hv), bv, _index_vocab(bv)))

    all_scores: list[list[float]] = []
    for query in queries_list:
        terms = query_terms(query)
        if not terms:
            all_scores.append([0.0] * len(docs))
            continue
        specific = [
            t for t in terms
            if t not in _GENERIC and not t.replace(".", "").rstrip("%").isdigit()
            and not difflib.get_close_matches(t, _GENERIC, n=1, cutoff=0.85)
        ]
        n_terms = len(terms)
        n_spec = len(specific)
        out = []
        for hv, h_idx, bv, b_idx in prepared:
            hits = {t: _term_match(t, bv, b_idx) for t in terms}
            body = sum(hits.values()) / n_terms
            head = sum(_term_match(t, hv, h_idx) for t in terms) / n_terms
            score = 0.75 * body + 0.25 * head
            if n_spec:
                spec_cov = sum(hits[t] for t in specific) / n_spec
                score *= spec_cov ** 0.7
            out.append(round(min(1.0, score), 4))
        all_scores.append(out)
    return all_scores


def local_rerank(query: str, docs: list[tuple[str, str]]) -> list[float]:
    """docs: (heading/title, content). Coverage-based relevance in [0, 1].

    Distinctive (non-generic) query terms that the passage lacks are penalised
    multiplicatively, so "<unknown product> account fee" does not pass the gate.
    """
    return local_rerank_many([query], docs)[0]


def _blocks(content: str) -> list[str]:
    """Split parent content into paragraphs while keeping each Markdown table atomic."""
    blocks, cur, in_table = [], [], False
    for line in content.splitlines():
        is_row = line.strip().startswith("|")
        if is_row != in_table and cur:
            blocks.append("\n".join(cur).strip())
            cur = []
        in_table = is_row
        if not line.strip() and not in_table:
            if cur:
                blocks.append("\n".join(cur).strip())
                cur = []
            continue
        cur.append(line)
    if cur:
        blocks.append("\n".join(cur).strip())
    # Bind captions directly before a table and footnotes directly after a table to that table.
    merged: list[str] = []
    for b in blocks:
        if (
            merged
            and b.lstrip().startswith("|")
            and re.match(r"^\*\*[^*\n]{3,120}\*\*$", merged[-1].strip())
        ):
            merged[-1] = merged[-1] + "\n\n" + b
        elif (
            merged
            and ("\n|" in merged[-1] or merged[-1].lstrip().startswith("|"))
            and re.match(r"^\s*(\*|†|#|note\b|t&c|conditions apply|offer valid)", b, re.I)
        ):
            merged[-1] = merged[-1] + "\n\n" + b
        else:
            merged.append(b)
    return [b for b in merged if b]


def _has_table(block: str) -> bool:
    return block.lstrip().startswith("|") or "\n|" in block


def _trim_table(block: str, terms: list[str], max_rows: int = 12) -> str:
    lines = block.splitlines()
    pre = []
    for i, l in enumerate(lines):
        if l.strip().startswith("|"):
            pre = lines[:i]
            rest = lines[i:]
            break
    else:
        return block
    rows = [l for l in rest if l.strip().startswith("|")]
    tail = [l for l in rest if not l.strip().startswith("|")]
    if len(rows) <= max_rows + 2:
        return block
    header, sep, body = rows[0], rows[1], rows[2:]
    scored = sorted(body, key=lambda r: -_term_hits(terms, r))
    keep = set(scored[:max_rows])
    body = [r for r in body if r in keep]
    return "\n".join([*pre, header, sep, *body, *tail])


_HI_INTRO = {"hi-Deva": "AU Bank के आधिकारिक पेज के अनुसार:\n\n",
             "hi-Latn": "AU Bank ke official page ke anusaar:\n\n"}
_LEGACY_RE = re.compile(r"discontinued|no longer (offered|available)|existing customers only|closed for new", re.I)


def _is_substantive(block: str) -> bool:
    return bool(
        block.lstrip().startswith(("|", "- ", "* "))
        or re.search(r"\d|₹|%|nil\b|free\b", block, re.I)
        or ":" in block
    )


def _is_tagline(block: str) -> bool:
    s = block.strip()
    return (
        len(s) < 160
        and not s.startswith(("|", "- ", "* ", "#"))
        and not re.search(r"\d|₹|%", s)
        and ":" not in s
        and not _LEGACY_RE.search(s)
    )


def _block_score(block: str, terms: list[str]) -> float:
    score = _term_hits(terms, block)
    if _has_table(block):
        score += 0.2
    elif _is_substantive(block):
        score += 0.1
    if _is_tagline(block):
        score -= 0.18
    return score


def _select_extractive_sources(
    sources: list[Source], query: str, route: str, sub_queries: list[str] | None
) -> list[tuple[Source, list[str]]]:
    terms = query_terms(query)
    if not sources:
        return []
    if route == "MULTI_HOP_COMPARE":
        targets: list[tuple[Source, list[str]]] = []
        seen: set[str] = set()
        docs = [(f"{s.title} {s.heading_path}", s.content) for s in sources]
        sqs = sub_queries or [query]
        batched = local_rerank_many([query, *sqs], docs)
        full_scores, per_sq_scores = batched[0], batched[1:]
        for sq, sq_scores in zip(sqs, per_sq_scores):
            st = query_terms(sq)
            best_idx = max(
                range(len(sources)),
                key=lambda i: 0.6 * sq_scores[i]
                + 0.4 * full_scores[i]
                + 0.3 * sources[i].score
                + (0.08 if _is_substantive(sources[i].content) else 0.0)
                - (0.25 if urlsplit(sources[i].url).path in ("", "/") else 0.0),
            )
            best = sources[best_idx]
            if best.chunk_id not in seen:
                seen.add(best.chunk_id)
                targets.append((best, st or terms))
        if len(targets) < 2:
            for s in sources:
                if s.chunk_id not in seen:
                    seen.add(s.chunk_id)
                    targets.append((s, terms))
                if len(targets) >= 2:
                    break
        return targets or [(s, terms) for s in sources[:2]]

    # SINGLE_INFO: keep top source plus up to 2 close/substantive complementary sources.
    top_score = sources[0].score
    chosen: list[Source] = [sources[0]]
    need_substantive = _is_tagline(sources[0].content) or not _is_substantive(sources[0].content)
    is_home = urlsplit(sources[0].url).path in ("", "/")
    for s in sources[1:4]:
        if (
            s.score >= max(0.3, top_score * 0.55)
            or (need_substantive and _is_substantive(s.content))
            or (is_home and urlsplit(s.url).path not in ("", "/"))
        ):
            chosen.append(s)
            if _is_substantive(s.content):
                need_substantive = False
        if len(chosen) >= 3:
            break
    return [(s, terms) for s in chosen]


def extractive_answer(sources: list[Source], query: str, language: str, route: str,
                      sub_queries: list[str] | None = None) -> str:
    terms = query_terms(query)
    parts: list[str] = [_HI_INTRO.get(language, "")]
    targets = _select_extractive_sources(sources, query, route, sub_queries)
    for src, b_terms in targets:
        blocks = _blocks(src.content)
        active_terms = list(dict.fromkeys([*terms, *b_terms]))
        rel = {id(b): _block_score(b, active_terms) for b in blocks}
        ranked = sorted(blocks, key=lambda b: -rel[id(b)])
        cap = 2 if len(targets) > 1 else 3
        chosen = [b for b in ranked[:cap] if _term_hits(active_terms, b) > 0 or _is_substantive(b)]
        if not chosen:
            chosen = ranked[:1]
        if src.product_status == "legacy" or any(_LEGACY_RE.search(b) for b in blocks):
            notice = next((b for b in blocks if _LEGACY_RE.search(b)), None)
            if notice and notice not in chosen:
                chosen.insert(0, notice)
        chosen.sort(key=blocks.index)
        if len(targets) > 1:
            parts.append(f"**{src.title}**\n\n")
        for b in chosen:
            b = _trim_table(b, active_terms) if _has_table(b) else b
            parts.append(f"{b} [{src.alias}]\n\n")
    return "".join(parts).strip()


class LocalProvider:
    name = "local"

    def model_id(self, tier: str) -> str:
        return f"local-extractive-{tier}"

    async def route(self, query, history, language_pref):
        return rule_route(query, history, language_pref)

    async def stream(self, tier, system_prompt, sources, query, language, route, sub_queries=None):
        text = extractive_answer(sources, query, language, route, sub_queries)
        if not text:
            return
        buf: list[str] = []
        size = 0
        for piece in re.findall(r"\S+\s*|\s+", text):
            buf.append(piece)
            size += len(piece)
            if size >= 240:
                yield "".join(buf)
                buf.clear()
                size = 0
        if buf:
            yield "".join(buf)


# ---------------------------------------------------------------- Bedrock
# Indicative USD per 1M tokens (input, output, cache_read) for $100 hackathon budget tracking.
_BEDROCK_PRICING_PER_1M: list[tuple[str, tuple[float, float, float]]] = [
    ("nova-micro", (0.035, 0.14, 0.00875)),
    ("nova-lite", (0.06, 0.24, 0.015)),
    ("nova-pro", (0.80, 3.20, 0.20)),
    ("claude-haiku", (0.80, 4.00, 0.08)),
    ("claude-3-5-haiku", (0.80, 4.00, 0.08)),
    ("claude-3-haiku", (0.25, 1.25, 0.03)),
    ("claude-sonnet", (3.00, 15.00, 0.30)),
    ("claude-3-5-sonnet", (3.00, 15.00, 0.30)),
    ("claude-3-7-sonnet", (3.00, 15.00, 0.30)),
]


def estimate_bedrock_cost_usd(
    model_id: str, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0
) -> float | None:
    low = (model_id or "").lower()
    for needle, (p_in, p_out, p_cache) in _BEDROCK_PRICING_PER_1M:
        if needle in low:
            cost = (
                input_tokens * p_in
                + output_tokens * p_out
                + cache_read_tokens * p_cache
            ) / 1_000_000.0
            return round(cost, 6)
    return None


def _log_bedrock_usage(operation: str, model_id: str, usage: dict | None, latency_ms: int | None = None) -> None:
    u = usage or {}
    in_tok = int(u.get("inputTokens", 0) or 0)
    out_tok = int(u.get("outputTokens", 0) or 0)
    cache_read = int(u.get("cacheReadInputTokens", 0) or 0)
    cache_write = int(u.get("cacheWriteInputTokens", 0) or 0)
    total_tok = int(u.get("totalTokens", in_tok + out_tok) or 0)
    fields = {
        "operation": operation,
        "modelId": model_id,
        "inputTokens": in_tok,
        "outputTokens": out_tok,
        "cacheReadInputTokens": cache_read,
        "cacheWriteInputTokens": cache_write,
        "totalTokens": total_tok,
        "estimatedCostUsd": estimate_bedrock_cost_usd(model_id, in_tok, out_tok, cache_read),
    }
    if latency_ms is not None:
        fields["latencyMs"] = latency_ms
    log.info("bedrock_usage", extra={"extra_fields": fields})


class BedrockProvider:
    name = "bedrock"

    def __init__(self, settings):
        from botocore.config import Config

        self.s = settings
        cfg = Config(retries={"max_attempts": 2, "mode": "adaptive"}, read_timeout=30)
        self.client = boto3_session(settings).client(
            "bedrock-runtime", region_name=settings.aws_region, config=cfg
        )

    def model_id(self, tier: str) -> str:
        return {"router": self.s.bedrock_router_model, "fast": self.s.bedrock_fast_model}.get(
            tier, self.s.bedrock_reasoning_model
        )

    async def route(self, query, history, language_pref):
        model = self.s.bedrock_router_model
        max_tokens = min(400, max(64, int(self.s.bedrock_max_output_tokens)))
        t0 = time.perf_counter()

        def call():
            return self.client.converse(
                modelId=model,
                system=[{"text": ROUTER_SYSTEM_PROMPT}],
                messages=[{"role": "user", "content": [{"text": _router_messages(query, history)}]}],
                inferenceConfig={"maxTokens": max_tokens, "temperature": 0},
            )

        try:
            resp = await asyncio.to_thread(call)
        except Exception as e:
            raise ProviderError(str(e)) from e
        _log_bedrock_usage("route", model, resp.get("usage"), int((time.perf_counter() - t0) * 1000))
        raw = resp["output"]["message"]["content"][0]["text"]
        return parse_router_json(raw, query, history, language_pref)

    async def stream(self, tier, system_prompt, sources, query, language, route, sub_queries=None):
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()
        done = object()
        cancel = threading.Event()
        stream_ref: dict = {"stream": None}
        model = self.model_id(tier)
        max_tokens = max(64, int(self.s.bedrock_max_output_tokens))

        def worker():
            t0 = time.perf_counter()
            usage_logged = False
            try:
                if cancel.is_set():
                    return
                resp = self.client.converse_stream(
                    modelId=model,
                    # cachePoint enables prompt caching of the static system instructions
                    system=[{"text": system_prompt}, {"cachePoint": {"type": "default"}}],
                    messages=[{"role": "user", "content": [{"text": _user_message(sources, query, language)}]}],
                    inferenceConfig={"maxTokens": max_tokens, "temperature": 0},
                )
                stream_ref["stream"] = resp["stream"]
                for ev in resp["stream"]:
                    if cancel.is_set():
                        break
                    meta_usage = ev.get("metadata", {}).get("usage")
                    if meta_usage is not None:
                        _log_bedrock_usage(
                            "generate_stream", model, meta_usage, int((time.perf_counter() - t0) * 1000)
                        )
                        usage_logged = True
                    delta = ev.get("contentBlockDelta", {}).get("delta", {}).get("text")
                    if delta:
                        loop.call_soon_threadsafe(q.put_nowait, delta)
            except Exception as e:  # noqa: BLE001
                if not cancel.is_set():
                    loop.call_soon_threadsafe(q.put_nowait, ProviderError(str(e)))
            finally:
                if not usage_logged and stream_ref["stream"] is not None:
                    _log_bedrock_usage("generate_stream", model, None, int((time.perf_counter() - t0) * 1000))
                st = stream_ref["stream"]
                if cancel.is_set() and st is not None and hasattr(st, "close"):
                    try:
                        st.close()
                    except Exception:
                        pass
                loop.call_soon_threadsafe(q.put_nowait, done)

        fut = loop.run_in_executor(None, worker)
        try:
            while True:
                item = await q.get()
                if item is done:
                    return
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            cancel.set()
            fut.cancel()


# ---------------------------------------------------------------- OpenAI
class OpenAIProvider:
    name = "openai"

    def __init__(self, settings):
        from openai import AsyncOpenAI

        from au_common.secrets import resolve_openai_api_key

        self.s = settings
        api_key = resolve_openai_api_key(
            secret_name=getattr(settings, "openai_secret_name", ""),
            region=getattr(settings, "aws_region", "ap-south-1"),
        )
        kwargs = {"timeout": 30, "max_retries": 1}
        if api_key:
            kwargs["api_key"] = api_key
        self.client = AsyncOpenAI(**kwargs)

    def model_id(self, tier: str) -> str:
        return {"router": self.s.openai_router_model, "fast": self.s.openai_fast_model}.get(
            tier, self.s.openai_reasoning_model
        )

    def _reasoning_kwargs(self, model: str) -> dict:
        effort = (getattr(self.s, "openai_reasoning_effort", "") or "").strip().lower()
        if effort and ("gpt-5." in model or model.startswith("o3") or model.startswith("o4")):
            return {"reasoning_effort": effort}
        return {}

    async def route(self, query, history, language_pref):
        model = self.s.openai_router_model
        try:
            resp = await self.client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": ROUTER_SYSTEM_PROMPT},
                    {"role": "user", "content": _router_messages(query, history)},
                ],
                response_format={"type": "json_object"},
                max_completion_tokens=200,
                **self._reasoning_kwargs(model),
            )
        except Exception as e:
            raise ProviderError(str(e)) from e
        return parse_router_json(resp.choices[0].message.content or "", query, history, language_pref)

    async def stream(self, tier, system_prompt, sources, query, language, route, sub_queries=None):
        model = self.model_id(tier)
        max_toks = int(getattr(self.s, "openai_max_output_tokens", 650) or 650)
        try:
            resp = await self.client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": _user_message(sources, query, language)},
                ],
                stream=True,
                max_completion_tokens=max_toks,
                **self._reasoning_kwargs(model),
            )
            async for chunk in resp:
                if chunk.choices and chunk.choices[0].delta.content:
                    yield chunk.choices[0].delta.content
        except Exception as e:
            raise ProviderError(str(e)) from e


def _make(name: str, settings) -> Provider:
    if name == "bedrock":
        return BedrockProvider(settings)
    if name == "openai":
        return OpenAIProvider(settings)
    return LocalProvider()


class LLMGateway:
    def __init__(self, settings):
        self.s = settings
        if getattr(settings, "aws_profile", ""):
            os.environ.setdefault("AWS_PROFILE", settings.aws_profile)
        self.primary = _make(settings.llm_provider, settings)
        self.fallback = (
            _make(settings.llm_fallback_provider, settings)
            if settings.llm_fallback_provider != settings.llm_provider
            else None
        )
        self.breaker = CircuitBreaker()
        self.embedder = get_embedder(
            getattr(settings, "embed_provider", None),
            region=getattr(settings, "aws_region", None),
        )
        self._rerank_client = None
        self.last_model_id = self.primary.model_id("fast")

    def _providers(self) -> list[Provider]:
        if self.breaker.open and self.fallback is not None:
            return [self.fallback]
        return [p for p in (self.primary, self.fallback) if p is not None]

    async def route_and_rewrite(self, query: str, history: list[dict], language_pref: str) -> RouterOutput:
        if getattr(self.s, "fast_rule_router", False):
            fast = rule_route(query, history, language_pref)
            # Only spend an LLM router RTT when rule_route thinks the query is OUT_OF_SCOPE
            # (double-check unusual banking phrasings); confident banking/compare/escalation
            # hits proceed immediately with 0 ms router latency.
            if fast.route != "OUT_OF_SCOPE":
                return fast
        for p in self._providers():
            try:
                out = await asyncio.wait_for(p.route(query, history, language_pref), self.s.timeout_router_s)
                if p is self.primary:
                    self.breaker.success()
                return out
            except Exception as e:  # timeout / throttling / 5xx
                log.warning("router provider %s failed: %s", p.name, type(e).__name__)
                if p is self.primary:
                    self.breaker.failure()
        return rule_route(query, history, language_pref)

    async def generate_stream(self, tier: str, system_prompt: str, sources: list[Source], query: str,
                              language: str, route: str, sub_queries: list[str] | None = None,
                              meta_out: dict | None = None
                              ) -> AsyncIterator[str]:
        providers = self._providers()
        for i, p in enumerate(providers):
            gen = p.stream(tier, system_prompt, sources, query, language, route, sub_queries)
            try:
                first = await asyncio.wait_for(gen.__anext__(), self.s.timeout_llm_ttft_s)
            except StopAsyncIteration:
                await gen.aclose()
                return
            except Exception as e:
                await gen.aclose()
                log.warning("generation provider %s failed before first token: %s", p.name, type(e).__name__)
                if p is self.primary:
                    self.breaker.failure()
                if i == len(providers) - 1:
                    raise ProviderError("all providers failed") from e
                continue
            if p is self.primary:
                self.breaker.success()
            mid = p.model_id(tier)
            self.last_model_id = mid
            if meta_out is not None:
                meta_out["model_id"] = mid
            try:
                yield first
                async for piece in gen:
                    yield piece
            except Exception as e:
                log.warning("generation provider %s failed mid-stream: %s", p.name, type(e).__name__)
                if p is self.primary:
                    self.breaker.failure()
                if isinstance(e, ProviderError):
                    raise
                raise ProviderError(str(e)) from e
            finally:
                await gen.aclose()
            return

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return await self.embedder.embed(texts)

    async def rerank(self, query: str, docs: list[tuple[str, str]]) -> list[float]:
        provider = self.s.rerank_provider
        if provider == "local" or not docs:
            return local_rerank(query, docs)
        try:
            if provider == "bge":
                return await asyncio.wait_for(self._rerank_bge(query, docs), self.s.timeout_rerank_s)
            return await asyncio.wait_for(self._rerank_bedrock(query, docs), self.s.timeout_rerank_s)
        except Exception as e:
            log.warning("reranker %s failed (%s); using local reranker", provider, type(e).__name__)
            return local_rerank(query, docs)

    async def rerank_many(self, queries_list: list[str], docs: list[tuple[str, str]]) -> list[list[float]]:
        if not queries_list:
            return []
        if self.s.rerank_provider == "local" or not docs:
            return local_rerank_many(queries_list, docs)
        return list(await asyncio.gather(*(self.rerank(q, docs) for q in queries_list)))

    async def _rerank_bge(self, query, docs):
        import httpx

        async with httpx.AsyncClient(timeout=self.s.timeout_rerank_s) as c:
            r = await c.post(self.s.bge_reranker_url,
                             json={"query": query, "documents": [f"{h}\n{d}" for h, d in docs]})
            r.raise_for_status()
            return [float(x) for x in r.json()["scores"]]

    async def _rerank_bedrock(self, query, docs):
        if self._rerank_client is None:
            self._rerank_client = boto3_session(self.s).client(
                "bedrock-agent-runtime", region_name=self.s.rerank_region
            )

        def call():
            return self._rerank_client.rerank(
                queries=[{"type": "TEXT", "textQuery": {"text": query}}],
                sources=[
                    {"type": "INLINE", "inlineDocumentSource": {"type": "TEXT", "textDocument": {"text": f"{h}\n{d}"[:4000]}}}
                    for h, d in docs
                ],
                rerankingConfiguration={
                    "type": "BEDROCK_RERANKING_MODEL",
                    "bedrockRerankingConfiguration": {
                        "numberOfResults": len(docs),
                        "modelConfiguration": {"modelArn": self.s.bedrock_rerank_model_arn},
                    },
                },
            )

        resp = await asyncio.to_thread(call)
        scores = [0.0] * len(docs)
        for r in resp["results"]:
            scores[r["index"]] = float(r["relevanceScore"])
        return scores


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
