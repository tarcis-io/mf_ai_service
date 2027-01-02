"""Tests for the request-id ASGI middleware.

Driven through a real app (the `/health` route needs no backend), asserting the
``X-Request-Id`` response header the middleware writes. Entering the ``TestClient``
as a context manager runs the lifespan (a non-HTTP scope), exercising the
middleware's pass-through branch as well as the HTTP path.
"""

from __future__ import annotations

import asyncio
import uuid

from fastapi.testclient import TestClient

from mf_ai_service import create_app
from mf_ai_service.api.middleware import REQUEST_ID_HEADER, RequestIdMiddleware


def test_generates_request_id_when_absent() -> None:
    # No inbound X-Request-Id: the middleware mints a UUID4 and echoes it back, so
    # every response is correlatable even when the caller sends none. The `with`
    # runs the lifespan scope too (the middleware's non-HTTP pass-through).
    with TestClient(create_app()) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    assert uuid.UUID(resp.headers[REQUEST_ID_HEADER]).version == 4


def test_echoes_inbound_request_id() -> None:
    # A caller-supplied correlation id is adopted and echoed, so both sides' logs
    # line up on the same id.
    with TestClient(create_app()) as client:
        resp = client.get("/health", headers={REQUEST_ID_HEADER: "trace-abc"})
    assert resp.headers[REQUEST_ID_HEADER] == "trace-abc"


def test_blank_inbound_request_id_is_replaced_with_a_generated_one() -> None:
    # A blank/whitespace-only inbound id is treated as absent: the middleware
    # replaces it with a fresh UUID4 rather than echoing an empty header.
    with TestClient(create_app()) as client:
        resp = client.get("/health", headers={REQUEST_ID_HEADER: "   "})
    assert uuid.UUID(resp.headers[REQUEST_ID_HEADER]).version == 4


def test_every_request_gets_a_distinct_generated_id() -> None:
    # Two id-less requests get two different generated ids (the contextvar is
    # per-request, not a shared/leaked value).
    with TestClient(create_app()) as client:
        first = client.get("/health").headers[REQUEST_ID_HEADER]
        second = client.get("/health").headers[REQUEST_ID_HEADER]
    assert first != second


def test_non_http_scope_passes_through_untouched() -> None:
    # A non-HTTP scope (lifespan, websocket) carries no request to tag, so the
    # middleware forwards it to the app unchanged rather than trying to resolve or
    # echo an id. Driven directly with a stub app for a deterministic check.
    seen: list[str] = []

    async def downstream(scope: dict, receive: object, send: object) -> None:
        seen.append(scope["type"])

    async def receive() -> dict:  # pragma: no cover - never awaited by the branch
        return {"type": "lifespan.startup"}

    async def send(message: object) -> None:  # pragma: no cover - never called
        return None

    mw = RequestIdMiddleware(downstream)
    asyncio.run(mw({"type": "lifespan"}, receive, send))
    assert seen == ["lifespan"]
