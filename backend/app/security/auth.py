"""Admin authentication: Cognito JWT (prod) or static dev token (dev only)."""
from __future__ import annotations

import asyncio
import hmac
import time

import httpx
import jwt
from fastapi import Depends, HTTPException, Request

from app.config import Settings, get_settings

_JWKS: dict = {"keys": None, "fetched": 0.0, "last_forced": 0.0}
_JWKS_LOCK = asyncio.Lock()
_JWKS_MIN_REFRESH_COOLDOWN_S = 60.0


async def _jwks(settings: Settings, force_refresh: bool = False) -> dict:
    now = time.time()
    if not force_refresh and _JWKS["keys"] is not None and now - _JWKS["fetched"] <= 3600:
        return _JWKS["keys"]
    async with _JWKS_LOCK:
        now = time.time()
        if not force_refresh and _JWKS["keys"] is not None and now - _JWKS["fetched"] <= 3600:
            return _JWKS["keys"]
        if (
            force_refresh
            and _JWKS["keys"] is not None
            and _JWKS.get("last_forced", 0.0) > 0.0
            and now - _JWKS["last_forced"] < _JWKS_MIN_REFRESH_COOLDOWN_S
        ):
            return _JWKS["keys"]
        url = (
            f"https://cognito-idp.{settings.cognito_region}.amazonaws.com/"
            f"{settings.cognito_user_pool_id}/.well-known/jwks.json"
        )
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(url)
            r.raise_for_status()
            ts = time.time()
            _JWKS.update(keys=r.json(), fetched=ts)
            if force_refresh:
                _JWKS["last_forced"] = ts
    return _JWKS["keys"]


async def verify_cognito(token: str, settings: Settings) -> dict:
    header = jwt.get_unverified_header(token)
    kid = header.get("kid")
    if not isinstance(kid, str) or not (1 <= len(kid) <= 128):
        raise HTTPException(401, "unknown signing key")
    keys = await _jwks(settings)
    key = next((k for k in keys.get("keys", []) if k.get("kid") == kid), None)
    if key is None:
        keys = await _jwks(settings, force_refresh=True)
        key = next((k for k in keys.get("keys", []) if k.get("kid") == kid), None)
    if key is None:
        raise HTTPException(401, "unknown signing key")
    issuer = (
        f"https://cognito-idp.{settings.cognito_region}.amazonaws.com/{settings.cognito_user_pool_id}"
    )
    claims = jwt.decode(
        token,
        jwt.PyJWK(key).key,
        algorithms=["RS256"],
        issuer=issuer,
        options={"verify_aud": False, "require": ["exp", "iss", "token_use"]},
    )
    client = claims.get("client_id") or claims.get("aud")
    if client != settings.cognito_app_client_id:
        raise HTTPException(401, "invalid client")
    if claims.get("token_use") not in ("access", "id"):
        raise HTTPException(401, "invalid token_use")
    groups = claims.get("cognito:groups") or []
    if settings.cognito_admin_group and settings.cognito_admin_group not in groups:
        raise HTTPException(403, "not an admin")
    return claims


async def require_admin(request: Request, settings: Settings = Depends(get_settings)) -> dict:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(401, "missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    token = auth[7:].strip()
    if settings.admin_auth_mode == "dev":
        if settings.env.strip().lower() != "dev" or not hmac.compare_digest(token, settings.admin_dev_token):
            raise HTTPException(401, "invalid token")
        return {"sub": "dev-admin"}
    try:
        return await verify_cognito(token, settings)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(401, "invalid token")
