"""Cross-cutting ASGI middleware, registered by the app factory.

:class:`RequestIdMiddleware` assigns every request a correlation id (honouring an
inbound ``X-Request-Id`` when the caller sets one, otherwise minting a UUID4),
binds it on the request context so log records carry it (see
:mod:`mf_ai_service.core.context`), and echoes it back on the response so the
caller can correlate too.

It is written as a **pure ASGI** middleware rather than a Starlette
``BaseHTTPMiddleware``: the latter runs the downstream app in a separate task, so
a :class:`~contextvars.ContextVar` set in it does not reliably reach the endpoint
(or the sync-route threadpool). Setting the context inline in the one ASGI call,
as here, propagates it to everything the request runs — the route, and the
AnyIO-copied worker thread a sync route runs in.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.datastructures import Headers, MutableHeaders

from mf_ai_service.core.context import request_id_scope, resolve_request_id

if TYPE_CHECKING:  # type-checker only; ASGI types used in annotations
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: Header the request id is read from (if the caller sets one) and always written
#: back on. The de-facto standard correlation header.
REQUEST_ID_HEADER = "X-Request-Id"


class RequestIdMiddleware:
    """Bind a per-request correlation id and echo it on the response.

    See the module docstring for why this is pure ASGI rather than
    ``BaseHTTPMiddleware``.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        # Non-HTTP scopes (lifespan, websocket) carry no request to tag; pass
        # them through untouched.
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        inbound = Headers(scope=scope).get(REQUEST_ID_HEADER)
        request_id = resolve_request_id(inbound)

        async def send_with_request_id(message: Message) -> None:
            # Stamp the id on the response headers as they go out (the one place
            # the response's start message is available to mutate).
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        # Bind for the whole downstream call so every log record emitted while
        # serving the request carries the id; the scope resets it afterwards.
        with request_id_scope(request_id):
            await self.app(scope, receive, send_with_request_id)


__all__ = ["RequestIdMiddleware", "REQUEST_ID_HEADER"]
