import ipaddress

from fastapi import HTTPException, Request

from app.engine.pipeline import AppContext


def ctx(request: Request) -> AppContext:
    return request.app.state.ctx


def _is_trusted_proxy(host: str, nets: tuple[ipaddress._BaseNetwork, ...]) -> bool:
    if not host or not nets:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(addr in net for net in nets)


def client_ip(request: Request) -> str:
    # Only trust X-Forwarded-For when the immediate peer is a configured trusted proxy;
    # walk right-to-left to take the proxy-appended client hop rather than spoofed prefixes.
    peer = request.client.host if request.client else ""
    settings = request.app.state.ctx.settings
    nets = settings.trusted_proxy_networks
    if _is_trusted_proxy(peer, nets):
        fwd = request.headers.get("x-forwarded-for", "")
        hops = [h.strip() for h in fwd.split(",") if h.strip()]
        for hop in reversed(hops):
            try:
                addr = ipaddress.ip_address(hop)
            except ValueError:
                continue
            if not any(addr in net for net in nets):
                return str(addr)
    return peer or "unknown"


async def enforce_rate_limit(request: Request, session_id: str | None, *, check_ip: bool = True) -> None:
    c = ctx(request)
    s = c.settings
    try:
        if check_ip and await c.cache.hit_rate_limit(f"ip:{client_ip(request)}", s.rate_limit_per_min_ip):
            raise HTTPException(429, "Too many requests. Please wait a minute.", headers={"Retry-After": "60"})
        if session_id and await c.cache.hit_rate_limit(f"sess:{session_id[:64]}", s.rate_limit_per_min_session):
            raise HTTPException(429, "Too many requests. Please wait a minute.", headers={"Retry-After": "60"})
    except HTTPException:
        raise
    except Exception:
        pass  # cache outage must not take the assistant down


async def rate_limit_ip(request: Request) -> None:
    await enforce_rate_limit(request, None, check_ip=True)
