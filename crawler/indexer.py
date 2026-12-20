"""Delta indexing into versioned (blue/green) index tables, plus single-URL hot-swap."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass

import asyncpg

from au_common.embeddings import get_embedder, to_pgvector

from .chunker import ParentChunk, chunk_document
from .config import CrawlerConfig, get_config
from .discover import extract_pdf_links, is_excluded, normalize_url
from .fetcher import Fetcher, FetchResult
from .models import ParsedDocument
from .parser_html import parse_html
from .parser_pdf import parse_pdf

log = logging.getLogger(__name__)
INDEX_LOCK_KEY = 0x41554755  # serializes version activation and hot-swaps
EMBED_BATCH = 64


@dataclass
class DocRow:
    doc_id: uuid.UUID
    canonical_url: str
    source_url: str
    doc_type: str
    content_hash: str
    etag: str | None
    last_modified: str | None
    product_line: str | None


def _strip_nul(text: str) -> str:
    return text.replace("\x00", "")


def content_hash(doc: ParsedDocument) -> str:
    payload = _strip_nul(f"{doc.title}\n{doc.text}")
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def parse_fetch(res: FetchResult, cfg: CrawlerConfig) -> ParsedDocument:
    if res.doc_type == "pdf":
        return parse_pdf(res.content, res.canonical_url)
    links = extract_pdf_links(res.text, res.final_url, cfg)
    return parse_html(res.text, res.canonical_url, links)


MAX_DOC_CHUNKS = 400


async def embed_parents(parents: list[ParentChunk], embedder) -> list[list[float]]:
    texts = [_strip_nul(f"{p.heading_path}\n{c.content}") for p in parents for c in p.children]
    if len(texts) > MAX_DOC_CHUNKS:
        raise ValueError(f"document chunk count {len(texts)} exceeds limit {MAX_DOC_CHUNKS}")
    out: list[list[float]] = []
    for i in range(0, len(texts), EMBED_BATCH):
        out.extend(await embedder.embed(texts[i : i + EMBED_BATCH]))
    return out


# ---------------------------------------------------------------- version management
async def get_active_version(conn) -> int | None:
    return await conn.fetchval("SELECT version_id FROM index_versions WHERE status = 'active'")


async def create_building_version(conn, notes: str | None = None) -> int:
    return await conn.fetchval(
        "INSERT INTO index_versions (status, notes) VALUES ('building', $1) RETURNING version_id", notes
    )


async def load_version_docs(conn, version: int) -> list[DocRow]:
    rows = await conn.fetch(
        """SELECT doc_id, canonical_url, source_url, doc_type, content_hash, etag, last_modified, product_line
           FROM documents WHERE index_version = $1""",
        version,
    )
    return [DocRow(**dict(r)) for r in rows]


async def activate_version(conn, version: int) -> int | None:
    """Atomically archive the current active version and activate ``version``. Returns previous."""
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", INDEX_LOCK_KEY)
        prev = await conn.fetchval(
            "UPDATE index_versions SET status = 'archived' WHERE status = 'active' RETURNING version_id"
        )
        await conn.execute(
            "UPDATE index_versions SET status = 'active', activated_at = NOW() WHERE version_id = $1", version
        )
    return prev


async def discard_version(conn, version: int, note: str) -> None:
    async with conn.transaction():
        await conn.execute("DELETE FROM documents WHERE index_version = $1", version)
        await conn.execute(
            "UPDATE index_versions SET status = 'rolled_back', notes = coalesce(notes, '') || $2 WHERE version_id = $1",
            version, f" | discarded: {note}"[:500],
        )


# ---------------------------------------------------------------- document writes
async def insert_document(
    conn, version: int, doc: ParsedDocument, res: FetchResult, chash: str,
    parents: list[ParentChunk], embeddings: list[list[float]],
) -> tuple[uuid.UUID, int]:
    doc_id = uuid.uuid4()
    title = _strip_nul(doc.title)[:1000]
    product_line = _strip_nul(doc.product_line)[:100] if doc.product_line else None
    await conn.execute(
        """INSERT INTO documents (doc_id, index_version, canonical_url, source_url, doc_type, title, product_line,
               product_status, effective_date, content_hash, http_status, etag, last_modified)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)""",
        doc_id, version, res.canonical_url, res.url, doc.doc_type, title,
        product_line, doc.product_status, doc.effective_date,
        chash, res.status, res.etag, res.last_modified,
    )
    parent_rows, child_rows = [], []
    emb_iter = iter(embeddings)
    for p in parents:
        pid = uuid.uuid4()
        hp = _strip_nul(p.heading_path)
        p_content = _strip_nul(p.content)
        parent_rows.append((pid, doc_id, version, None, True, hp, p_content, p.token_count, None))
        for c in p.children:
            c_content = _strip_nul(c.content)
            child_rows.append(
                (uuid.uuid4(), doc_id, version, pid, False, hp, c_content, c.token_count,
                 to_pgvector(next(emb_iter)))
            )
    sql = """INSERT INTO chunks (chunk_id, doc_id, index_version, parent_chunk_id, is_parent, heading_path,
                 content, token_count, embedding) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::text::vector)"""
    if parent_rows:
        await conn.executemany(sql, parent_rows)
    if child_rows:
        await conn.executemany(sql, child_rows)
    return doc_id, len(parent_rows) + len(child_rows)


async def clone_document(
    conn, src_doc_id: uuid.UUID, version: int, *, source_url: str | None = None, http_status: int | None = None,
    etag: str | None = None, last_modified: str | None = None,
) -> uuid.UUID:
    """Copy a document and all its chunks (incl. embeddings) into ``version`` without re-embedding."""
    new_id = uuid.uuid4()
    async with conn.transaction():
        await conn.execute(
            """INSERT INTO documents (doc_id, index_version, canonical_url, source_url, doc_type, title, product_line,
                   product_status, effective_date, content_hash, http_status, last_crawled_at, etag, last_modified)
               SELECT $2, $3, canonical_url, coalesce($4, source_url), doc_type, title, product_line, product_status,
                   effective_date, content_hash, coalesce($5, http_status), NOW(), coalesce($6, etag),
                   coalesce($7, last_modified)
               FROM documents WHERE doc_id = $1""",
            src_doc_id, new_id, version, source_url, http_status, etag, last_modified,
        )
        await conn.execute(
            """WITH m AS MATERIALIZED (SELECT chunk_id AS old_id, uuid_generate_v4() AS new_id
                                       FROM chunks WHERE doc_id = $1)
               INSERT INTO chunks (chunk_id, doc_id, index_version, parent_chunk_id, is_parent, heading_path,
                   content, token_count, embedding, created_at)
               SELECT m.new_id, $2, $3, pm.new_id, c.is_parent, c.heading_path, c.content, c.token_count,
                   c.embedding, c.created_at
               FROM chunks c JOIN m ON m.old_id = c.chunk_id LEFT JOIN m pm ON pm.old_id = c.parent_chunk_id""",
            src_doc_id, new_id, version,
        )
    return new_id


# ---------------------------------------------------------------- crawl_runs bookkeeping
async def start_run(pool: asyncpg.Pool, trigger_type: str) -> uuid.UUID:
    return await pool.fetchval(
        "INSERT INTO crawl_runs (trigger_type, status) VALUES ($1, 'running') RETURNING run_id", trigger_type
    )


async def update_run(pool: asyncpg.Pool, run_id, *, status: str | None = None, completed: bool = False,
                     errors: list | None = None, **counters: int) -> None:
    sets, args = [], [run_id]
    for col, val in counters.items():
        args.append(val)
        sets.append(f"{col} = ${len(args)}")
    if status:
        args.append(status)
        sets.append(f"status = ${len(args)}")
    if errors is not None:
        args.append(json.dumps(errors[-500:], default=str))
        sets.append(f"error_log = ${len(args)}::jsonb")
    if completed:
        sets.append("completed_at = NOW()")
    if sets:
        await pool.execute(f"UPDATE crawl_runs SET {', '.join(sets)} WHERE run_id = $1", *args)


# ---------------------------------------------------------------- priority hot-swap
async def reindex_single_url(pool: asyncpg.Pool, url: str, embedder=None) -> dict:
    """Fetch, parse and hot-swap one URL/PDF in the ACTIVE index version (single transaction).

    Returns {"status": "updated"|"unchanged"|"removed"|"failed", "url", "doc_id", "chunks", "product_line"}
    (plus "error" when failed)."""
    from .conflict_auditor import run_audit

    cfg = get_config()
    embedder = embedder or get_embedder()
    t0 = time.perf_counter()
    norm = normalize_url(url, cfg)
    result: dict = {"status": "failed", "url": norm or url, "doc_id": None, "chunks": 0, "product_line": None}
    run_id = await start_run(pool, "priority_url")
    counters = {"pages_discovered": 1, "pages_updated": 0, "pages_skipped_hash": 0, "failures_count": 0}
    try:
        if not norm or is_excluded(norm, cfg):
            raise ValueError("URL is outside the allowed hosts or excluded by policy")
        active = await pool.fetchval("SELECT version_id FROM index_versions WHERE status = 'active'")
        if active is None:
            raise RuntimeError("no active index version; run a full crawl first")
        async with Fetcher(cfg, rate_per_sec=0) as fetcher:
            res = await fetcher.fetch(norm)
        if res.gone:
            async with pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1)", INDEX_LOCK_KEY)
                row = await conn.fetchrow(
                    """DELETE FROM documents WHERE index_version = $1 AND (canonical_url = $2 OR source_url = $2)
                       RETURNING doc_id, product_line""",
                    active, norm,
                )
            result.update(status="removed", doc_id=str(row["doc_id"]) if row else None,
                          product_line=row["product_line"] if row else None)
            counters["pages_updated"] = 1 if row else 0
        elif not res.ok:
            raise RuntimeError(res.error or f"HTTP {res.status}")
        else:
            if res.canonical_url != res.final_url:
                # Require canonical reciprocity when reindexing a different target URL to prevent hijacking.
                async with Fetcher(cfg) as canon_fetcher:
                    canon_res = await canon_fetcher.fetch(res.canonical_url)
                if not canon_res.ok or canon_res.canonical_url != res.canonical_url:
                    res.canonical_url = res.final_url
            doc = await asyncio.to_thread(parse_fetch, res, cfg)
            chash = content_hash(doc)
            result.update(url=res.canonical_url, product_line=doc.product_line)
            existing = await pool.fetchrow(
                """SELECT doc_id, content_hash FROM documents WHERE index_version = $1 AND canonical_url = $2""",
                active, res.canonical_url,
            )
            if existing and existing["content_hash"] == chash:
                await pool.execute(
                    """UPDATE documents SET last_crawled_at = NOW(), etag = $2, last_modified = $3, http_status = $4
                       WHERE doc_id = $1""",
                    existing["doc_id"], res.etag, res.last_modified, res.status,
                )
                n = await pool.fetchval("SELECT count(*) FROM chunks WHERE doc_id = $1", existing["doc_id"])
                result.update(status="unchanged", doc_id=str(existing["doc_id"]), chunks=n)
                counters["pages_skipped_hash"] = 1
            else:
                parents = chunk_document(doc)
                embeddings = await embed_parents(parents, embedder)
                async with pool.acquire() as conn, conn.transaction():
                    await conn.execute("SELECT pg_advisory_xact_lock($1)", INDEX_LOCK_KEY)
                    await conn.execute(
                        """DELETE FROM documents WHERE index_version = $1
                           AND (canonical_url = ANY($2::text[]) OR source_url = $3)""",
                        active, list({res.canonical_url, norm}), norm,
                    )
                    doc_id, n = await insert_document(conn, active, doc, res, chash, parents, embeddings)
                result.update(status="updated", doc_id=str(doc_id), chunks=n)
                counters["pages_updated"] = 1
                async with pool.acquire() as conn:
                    await run_audit(conn, active)
        await update_run(pool, run_id, status="success", completed=True, **counters)
    except Exception as exc:  # noqa: BLE001 - reported to caller + crawl_runs
        log.exception("reindex_single_url failed for %s", url)
        result["error"] = str(exc)
        counters["failures_count"] = 1
        await update_run(pool, run_id, status="failed", completed=True,
                         errors=[{"url": url, "error": str(exc)}], **counters)
    log.info("reindex %s -> %s in %d ms", url, result["status"], (time.perf_counter() - t0) * 1000)
    return result
