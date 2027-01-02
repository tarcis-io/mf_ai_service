"""Logging configuration for the service.

The background jobs (the processing pipeline and the finaliser) log their
progress through the ``mf_ai_service`` logger namespace *after* the HTTP response
is sent — so those records are the main trace of what a job actually did. Under
uvicorn's default configuration the root logger has no handler, so records at
INFO fall through to Python's last-resort handler, which emits only WARNING and
above: the happy-path lifecycle logs ("running pipeline", "job finished") would
silently vanish.

:func:`configure_logging` fixes that by attaching one stream handler to the
``mf_ai_service`` logger at INFO. It is idempotent and targets only this package's
namespace, so it neither stacks duplicate handlers nor disturbs uvicorn's own
loggers or the root logger (propagation is left on, so test log capture — which
reads via the root logger — still sees the records). It is called from
:func:`~mf_ai_service.app.create_app`, which runs for both entry points
(``uvicorn mf_ai_service:app`` and ``python -m mf_ai_service``).

Every record carries the current request id (via the
:class:`~mf_ai_service.core.context.RequestIdFilter` on the handler), so a job's
logs can be traced back to the request that started it. The handler's format is
chosen by :func:`~mf_ai_service.app.create_app` from ``MF_AI_SERVICE_LOG_FORMAT``:
``text`` (the readable default) or ``json`` (one JSON object per record, for a
structured-logging backend like Cloud Logging).
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from datetime import UTC, datetime

from mf_ai_service.core.context import REQUEST_ID_UNSET, RequestIdFilter

#: The namespace the service's deliberate background-job loggers live under. They
#: take stable names — ``mf_ai_service.jobs`` / ``mf_ai_service.process``, set at
#: their modules rather than ``__name__`` — so the hierarchy an operator filters on
#: is decoupled from the package layout; configuring this parent configures them all.
_LOGGER_NAMESPACE = "mf_ai_service"

#: The human-readable handler format. Includes the request id (stamped on every
#: record by :class:`RequestIdFilter`) so a line can be traced to its request.
_TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s [%(request_id)s]: %(message)s"

#: Serialises the check-and-set in :func:`configure_logging` so two threads building
#: apps at once (a threaded test harness) still install exactly one handler.
_configure_lock = threading.Lock()

#: True once the handler is attached; the flag that makes :func:`configure_logging`
#: idempotent, so repeated builds (per ``create_app``, a reload) never stack handlers.
_configured = False


class JsonFormatter(logging.Formatter):
    """Format a record as one JSON object, for a structured-logging backend.

    Emits the fields Cloud Logging reads to index a record: ``severity`` (Python
    level names — INFO/WARNING/ERROR/… — are valid Cloud Logging severities, and
    it keys the entry's level off ``severity``, not a ``level`` field) and ``time``
    (an RFC 3339 UTC timestamp parsed as the entry's own time, rather than the
    default :meth:`logging.Formatter.formatTime` local-time string Cloud Logging
    ignores — leaving it to fall back to ingestion time). Plus the logger name, the
    request id, the (arg-interpolated) message, and the formatted traceback when
    the record carries exception info. ``request_id`` is read defensively (a record
    that somehow bypassed :class:`RequestIdFilter` still formats) and falls back to
    the unset sentinel.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            # Cloud Logging sets the entry's level from `severity` (not `level`);
            # Python's level names map onto its severities one-for-one.
            "severity": record.levelname,
            # RFC 3339 UTC, from the record's own creation time, so Cloud Logging
            # uses it as the entry timestamp instead of ingestion time (which the
            # default local-time formatTime, unrecognised as a timestamp, causes).
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "logger": record.name,
            "request_id": getattr(record, "request_id", REQUEST_ID_UNSET),
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload)


def configure_logging(level: int = logging.INFO, *, json_format: bool = False) -> None:
    """Attach a stdout handler to the ``mf_ai_service`` logger at ``level``.

    The handler carries a :class:`~mf_ai_service.core.context.RequestIdFilter` (so
    every record gets a ``request_id``) and formats as JSON when ``json_format``
    is set, otherwise as :data:`_TEXT_FORMAT`. Idempotent and thread-safe: only
    the first call installs the handler, held under a lock so concurrent first
    calls still install exactly one — so the format is fixed by whichever build
    configures logging first. See the module docstring for why this is needed and
    why propagation is left on.
    """
    global _configured
    with _configure_lock:
        if _configured:
            return
        logger = logging.getLogger(_LOGGER_NAMESPACE)
        logger.setLevel(level)
        handler = logging.StreamHandler(sys.stdout)
        handler.addFilter(RequestIdFilter())
        formatter: logging.Formatter = (
            JsonFormatter() if json_format else logging.Formatter(_TEXT_FORMAT)
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)
        _configured = True


__all__ = ["configure_logging", "JsonFormatter"]
