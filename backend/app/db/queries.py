"""SQL access: hybrid retrieval, audit ledger, content gaps, admin queries."""
from __future__ import annotations

import json
import re
import time
import uuid

import asyncpg

from au_common.embeddings import to_pgvector

_active_cache: dict = {"v": None, "t": 0.0}

_TRGM_STOP = {
    "a", "an", "the", "of", "to", "in", "for", "and", "or", "is", "are", "was", "were",
    "on", "at", "by", "with", "from", "as", "this", "that", "it", "its", "your", "you",
    "i", "me", "my", "we", "our", "what", "which", "who", "when", "where", "why", "how",
    "do", "does", "did", "can", "could", "should", "would", "will", "if", "not", "about",
    "tell", "please", "give", "show", "there", "their", "than", "then", "also", "have",
    "has", "had", "much", "many", "any", "does", "offer", "offers", "offered", "available",
}


def _trgm_query(text: str, max_chars: int = 80) -> str:
    """Distill a natural-language query to concise keywords for fast pg_trgm word_similarity."""
    words = [w for w in re.findall(r"[\w./%-]+", text) if w.lower() not in _TRGM_STOP and len(w) > 1]
    out = " ".join(dict.fromkeys(words)) if words else text.strip()
    return out[:max_chars].strip() or text[:max_chars].strip()


