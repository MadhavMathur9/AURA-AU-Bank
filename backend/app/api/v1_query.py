import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.api.deps import ctx, enforce_rate_limit, rate_limit_ip
from app.db import queries
from app.db.models import FeedbackRequest, QueryRequest
from app.engine.pipeline import run_turn

router = APIRouter(prefix="/v1")


def _sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'), default=str)}\n\n".encode()


@router.post("/query", dependencies=[Depends(rate_limit_ip)])
async def query(req: QueryRequest, request: Request):
    c = ctx(request)
    if len(req.query) > c.settings.max_query_chars:
        raise HTTPException(413, f"query exceeds {c.settings.max_query_chars} characters")
    await enforce_rate_limit(request, req.session_id, check_ip=False)

    async def stream():
        try:
            tok_n = 0
            async for event, data in run_turn(req, c):
                # StreamingResponse cancels on client disconnect; check explicitly on
                # non-token events and periodically on tokens to avoid per-chunk CancelScope overhead.
                if event != "token" or (tok_n & 15) == 0:
                    if await request.is_disconnected():
                        break
                if event == "token":
                    tok_n += 1
                yield _sse(event, data)
        except Exception:
            import logging

            logging.getLogger("au_guide.api").exception("query failed")
            yield _sse("error", {"code": "INTERNAL", "message": "Something went wrong. Please try again."})

    return StreamingResponse(
        stream(), media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/feedback", dependencies=[Depends(rate_limit_ip)])
async def feedback(req: FeedbackRequest, request: Request):
    c = ctx(request)
    ok = await queries.insert_feedback(c.pool_ro, req.turn_id, req.helpful, req.reason)
    if not ok:
        return JSONResponse({"ok": False, "error": "unknown turn"}, status_code=404)
    return {"ok": True}
