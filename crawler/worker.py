"""Full-crawl orchestration and CLI.

    python -m crawler.worker --full [--max-pages N]
    python -m crawler.worker --url https://www.au.bank.in/...
    python -m crawler.worker --sqs        (long-poll SQS_QUEUE_URL; untested in this environment)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from dataclasses import dataclass, field

import asyncpg

from au_common.embeddings import get_embedder

from .chunker import chunk_document
from .conflict_auditor import run_audit
from .config import get_config
from .discover import discover_urls, is_excluded, normalize_url
from .fetcher import Fetcher, make_client
from .indexer import (
    DocRow, activate_version, clone_document, content_hash, create_building_version, discard_version,
    embed_parents, get_active_version, insert_document, load_version_docs, parse_fetch, start_run, update_run,
)

log = logging.getLogger("crawler.worker")


@dataclass
class _State:
    queued: set[str] = field(default_factory=set)
    claimed: set[str] = field(default_factory=set)  # canonical URLs written into the new version
    not_fetched: list[str] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    fetched: int = 0
    updated: int = 0
    skipped: int = 0
    failures: int = 0
    carried: int = 0


async def run_full_crawl(pool: asyncpg.Pool, trigger_type: str = "manual_full",
                         max_pages: int | None = None, embedder=None) -> str:
    """Crawl the site into a new 'building' index version, then activate it. Returns run_id."""
    cfg = get_config()
    embedder = embedder or get_embedder()
    run_id = await start_run(pool, trigger_type)
    st = _State()
    version: int | None = None

    def counters() -> dict:
        return {"pages_discovered": len(st.queued), "pages_updated": st.updated,
                "pages_skipped_hash": st.skipped, "failures_count": st.failures}

    def fail(url: str, error: str, status: int | None = None) -> None:
        st.failures += 1
        if len(st.errors) < 500:
            st.errors.append({"url": url, "error": error, "status": status})

    try:
        async with pool.acquire() as conn:
            active = await get_active_version(conn)
            prev_docs = await load_version_docs(conn, active) if active else []
            version = await create_building_version(conn, f"run {run_id} ({trigger_type})")
        by_canonical: dict[str, DocRow] = {d.canonical_url: d for d in prev_docs}
        by_any: dict[str, DocRow] = {**{d.source_url: d for d in prev_docs}, **by_canonical}

        async with make_client(cfg) as client:
            disc = await discover_urls(client, cfg)
            rate = cfg.rate_per_sec
            if (delay := disc.robots.crawl_delay()) and rate > 0:
                rate = min(rate, 1.0 / min(delay, 30.0))
            fetcher = Fetcher(cfg, client, rate)
            effective_max_pages = max_pages if max_pages is not None else 5000
            max_queue_size = min(effective_max_pages * 4, 20_000)
            queue: asyncio.Queue[str] = asyncio.Queue()

            def enqueue(url: str | None) -> None:
                if (
                    url
                    and url not in st.queued
                    and len(st.queued) < max_queue_size
                    and not is_excluded(url, cfg)
                    and disc.robots.allowed(url)
                ):
                    st.queued.add(url)
                    queue.put_nowait(url)

            for u in disc.urls:
                enqueue(u)
            # Re-validate previously indexed URLs (detects 404/410 and keeps PDFs whose parent page was 304).
            for d in prev_docs:
                enqueue(normalize_url(d.canonical_url, cfg))

            async def process(url: str) -> None:
                prev = by_any.get(url)
                res = await fetcher.fetch(url, prev.etag if prev else None, prev.last_modified if prev else None)
                if res.gone:
                    st.gone.append(url)
                    if not prev:
                        fail(url, res.error or "gone", res.status)
                    return
                if res.not_modified and prev:
                    if prev.canonical_url not in st.claimed:
                        st.claimed.add(prev.canonical_url)
                        async with pool.acquire() as conn:
                            await clone_document(conn, prev.doc_id, version, http_status=200,
                                                 etag=res.etag, last_modified=res.last_modified)
                        st.skipped += 1
                    return
                if not res.ok:
                    fail(url, res.error or f"HTTP {res.status}", res.status)
                    return
                if res.canonical_url != res.final_url and res.canonical_url in st.claimed:
                    return
                if res.canonical_url != res.final_url:
                    canon_check = await fetcher.fetch(res.canonical_url)
                    if not canon_check.ok or canon_check.canonical_url != res.canonical_url:
                        res.canonical_url = res.final_url
                if res.canonical_url in st.claimed:
                    return
                st.claimed.add(res.canonical_url)
                doc = await asyncio.to_thread(parse_fetch, res, cfg)
                for pdf in doc.pdf_links:  # 1-hop only: PDFs never enqueue further links
                    enqueue(pdf)
                chash = content_hash(doc)
                old = by_canonical.get(res.canonical_url)
                async with pool.acquire() as conn:
                    if old and old.content_hash == chash:
                        await clone_document(conn, old.doc_id, version, source_url=url, http_status=res.status,
                                             etag=res.etag, last_modified=res.last_modified)
                        st.skipped += 1
                        return
                parents = chunk_document(doc)
                if not parents:
                    st.claimed.discard(res.canonical_url)
                    fail(url, "no content extracted", res.status)
                    return
                embeddings = await embed_parents(parents, embedder)
                async with pool.acquire() as conn, conn.transaction():
                    await insert_document(conn, version, doc, res, chash, parents, embeddings)
                st.updated += 1

            async def worker() -> None:
                while True:
                    url = await queue.get()
                    try:
                        if st.fetched >= effective_max_pages:
                            st.not_fetched.append(url)
                            continue
                        st.fetched += 1
                        await process(url)
                        if st.fetched % 10 == 0:
                            await update_run(pool, run_id, **counters())
                    except Exception as exc:  # noqa: BLE001 - one bad page must not abort the crawl
                        log.exception("failed processing %s", url)
                        fail(url, f"{type(exc).__name__}: {exc}")
                    finally:
                        queue.task_done()

            tasks = [asyncio.create_task(worker()) for _ in range(max(1, cfg.concurrency))]
            try:
                await queue.join()
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        # Carry over unfetched (max_pages) documents unchanged so a partial crawl never shrinks the index.
        async with pool.acquire() as conn:
            for url in st.not_fetched:
                prev = by_any.get(url)
                if prev and prev.canonical_url not in st.claimed:
                    st.claimed.add(prev.canonical_url)
                    await clone_document(conn, prev.doc_id, version)
                    st.carried += 1

            new_count = await conn.fetchval("SELECT count(*) FROM documents WHERE index_version = $1", version)
            if new_count == 0 or (prev_docs and new_count < cfg.min_activate_ratio * len(prev_docs)):
                reason = f"guard: {new_count} docs vs {len(prev_docs)} in active version"
                await discard_version(conn, version, reason)
                fail("*", reason)
                await update_run(pool, run_id, status="failed", completed=True, errors=st.errors, **counters())
                return str(run_id)

            await conn.execute(
                "UPDATE index_versions SET notes = notes || $2 WHERE version_id = $1", version,
                f" | docs={new_count} updated={st.updated} cloned={st.skipped} carried={st.carried}",
            )
            previous = await activate_version(conn, version)
            await run_audit(conn, version, previous, st.gone)
        await update_run(pool, run_id, status="success" if st.failures == 0 else "partial", completed=True,
                         errors=st.errors, **counters())
    except Exception as exc:  # noqa: BLE001
        log.exception("full crawl failed")
        fail("*", f"{type(exc).__name__}: {exc}")
        if version is not None:
            try:
                async with pool.acquire() as conn:
                    status = await conn.fetchval("SELECT status FROM index_versions WHERE version_id = $1", version)
                    if status == "building":
                        await discard_version(conn, version, str(exc))
            except Exception:  # noqa: BLE001
                log.exception("failed to discard version %s", version)
        await update_run(pool, run_id, status="failed", completed=True, errors=st.errors, **counters())
    return str(run_id)


async def create_pool(dsn: str | None = None) -> asyncpg.Pool:
    return await asyncpg.create_pool(dsn or get_config().database_url_rw, min_size=1, max_size=8)


async def sqs_loop(pool: asyncpg.Pool, queue_url: str) -> None:
    """Untested in this environment. Message body: {"type": "full", "max_pages"?, "trigger_type"?}
    or {"type": "url", "url": "..."}; EventBridge schedules should send trigger_type 'scheduled_24h'."""
    import boto3  # type: ignore

    from .indexer import reindex_single_url

    sqs = boto3.client("sqs", region_name=os.getenv("AWS_REGION", "ap-south-1"))
    while True:
        resp = await asyncio.to_thread(
            sqs.receive_message, QueueUrl=queue_url, MaxNumberOfMessages=1, WaitTimeSeconds=20,
            VisibilityTimeout=int(os.getenv("SQS_VISIBILITY_TIMEOUT", "7200")),
        )
        for msg in resp.get("Messages", []):
            try:
                body = json.loads(msg.get("Body") or "{}")
                if body.get("type") == "url":
                    print(json.dumps(await reindex_single_url(pool, body["url"], get_embedder())))
                else:
                    run_id = await run_full_crawl(pool, body.get("trigger_type", "scheduled_24h"), body.get("max_pages"))
                    print(json.dumps({"run_id": run_id}))
                await asyncio.to_thread(sqs.delete_message, QueueUrl=queue_url, ReceiptHandle=msg["ReceiptHandle"])
            except Exception:  # noqa: BLE001 - message becomes visible again for retry / DLQ
                log.exception("failed to handle SQS message")


async def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m crawler.worker")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--full", action="store_true", help="run a full crawl and activate a new index version")
    g.add_argument("--url", help="hot-swap a single URL in the active index")
    g.add_argument("--sqs", action="store_true", help="consume SQS_QUEUE_URL (untested)")
    ap.add_argument("--max-pages", type=int, default=None)
    ap.add_argument("--trigger", default="manual_full", choices=["manual_full", "scheduled_24h"])
    args = ap.parse_args(argv)
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    pool = await create_pool()
    try:
        if args.url:
            from .indexer import reindex_single_url

            result = await reindex_single_url(pool, args.url, get_embedder())
            print(json.dumps(result, default=str))
            return 0 if result["status"] != "failed" else 1
        if args.sqs:
            queue_url = os.getenv("SQS_QUEUE_URL")
            if not queue_url:
                print("SQS_QUEUE_URL is not set", file=sys.stderr)
                return 2
            await sqs_loop(pool, queue_url)
            return 0
        run_id = await run_full_crawl(pool, args.trigger, args.max_pages)
        row = await pool.fetchrow("SELECT * FROM crawl_runs WHERE run_id = $1::uuid", run_id)
        print(json.dumps(dict(row), default=str))
        return 0 if row["status"] in ("success", "partial") else 1
    finally:
        await pool.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
