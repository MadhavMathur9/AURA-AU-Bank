import os

import asyncpg
import pytest

from crawler.demo_server import start_server

ADMIN_DSN = os.getenv("DATABASE_URL_ADMIN", "postgresql://au_admin:au_admin_dev@localhost:5433/au_guide")
RW_DSN = os.getenv("DATABASE_URL_RW", "postgresql://au_crawler_rw:crawler_dev@localhost:5433/au_guide")


class CountingEmbedder:
    """Deterministic fake embedder that counts how many texts it embedded."""

    model_id = "counting-fake"

    def __init__(self):
        self.calls = 0
        self.texts = 0

    async def embed(self, texts):
        self.calls += 1
        self.texts += len(texts)
        return [[(len(t) % 97) / 97.0 + 0.01] + [0.0] * 1023 for t in texts]


@pytest.fixture
def prod_env(monkeypatch):
    for k, v in {
        "CRAWL_SEED_URL": "https://www.au.bank.in/",
        "CRAWL_ALLOWED_HOSTS": "www.au.bank.in,au.bank.in,aubank.in,www.aubank.in",
        "CANONICAL_HOST": "www.au.bank.in",
        "CRAWL_RATE_PER_SEC": "0",
        "MIN_BODY_TEXT_LEN": "10",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("CRAWL_EXCLUDE_REGEXES", raising=False)


@pytest.fixture
def demo_site(monkeypatch):
    srv, _ = start_server(port=0)
    host = f"127.0.0.1:{srv.server_address[1]}"
    for k, v in {
        "CRAWL_SEED_URL": f"http://{host}/",
        "CRAWL_ALLOWED_HOSTS": host,
        "CANONICAL_HOST": host,
        "CRAWL_RATE_PER_SEC": "0",
        "CRAWL_MIN_ACTIVATE_RATIO": "0",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("CRAWL_EXCLUDE_REGEXES", raising=False)
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
async def db_pool():
    try:
        pool = await asyncpg.create_pool(RW_DSN, min_size=1, max_size=6, timeout=3)
    except (OSError, asyncpg.PostgresError, TimeoutError) as exc:
        pytest.skip(f"Postgres unreachable: {exc}")
    yield pool
    await pool.close()


@pytest.fixture
async def isolated_db(db_pool):
    """Snapshot index state; afterwards delete everything the test created and restore the
    previously active version (never touches audit_turns)."""
    try:
        admin = await asyncpg.connect(ADMIN_DSN, timeout=3)
        own = True
    except (OSError, asyncpg.PostgresError, TimeoutError):
        admin, own = await db_pool.acquire(), False
    versions = {r["version_id"]: r["status"] for r in await admin.fetch("SELECT version_id, status FROM index_versions")}
    max_version = max(versions, default=0)
    runs = [r["run_id"] for r in await admin.fetch("SELECT run_id FROM crawl_runs")]
    alerts = [r["alert_id"] for r in await admin.fetch("SELECT alert_id FROM conflict_alerts")]
    yield db_pool
    try:
        async with admin.transaction():
            new = [r["version_id"] for r in await admin.fetch(
                "SELECT version_id FROM index_versions WHERE version_id > $1", max_version)]
            await admin.execute("DELETE FROM conflict_alerts WHERE NOT (alert_id = ANY($1::uuid[]))", alerts)
            await admin.execute("DELETE FROM documents WHERE index_version = ANY($1::int[])", new)
            await admin.execute("DELETE FROM index_versions WHERE version_id = ANY($1::int[])", new)
            await admin.execute("DELETE FROM crawl_runs WHERE NOT (run_id = ANY($1::uuid[]))", runs)
            await admin.execute("UPDATE index_versions SET status = 'archived' WHERE status = 'active'")
            for vid, status in versions.items():
                await admin.execute("UPDATE index_versions SET status = $2 WHERE version_id = $1", vid, status)
    finally:
        if own:
            await admin.close()
        else:
            await db_pool.release(admin)
