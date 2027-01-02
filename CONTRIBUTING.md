# Contributing

Thanks for helping improve `mf_ai_service`.

## Development setup

Install the package with its dev tooling (this pulls the git-pinned
`mf_ai_engine`):

```bash
pip install -e ".[dev]"
```

## Before opening a pull request

Run the full local gate — lint (ruff), type-check (mypy), and the cloud-free test
suite with its 100% coverage gate — and make sure it is green:

```bash
make check
```

If you changed the repository's transaction behaviour, also run the opt-in
Firestore-emulator suite (needs the Google Cloud SDK's `cloud-firestore-emulator`),
which verifies the transaction isolation the fakes can't:

```bash
make test-integration
```

If you bumped the `mf_ai_engine` pin, run the opt-in contract test, which drives the
pipeline over the real engine to catch a processor-API change the faked suite can't:

```bash
make test-contract
```

If you changed the dependencies in `pyproject.toml`, regenerate the lockfile so
reproducible installs stay in step, and commit it alongside your change:

```bash
make lock
```

See the README's [Development](README.md#development) section for the individual
`ruff` / `mypy` / `pytest` commands, and [DEPLOYMENT.md](DEPLOYMENT.md) for how CI
(GitHub Actions + Cloud Build) runs these same checks.
