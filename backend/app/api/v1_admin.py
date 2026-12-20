import asyncio
import logging
import os
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api.deps import ctx
from app.db import queries
from app.db.models import CrawlTriggerRequest, KillSwitchRequest, ReindexRequest, RollbackRequest
from app.security.auth import require_admin

log = logging.getLogger("au_guide.admin")
router = APIRouter(prefix="/v1/admin", dependencies=[Depends(require_admin)])

_DEFAULT_HOSTS = "www.au.bank.in,au.bank.in,aubank.in,www.aubank.in"


def _rw(request: Request):
    pool = ctx(request).pool_rw
    if pool is None:
        raise HTTPException(503, "admin database role not configured")
    return pool


def _host_port(parts) -> str:
    host = (parts.hostname or "").lower().rstrip(".")
    port = parts.port
    scheme = parts.scheme.lower()
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        return f"{host}:{port}"
    return host


def _validate_url(url: str) -> str:
    """SSRF guard: only crawl allow-listed AU Bank hosts."""
    allowed = {h.strip().lower() for h in os.getenv("CRAWL_ALLOWED_HOSTS", _DEFAULT_HOSTS).split(",") if h.strip()}
    try:
        parts = urlsplit(url.strip())
        host = _host_port(parts)
    except ValueError:
        raise HTTPException(400, "URL is not on an authorised AU Bank domain")
    scheme = parts.scheme.lower()
    if scheme not in ("https", "http") or host not in allowed or parts.username or parts.password:
        raise HTTPException(400, "URL is not on an authorised AU Bank domain")
    hostname = (parts.hostname or "").lower().rstrip(".")
    if scheme == "http" and hostname not in ("127.0.0.1", "localhost"):
        raise HTTPException(400, "https is required")
    return url.strip()


def _crawler():
    try:
        from crawler import indexer, worker  # noqa: F401

        return indexer, worker
    except ImportError as e:
        raise HTTPException(503, f"crawler package unavailable: {e}")


@router.get("/crawl/status")
async def crawl_status(request: Request):
    status = await queries.crawl_status(_rw(request))
    task = getattr(request.app.state, "crawl_task", None)
    db_running = any(r.get("status") == "running" for r in status.get("runs", []))
    status["crawl_in_progress"] = bool((task and not task.done()) or db_running)
    return status


@router.post("/crawl/trigger")
async def crawl_trigger(body: CrawlTriggerRequest, request: Request):
    pool = _rw(request)
    task = getattr(request.app.state, "crawl_task", None)
    if (task and not task.done()) or await queries.has_running_crawl(pool):
        raise HTTPException(409, "a crawl is already running")
    _, worker = _crawler()
    app_ctx = ctx(request)

    async def run():
        try:
            await worker.run_full_crawl(pool, "manual_full", body.max_pages, embedder=app_ctx.gateway.embedder)
            queries.reset_active_cache()
            app_ctx.invalidate_threshold()
        except Exception:
            log.exception("manual crawl failed")

    request.app.state.crawl_task = asyncio.create_task(run())
    return {"status": "started"}


@router.post("/reindex-url")
async def reindex_url(body: ReindexRequest, request: Request):
    c = ctx(request)
    url = _validate_url(body.url)
    indexer, _ = _crawler()
    t0 = time.perf_counter()
    result = await indexer.reindex_single_url(_rw(request), url, c.gateway.embedder)
    if result.get("status") == "failed":
        raise HTTPException(502, {**result, "elapsed_ms": int((time.perf_counter() - t0) * 1000)})
    version = await queries.active_index_version(c.pool_ro, max_age_s=0)
    invalidated = 0
    if version is not None:
        for u in {url, result.get("url") or url}:
            invalidated += await c.cache.faq_invalidate_url(version, u)
    return {**result, "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "cache_invalidated": invalidated}


@router.post("/index/rollback")
async def rollback(body: RollbackRequest, request: Request):
    try:
        res = await queries.rollback_index(_rw(request), body.target_version)
        ctx(request).invalidate_threshold()
        return res
    except ValueError as e:
        raise HTTPException(409, str(e))


@router.get("/kill-switch")
async def get_kill_switch(request: Request):
    return {"ai_generation_enabled": await ctx(request).kill_switch.is_enabled()}


@router.put("/kill-switch")
async def put_kill_switch(body: KillSwitchRequest, request: Request):
    try:
        value = await ctx(request).kill_switch.set(body.ai_generation_enabled)
    except NotImplementedError as e:
        raise HTTPException(409, str(e))
    log.warning("kill-switch changed", extra={"extra_fields": {"ai_generation_enabled": value}})
    return {"ai_generation_enabled": value}


@router.get("/content-gaps")
async def content_gaps(request: Request, limit: int = Query(100, ge=1, le=1000)):
    return {"items": await queries.list_content_gaps(_rw(request), limit)}


@router.get("/conflicts")
async def conflicts(request: Request, resolved: bool = False):
    return {"items": await queries.list_conflicts(_rw(request), resolved)}


@router.post("/conflicts/{alert_id}/resolve")
async def resolve(alert_id: str, request: Request):
    try:
        ok = await queries.resolve_conflict(_rw(request), alert_id)
    except ValueError:
        raise HTTPException(400, "invalid alert id")
    if not ok:
        raise HTTPException(404, "alert not found")
    return {"ok": True}
