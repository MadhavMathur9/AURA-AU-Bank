"""Per-turn orchestration. Yields (event_name, payload) tuples for SSE."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import uuid
from dataclasses import dataclass
from typing import AsyncIterator

from app.config import KillSwitch, Settings
from app.db import queries
from app.db.models import QueryRequest
from app.engine import generator as gen
from app.engine.llm_gateway import LLMGateway, ProviderError
from app.engine.retriever import Retriever
from app.engine.router import detect_language, rule_route
from app.engine.verifier import CitationVerifier
from app.security.guardrails import Guardrails
from app.security.pii_scrubber import scrub, strip_redactions

log = logging.getLogger("au_guide.pipeline")

Event = tuple[str, dict]


@dataclass
class AppContext:
    settings: Settings
    pool_ro: object
    pool_rw: object | None
    cache: object
    gateway: LLMGateway
    retriever: Retriever
    guardrails: Guardrails
    kill_switch: KillSwitch
    _threshold: float = 0.35
    _threshold_at: float = 0.0

    async def confidence_threshold(self) -> float:
        if self.settings.confidence_threshold is not None:
            return self.settings.confidence_threshold
        if time.monotonic() - self._threshold_at > 60:
            try:
                cfg = await queries.widget_config(self.pool_ro)
                if cfg:
                    self._threshold = float(cfg["confidence_threshold"])
            except Exception:
                log.exception("could not load confidence threshold")
            self._threshold_at = time.monotonic()
        return self._threshold

    def invalidate_threshold(self) -> None:
        self._threshold_at = 0.0


def session_hash(settings: Settings, session_id: str) -> str:
    return hashlib.sha256(f"{settings.session_hash_salt}:{session_id}".encode()).hexdigest()


def _chunks(text: str, target_chars: int = 160) -> list[str]:
    if not text:
        return [text]
    if len(text) <= target_chars:
        return [text]
    out: list[str] = []
    buf: list[str] = []
    size = 0
    for tok in re.findall(r"\S+\s*|\s+", text):
        buf.append(tok)
        size += len(tok)
        if size >= target_chars:
            out.append("".join(buf))
            buf.clear()
            size = 0
    if buf:
        out.append("".join(buf))
    return out or [text]


async def run_turn(req: QueryRequest, ctx: AppContext) -> AsyncIterator[Event]:
    s = ctx.settings
    t0 = time.perf_counter()
    turn_id = str(uuid.uuid4())
    shash = session_hash(s, req.session_id)

    scrubbed = scrub(req.query[: s.max_query_chars])
    redacted = scrubbed.text
    ai_enabled = await ctx.kill_switch.is_enabled()

    history = await ctx.cache.get_history(shash)
    client_history_supplied = False
    if not history and req.history:
        client_history_supplied = True
        # Untrusted fresh sessions may only supply user-role turns (prevent assistant turn spoofing).
        history = [
            {"role": "user", "content": scrub(h.content).text}
            for h in req.history[-s.history_turns * 2 :]
            if h.role == "user"
        ]

    audit = {
        "turn_id": turn_id, "session_hash": shash, "redacted_query": redacted,
        "detected_language": "en", "route": "SINGLE_INFO", "index_version": None,
        "retrieved_chunk_ids": [], "cited_urls": [], "prompt_version": s.prompt_version,
        "model_id": "none", "guardrail_action": "NONE", "grounding_score": None, "cache_hit": False,
    }
    answer_parts: list[str] = []

    async def finish(refusal: bool, grounded: bool, faq_payload: dict | None = None) -> AsyncIterator[Event]:
        latency = int((time.perf_counter() - t0) * 1000)
        final = "".join(answer_parts)
        audit.update(latency_ms=latency, response_hash=hashlib.sha256(final.encode()).hexdigest())

        async def _write_audit() -> None:
            try:
                await queries.insert_audit(ctx.pool_ro, **audit)
            except Exception:
                log.exception("audit insert failed", extra={"extra_fields": {"turn_id": turn_id}})

        async def _write_history() -> None:
            try:
                await ctx.cache.append_history(
                    shash,
                    [{"role": "user", "content": redacted},
                     {"role": "assistant", "content": re.sub(r"\[\d+\]", "", final)[:600]}],
                    s.history_turns, s.session_ttl_s,
                )
            except Exception:
                log.exception("session memory write failed")

        tasks = [_write_audit(), _write_history()]
        if faq_payload is not None and q_emb is not None:
            async def _write_faq() -> None:
                try:
                    await ctx.cache.faq_store(version, lang, q_emb, faq_payload, s.faq_cache_ttl_s)
                except Exception:
                    log.exception("faq cache store failed")
            tasks.append(_write_faq())
        await asyncio.gather(*tasks)

        log.info("turn", extra={"extra_fields": {
            "turn_id": turn_id, "route": audit["route"], "lang": audit["detected_language"],
            "latency_ms": latency, "cache_hit": audit["cache_hit"], "guardrail": audit["guardrail_action"],
            "grounding": audit["grounding_score"], "model": audit["model_id"]}})
        yield "done", {"turn_id": turn_id, "latency_ms": latency, "refusal": refusal, "grounded": grounded}

    def meta(route: str, lang: str, cache_hit: bool = False) -> Event:
        return "meta", {"turn_id": turn_id, "route": route, "detected_language": lang,
                        "cache_hit": cache_hit, "pii_warning": scrubbed.warning(lang),
                        "ai_generation_enabled": ai_enabled}

    def emit_text(text: str) -> list[Event]:
        answer_parts.append(text)
        return [("token", {"text": t}) for t in _chunks(text)]

    # ---- Layer 3 input guardrail ----
    lang = req.language_pref if req.language_pref != "auto" else detect_language(redacted)
    decision = await ctx.guardrails.check_input(redacted, lang)
    if decision.action == "NONE" and client_history_supplied:
        for h in history:
            h_lang = req.language_pref if req.language_pref != "auto" else detect_language(h["content"])
            h_dec = await ctx.guardrails.check_input(h["content"], h_lang)
            if h_dec.action != "NONE":
                decision = h_dec
                break
    if decision.action != "NONE":
        audit.update(route="GUARDRAIL_BLOCKED", guardrail_action=decision.action, detected_language=lang)
        yield meta("GUARDRAIL_BLOCKED", lang)
        for ev in emit_text(decision.message or ""):
            yield ev
        async for ev in finish(refusal=True, grounded=True):
            yield ev
        return

    # ---- Route ----
    search_text = strip_redactions(redacted)
    if not ai_enabled:
        router_out = rule_route(search_text, history, req.language_pref)
    else:
        router_out = await ctx.gateway.route_and_rewrite(search_text, history, req.language_pref)
    lang, route = router_out.detected_language, router_out.route
    audit.update(detected_language=lang, route=route)
    if router_out.source == "llm":
        audit["model_id"] = ctx.gateway.primary.model_id("router")

    if route == "SECURE_ESCALATION":
        yield meta(route, lang)
        for ev in emit_text(gen.text("secure", lang) + "\n\n" + gen.support_markdown(s.support_links)):
            yield ev
        yield "chips", gen.support_chips(s.support_links)
        async for ev in finish(refusal=True, grounded=True):
            yield ev
        return

    if route == "OUT_OF_SCOPE":
        yield meta(route, lang)
        for ev in emit_text(gen.text("oos", lang)):
            yield ev
        async for ev in finish(refusal=True, grounded=True):
            yield ev
        return

    version = await queries.active_index_version(ctx.pool_ro)
    audit["index_version"] = version
    if version is None:
        yield meta(route, lang)
        yield "error", {"code": "INDEX_UNAVAILABLE", "message": "Search index is not ready."}
        audit.update(guardrail_action="INDEX_UNAVAILABLE")
        async for ev in finish(refusal=True, grounded=False):
            pass
        return

    # ---- Kill-switch: verified static keyword search only ----
    if not ai_enabled:
        audit.update(route="KILL_SWITCH_SEARCH", model_id="none")
        yield meta("KILL_SWITCH_SEARCH", lang)
        rows = await queries.keyword_search(ctx.pool_ro, router_out.standalone_query_en, version)
        if not rows:
            for ev in emit_text(gen.text("refusal", lang) + "\n\n" + gen.support_markdown(s.support_links)):
                yield ev
            yield "chips", gen.support_chips(s.support_links)
            async for ev in finish(refusal=True, grounded=True):
                yield ev
            return
        md, sources = gen.keyword_results_markdown(rows, lang)
        verifier = CitationVerifier(sources)
        text, cits = verifier.process_all(md)
        audit.update(retrieved_chunk_ids=[x.chunk_id for x in sources], cited_urls=verifier.cited_urls)
        for ev in emit_text(text):
            yield ev
        for c in cits:
            yield "citation", c
        yield "chips", gen.support_chips(s.support_links)
        async for ev in finish(refusal=False, grounded=True):
            yield ev
        return

    # ---- Semantic FAQ cache ----
    # Only cache English turns where the cache key (standalone_query_en) equals the prompt sent to generation.
    cacheable = route == "SINGLE_INFO" and not router_out.needs_suitability_chips and lang == "en"
    q_emb = None
    if cacheable:
        try:
            q_emb = (await ctx.gateway.embed([router_out.standalone_query_en.lower()]))[0]
            hit = await ctx.cache.faq_lookup(version, lang, q_emb, s.faq_cache_similarity)
        except Exception:
            log.exception("faq cache lookup failed")
            hit = None
        if hit:
            audit.update(cache_hit=True, model_id=hit.get("model_id", "cache"),
                         retrieved_chunk_ids=hit.get("chunk_ids", []),
                         cited_urls=[c["url"] for c in hit["citations"]],
                         grounding_score=hit.get("grounding_score"))
            yield meta(route, lang, cache_hit=True)
            for ev in emit_text(hit["text"]):
                yield ev
            for c in hit["citations"]:
                yield "citation", c
            async for ev in finish(refusal=False, grounded=True):
                yield ev
            return

    # ---- Retrieve + rerank + confidence gate ----
    yield meta(route, lang)
    threshold = await ctx.confidence_threshold()
    pre_embs = {router_out.standalone_query_en.lower(): q_emb} if q_emb is not None else None
    result = await ctx.retriever.retrieve(
        router_out.standalone_query_en, search_text, version,
        router_out.sub_queries_en if route == "MULTI_HOP_COMPARE" else None,
        confidence_threshold=threshold,
        precomputed_embs=pre_embs,
    )
    audit["retrieved_chunk_ids"] = result.retrieved_parent_ids
    if not result.sources or result.top_score < threshold:
        audit.update(route="LOW_CONFIDENCE", guardrail_action="CONFIDENCE_GATE",
                     grounding_score=result.top_score)
        try:
            await queries.insert_content_gap(ctx.pool_ro, redacted, router_out.route,
                                             result.top_score, "low_confidence_refusal")
        except Exception:
            log.exception("content gap insert failed")
        for ev in emit_text(gen.text("refusal", lang) + "\n\n" + gen.support_markdown(s.support_links)):
            yield ev
        yield "chips", gen.support_chips(s.support_links)
        async for ev in finish(refusal=True, grounded=True):
            yield ev
        return

    # ---- Grounded generation + deterministic verification ----
    tier = gen.tier_for(route, result.sources)
    verifier = CitationVerifier(result.sources)
    buffered: list[str] = []
    streamed_citations: list[dict] = []
    stream_meta: dict[str, str] = {}
    try:
        async for piece in ctx.gateway.generate_stream(
            tier, gen.system_prompt(route), result.sources, router_out.standalone_query_en
            if lang == "en" else f"{redacted}\n(English: {router_out.standalone_query_en})",
            lang, route, router_out.sub_queries_en, meta_out=stream_meta,
        ):
            text, cits = verifier.feed(piece)
            if s.grounding_mode == "stream":
                for ev in emit_text(text):
                    yield ev
                for c in cits:
                    yield "citation", c
            else:
                buffered.append(text)
                streamed_citations += cits
        text, cits = verifier.flush()
    except ProviderError:
        audit.update(guardrail_action="PROVIDER_ERROR",
                     model_id=stream_meta.get("model_id", ctx.gateway.last_model_id))
        yield "error", {"code": "GENERATION_UNAVAILABLE",
                        "message": "The assistant is temporarily unavailable. Please try again."}
        async for _ in finish(refusal=True, grounded=False):
            pass
        return
    audit["model_id"] = stream_meta.get("model_id", ctx.gateway.last_model_id)
    if s.grounding_mode == "stream":
        for ev in emit_text(text):
            yield ev
        for c in cits:
            yield "citation", c
        full = "".join(answer_parts)
    else:
        buffered.append(text)
        streamed_citations += cits
        full = "".join(buffered)

    sources_text = [x.grounding_text() for x in (verifier.cited_sources or result.sources)]
    score, g_action = await ctx.guardrails.check_output(router_out.standalone_query_en, full, sources_text)
    if not verifier.citations:
        g_action = "NO_CITATIONS"
    grounded = g_action == "NONE"
    audit.update(grounding_score=round(score, 4), guardrail_action=g_action,
                 cited_urls=verifier.cited_urls)

    if not grounded:
        try:
            await queries.insert_content_gap(
                ctx.pool_ro, redacted, router_out.route, score, "grounding_failed"
            )
        except Exception:
            log.exception("content gap insert failed")

    if s.grounding_mode == "stream":
        if not grounded:
            for ev in emit_text("\n\n⚠️ " + gen.text("ungrounded", lang)):
                yield ev
    elif grounded:
        for ev in emit_text(full):
            yield ev
        for c in streamed_citations:
            yield "citation", c
    else:
        audit["cited_urls"] = []
        for ev in emit_text(gen.text("ungrounded", lang) + "\n\n" + gen.support_markdown(s.support_links)):
            yield ev
        yield "chips", gen.support_chips(s.support_links)

    if grounded and router_out.needs_suitability_chips:
        for ev in emit_text("\n\n" + gen.text("suitability_disclaimer", lang)):
            yield ev
        yield "chips", gen.suitability_chips(lang)

    faq_payload = None
    if grounded and cacheable and q_emb is not None and s.grounding_mode != "stream":
        faq_payload = {
            "text": "".join(answer_parts), "citations": verifier.citations,
            "chunk_ids": result.retrieved_parent_ids, "model_id": audit["model_id"],
            "grounding_score": audit["grounding_score"],
        }

    async for ev in finish(refusal=not grounded, grounded=grounded, faq_payload=faq_payload):
        yield ev
