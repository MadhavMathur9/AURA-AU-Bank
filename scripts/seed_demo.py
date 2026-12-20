"""Seed the local database with the synthetic demo corpus.

Starts the demo site server on 127.0.0.1:<port> in a thread, points the crawler at it and runs a
full crawl that leaves an ACTIVE index version. Connects as au_crawler_rw (DATABASE_URL_RW).

Usage: python scripts/seed_demo.py [--port 8765] [--max-pages N]
"""
import argparse
import asyncio
import json
import logging
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "common")]

from crawler.demo_server import start_server  # noqa: E402


async def seed(port: int, max_pages: int | None) -> int:
    srv, _ = start_server(port)
    host = f"127.0.0.1:{srv.server_address[1]}"
    os.environ.update({
        "CRAWL_SEED_URL": f"http://{host}/",
        "CRAWL_ALLOWED_HOSTS": host,
        "CANONICAL_HOST": host,
    })
    os.environ.setdefault("CRAWL_RATE_PER_SEC", "20")

    from crawler.worker import create_pool, run_full_crawl

    pool = await create_pool()
    try:
        run_id = await run_full_crawl(pool, "manual_full", max_pages)
        run = await pool.fetchrow("SELECT * FROM crawl_runs WHERE run_id = $1::uuid", run_id)
        version = await pool.fetchval("SELECT version_id FROM index_versions WHERE status = 'active'")
        docs = await pool.fetch(
            """SELECT canonical_url, doc_type, product_line, product_status, effective_date,
                      (SELECT count(*) FROM chunks c WHERE c.doc_id = d.doc_id) AS chunks
               FROM documents d WHERE index_version = $1 ORDER BY canonical_url""", version)
        chunk_stats = await pool.fetchrow(
            """SELECT count(*) FILTER (WHERE is_parent) AS parents, count(*) FILTER (WHERE NOT is_parent) AS children,
                      count(embedding) AS embedded FROM chunks WHERE index_version = $1""", version)
        alerts = await pool.fetch(
            "SELECT alert_type, product_line, description FROM conflict_alerts WHERE index_version = $1", version)
        print(f"\nrun {run_id}: status={run['status']} discovered={run['pages_discovered']} "
              f"updated={run['pages_updated']} skipped_hash={run['pages_skipped_hash']} failures={run['failures_count']}")
        print(f"active index_version={version}: {len(docs)} documents, {chunk_stats['parents']} parent + "
              f"{chunk_stats['children']} child chunks ({chunk_stats['embedded']} embedded)")
        for d in docs:
            print(f"  [{d['doc_type']}] {d['canonical_url']}  line={d['product_line']} status={d['product_status']} "
                  f"eff={d['effective_date']} chunks={d['chunks']}")
        print(f"conflict alerts: {len(alerts)}")
        for a in alerts:
            print(f"  {a['alert_type']} [{a['product_line']}] {a['description'][:160]}")
        errors = run["error_log"]
        if errors and errors != "[]":
            print("error_log:", json.dumps(json.loads(errors), indent=1)[:2000])
        return 0 if run["status"] in ("success", "partial") else 1
    finally:
        await pool.close()
        srv.shutdown()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--max-pages", type=int, default=None)
    args = ap.parse_args()
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "WARNING"))
    sys.exit(asyncio.run(seed(args.port, args.max_pages)))


if __name__ == "__main__":
    main()
