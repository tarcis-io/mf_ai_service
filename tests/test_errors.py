"""Tests for the domain-error → HTTP mapping (``api/errors.py``).

``register_exception_handlers`` wires each repository/storage domain error to a
status and a ``{"detail": "<prefix>: <exc>"}`` body. These pin the whole mapping
on a throwaway app (no routes of the service, no backends), so a dropped or
mis-statused handler fails here rather than only surfacing through some route.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mf_ai_service.api.errors import register_exception_handlers
from mf_ai_service.repository import (
    BatchNotConfirmableError,
    BatchNotFoundError,
    BatchNotProcessableError,
    DuplicateBatchNameError,
)
from mf_ai_service.storage import ObjectNotFoundError

# Every domain error the repository/storage raise and the HTTP layer must map.
_DOMAIN_ERRORS = [
    BatchNotFoundError,
    DuplicateBatchNameError,
    ObjectNotFoundError,
    BatchNotProcessableError,
    BatchNotConfirmableError,
]


def test_registers_a_handler_for_every_domain_error() -> None:
    # Each domain error must be wired, so none ever escapes as an unhandled 500.
    # Asserting the whole set catches a handler dropped in a future edit.
    app = FastAPI()
    register_exception_handlers(app)
    assert set(_DOMAIN_ERRORS) <= set(app.exception_handlers)


@pytest.mark.parametrize(
    ("exception", "expected_status", "expected_detail"),
    [
        (BatchNotFoundError("b1"), 404, "Batch not found: b1"),
        (DuplicateBatchNameError("dup"), 409, "Batch name already in use: dup"),
        (ObjectNotFoundError("b1/f.csv"), 404, "File not found: b1/f.csv"),
        (BatchNotProcessableError("b1"), 409, "Batch is not processable: b1"),
        (
            BatchNotConfirmableError("b1"),
            409,
            "Batch upload is not confirmable: b1",
        ),
    ],
)
def test_domain_error_maps_to_status_and_detail(
    exception: Exception, expected_status: int, expected_detail: str
) -> None:
    # End to end: a route that raises the domain error yields the mapped status and
    # a {"detail": "<prefix>: <exc>"} body. Pins each prefix and status so the
    # contract can't drift silently. A throwaway route keeps this independent of the
    # service's own routes.
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/boom")
    def boom() -> None:
        raise exception

    resp = TestClient(app).get("/boom")
    assert resp.status_code == expected_status
    assert resp.json() == {"detail": expected_detail}
