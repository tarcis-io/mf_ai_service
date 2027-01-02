"""Tests for the request-id context (``mf_ai_service.core.context``).

The contextvar, its scope, the inbound-id resolver, and the logging filter are
stdlib-only and exercised directly here; the HTTP wiring that sets them is covered
in ``test_middleware.py``.
"""

from __future__ import annotations

import logging
import uuid

from mf_ai_service.core.context import (
    REQUEST_ID_UNSET,
    RequestIdFilter,
    get_request_id,
    request_id_scope,
    resolve_request_id,
)


def test_resolve_prefers_inbound_trimmed() -> None:
    # A caller-supplied correlation id is honoured, with surrounding whitespace
    # stripped (but interior content kept).
    assert resolve_request_id("  trace-1  ") == "trace-1"


def test_resolve_caps_overlong_inbound() -> None:
    # An over-long inbound id is truncated so it can't bloat every log line or the
    # echoed response header.
    assert resolve_request_id("x" * 500) == "x" * 128


def test_resolve_generates_uuid4_when_absent_or_blank() -> None:
    # A missing, empty, or whitespace-only inbound id yields a fresh UUID4, so
    # every request has exactly one non-empty id.
    for value in (None, "", "   "):
        generated = resolve_request_id(value)
        assert uuid.UUID(generated).version == 4


def test_scope_binds_and_resets() -> None:
    assert get_request_id() == REQUEST_ID_UNSET  # unset by default
    with request_id_scope("req-1"):
        assert get_request_id() == "req-1"
    assert get_request_id() == REQUEST_ID_UNSET  # reset on exit


def test_scope_restores_previous_value_when_nested() -> None:
    # Reset restores the enclosing scope's value (via the saved token), not the
    # bare sentinel — so a nested bind doesn't clobber an outer one.
    with request_id_scope("outer"):
        with request_id_scope("inner"):
            assert get_request_id() == "inner"
        assert get_request_id() == "outer"


def test_filter_stamps_current_request_id() -> None:
    record = logging.LogRecord("n", logging.INFO, "f", 1, "m", None, None)
    with request_id_scope("req-2"):
        assert RequestIdFilter().filter(record) is True
        assert record.__dict__["request_id"] == "req-2"


def test_filter_uses_sentinel_when_unbound() -> None:
    # A record emitted with no request id bound still gets the attribute (so the
    # formatters never trip on a missing field), carrying the unset sentinel.
    record = logging.LogRecord("n", logging.INFO, "f", 1, "m", None, None)
    assert RequestIdFilter().filter(record) is True
    assert record.__dict__["request_id"] == REQUEST_ID_UNSET
