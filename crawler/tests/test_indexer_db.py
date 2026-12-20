import json

from crawler.conflict_auditor import extract_facts
from crawler.indexer import reindex_single_url
from crawler.worker import run_full_crawl

from .conftest import CountingEmbedder

FD = "/personal-banking/fixed-deposit/"
OFFERS = "/personal-banking/fixed-deposit/fd-offers/"
PL = "/personal-banking/loans/personal-loan/"


async def _active(pool):
    return await pool.fetchval("SELECT version_id FROM index_versions WHERE status = 'active'")


async def _run(pool, run_id):
    return await pool.fetchrow("SELECT * FROM crawl_runs WHERE run_id = $1::uuid", run_id)


async def test_full_crawl_delta_clone_activation_and_archival(demo_site, isolated_db):
    pool = isolated_db
    origin = demo_site.origin
    emb1 = CountingEmbedder()
    run1 = await run_full_crawl(pool, "manual_full", embedder=emb1)
    r1 = await _run(pool, run1)
    v1 = await _active(pool)
    assert r1["status"] == "success" and r1["completed_at"] is not None
    assert emb1.texts > 0 and r1["pages_updated"] == r1["pages_discovered"] == 13
    urls = {r["canonical_url"]: r for r in await pool.fetch(
        "SELECT canonical_url, doc_type, product_status, product_line FROM documents WHERE index_version = $1", v1)}
    assert f"{origin}/docs/savings-account-schedule-of-charges.pdf" in urls  # 1-hop PDF
    assert f"{origin}/personal-banking/savings-account/" in urls  # utm stripped, deduped
    assert not any("/login" in u or "/internal/" in u or "example.com" in u for u in urls)
    assert urls[f"{origin}/personal-banking/savings-account/au-classic/"]["product_status"] == "legacy"
    assert await pool.fetchval(
        "SELECT count(*) FROM chunks WHERE index_version = $1 AND NOT is_parent AND embedding IS NULL", v1) == 0

    emb2 = CountingEmbedder()
    run2 = await run_full_crawl(pool, "scheduled_24h", embedder=emb2)
    r2 = await _run(pool, run2)
    v2 = await _active(pool)
    assert v2 != v1 and emb2.calls == 0, "unchanged content must be cloned without re-embedding"
    assert r2["pages_skipped_hash"] == 13 and r2["pages_updated"] == 0
    statuses = dict(await pool.fetch("SELECT version_id, status FROM index_versions WHERE version_id = ANY($1::int[])",
                                     [v1, v2]))
    assert statuses == {v1: "archived", v2: "active"}
    counts = await pool.fetch(
        """SELECT index_version, count(*) AS n, count(embedding) AS e FROM chunks
           WHERE index_version = ANY($1::int[]) GROUP BY 1 ORDER BY 1""", [v1, v2])
    assert counts[0]["n"] == counts[1]["n"] and counts[0]["e"] == counts[1]["e"]
    # cloned children point at parents of the NEW version
    bad = await pool.fetchval(
        """SELECT count(*) FROM chunks c JOIN chunks p ON p.chunk_id = c.parent_chunk_id
           WHERE c.index_version = $1 AND (p.index_version <> $1 OR p.doc_id <> c.doc_id OR NOT p.is_parent)""", v2)
    assert bad == 0
    orphans = await pool.fetchval(
        "SELECT count(*) FROM chunks WHERE index_version = $1 AND NOT is_parent AND parent_chunk_id IS NULL", v2)
    assert orphans == 0


