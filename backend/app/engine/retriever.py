"""Hybrid retrieval (dense + FTS + trigram) → RRF → parent mapping → rerank → confidence gate."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import defaultdict
from urllib.parse import urlsplit

from app.db import queries
from app.db.models import RetrievalResult
from app.engine.llm_gateway import Source

log = logging.getLogger("au_guide.retriever")

RRF_K = 60
LIST_K = 30
MAX_PARENTS = 35
MAX_CONTEXT_SOURCES = 6


def rrf_fuse(ranked_lists: list[list[tuple[str, str]]], k: int = RRF_K) -> list[tuple[str, float]]:
    """Fuse (child_id, parent_id) rankings; aggregate child scores onto parents."""
    child_score: dict[str, float] = defaultdict(float)
    child_parent: dict[str, str] = {}
    for lst in ranked_lists:
        for rank, (cid, pid) in enumerate(lst, start=1):
            child_score[cid] += 1.0 / (k + rank)
            child_parent[cid] = pid
    parent_score: dict[str, float] = defaultdict(float)
    parent_best: dict[str, float] = defaultdict(float)
    for cid, s in child_score.items():
        pid = child_parent[cid]
        parent_score[pid] += s
        parent_best[pid] = max(parent_best[pid], s)
    # Best child dominates; extra matching children add a damped bonus.
    fused = {p: parent_best[p] + 0.25 * (parent_score[p] - parent_best[p]) for p in parent_score}
    return sorted(fused.items(), key=lambda kv: -kv[1])


_NAME_NOISE = {
    "bank", "banking", "account", "accounts", "savings", "saving", "card", "cards", "credit", "debit",
    "loan", "loans", "deposit", "deposits", "discontinued", "legacy", "demo", "closed", "fixed",
    "online", "apply", "for", "the", "and",
}
_TITLE_SUFFIX_RE = re.compile(
    r"\s*(?:\|.*$|"
    r"[-–—_:]+\s*(?:au\s+(?:small\s+finance\s+|demo\s+)?bank|small\s+finance\s+bank)"
    r"(?:\s+(?:limited|ltd\.?))?\s*$)",
    re.I,
)
_BRAND_PHRASE_RE = re.compile(
    r"\b(?:au\s+(?:small\s+finance\s+|demo\s+)?bank|small\s+finance\s+bank)(?:\s+(?:limited|ltd\.?))?\b",
    re.I,
)
_SUBTITLE_SPLIT_RE = re.compile(r"\s*(?:[–—]|\s-\s|:\s)\s*")


def strip_title_suffix(title: str | None) -> str:
    """Remove parentheticals and AU Bank pipe/dash/underscore suffixes from a page title."""
    s = re.sub(r"\(.*?\)", " ", (title or "").lower())
    while True:
        nxt = _TITLE_SUFFIX_RE.sub("", s).strip()
        if nxt == s:
            break
        s = nxt
    s = _BRAND_PHRASE_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip(" -–—_:|")


def _title_product_tokens(name: str | None) -> list[str]:
    clean = strip_title_suffix(name)
    if not clean:
        return []
    primary = _SUBTITLE_SPLIT_RE.split(clean, maxsplit=1)[0].strip()
    return [t for t in re.findall(r"[a-z0-9]+", primary) if len(t) > 2 and t not in _NAME_NOISE and t != "au"]


def _is_product_title(title: str | None) -> bool:
    """True when the title names a specific product (has a distinctive token beyond category words)."""
    return bool(_title_product_tokens(title))


def names_legacy_product(query: str, title: str, product_line: str | None) -> bool:
    q = query.lower()
    for name in (title or "", product_line or ""):
        tokens = _title_product_tokens(name)
        if tokens and all(t in q for t in tokens[:2]):
            return True
    return False


class Retriever:
    def __init__(self, pool, gateway, settings):
        self.pool, self.gw, self.s = pool, gateway, settings

    async def _embed_dedup(
        self, texts: list[str], precomputed: dict[str, list[float]] | None = None
    ) -> list[list[float]]:
        cache: dict[str, list[float]] = {k.lower(): v for k, v in (precomputed or {}).items()}
        missing: list[str] = []
        missing_keys: set[str] = set()
        for t in texts:
            k = t.lower()
            if k not in cache and k not in missing_keys:
                missing.append(t)
                missing_keys.add(k)
        if missing:
            vecs = await self.gw.embed(missing)
            for t, v in zip(missing, vecs):
                cache[t.lower()] = v
        return [cache[t.lower()] for t in texts]

    async def _search_all(
        self,
        queries_text: list[str],
        version: int,
        precomputed_embs: dict[str, list[float]] | None = None,
    ) -> tuple[list[list[tuple[str, str]]], dict[str, float], dict[str, dict[str, float]]]:
        embs = await self._embed_dedup(queries_text, precomputed_embs)
        tasks = []
        dense_meta: dict[int, str] = {}
        fts_indices: set[int] = set()
        seen_trgm: set[str] = set()
        use_scored = getattr(self.s, "embed_provider", "local") != "local" and hasattr(
            queries, "dense_search_scored"
        )
        for text, emb in zip(queries_text, embs):
            dense_meta[len(tasks)] = text
            if use_scored:
                tasks.append(queries.dense_search_scored(self.pool, emb, version, LIST_K))
            else:
                tasks.append(queries.dense_search(self.pool, emb, version, LIST_K))
            fts_indices.add(len(tasks))
            tasks.append(queries.fts_search(self.pool, text, version, LIST_K))
            tq = queries._trgm_query(text).lower()
            if tq and tq not in seen_trgm:
                seen_trgm.add(tq)
                tasks.append(queries.trgm_search(self.pool, text, version, LIST_K))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        out: list[list[tuple[str, str]]] = []
        dense_sim: dict[str, float] = {}
        per_q_dense: dict[str, dict[str, float]] = defaultdict(dict)
        fts_hits = 0
        for idx, r in enumerate(results):
            if isinstance(r, Exception):
                log.warning("retrieval leg failed: %s", type(r).__name__)
                continue
            if idx in dense_meta and use_scored:
                qtxt = dense_meta[idx]
                pairs: list[tuple[str, str]] = []
                for item in r:
                    cid, pid, sim = item
                    pairs.append((cid, pid))
                    if sim > dense_sim.get(pid, 0.0):
                        dense_sim[pid] = sim
                    if sim > per_q_dense[qtxt].get(pid, 0.0):
                        per_q_dense[qtxt][pid] = sim
                out.append(pairs)
            else:
                out.append(r)
                if idx in fts_indices:
                    fts_hits += len(r)
        if fts_hits < 5 and queries_text:
            try:
                out.append(await queries.trgm_content_search(self.pool, queries_text[0], version, LIST_K))
            except Exception as e:
                log.warning("trgm content fallback failed: %s", type(e).__name__)
        return out, dense_sim, per_q_dense

    async def retrieve(self, standalone_en: str, raw_query: str, version: int,
                       sub_queries: list[str] | None = None,
                       confidence_threshold: float | None = None,
                       precomputed_embs: dict[str, list[float]] | None = None) -> RetrievalResult:
        t0 = time.perf_counter()
        # Deduplicate query forms case-insensitively so we don't pay redundant embed/SQL legs.
        texts: list[str] = []
        seen_t: set[str] = set()
        for q in [standalone_en, raw_query, *(sub_queries or [])]:
            if q and q.strip() and q.strip().lower() not in seen_t:
                seen_t.add(q.strip().lower())
                texts.append(q.strip())
        dense_sim: dict[str, float] = {}
        per_q_dense: dict[str, dict[str, float]] = {}
        try:
            lists, dense_sim, per_q_dense = await asyncio.wait_for(
                self._search_all(texts, version, precomputed_embs), self.s.timeout_retrieval_s
            )
        except asyncio.TimeoutError:
            log.warning("retrieval timed out")
            lists = []
        fused = rrf_fuse(lists)[:MAX_PARENTS]
        t1 = time.perf_counter()
        if not fused:
            return RetrievalResult(timings_ms={"retrieval": int((t1 - t0) * 1000)})

        rrf_map = dict(fused)
        max_rrf = fused[0][1] if fused and fused[0][1] > 0 else 1.0
        parents = await queries.fetch_parents(self.pool, [p for p, _ in fused], version)
        candidates = [parents[p] for p, _ in fused if p in parents]
        docs = [(f"{r['title'] or ''} {r['heading_path'] or ''}", r["content"]) for r in candidates]

        rerank_query = standalone_en
        per_sub_lex: list[list[float]] = []
        if sub_queries and len(sub_queries) > 1:
            # Multi-page: a parent is relevant if it answers any sub-query well.
            batched = await self.gw.rerank_many([rerank_query, *sub_queries], docs)
            scores, per_sub_lex = batched[0], batched[1:]
            scores = [max([s, *(ps[i] for ps in per_sub_lex)]) for i, s in enumerate(scores)]
        else:
            scores = await self.gw.rerank(rerank_query, docs)
        t2 = time.perf_counter()

        use_semantic_blend = (
            getattr(self.s, "embed_provider", "local") != "local"
            and getattr(self.s, "rerank_provider", "local") == "local"
            and bool(dense_sim)
        )

        def _adjust(base_score: float, row, q_text: str) -> float:
            sc = base_score
            named = names_legacy_product(q_text, row["title"], row["product_line"])
            is_root = urlsplit(row["canonical_url"]).path in ("", "/")
            if row["product_status"] == "legacy" and not named:
                sc *= self.s.legacy_penalty
            elif is_root:
                sc *= 0.6
            elif named and _is_product_title(row["title"]):
                sc = min(1.0, sc * 1.15)
            return sc

        ranked = []
        per_sub_ranked: list[list[tuple[float, dict]]] = [[] for _ in (sub_queries or [])]
        q_all = f"{raw_query} {standalone_en}"
        for i, (row, lex_score) in enumerate(zip(candidates, scores)):
            pid = str(row["chunk_id"])
            if use_semantic_blend:
                sem = max(0.0, min(1.0, (dense_sim.get(pid, 0.0) - 0.20) / 0.45))
                rrf_norm = rrf_map.get(pid, 0.0) / max_rrf
                base = 0.58 * sem + 0.27 * lex_score + 0.15 * rrf_norm
            else:
                base = lex_score
            score = _adjust(base, row, q_all)
            ranked.append((score, row))
            if sub_queries and len(sub_queries) > 1 and per_sub_lex:
                for si, sq in enumerate(sub_queries):
                    sq_lex = per_sub_lex[si][i]
                    if use_semantic_blend:
                        sq_sim = per_q_dense.get(sq.strip(), {}).get(pid, dense_sim.get(pid, 0.0) * 0.85)
                        sq_sem = max(0.0, min(1.0, (sq_sim - 0.20) / 0.45))
                        sq_base = 0.60 * sq_sem + 0.40 * sq_lex
                    else:
                        sq_base = sq_lex
                    per_sub_ranked[si].append((_adjust(sq_base, row, sq), row))
        ranked.sort(key=lambda x: -x[0])
        for lst in per_sub_ranked:
            lst.sort(key=lambda x: -x[0])

        selected = self._select(
            ranked, sub_queries, confidence_threshold, per_sub_ranked=per_sub_ranked if len(per_sub_ranked) > 1 else None
        )
        sources = [
            Source(
                alias=f"S{i}", chunk_id=str(row["chunk_id"]), url=row["canonical_url"],
                title=row["title"] or "", heading_path=row["heading_path"] or "",
                effective_date=row["effective_date"].isoformat() if row["effective_date"] else None,
                content=row["content"], score=round(score, 4), product_status=row["product_status"],
            )
            for i, (score, row) in enumerate(selected, start=1)
        ]
        return RetrievalResult(
            sources=sources,
            top_score=ranked[0][0] if ranked else 0.0,
            retrieved_parent_ids=[s.chunk_id for s in sources],
            timings_ms={"retrieval": int((t1 - t0) * 1000), "rerank": int((t2 - t1) * 1000)},
        )

    def _select(
        self,
        ranked,
        sub_queries,
        confidence_threshold: float | None = None,
        per_sub_ranked: list[list[tuple[float, dict]]] | None = None,
    ):
        """Top sources for the prompt; drop near-irrelevant tails and cap duplicates per URL."""
        if not ranked:
            return []
        top = ranked[0][0]
        thresh = self.s.confidence_threshold if confidence_threshold is None else confidence_threshold
        floor = max(thresh or 0.0, top * 0.5) if top > 0 else 0
        max_per_url = 3 if getattr(self.s, "embed_provider", "local") != "local" else 2
        per_url: dict[str, int] = defaultdict(int)
        seen_ids: set[str] = set()
        out: list[tuple[float, dict]] = []
        limit = MAX_CONTEXT_SOURCES + (3 if sub_queries and len(sub_queries) > 1 else 0)

        # For multi-hop comparisons, guarantee top evidence from each sub-query first.
        if per_sub_ranked:
            for sub_list in per_sub_ranked:
                for score, row in sub_list:
                    cid = str(row.get("chunk_id", id(row)))
                    if cid in seen_ids or score < (thresh or 0.0):
                        continue
                    if per_url[row["canonical_url"]] >= max_per_url:
                        continue
                    seen_ids.add(cid)
                    per_url[row["canonical_url"]] += 1
                    out.append((score, row))
                    break

        for score, row in ranked:
            cid = str(row.get("chunk_id", id(row)))
            if cid in seen_ids:
                continue
            if score < floor and out:
                continue
            if per_url[row["canonical_url"]] >= max_per_url:
                continue
            seen_ids.add(cid)
            per_url[row["canonical_url"]] += 1
            out.append((score, row))
            if len(out) >= limit:
                break
        return out
