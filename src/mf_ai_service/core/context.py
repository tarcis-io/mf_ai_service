"""Per-request context carried across the async boundary — the request id.

A request id (a correlation id) is assigned to every inbound request by the
:func:`~mf_ai_service.api.middleware.request_id_middleware` and stored in a
:class:`~contextvars.ContextVar` here, so any log record emitted while handling
that request — on the event loop, in the sync-route threadpool (AnyIO copies the
context into the worker thread), or in a background job that re-binds it — can be
tagged with it. That is what lets an operator stitch a request together with the
*post-response* processing it kicked off (see :func:`request_id_scope`, used by
the ``/process`` background job).

The pieces are kept here, dependency-free (stdlib only), rather than in
:mod:`mf_ai_service.core.logging`: the logging config imports
:class:`RequestIdFilter` from here, and the HTTP middleware and the background
job import :func:`request_id_scope` / :func:`get_request_id` — so the context
plumbing has one home and no module has to import the web layer to use it.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

#: Value a log record carries when no request id is bound — a background job that
#: did not re-bind one, or a record emitted outside any request. A single
#: non-empty sentinel keeps the log field present and aligned rather than blank.
REQUEST_ID_UNSET = "-"

#: Cap on an id accepted from the inbound header, so a pathological multi-KB value
#: can't bloat every log line or the echoed response header. A generated id (a
#: UUID4) is well under this; a caller's own trace id normally is too.
_MAX_REQUEST_ID_LENGTH = 128

#: The current request's id. Context-local, so concurrent requests never see each
#: other's value; the default is used until the middleware binds one.
_request_id: ContextVar[str] = ContextVar("request_id", default=REQUEST_ID_UNSET)


def resolve_request_id(inbound: str | None) -> str:
    """Return the id to use for a request: the caller's, trimmed/capped, else fresh.

    An upstream caller (the ``mf_ai_app`` backend, a gateway) may pass its own
    correlation id so the two sides' logs line up; it is honoured when present —
    trimmed, and truncated to :data:`_MAX_REQUEST_ID_LENGTH`. A missing, blank, or
    whitespace-only value yields a fresh UUID4 instead, so every request has
    exactly one non-empty id whether or not the caller supplied one.
    """
    if inbound is not None:
        trimmed = inbound.strip()[:_MAX_REQUEST_ID_LENGTH]
        if trimmed:
            return trimmed
    return str(uuid.uuid4())


def get_request_id() -> str:
    """Return the request id bound to the current context (or the unset sentinel)."""
    return _request_id.get()


@contextmanager
def request_id_scope(request_id: str) -> Iterator[None]:
    """Bind ``request_id`` for the duration of the ``with`` block, then restore.

    Used where a request id must be carried into work that runs in a *fresh*
    context — the ``/process`` background job, which executes after the response
    (so the middleware's binding is already gone): the route captures the id and
    the job re-binds it here, so the pipeline's and finaliser's log records carry
    the originating request's id. Restoring on exit (via the saved token) keeps a
    reused worker thread from leaking the id into the next task.
    """
    token = _request_id.set(request_id)
    try:
        yield
    finally:
        _request_id.reset(token)


class RequestIdFilter(logging.Filter):
    """Logging filter that stamps the current request id onto every record.

    Attached to the service's log handler (see
    :func:`~mf_ai_service.core.logging.configure_logging`), so ``request_id`` is
    always present on records that reach it — both formatters below reference it,
    and a record emitted with no request id bound gets :data:`REQUEST_ID_UNSET`
    rather than a missing attribute that would break formatting.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        # Write through __dict__ (not ``record.request_id = ...``): LogRecord does
        # not declare the attribute, so a plain assignment fails the strict type
        # check, while the %-style formatter reads fields from __dict__ anyway.
        record.__dict__["request_id"] = get_request_id()
        return True


__all__ = [
    "REQUEST_ID_UNSET",
    "resolve_request_id",
    "get_request_id",
    "request_id_scope",
    "RequestIdFilter",
]