async def test_conflict_auditor_on_demo_site_and_stale_404(demo_site, isolated_db):
    pool = isolated_db
    origin = demo_site.origin
    await run_full_crawl(pool, embedder=CountingEmbedder())
    v1 = await _active(pool)
    alerts = await pool.fetch("SELECT * FROM conflict_alerts WHERE index_version = $1", v1)
    numeric = [a for a in alerts if a["alert_type"] == "numeric_conflict"]
    assert len(numeric) == 1 and numeric[0]["product_line"] == "Fixed Deposit"
    assert set(json.loads(numeric[0]["affected_urls"])) == {origin + FD, origin + OFFERS}
    assert "'1 year / regular' (rate): 7.25%" in numeric[0]["description"]
    assert "7.50%" in numeric[0]["description"]
    tariff = [a for a in alerts if a["alert_type"] == "outdated_tariff"]
    assert len(tariff) == 1 and "savings-account-schedule-of-charges.pdf" in tariff[0]["affected_urls"]

    demo_site.forced_status[PL] = 404
    run2 = await run_full_crawl(pool, embedder=CountingEmbedder())
    v2 = await _active(pool)
    stale = await pool.fetch(
        "SELECT * FROM conflict_alerts WHERE index_version = $1 AND alert_type = 'stale_404'", v2)
    assert [json.loads(a["affected_urls"]) for a in stale] == [[origin + PL]]
    assert await pool.fetchval(
        "SELECT count(*) FROM documents WHERE index_version = $1 AND canonical_url = $2", v2, origin + PL) == 0
    assert (await _run(pool, run2))["status"] == "success"


async def test_reindex_single_url_hot_swap_unchanged_and_removed(demo_site, isolated_db):
    pool = isolated_db
    origin = demo_site.origin
    await run_full_crawl(pool, embedder=CountingEmbedder())
    active = await _active(pool)
    old_id = await pool.fetchval(
        "SELECT doc_id FROM documents WHERE index_version = $1 AND canonical_url = $2", active, origin + OFFERS)

    page = (demo_site.root / "personal-banking/fixed-deposit/fd-offers/index.html").read_text("utf-8")
    demo_site.overrides[OFFERS] = page.replace("7.50%", "7.25%").replace("8.00%", "7.75%")
    emb = CountingEmbedder()
    res = await reindex_single_url(pool, origin + OFFERS + "?utm_source=admin", emb)
    assert res["status"] == "updated" and res["url"] == origin + OFFERS
    assert res["chunks"] > 0 and res["product_line"] == "Fixed Deposit" and emb.texts > 0
    assert await _active(pool) == active, "hot-swap happens inside the active version"
    rows = await pool.fetch("SELECT doc_id FROM documents WHERE index_version = $1 AND canonical_url = $2",
                            active, origin + OFFERS)
    assert [str(r["doc_id"]) for r in rows] == [res["doc_id"]] and res["doc_id"] != str(old_id)
    content = await pool.fetchval(
        "SELECT string_agg(content, ' ') FROM chunks WHERE doc_id = $1::uuid AND is_parent", res["doc_id"])
    assert "7.25%" in content and "7.50%" not in content.split("18 months")[0]
    assert await pool.fetchval(
        "SELECT count(*) FROM chunks WHERE doc_id = $1::uuid", res["doc_id"]) == res["chunks"]
    run = await pool.fetchrow("SELECT * FROM crawl_runs WHERE trigger_type = 'priority_url' ORDER BY started_at DESC LIMIT 1")
    assert run["status"] == "success" and run["pages_updated"] == 1

    again = await reindex_single_url(pool, origin + OFFERS, CountingEmbedder())
    assert again["status"] == "unchanged" and again["doc_id"] == res["doc_id"]

    demo_site.forced_status[OFFERS] = 410
    gone = await reindex_single_url(pool, origin + OFFERS, CountingEmbedder())
    assert gone["status"] == "removed" and gone["doc_id"] == res["doc_id"]
    assert await pool.fetchval(
        "SELECT count(*) FROM documents WHERE index_version = $1 AND canonical_url = $2", active, origin + OFFERS) == 0

    bad = await reindex_single_url(pool, "https://not-allowed.example.com/x", CountingEmbedder())
    assert bad["status"] == "failed" and bad["chunks"] == 0


def test_extract_facts_tables_and_lines():
    content = ("| Tenure | Regular (% p.a.) | Senior Citizen (% p.a.) |\n|---|---|---|\n"
               "| 1 year | 7.25% | 7.75% |\n| 2 years | Nil | Nil |\n\n*T&C apply.\n\n"
               "Processing fee: up to ₹ 1,000\nRandom text without numbers")
    facts = {(f.label, f.column, f.kind, f.value) for f in extract_facts(content)}
    assert ("1 year", "regular", "rate", "7.25") in facts
    assert ("1 year", "senior citizen", "rate", "7.75") in facts
    assert ("processing fee", "", "fee", "1000") in facts
    assert len(facts) == 3
