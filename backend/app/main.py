"""AU-Guide FastAPI orchestrator."""
from __future__ import annotations

import logging
import pathlib
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

# Allow `uvicorn app.main:app` from backend/ to import the shared + crawler packages.
_ROOT = pathlib.Path(__file__).resolve().parents[2]
for p in (_ROOT / "common", _ROOT):
    if str(p) not in sys.path:
        sys.path.append(str(p))

from app.api import v1_admin, v1_query, v1_voice, v1_widget  # noqa: E402
from app.cache.valkey_client import ValkeyClient  # noqa: E402
from app.config import KillSwitch, configure_logging, get_settings  # noqa: E402
from app.db.queries import create_pool  # noqa: E402
from app.engine.llm_gateway import LLMGateway  # noqa: E402
from app.engine.pipeline import AppContext  # noqa: E402
from app.engine.retriever import Retriever  # noqa: E402
from app.security.guardrails import Guardrails  # noqa: E402

log = logging.getLogger("au_guide")


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    s = get_settings()
    cache = ValkeyClient(s.valkey_url)
    await cache.connect()
    pool_ro = await create_pool(s.database_url_ro, max_size=20)
    pool_rw = None
    try:
        pool_rw = await create_pool(s.database_url_rw, max_size=5)
    except Exception:
        log.warning("admin RW pool unavailable; admin write endpoints disabled")
    gateway = LLMGateway(s)
    app.state.ctx = AppContext(
        settings=s, pool_ro=pool_ro, pool_rw=pool_rw, cache=cache, gateway=gateway,
        retriever=Retriever(pool_ro, gateway, s), guardrails=Guardrails(s),
        kill_switch=KillSwitch(s, cache),
    )
    log.info("started", extra={"extra_fields": {"env": s.env, "llm": s.llm_provider, "cache": cache.backend}})
    yield
    await pool_ro.close()
    if pool_rw:
        await pool_rw.close()
    await cache.close()


_DEFAULT_BODY_LIMIT = 131_072  # 128 KiB JSON/admin requests
_VOICE_BODY_LIMIT = 2_500_000  # 2 MiB audio + multipart framing


class _BodyLimitTooLarge(Exception):
    pass


class BodySizeLimitMiddleware:
    """Reject oversized request bodies before FastAPI buffers or parses payloads."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        limit = _VOICE_BODY_LIMIT if path == "/v1/voice/transcribe" else _DEFAULT_BODY_LIMIT
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        cl_raw = headers.get(b"content-length")
        if cl_raw is not None:
            try:
                if int(cl_raw) > limit:
                    resp = JSONResponse({"detail": "request body too large"}, status_code=413)
                    await resp(scope, receive, send)
                    return
            except ValueError:
                pass

        seen = 0

        async def guarded_receive():
            nonlocal seen
            msg = await receive()
            if msg["type"] == "http.request":
                seen += len(msg.get("body", b""))
                if seen > limit:
                    raise _BodyLimitTooLarge()
            return msg

        response_started = False

        async def guarded_send(msg):
            nonlocal response_started
            if msg["type"] == "http.response.start":
                response_started = True
            await send(msg)

        try:
            await self.app(scope, guarded_receive, guarded_send)
        except _BodyLimitTooLarge:
            if not response_started:
                resp = JSONResponse({"detail": "request body too large"}, status_code=413)
                await resp(scope, receive, send)


def create_app() -> FastAPI:
    s = get_settings()
    is_dev = s.env.strip().lower() == "dev"
    app = FastAPI(
        title="AURA",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if is_dev else None,
        openapi_url="/openapi.json" if is_dev else None,
        redoc_url=None,
    )
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(
        CORSMiddleware, allow_origins=s.cors_origin_list, allow_credentials=False,
        allow_methods=["GET", "POST", "PUT"], allow_headers=["Content-Type", "Authorization"],
        max_age=600,
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return resp

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # Never echo request bodies (may contain PII) back in errors or logs.
        fields = [".".join(str(x) for x in e.get("loc", [])) for e in exc.errors()]
        return JSONResponse({"detail": "invalid request", "fields": fields}, status_code=422)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    for r in (v1_query.router, v1_voice.router, v1_widget.router, v1_admin.router):
        app.include_router(r)
    return app


app = create_app()
