"""Tests for the service's logging configuration.

``configure_logging`` attaches a single stdout handler to the ``mf_ai_service``
logger at INFO so background-job records actually emit (uvicorn leaves the root
logger without one). The app configures logging at import, so these tests reset
the module flag and the namespace logger's state first, then restore it, to drive
both the first-call and already-configured paths without leaking into other tests.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest

from mf_ai_service.core import logging as svc_logging
from mf_ai_service.core.context import RequestIdFilter, request_id_scope
from mf_ai_service.core.logging import JsonFormatter, configure_logging


@pytest.fixture
def fresh_logging() -> Iterator[logging.Logger]:
    """Yield the ``mf_ai_service`` logger reset to unconfigured, restoring after."""
    logger = logging.getLogger("mf_ai_service")
    saved_flag = svc_logging._configured
    saved_handlers = logger.handlers[:]
    saved_level = logger.level
    svc_logging._configured = False
    logger.handlers[:] = []
    try:
        yield logger
    finally:
        svc_logging._configured = saved_flag
        logger.handlers[:] = saved_handlers
        logger.setLevel(saved_level)


def test_configure_logging_attaches_one_stdout_handler_at_info(
    fresh_logging: logging.Logger,
) -> None:
    configure_logging()
    assert fresh_logging.level == logging.INFO
    assert len(fresh_logging.handlers) == 1
    handler = fresh_logging.handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    # The handler carries the request-id filter (so every record gets a request_id)
    # and, by default, the human-readable text formatter (not JSON).
    assert any(isinstance(f, RequestIdFilter) for f in handler.filters)
    assert isinstance(handler.formatter, logging.Formatter)
    assert not isinstance(handler.formatter, JsonFormatter)
    # Propagation stays on, so root-based capture (e.g. caplog) still sees records.
    assert fresh_logging.propagate is True


def test_configure_logging_is_idempotent(
    fresh_logging: logging.Logger,
) -> None:
    # Only the first call installs a handler; a second is a no-op, so building
    # several apps in one process never stacks duplicate handlers.
    configure_logging()
    configure_logging()
    assert len(fresh_logging.handlers) == 1


# Window (seconds) the thread-safety test below holds the configure body open via
# an injected sleep, so the check-and-set straddles a scheduler yield. With the
# lock exactly one handler is attached regardless; without it every racing thread
# would clear the `if _configured` check before any set and attach its own — which
# is what this would then catch. Raise it if the test ever flakes on a loaded box.
_RACE_WINDOW_SECONDS = 0.02


def test_configure_logging_is_thread_safe(
    fresh_logging: logging.Logger, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Concurrent first calls (several apps built at once) must still install a
    # single handler. Inject a sleep into the configure body — only for this
    # function's own formatter, so unrelated logging is untouched — to force the
    # check-then-set race open, then race many threads through configure_logging.
    # The lock serialises them so exactly one wins; without it all would.
    our_format = svc_logging._TEXT_FORMAT
    real_formatter = logging.Formatter

    def slow_formatter(
        fmt: str | None = None, *args: object, **kwargs: object
    ) -> logging.Formatter:
        if fmt == our_format:
            time.sleep(_RACE_WINDOW_SECONDS)
        return real_formatter(fmt, *args, **kwargs)

    monkeypatch.setattr(logging, "Formatter", slow_formatter)

    n = 16
    barrier = threading.Barrier(n)

    def worker() -> None:
        barrier.wait()  # release all threads into configure_logging together
        configure_logging()

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Exactly one handler despite the N-way race.
    assert len(fresh_logging.handlers) == 1


# --- format selection + request id in records --------------------------------


def test_configure_logging_json_format_installs_json_formatter(
    fresh_logging: logging.Logger,
) -> None:
    # With json_format=True the handler serialises records as JSON (for a
    # structured-logging backend), rather than the text format.
    configure_logging(json_format=True)
    assert isinstance(fresh_logging.handlers[0].formatter, JsonFormatter)


def test_text_handler_formats_with_the_bound_request_id(
    fresh_logging: logging.Logger,
) -> None:
    # The text handler stamps and renders the current request id: the unset
    # sentinel when none is bound, and the bound id within a request_id_scope — so
    # a log line can be traced to its request.
    configure_logging()
    handler = fresh_logging.handlers[0]

    def rendered(message: str) -> str:
        record = logging.LogRecord(
            "mf_ai_service.jobs", logging.INFO, "f", 1, message, None, None
        )
        for flt in handler.filters:
            # handler.filters is typed as a union that includes plain callables
            # (no .filter method); ours are RequestIdFilter instances — same reason
            # the formatter line below is ignored.
            flt.filter(record)  # type: ignore[union-attr]
        return handler.formatter.format(record)  # type: ignore[union-attr]

    assert "[-]" in rendered("no request bound")
    with request_id_scope("req-77"):
        assert "[req-77]" in rendered("inside a request")


def test_json_formatter_emits_structured_fields() -> None:
    # One JSON object per record, carrying the fields Cloud Logging indexes on:
    # `severity` (so level filtering works) and an RFC 3339 UTC `time`, with the
    # message's args interpolated and no exc_info when the record has none.
    record = logging.LogRecord(
        "mf_ai_service.jobs", logging.WARNING, "f", 1, "batch %s done", ("b1",), None
    )
    record.__dict__["request_id"] = "req-9"
    payload = json.loads(JsonFormatter().format(record))
    assert payload["severity"] == "WARNING"
    assert payload["logger"] == "mf_ai_service.jobs"
    assert payload["request_id"] == "req-9"
    assert payload["message"] == "batch b1 done"
    # `time` is timezone-aware UTC in RFC 3339 form, so Cloud Logging parses it as
    # the entry timestamp (a naive/local value would be ignored).
    parsed = datetime.fromisoformat(payload["time"])
    assert parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0)
    assert "exc_info" not in payload


def test_json_formatter_includes_the_traceback_when_present() -> None:
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        record = logging.LogRecord(
            "x", logging.ERROR, "f", 1, "oops", None, sys.exc_info()
        )
    record.__dict__["request_id"] = "req-e"
    payload = json.loads(JsonFormatter().format(record))
    assert "RuntimeError: boom" in payload["exc_info"]


def test_json_formatter_defaults_missing_request_id_to_sentinel() -> None:
    # A record that never passed through the filter (so has no request_id attr)
    # still formats, defaulting the field to the unset sentinel.
    record = logging.LogRecord("x", logging.INFO, "f", 1, "m", None, None)
    assert json.loads(JsonFormatter().format(record))["request_id"] == "-"
