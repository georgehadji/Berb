"""Basic token authentication middleware."""

from __future__ import annotations

import hmac
from collections.abc import Iterable
from urllib.parse import parse_qs, urlsplit

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


class TokenAuthMiddleware:
    """Optional bearer-token authentication.

    Pure ASGI middleware — not ``BaseHTTPMiddleware``. Starlette only routes
    ``scope["type"] == "http"`` through ``BaseHTTPMiddleware``, which silently
    let every WebSocket connection through unauthenticated even when a token
    was configured. Implementing ``__call__`` directly lets this middleware
    see and reject "websocket" scopes too.

    If *token* is empty, all requests are allowed (no-op).
    """

    # Paths that never require auth. /docs and /openapi.json are deliberately
    # NOT exempt: they expose the full API surface and must be gated like any
    # other route when a token is configured.
    EXEMPT_PATHS = frozenset({"/api/health"})

    def __init__(self, app: ASGIApp, token: str = "") -> None:
        self.app = app
        self._token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or not self._token:
            await self.app(scope, receive, send)
            return

        path = scope["path"]
        if path in self.EXEMPT_PATHS or path.startswith("/static"):
            await self.app(scope, receive, send)
            return

        token = self._extract_token(scope)
        if hmac.compare_digest(token, self._token):
            await self.app(scope, receive, send)
            return

        if scope["type"] == "websocket":
            await self._reject_websocket(receive, send)
        else:
            await self._reject_http(scope, receive, send)

    @staticmethod
    def _extract_token(scope: Scope) -> str:
        if scope["type"] == "websocket":
            query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
            return query.get("token", [""])[0]
        headers = dict(scope.get("headers") or ())
        auth_header = headers.get(b"authorization", b"").decode("latin-1")
        return auth_header.removeprefix("Bearer ").strip()

    @staticmethod
    async def _reject_websocket(receive: Receive, send: Send, code: int = 4401) -> None:
        # Per the ASGI websocket protocol, the handshake's "websocket.connect"
        # message must be consumed before the connection can be closed.
        message = await receive()
        if message["type"] == "websocket.connect":
            await send({"type": "websocket.close", "code": code})

    @staticmethod
    async def _reject_http(scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse({"detail": "Unauthorized"}, status_code=401)
        await response(scope, receive, send)


class OriginCheckMiddleware:
    """Refuse requests that a page of another website sends to this server.

    CORS only stops such a page from *reading* HTTP responses. Browsers still
    send its body-less POSTs and file uploads, and CORS does not cover
    WebSockets at all, so any site the user visits could read run data from
    ``/ws/events`` or stop a run on a local server that has no token.

    Clients that are not browsers send no Origin header and are unaffected.
    Local pages (the Vite dev server on another port) stay allowed.
    """

    _LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

    def __init__(self, app: ASGIApp, allowed_origins: Iterable[str] = ()) -> None:
        self.app = app
        self._allowed = frozenset(allowed_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or self._is_allowed(scope):
            await self.app(scope, receive, send)
        elif scope["type"] == "websocket":
            await TokenAuthMiddleware._reject_websocket(receive, send, code=4403)
        else:
            response = JSONResponse({"detail": "Cross-origin request refused"}, status_code=403)
            await response(scope, receive, send)

    def _is_allowed(self, scope: Scope) -> bool:
        headers = dict(scope.get("headers") or ())
        origin = headers.get(b"origin", b"").decode("latin-1")
        if not origin or origin in self._allowed:
            return True
        try:
            parts = urlsplit(origin)
        except ValueError:
            return False
        host = headers.get(b"host", b"").decode("latin-1")
        return parts.hostname in self._LOCAL_HOSTS or (bool(host) and parts.netloc == host)
