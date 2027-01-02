# Developer convenience targets. Install the dev tooling first:
#     make install        # = python -m pip install -e ".[dev]"
#
# `make check` runs lint, type-check, and tests together.
# `make run` starts the service locally with auto-reload.
# `make test-integration` runs the opt-in Firestore-emulator tests (needs gcloud).
#
# PYTHON selects the interpreter for every target, so install and the import
# guard always use the *same* one. It defaults to python, falling back to
# python3 (whichever is on PATH). Override it to target a specific env, e.g.
#     make install PYTHON=.venv/bin/python

PYTHON ?= $(shell command -v python || command -v python3)

ifeq ($(strip $(PYTHON)),)
$(error No python3/python found on PATH — install Python or pass PYTHON=/path/to/python)
endif

.PHONY: help install lock sync run test test-integration test-contract lint format typecheck check _require-install _require-uv

help:  ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  %-12s %s\n", $$1, $$2}'

install:  ## Editable install with dev extras (pulls mf_ai_engine from the git pin)
	$(PYTHON) -m pip install -e ".[dev]"

# Reproducible installs via uv (https://docs.astral.sh/uv). `pyproject.toml` keeps
# abstract version ranges (so the floors stay meaningful); `uv.lock` pins the exact
# resolved graph — including the git-pinned mf_ai_engine — so every environment
# installs byte-identical dependencies. Regenerate the lock with `make lock` whenever
# the dependencies in pyproject.toml change, and commit it. `make install` (plain
# pip, editable) stays the quick path for day-to-day dev; `make sync` is the
# reproducible one for CI and release builds.
_require-uv:
	@command -v uv >/dev/null 2>&1 \
		|| { echo "uv not found — install it: https://docs.astral.sh/uv/getting-started/installation/"; exit 1; }

lock: _require-uv  ## Resolve dependencies into uv.lock (commit it); needs uv
	uv lock

sync: _require-uv  ## Install exactly what uv.lock pins into .venv (frozen); needs uv
	uv sync --frozen --extra dev

run:  ## Run the service locally with auto-reload
	$(PYTHON) -m uvicorn mf_ai_service:app --reload

# typecheck and tests import mf_ai_service and mf_ai_engine, so the package must be
# installed first (`make install`). This guard fails fast with that hint
# instead of a confusing ModuleNotFoundError on a fresh checkout. It uses the
# same $(PYTHON) as `install`, so a pip/python interpreter mismatch can't make
# it misfire after a successful install.
_require-install:
	@$(PYTHON) -c "import mf_ai_service, mf_ai_engine" 2>/dev/null \
		|| { echo "mf_ai_service / mf_ai_engine not importable — run 'make install' first (same interpreter: $(PYTHON))."; exit 1; }

test: _require-install  ## Run the test suite (with coverage)
	$(PYTHON) -m pytest

# Host:port the local Firestore emulator binds for `make test-integration`.
# Override for a busy port, e.g. `make test-integration FIRESTORE_HOST=localhost:8099`.
FIRESTORE_HOST ?= localhost:8080

# Opt-in Firestore-emulator integration tests (tests/test_firestore_integration.py) —
# the only thing that exercises real transaction isolation, which the default suite's
# fake can't (see that module's docstring). Boots the emulator, points the tests at it
# via FIRESTORE_EMULATOR_HOST, and tears it down afterwards (on success, failure, or
# Ctrl-C). Deliberately NOT part of `make check`: it needs gcloud's
# cloud-firestore-emulator component, so keeping it separate leaves the default,
# cloud-free suite runnable anywhere. Coverage is off here (--no-cov) — this one module
# can't meet the 100% gate, which is the full suite's job, not this target's.
test-integration: _require-install  ## Run Firestore-emulator integration tests (needs gcloud + cloud-firestore-emulator)
	@command -v gcloud >/dev/null 2>&1 || { \
	    echo "gcloud not found. Install the Google Cloud SDK, then:"; \
	    echo "    gcloud components install cloud-firestore-emulator"; \
	    exit 1; \
	}
	@echo "Starting the Firestore emulator on $(FIRESTORE_HOST)..."
	@host='$(FIRESTORE_HOST)'; \
	    port=$${host##*:}; \
	    log=/tmp/mf_ai_service-firestore-emulator.log; \
	    gcloud emulators firestore start --host-port="$$host" >"$$log" 2>&1 & \
	    wrapper_pid=$$!; \
	    trap 'kill $$wrapper_pid 2>/dev/null || true; lsof -ti tcp:$$port 2>/dev/null | xargs kill 2>/dev/null || true' EXIT INT TERM; \
	    printf 'Waiting for it to accept connections'; \
	    ready=; \
	    for _ in $$(seq 1 30); do \
	        kill -0 $$wrapper_pid 2>/dev/null || break; \
	        if curl -sf "http://$$host/" >/dev/null 2>&1; then ready=1; break; fi; \
	        printf '.'; sleep 1; \
	    done; \
	    echo; \
	    if [ -z "$$ready" ]; then \
	        echo "Firestore emulator did not come up — last lines of $$log:"; \
	        tail -n 20 "$$log"; \
	        exit 1; \
	    fi; \
	    FIRESTORE_EMULATOR_HOST="$$host" $(PYTHON) -m pytest --no-cov tests/test_firestore_integration.py; \
	    status=$$?; \
	    exit $$status

# Opt-in mf_ai_engine contract test (tests/test_engine_contract.py) — the only thing
# that runs the pipeline over the REAL engine processors (the default suite fakes
# them), so an engine bump that changed the AnnotationProcessor / AbundanceProcessor
# API is caught here, not in production. Deliberately NOT part of `make check`: it pins
# the service against whatever engine commit is installed, so run it when bumping the
# engine pin. RUN_ENGINE_CONTRACT enables the otherwise-skipped module; coverage is
# off (--no-cov) — the 100% gate is the full suite's job, not this one's.
test-contract: _require-install  ## Run the mf_ai_engine contract test (uses the real engine)
	RUN_ENGINE_CONTRACT=1 $(PYTHON) -m pytest --no-cov tests/test_engine_contract.py

lint:  ## Lint with ruff
	$(PYTHON) -m ruff check .

# Opt-in formatter, deliberately NOT part of `make check`: the tree uses manual
# line-wrapping that `ruff format` would collapse, so adopting it is a one-time
# reflow to decide on, not a silent gate. Run it, review the diff, then wire
# `ruff format --check .` into `lint` if you want it enforced.
format:  ## Auto-format the tree with ruff (optional; not gated by `make check`)
	$(PYTHON) -m ruff format .

typecheck: _require-install  ## Type-check with mypy
	$(PYTHON) -m mypy

check: lint typecheck test  ## Run lint, type-check, and tests
