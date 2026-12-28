"""The HTTP middleware does not run on WebSocket upgrades. Check both here."""

from fastapi import HTTPException


def bind_origin(request, port, public_origin):
    headers = request.headers
    host = headers.get("host")
    if len(headers.getlist("host")) != 1:
        raise HTTPException(400, "host")
    local = f"http://127.0.0.1:{port}"
    if f"http://{host}" == local:
        if any(
            name in headers
            for name in ("cf-connecting-ip", "cf-ray", "x-forwarded-for", "forwarded")
        ):
            raise HTTPException(403, "proxy")
        origin = local
    elif public_origin and f"https://{host}" == public_origin:
        if headers.getlist("x-forwarded-proto") != ["https"]:
            raise HTTPException(403, "https_required")
        origin = public_origin
    else:
        raise HTTPException(403, "host")
    if (
        request.scope["type"] == "websocket"
        or request.scope.get("method") == "POST"
        or "origin" in headers
    ) and headers.getlist("origin") != [origin]:
        raise HTTPException(403, "origin")
    request.state.origin = origin
    request.state.remote = origin != local
    request.state.cookie = (
        "__Host-dotbridge"
        if request.state.remote
        else ("dotbridge" if port == 8765 else f"dotbridge-{port}")
    )
