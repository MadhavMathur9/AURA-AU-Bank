from fastapi import APIRouter, Request

from app.api.deps import ctx
from app.db import queries

router = APIRouter(prefix="/v1")

DISCLAIMER = (
    "AURA is an AI assistant that answers from AU Small Finance Bank's public web pages. "
    "Answers may be incomplete; please verify on the cited pages. Never share OTP, PIN, CVV or passwords."
)


@router.get("/widget-config")
async def widget_config(request: Request):
    c = ctx(request)
    cfg = await queries.widget_config(c.pool_ro) or {}
    return {
        "config_version": cfg.get("config_version", 0),
        "branding": cfg.get("branding_json") or {"primary": "#6D2077", "accent": "#F37021", "title": "AURA"},
        "starter_chips": cfg.get("starter_chips_json") or [],
        "ai_generation_enabled": await c.kill_switch.is_enabled(),
        "support_links": c.settings.support_links,
        "disclaimer": DISCLAIMER,
    }