async def init_conn(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    try:
        await conn.execute("SET pg_trgm.word_similarity_threshold = 0.45")
    except Exception:
        pass


async def create_pool(dsn: str, **kw) -> asyncpg.Pool:
    return await asyncpg.create_pool(dsn, init=init_conn, min_size=kw.pop("min_size", 1),
                                     max_size=kw.pop("max_size", 10), command_timeout=10, **kw)


async def active_index_version(pool: asyncpg.Pool, max_age_s: float = 5.0) -> int | None:
    if max_age_s > 0 and _active_cache["v"] is not None and time.monotonic() - _active_cache["t"] < max_age_s:
        return _active_cache["v"]
    v = await pool.fetchval("SELECT version_id FROM index_versions WHERE status='active'")
    _active_cache.update(v=v, t=time.monotonic())
    return v


def reset_active_cache() -> None:
    _active_cache.update(v=None, t=0.0)


# ---------------- retrieval ----------------
DENSE_SQL = """
SELECT chunk_id, COALESCE(parent_chunk_id, chunk_id) AS parent_id
FROM chunks
WHERE index_version = $2 AND NOT is_parent AND embedding IS NOT NULL
ORDER BY embedding <=> $1::vector
LIMIT $3
"""

DENSE_SCORED_SQL = """
SELECT chunk_id, COALESCE(parent_chunk_id, chunk_id) AS parent_id,
       GREATEST(0.0, 1.0 - (embedding <=> $1::vector)) AS sim
FROM chunks
WHERE index_version = $2 AND NOT is_parent AND embedding IS NOT NULL
ORDER BY embedding <=> $1::vector
LIMIT $3
"""

# OR-semantics tsquery built from the query's own lexemes.
FTS_SQL = """
WITH q AS (
  SELECT string_agg(quote_literal(lexeme), ' | ')::tsquery AS tsq
  FROM unnest(to_tsvector('english', $1))
)
SELECT c.chunk_id, COALESCE(c.parent_chunk_id, c.chunk_id) AS parent_id
FROM chunks c, q
WHERE q.tsq IS NOT NULL AND c.index_version = $2 AND NOT c.is_parent AND c.fts_vector @@ q.tsq
ORDER BY ts_rank(c.fts_vector, q.tsq, 32) DESC
LIMIT $3
"""

# Fast trigram match over document titles and distinct chunk headings (~15-30 ms vs >1,000 ms
# for full-body word_similarity scans across thousands of large chunks).
TRGM_SQL = """
WITH matched_docs AS (
  SELECT doc_id, word_similarity($1, COALESCE(title, '')) AS sim
  FROM documents
  WHERE index_version = $2 AND $1 <% COALESCE(title, '')
),
distinct_h AS MATERIALIZED (
  SELECT DISTINCT heading_path
  FROM chunks
  WHERE index_version = $2 AND NOT is_parent AND heading_path IS NOT NULL
),
matched_h AS (
  SELECT heading_path, word_similarity($1, heading_path) AS sim
  FROM distinct_h
  WHERE $1 <% heading_path
),
scored AS (
  SELECT c.chunk_id, COALESCE(c.parent_chunk_id, c.chunk_id) AS parent_id, md.sim * 1.1 AS sim
  FROM matched_docs md
  JOIN chunks c ON c.doc_id = md.doc_id
  WHERE c.index_version = $2 AND NOT c.is_parent
  UNION ALL
  SELECT c.chunk_id, COALESCE(c.parent_chunk_id, c.chunk_id) AS parent_id, mh.sim AS sim
  FROM matched_h mh
  JOIN chunks c ON c.heading_path = mh.heading_path
  WHERE c.index_version = $2 AND NOT c.is_parent
)
SELECT chunk_id, parent_id
FROM (
  SELECT chunk_id, parent_id, MAX(sim) AS sim
  FROM scored
  GROUP BY chunk_id, parent_id
) dedup
ORDER BY sim DESC
LIMIT $3
"""

# Full-content trigram fallback (used only when FTS yields very few hits, e.g. heavy body typos).
TRGM_CONTENT_SQL = """
SELECT chunk_id, COALESCE(parent_chunk_id, chunk_id) AS parent_id
FROM chunks
WHERE index_version = $2 AND NOT is_parent AND $1 <% content
ORDER BY word_similarity($1, content) DESC
LIMIT $3
"""

PARENTS_SQL = """
SELECT c.chunk_id, c.heading_path, c.content, d.canonical_url, d.title, d.product_line,
       d.product_status, d.effective_date
FROM chunks c JOIN documents d ON d.doc_id = c.doc_id
WHERE c.chunk_id = ANY($1::uuid[]) AND c.index_version = $2
"""


async def dense_search(pool, emb: list[float], version: int, k: int = 30) -> list[tuple[str, str]]:
    rows = await pool.fetch(DENSE_SQL, to_pgvector(emb), version, k)
    return [(str(r["chunk_id"]), str(r["parent_id"])) for r in rows]


async def dense_search_scored(
    pool, emb: list[float], version: int, k: int = 30
) -> list[tuple[str, str, float]]:
    rows = await pool.fetch(DENSE_SCORED_SQL, to_pgvector(emb), version, k)
    return [(str(r["chunk_id"]), str(r["parent_id"]), float(r["sim"])) for r in rows]


async def fts_search(pool, text: str, version: int, k: int = 30) -> list[tuple[str, str]]:
    rows = await pool.fetch(FTS_SQL, text, version, k)
    return [(str(r["chunk_id"]), str(r["parent_id"])) for r in rows]


async def trgm_search(pool, text: str, version: int, k: int = 30, threshold: float = 0.45):
    q = _trgm_query(text)
    if not q:
        return []
    if threshold == 0.45:
        rows = await pool.fetch(TRGM_SQL, q, version, k)
    else:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL pg_trgm.word_similarity_threshold = {float(threshold)}")
                rows = await conn.fetch(TRGM_SQL, q, version, k)
    return [(str(r["chunk_id"]), str(r["parent_id"])) for r in rows]


async def trgm_content_search(pool, text: str, version: int, k: int = 30, threshold: float = 0.45):
    q = _trgm_query(text)
    if not q:
        return []
    if threshold == 0.45:
        rows = await pool.fetch(TRGM_CONTENT_SQL, q, version, k)
    else:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL pg_trgm.word_similarity_threshold = {float(threshold)}")
                rows = await conn.fetch(TRGM_CONTENT_SQL, q, version, k)
    return [(str(r["chunk_id"]), str(r["parent_id"])) for r in rows]


async def fetch_parents(pool, parent_ids: list[str], version: int) -> dict[str, asyncpg.Record]:
    rows = await pool.fetch(PARENTS_SQL, [uuid.UUID(p) for p in parent_ids], version)
    return {str(r["chunk_id"]): r for r in rows}


# ---------------- audit & analytics (insert-only for au_query_ro) ----------------
async def insert_audit(pool, **f) -> None:
    await pool.execute(
        """INSERT INTO audit_turns (turn_id, session_hash, redacted_query, detected_language, route_taken,
             index_version, retrieved_chunk_ids, cited_urls, prompt_version, model_id, guardrail_action,
             grounding_score, cache_hit, latency_ms, response_hash)
           VALUES ($1,$2,$3,$4,$5,$6,$7::uuid[],$8,$9,$10,$11,$12,$13,$14,$15)""",
        uuid.UUID(f["turn_id"]), f["session_hash"], f["redacted_query"], f["detected_language"],
        f["route"], f["index_version"] or 0, [uuid.UUID(c) for c in f["retrieved_chunk_ids"]],
        f["cited_urls"], f["prompt_version"], f["model_id"][:80], f["guardrail_action"],
        f.get("grounding_score"), f.get("cache_hit", False), f["latency_ms"], f["response_hash"],
    )


async def insert_content_gap(pool, redacted_query: str, intent: str | None, top_score: float | None,
                             reason: str) -> None:
    await pool.execute(
        "INSERT INTO content_gaps (redacted_query, detected_intent, top_rerank_score, trigger_reason) "
        "VALUES ($1,$2,$3,$4)", redacted_query, intent, top_score, reason,
    )


async def insert_feedback(pool, turn_id: str, helpful: bool, reason: str | None) -> bool:
    from app.security.pii_scrubber import scrub

    row = await pool.fetchrow(
        "SELECT redacted_query, route_taken FROM audit_turns WHERE turn_id=$1", uuid.UUID(turn_id)
    )
    if row is None:
        return False
    clean_reason = scrub(reason, use_presidio=False).text if reason else reason
    await pool.execute(
        "INSERT INTO turn_feedback (turn_id, helpful, reason) VALUES ($1,$2,$3)",
        uuid.UUID(turn_id), helpful, clean_reason,
    )
    if not helpful:
        await insert_content_gap(pool, row["redacted_query"], row["route_taken"], None, "negative_feedback")
    return True


async def widget_config(pool) -> dict | None:
    row = await pool.fetchrow(
        "SELECT config_version, branding_json, starter_chips_json, confidence_threshold "
        "FROM widget_configs WHERE is_active ORDER BY config_version DESC LIMIT 1"
    )
    return dict(row) if row else None


# ---------------- admin (au_crawler_rw) ----------------
async def crawl_status(pool, limit: int = 20) -> dict:
    versions = await pool.fetch(
        "SELECT v.version_id, v.status, v.created_at, v.activated_at, v.notes, "
        "(SELECT count(*) FROM documents d WHERE d.index_version=v.version_id) AS documents, "
        "(SELECT count(*) FROM chunks c WHERE c.index_version=v.version_id) AS chunks "
        "FROM index_versions v ORDER BY version_id DESC LIMIT 20"
    )
    runs = await pool.fetch("SELECT * FROM crawl_runs ORDER BY started_at DESC LIMIT $1", limit)
    active = next((v["version_id"] for v in versions if v["status"] == "active"), None)
    return {"active_index_version": active, "versions": [dict(v) for v in versions],
            "runs": [dict(r) for r in runs]}


async def has_running_crawl(pool) -> bool:
    return bool(await pool.fetchval("SELECT 1 FROM crawl_runs WHERE status='running' LIMIT 1"))


async def rollback_index(pool, target: int | None) -> dict:
    async with pool.acquire() as conn:
        async with conn.transaction():
            current = await conn.fetchval(
                "SELECT version_id FROM index_versions WHERE status='active' FOR UPDATE"
            )
            if target is None:
                target = await conn.fetchval(
                    "SELECT version_id FROM index_versions WHERE status='archived' AND version_id < "
                    "COALESCE($1, 2147483647) ORDER BY version_id DESC LIMIT 1", current,
                )
            if target is None or target == current:
                raise ValueError("no eligible version to roll back to")
            status = await conn.fetchval("SELECT status FROM index_versions WHERE version_id=$1", target)
            if status not in ("archived", "rolled_back"):
                raise ValueError(f"version {target} is {status}; only archived versions can be activated")
            if current is not None:
                await conn.execute(
                    "UPDATE index_versions SET status='rolled_back' WHERE version_id=$1", current
                )
            await conn.execute(
                "UPDATE index_versions SET status='active', activated_at=NOW(), "
                "notes=COALESCE(notes,'') || ' [reactivated by rollback]' WHERE version_id=$1", target,
            )
    reset_active_cache()
    return {"active_index_version": target, "previous": current}


async def list_content_gaps(pool, limit: int) -> list[dict]:
    rows = await pool.fetch("SELECT * FROM content_gaps ORDER BY created_at DESC LIMIT $1", limit)
    return [dict(r) for r in rows]


async def list_conflicts(pool, resolved: bool) -> list[dict]:
    # The auditor re-detects open issues on every crawl; show one row per distinct issue.
    rows = await pool.fetch(
        """SELECT * FROM (
             SELECT DISTINCT ON (alert_type, description) *,
                    count(*) OVER (PARTITION BY alert_type, description) AS occurrences
             FROM conflict_alerts WHERE resolved=$1
             ORDER BY alert_type, description, created_at DESC
           ) t ORDER BY created_at DESC LIMIT 500""",
        resolved,
    )
    return [dict(r) for r in rows]


async def resolve_conflict(pool, alert_id: str) -> bool:
    res = await pool.execute(
        """UPDATE conflict_alerts c SET resolved=TRUE
           FROM conflict_alerts a
           WHERE a.alert_id=$1 AND c.alert_type=a.alert_type AND c.description=a.description""",
        uuid.UUID(alert_id),
    )
    return not res.endswith(" 0")


async def keyword_search(pool, text: str, version: int, k: int = 5) -> list[asyncpg.Record]:
    """Kill-switch mode: lexical-only search returning verbatim parent chunks."""
    hits = await fts_search(pool, text, version, 20)
    if not hits:
        hits = await trgm_search(pool, text, version, 20, threshold=0.3)
    if not hits:
        hits = await trgm_content_search(pool, text, version, 20, threshold=0.3)
    parent_ids = list(dict.fromkeys(p for _, p in hits))[:k]
    parents = await fetch_parents(pool, parent_ids, version) if parent_ids else {}
    return [parents[p] for p in parent_ids if p in parents]
