"""Apply SQL migrations and set dev role passwords.

Usage: python scripts/migrate.py
Env: DATABASE_URL_ADMIN (default postgresql://au_admin:au_admin_dev@localhost:5433/au_guide)
     AU_CRAWLER_RW_PASSWORD (default crawler_dev), AU_QUERY_RO_PASSWORD (default query_dev)
"""
import asyncio
import os
import pathlib
from urllib.parse import urlparse

import asyncpg

ROOT = pathlib.Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "backend" / "app" / "db" / "migrations"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "postgres", ""}


def _is_local_dev(dsn: str) -> bool:
    env = os.getenv("ENV", "dev").strip().lower()
    host = (urlparse(dsn).hostname or "").strip().lower()
    return env == "dev" and host in _LOCAL_HOSTS


async def main() -> None:
    env = os.getenv("ENV", "dev").strip().lower()
    dsn = os.getenv("DATABASE_URL_ADMIN", "")
    if not dsn:
        if env != "dev":
            raise RuntimeError("DATABASE_URL_ADMIN must be set when ENV != dev")
        dsn = "postgresql://au_admin:au_admin_dev@localhost:5433/au_guide"
    local_dev = _is_local_dev(dsn)
    conn = await asyncpg.connect(dsn)
    try:
        for path in sorted(MIGRATIONS.glob("*.sql")):
            await conn.execute(path.read_text(encoding="utf-8"))
            print(f"applied {path.name}")
        for role, env_var, default in (
            ("au_crawler_rw", "AU_CRAWLER_RW_PASSWORD", "crawler_dev"),
            ("au_query_ro", "AU_QUERY_RO_PASSWORD", "query_dev"),
        ):
            raw_pw = os.getenv(env_var)
            if not raw_pw:
                if not local_dev:
                    print(f"skipping ALTER ROLE {role}: {env_var} not set outside local dev")
                    continue
                raw_pw = default
            pw = raw_pw.replace("'", "''")
            await conn.execute(f"ALTER ROLE {role} WITH LOGIN PASSWORD '{pw}'")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
