"""Seed the local database with the real AU Small Finance Bank snapshot corpus (real_snapshot/).

Starts scripts/serve_real_snapshot.py in-process on 127.0.0.1:<port>, forces the crawler's
CRAWL_SEED_URL, CRAWL_ALLOWED_HOSTS, and CANONICAL_HOST to that local origin so zero requests
leave localhost, runs a full crawl that activates a new index version, and prints a detailed
crawl + chunk + conflict summary.

Default PDF size limit follows crawler.config.get_config() (CRAWL_MAX_PDF_BYTES, default 25 MB).
Pass --max-pdf-mb (e.g. --max-pdf-mb 50) to override CRAWL_MAX_PDF_BYTES when indexing large real
PDFs such as annual-report-2026.pdf (~29 MB) and Consolidated-SOC-Hindi.pdf (~42 MB).

Usage:
    python scripts/seed_real_snapshot.py [--port 8766] [--dir real_snapshot]
                                         [--max-pages N] [--max-pdf-mb 50]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "common"), str(SCRIPTS_DIR)]

from serve_real_snapshot import DEFAULT_SNAPSHOT_DIR, start_server  # noqa: E402


def _warn_oversized_pdfs(catalog, max_pdf_bytes: int) -> None:
    oversized = [
        catalog.routes[r]
        for r in catalog.pdf_routes
        if catalog.routes[r].size_bytes > max_pdf_bytes
    ]
    if not oversized:
        return
    limit_mb = max_pdf_bytes / (1024 * 1024)
    print(
        f"WARNING: {len(oversized)} PDF(s) exceed CRAWL_MAX_PDF_BYTES "
        f"({limit_mb:.1f} MB; pass --max-pdf-mb to override):"
    )
    for entry in sorted(oversized, key=lambda e: e.size_bytes, reverse=True):
        print(f"  - {entry.filename} ({entry.size_bytes / (1024 * 1024):.2f} MB) -> {entry.route}")


async def seed(
    host: str,
    port: int,
    snapshot_dir: pathlib.Path,
    max_pages: int | None,
    max_pdf_mb: float | None,
    rate_per_sec: float | None,
) -> int:
    srv, _ = start_server(port=port, root=snapshot_dir, host=host, quiet=True)
    bound_host = f"{host}:{srv.server_address[1]}"
    os.environ.update({
        "CRAWL_SEED_URL": f"http://{bound_host}/",
        "CRAWL_ALLOWED_HOSTS": bound_host,
        "CANONICAL_HOST": bound_host,
    })
    if max_pdf_mb is not None:
        os.environ["CRAWL_MAX_PDF_BYTES"] = str(int(max_pdf_mb * 1024 * 1024))
    if rate_per_sec is not None:
        os.environ["CRAWL_RATE_PER_SEC"] = str(rate_per_sec)
    else:
        os.environ.setdefault("CRAWL_RATE_PER_SEC", "20")

    from crawler.config import get_config
    from crawler.worker import create_pool, run_full_crawl

    cfg = get_config()
    print(
        f"Real snapshot server running at {srv.origin}/ "
        f"({len(srv.catalog.html_routes)} HTML, {len(srv.catalog.pdf_routes)} PDF)"
    )
    print(
        f"Crawler config: allowed_hosts={cfg.allowed_hosts} canonical_host={cfg.canonical_host} "
        f"max_pdf_mb={cfg.max_pdf_bytes / (1024 * 1024):.1f} rate={cfg.rate_per_sec}/s"
    )
    _warn_oversized_pdfs(srv.catalog, cfg.max_pdf_bytes)

    pool = await create_pool()
    try:
        run_id = await run_full_crawl(pool, "manual_full", max_pages)
        run = await pool.fetchrow("SELECT * FROM crawl_runs WHERE run_id = $1::uuid", run_id)
        version = await pool.fetchval("SELECT version_id FROM index_versions WHERE status = 'active'")
        docs = await pool.fetch(
            """SELECT canonical_url, doc_type, product_line, product_status, effective_date,
                      (SELECT count(*) FROM chunks c WHERE c.doc_id = d.doc_id) AS chunks
               FROM documents d WHERE index_version = $1 ORDER BY doc_type, canonical_url""",
            version,
        )
        chunk_stats = await pool.fetchrow(
            """SELECT count(*) FILTER (WHERE is_parent) AS parents,
                      count(*) FILTER (WHERE NOT is_parent) AS children,
                      count(embedding) AS embedded
               FROM chunks WHERE index_version = $1""",
            version,
        )
        alerts = await pool.fetch(
            "SELECT alert_type, product_line, description FROM conflict_alerts WHERE index_version = $1",
            version,
        )

        html_docs = sum(1 for d in docs if d["doc_type"] == "html")
        pdf_docs = sum(1 for d in docs if d["doc_type"] == "pdf")
        print(
            f"\nrun {run_id}: status={run['status']} discovered={run['pages_discovered']} "
            f"updated={run['pages_updated']} skipped_hash={run['pages_skipped_hash']} "
            f"failures={run['failures_count']}"
        )
        print(
            f"active index_version={version}: {len(docs)} documents "
            f"({html_docs} html, {pdf_docs} pdf), "
            f"{chunk_stats['parents']} parent + {chunk_stats['children']} child chunks "
            f"({chunk_stats['embedded']} embedded)"
        )
        for d in docs:
            print(
                f"  [{d['doc_type']}] {d['canonical_url']}  line={d['product_line']} "
                f"status={d['product_status']} eff={d['effective_date']} chunks={d['chunks']}"
            )
        print(f"conflict alerts: {len(alerts)}")
        for a in alerts:
            print(f"  {a['alert_type']} [{a['product_line']}] {a['description'][:160]}")
        errors = run["error_log"]
        if errors and errors != "[]":
            parsed_errors = json.loads(errors) if isinstance(errors, str) else errors
            print(f"error_log ({len(parsed_errors)} entries):")
            print(json.dumps(parsed_errors, indent=1)[:3000])
        return 0 if run["status"] in ("success", "partial") else 1
    finally:
        await pool.close()
        srv.shutdown()


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(
        description="Seed Postgres with the real AU Bank snapshot via the local snapshot server."
    )
    ap.add_argument("--host", default="127.0.0.1", help="Local snapshot server host (default: 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8766, help="Local snapshot server port (default: 8766; 0 for ephemeral)")
    ap.add_argument("--dir", dest="snapshot_dir", default=str(DEFAULT_SNAPSHOT_DIR),
                    help="Snapshot directory (default: real_snapshot/)")
    ap.add_argument("--max-pages", type=int, default=None, help="Optional crawl cap passed to run_full_crawl()")
    ap.add_argument(
        "--max-pdf-mb",
        type=float,
        default=None,
        help="Override CRAWL_MAX_PDF_BYTES in MiB (crawler default: 25 MB; set e.g. 50 to include all real PDFs)",
    )
    ap.add_argument("--rate", type=float, default=None, help="Override CRAWL_RATE_PER_SEC (default: 20)")
    args = ap.parse_args(argv)

    logging.basicConfig(level=os.getenv("LOG_LEVEL", "WARNING"))
    sys.exit(
        asyncio.run(
            seed(
                host=args.host,
                port=args.port,
                snapshot_dir=pathlib.Path(args.snapshot_dir),
                max_pages=args.max_pages,
                max_pdf_mb=args.max_pdf_mb,
                rate_per_sec=args.rate,
            )
        )
    )


if __name__ == "__main__":
    main()
