# mf_ai_service

[![CI](https://github.com/tarcis-io/mf_ai_service/actions/workflows/check.yml/badge.svg)](https://github.com/tarcis-io/mf_ai_service/actions/workflows/check.yml)

The **MassFlow AI Service** — a [FastAPI](https://fastapi.tiangolo.com/) service for
metabolomics batch processing powered by the [MassFlow AI Engine](https://github.com/tarcis-io/mf_ai_engine).

The engine is the core; `mf_ai_service` depends on it and serves it, staying a thin,
well-structured HTTP boundary so endpoints can be added over time without
reshaping the project.

## Install

From the package directory (editable install for development):

```bash
pip install -e .
```

With the developer tooling (pytest / ruff / mypy / httpx):

```bash
pip install -e ".[dev]"
```

`mf_ai_engine` is pinned to a specific `main` commit in `pyproject.toml`, so builds
are reproducible; bump the pin to adopt a newer engine.

## Run

```bash
mf-ai-service                       # the installed console script
python -m mf_ai_service             # equivalently, as a module
uvicorn mf_ai_service:app --reload  # or drive uvicorn directly, with auto-reload
```

The server binds to `MF_AI_SERVICE_HOST`:`MF_AI_SERVICE_PORT` (default
`0.0.0.0:8000`). Interactive API docs are served at `/docs` and the OpenAPI
schema at `/openapi.json`.

## Deployment

`mf_ai_service` deploys to **Google Cloud Run** from source, with a **Google Cloud
Build** pipeline (`cloudbuild.yaml`) that runs every check and then deploys on
green. See [DEPLOYMENT.md](DEPLOYMENT.md) for the full steps, the CPU-allocation
and threadpool notes, and the CI/CD setup.

## Security

**This service performs no authentication of its own and must not be exposed
directly to the public internet.** It runs behind a trusted boundary (the
`mf_ai_app` backend) that authenticates end users and sets `X-User-Id`. The full
security model — the trust boundary, how to enforce it on Cloud Run, and how to
report a vulnerability — is in [SECURITY.md](SECURITY.md).

## Endpoints

### `GET /info`

The identity of the service and the `mf_ai_engine` it runs against — one block
each, same shape:

```json
{
  "mf_ai_service": {
    "name": "mf_ai_service",
    "display_name": "MassFlow AI Service",
    "version": "0.1.0",
    "description": "A FastAPI service for metabolomics batch processing powered by the MassFlow AI Engine.",
    "author": "Tarcisio Oliveira",
    "author_email": "t@rcis.io",
    "repository": "https://github.com/tarcis-io/mf_ai_service",
    "keywords": ["ai", "gnps", "metabolomics", "mzmine", "service"]
  },
  "mf_ai_engine": {
    "name": "mf_ai_engine",
    "display_name": "MassFlow AI Engine",
    "version": "0.1.0",
    "description": "A reusable processors for MZmine + GNPS metabolomics batches.",
    "author": "Tarcisio Oliveira",
    "author_email": "t@rcis.io",
    "repository": "https://github.com/tarcis-io/mf_ai_engine",
    "keywords": ["ai", "engine", "gnps", "metabolomics", "mzmine"]
  }
}
```

Each block is read from that component's single source of truth — the service's
own installed package metadata (`pyproject.toml`, via `importlib.metadata`) and
the engine's own `mf_ai_engine.metadata` — so the two projects never disagree
about which build is deployed. Both are read once per process (cached), not on
every request. `display_name` is the only service field not taken from the package
metadata (it is fixed in code); `author`/`author_email` are the first author in
`pyproject.toml`. Run from an installed package to see real values; an uninstalled
source tree reports `version` `"0.0.0"` (see [Version](#version)).

### `GET /health`

A cheap liveness probe. Returns `200` with a fixed body as long as the process
is serving:

```json
{ "status": "ok" }
```

It deliberately touches no backend (Firestore, Cloud Storage, or the engine), so
it reports whether *this* instance is up and routing — not whether its
dependencies are reachable, so a transient backend blip can't make a healthy
instance fail its check. Point a Cloud Run / load-balancer liveness check here;
it needs no `X-User-Id`.

### `GET /ready`

A **readiness** probe (distinct from the liveness probe above). It does one cheap,
read-only round-trip to each backend — Firestore (via the repository) and Cloud
Storage — and returns `200` with `{ "status": "ready" }` when both answer, or
`503` when either does not:

```json
{ "status": "ready" }
```

Use it as a Cloud Run **startup** probe (and/or a readiness gate) so traffic is
held off an instance whose credentials are wrong, whose Firestore is unreachable,
or any of whose [composite indexes](#required-composite-indexes) are not built yet
— it probes **all three**, not just the one `GET /batches` uses — rather than the
first real request failing. Unlike `/health`, it reaches the backends, so don't
use it as the liveness check (a backend blip must not recycle a healthy instance).
It needs no `X-User-Id`.

### Observability: request IDs and structured logs

Every response carries an `X-Request-Id` header — the request's correlation id,
taken from an inbound `X-Request-Id` when the caller sets one (so an upstream
trace id flows through), otherwise a fresh UUID4. That id tags every log record
emitted while handling the request, **including the `/process` background job**
that runs after the response, so a batch's processing logs can be traced back to
the request that started it.

Logs go to stdout. Set `MF_AI_SERVICE_LOG_FORMAT=json` (see
[Configuration](#configuration)) in a structured-logging environment (Cloud Run /
Cloud Logging) to emit one JSON object per record — `severity`, `time` (RFC 3339
UTC), `logger`, `request_id`, `message`, and the traceback on errors — instead of
the human-readable `text` default. `severity` and `time` are the keys Cloud
Logging reads to set each entry's level and timestamp.

### Batches

CRUD over a **batch** — a unit of processing work owned by a user. Every batch
route requires an `X-User-Id` request header (this service is called by another
service, which identifies the end user that way); a request that omits it — or
sends it blank/whitespace-only, or longer than 255 characters — gets `422` (the
value is trimmed, so a blank id can never become a shared namespace, and the
length cap keeps a pathological header out of queries and logs). All operations
are scoped to that user: a batch id belonging to another user reads as `404`.

A batch has a server-assigned `id` (UUID4) and `created` timestamp, a `name`, a
`status`, an `error_message` (set only when `status` is `error`), and an
`updated` timestamp that tracks the last **status change** (it equals `created`
until the status first changes). The status moves through the lifecycle:

```
creating → created → processing → processed
       └───────┴──────────────┴──────────────→ error
```

A new batch is born `creating`. The later transitions are a convention, not an
enforced constraint. `name` must be unique **per user** (two different users may
use the same name, and uniqueness is case-sensitive); only `name` is mutable
through this API — all other fields are server-managed. Request bodies are
strict: an unknown field (including an attempt to set a server-managed one) is
rejected with `422`.

Uniqueness spans **every** status, so a batch that failed — one in `error`, or one
left `creating` because its upload never completed — keeps its name reserved. A
fresh `POST /batches` with that name returns `409` until the failed batch is
renamed (`PATCH /batches/{id}`) or deleted (`DELETE /batches/{id}`). This is
deliberate: the record (and any files it did upload) survives a failure so it can
be inspected or retried, rather than a same-name retry silently colliding with it.

| Method & path                        | Body              | Description                                                                                      |
| ------------------------------------ | ----------------- | ------------------------------------------------------------------------------------------------ |
| `POST /batches`                      | `{ "name" }`      | Create a batch; returns it plus signed upload URLs (see below). `409` if name taken.             |
| `POST /batches/{id}/complete`        | —                 | Confirm the uploads are done; moves the batch to `created` (see below). `404`/`409` per below.   |
| `GET /batches`                       | —                 | List the caller's batches, newest first.                                                         |
| `GET /batches/summary`               | —                 | Per-status batch counts + total storage used, for the caller.                                    |
| `GET /batches/{id}`                  | —                 | Fetch one batch. `404` if absent.                                                                |
| `GET /batches/{id}/files`            | —                 | List the batch's stored files. `404` if the batch is absent.                                     |
| `GET /batches/{id}/files/{filename}` | —                 | Download one stored file. `404` if the batch or file is absent.                                  |
| `GET /batches/{id}/files/archive`    | —                 | Download all stored files as one zip. `404` if the batch is absent.                              |
| `PATCH /batches/{id}`                | `{ "name" }`      | Rename. `404` if absent, `409` on duplicate name.                                                |
| `DELETE /batches/{id}`               | —                 | Delete the batch and its stored files. `404` if absent.                                          |
| `POST /process`                      | `{ "batch_id"? }` | Start processing a batch (see below). No `X-User-Id`. `404`/`409` per the rules below.           |
| `POST /process/timeouts`             | —                 | Time out batches stuck in-progress (see below). No `X-User-Id`. `?older_than_seconds=` optional. |

`GET /batches` is **cursor-paginated**: it takes `?limit=` (default 100, max 500)
and an opaque `?cursor=`, and returns `{ "batches": [...], "next_cursor": ... }`
newest first. Pass a page's `next_cursor` as the next request's `?cursor=` for the
following page; `next_cursor` is `null` on the last page (omit `?cursor=` for the
first). Cursor-based rather than offset-based, so deep paging stays cheap.

`GET /batches/summary` returns a per-user **summary**: the total number of batches, a
count per lifecycle status (every status present, `0` when none), and `storage_bytes` —
the total size of all files currently stored across the caller's batches, summed live
from storage. Scoped by `X-User-Id` like the other batch reads. It reads the user's
whole batch set and lists each batch's files on every call (no pagination), so it is
sized for the service's expected scale — on the order of a few hundred batches per
user; a user accumulating thousands would warrant maintained aggregate counters
instead.

### Creating a batch (signed-URL upload)

Creating a batch is a three-step flow: the client asks the service to create the
batch, uploads the files **directly** to Cloud Storage using the signed URLs it
gets back, then tells the service the uploads are done. The file bytes never pass
through this service.

**1. Create the batch.** `POST /batches` takes a JSON `name` — and, optionally,
the abundance config: `statistic` (how replicates combine; default `mean`),
`measure` (which per-sample metric; default `area`), and `fields` (the
`metadata.csv` column(s) to group by — one `abundances - <field>` tab per field,
duplicates ignored and at most 50; omit to let the engine choose
`ATTRIBUTE_Sample_Type` if present, else every candidate column). It returns the
new batch (status `creating`) together with one
short-lived signed upload URL per required file. `409` if the name is already
taken for this user. The five required files are named by origin: a file exported
by an upstream tool carries that tool's prefix (`mzmine_`, `gnps_`), while a file
you supply yourself has a plain name:

```
# exported by mzmine
mzmine_full_feature_table.csv

# exported by gnps
gnps_feature_table_reformated.csv
gnps_merged_results.tsv

# supplied by you
metadata.csv
annotations.csv
```

```bash
# statistic, measure and fields are optional (defaults: mean / area / engine-chosen)
curl -X POST http://localhost:8000/batches \
  -H "X-User-Id: user-123" \
  -H "Content-Type: application/json" \
  -d '{"name": "Spring run 2026", "fields": ["ATTRIBUTE_Specie", "ATTRIBUTE_Genus"]}'
```

```json
// 201 response: the batch (status 'creating') plus one upload URL per file
{
  "batch": {
    "id": "3f2504e0-4f89-41d3-9a0c-0305e82c3301",
    "user_id": "user-123",
    "name": "Spring run 2026",
    "statistic": "mean",
    "measure": "area",
    "fields": ["ATTRIBUTE_Specie", "ATTRIBUTE_Genus"],
    "created": "2026-01-15T09:30:00+00:00",
    "updated": "2026-01-15T09:30:00+00:00",
    "status": "creating",
    "error_message": null
  },
  "upload_urls": {
    "mzmine_full_feature_table.csv": "https://storage.googleapis.com/...",
    "gnps_feature_table_reformated.csv": "https://storage.googleapis.com/...",
    "gnps_merged_results.tsv": "https://storage.googleapis.com/...",
    "metadata.csv": "https://storage.googleapis.com/...",
    "annotations.csv": "https://storage.googleapis.com/..."
  }
}
```

**2. Upload each file.** `PUT` each file's bytes to its URL. Each URL authorises
writing only its own object and expires after a short window (15 minutes), so
upload promptly; create a fresh batch if they lapse.

```bash
# Use the matching URL from upload_urls (shown abbreviated here).
curl -X PUT -T annotations.csv "https://storage.googleapis.com/..."
```

**3. Confirm.** Once every file is uploaded, `POST /batches/{id}/complete` moves
the batch to `created` (its `updated` is stamped). The service checks that all
five files are present and returns `409` listing any still missing, so a partial
upload can't be marked ready; `404` if the batch is absent or another user's, and
`409` if it is not in `creating` (e.g. already completed). A batch left
unconfirmed stays `creating` and is eventually swept to `error` by the
[timeout sweep](#timing-out-stuck-batches).

```bash
curl -X POST http://localhost:8000/batches/3f2504e0-.../complete \
  -H "X-User-Id: user-123"
```

### Listing and downloading files

Once a batch's files have been uploaded, they can be listed, fetched one at a
time, or downloaded together as a zip. All three routes require `X-User-Id` and
resolve the batch by `(user_id, id)` first, so a missing batch — or one owned by
another user — is a `404`.

`GET /batches/{id}/files` returns the files currently stored under the batch,
ordered by filename (a batch still uploading, or one that errored, may list fewer
than five):

```json
// 200 response
[
  {
    "filename": "annotations.csv",
    "size": 20480,
    "content_type": "text/csv",
    "updated": "2026-01-15T09:30:05+00:00"
  }
]
```

`GET /batches/{id}/files/{filename}` returns that one file's bytes as
`application/octet-stream` with a `Content-Disposition: attachment` header; a
filename with no stored object is a `404`.

```bash
curl -OJ http://localhost:8000/batches/3f2504e0-.../files/annotations.csv \
  -H "X-User-Id: user-123"
```

`GET /batches/{id}/files/archive` returns all of the batch's stored files as a
single `application/zip` (each entry named by its filename), with a
`Content-Disposition: attachment` header naming the download after the batch
(`<name>.zip`). It zips whatever is present, so a partially-uploaded batch yields
fewer entries and a batch with no files yields a valid empty zip. The archive is
built in memory.

```bash
curl -OJ http://localhost:8000/batches/3f2504e0-.../files/archive \
  -H "X-User-Id: user-123"
```

### Processing

`POST /process` starts processing a batch. It is a **general** operation, not
scoped to a user, so it takes **no** `X-User-Id`. The optional JSON body selects
the batch:

- with `{"batch_id": "..."}` — that batch is processed; `404` if it does not
  exist, `409` if it is not in the `created` status.
- with no body (or no `batch_id`) — the **oldest** batch in the `created` status
  is processed; `404` if none is waiting.

The selected batch is flipped to `processing` and returned immediately (same
shape as `GET /batches/{id}`). A background job then runs the processing
**pipeline** over the batch's uploaded files and, on success, moves it to
`processed`; if any step fails the batch is moved to `error` with the failure in
`error_message`. Both outcomes update `updated`. Poll `GET /batches/{id}` to
watch the status move.

The pipeline is an ordered list of tasks that will grow over time. Today it runs
two `mf_ai_engine` processors over the batch's input tables and collects the results
into one workbook, `massflowai.xlsx`:

- **annotations** (one tab) — the annotation processor (*what* each feature is):
  per-feature identity, structure, library-match, and taxonomy fields, read from
  the reformatted GNPS feature table.
- **abundances** (one tab per grouping field, each titled `abundances - <field>`)
  — the abundance processor (*how much* of each feature there is): the **full
  MZmine** feature table's per-sample values reduced to one value per sample group,
  read from `mzmine_full_feature_table.csv` (so measures beyond `area` — `height`,
  `detection_rate`, … — work). The `statistic`, `measure` and grouping `fields`
  are **per-batch** (set at creation; see above), so a batch is aggregated and
  grouped however it was created without a code change. Omitting `fields` lets the
  engine choose (`ATTRIBUTE_Sample_Type` if present, else every candidate column).
  The engine validates `measure` and the grouping column(s) and fails the batch
  with a clear `error_message` if a value can't be satisfied. Each tab's title is
  the field prefixed with `abundances - `, sanitised for Excel's worksheet-name
  rules and capped at 31 characters (the prefix counts), so a long field name is
  truncated — e.g. `ATTRIBUTE_Sample_Type` becomes `abundances - ATTRIBUTE_Sample_T`.

Both processors canonicalise feature ids the same way, so every abundance tab
lines up one-to-one with the annotations tab on `Feature ID`.

A tab whose processor produced no rows is written **completely empty** — not
even the header row — so an empty result reads at a glance as "no data" rather
than a lone header that looks like a table whose body went missing.

`massflowai.xlsx` is written to storage alongside the inputs, so it is listed and
downloaded through the file endpoints above (its content type is the standard
`…spreadsheetml.sheet`).

```bash
# Process a specific batch
curl -X POST http://localhost:8000/process \
  -H "Content-Type: application/json" \
  -d '{"batch_id": "3f2504e0-4f89-41d3-9a0c-0305e82c3301"}'

# Or process the oldest 'created' batch
curl -X POST http://localhost:8000/process
```

#### Timing out stuck batches

Processing and uploading run in in-process background jobs, so if an instance
dies mid-job a batch can be left wedged in an in-progress status (`creating` or
`processing`) with nothing to finish it. `POST /process/timeouts` is the sweep
that clears them: it moves every in-progress batch whose `updated` is older than
a threshold to `error` with a timeout message, and returns the batches it timed
out. Like `/process` it is a global maintenance operation (no `X-User-Id`), meant
to run on a schedule.

The threshold is `older_than_seconds` when given (a positive integer), otherwise
`MF_AI_SERVICE_PROCESSING_TIMEOUT_SECONDS` (default one hour). Each call times out
at most a bounded number of batches (oldest-stuck first); on a scheduled sweep a
larger backlog simply clears over the next few runs.

```bash
# Time out anything stuck longer than the configured default
curl -X POST http://localhost:8000/process/timeouts

# Or override the threshold (e.g. 30 minutes)
curl -X POST "http://localhost:8000/process/timeouts?older_than_seconds=1800"
```

## Persistence

Batches are stored in **Google Cloud Firestore**, one document per batch (keyed
by the batch UUID) in a single collection. The collection name and the Firestore
database are configurable (see [Configuration](#configuration)); the database
defaults to Firestore's built-in `(default)` database and the collection to
`massflow-ai-batches`.

Storage sits behind the `mf_ai_service.repository.BatchRepository` interface, so the
routes are unaware of the backend. `FirestoreBatchRepository` is the default; an
in-memory implementation backs the tests (injected via FastAPI's dependency
overrides), so the suite needs no GCP access.

Credentials and the project are resolved from **Application Default
Credentials** — on Cloud Run both are auto-detected from the service identity,
so `MF_AI_SERVICE_GCP_PROJECT` is normally left unset. Locally, point
`GOOGLE_APPLICATION_CREDENTIALS` at a service-account key, or run the Firestore
emulator and set `FIRESTORE_EMULATOR_HOST`.

Per-user name uniqueness is checked inside a transaction (query-then-write).
Firestore has no unique constraint, so under two truly simultaneous creates of
the same name a duplicate could slip through; the cost of closing that last gap
(a second guard collection) was judged not worth it here.

#### Required composite indexes

Three endpoints run `where` + `order_by` (or multi-field `where`) queries, and
Firestore needs a **composite index** for each. Single-field lookups (get by id,
the uniqueness check's `user_id` + `name` equality filter) are served by the
automatic single-field indexes and need nothing extra.

| Index (fields, order)                   | Backs operation        | Endpoint(s)                                           |
| --------------------------------------- | ---------------------- | ----------------------------------------------------- |
| `user_id` ASC, `created` DESC, `id` ASC | `list_for_user`        | `GET /batches` (list a user's batches, newest first)  |
| `status` ASC, `created` ASC             | `claim_oldest_created` | `POST /process` with no body (oldest `created` batch) |
| `status` ASC, `updated` ASC             | `fail_timed_out`       | `POST /process/timeouts` (sweep stuck batches)        |

Until the matching index exists, its query fails at runtime with a
`FAILED_PRECONDITION` error — so a fresh deployment will see `GET /batches`,
body-less `POST /process`, and the scheduled `POST /process/timeouts` sweep
return `500` until the indexes are built. **Create all three before serving
traffic** (building is not instant on a non-empty collection); the
[`GET /ready`](#get-ready) probe exercises all three, so a Cloud Run startup probe
pointed at it turns a missing index into a failed rollout rather than a failed
request. Two ways:

- **On demand.** Firestore's first-run error for each query includes a console
  link that pre-fills the exact index; click it once per query and wait for the
  build. Fine for a quick start, but it means hitting the error once per index.
- **Declaratively (recommended).** Commit the index definitions and deploy them
  as part of the release, so a new environment is correct before first request.
  With the Firebase CLI, a `firestore.indexes.json` captures all three:

  ```json
  {
    "indexes": [
      {
        "collectionGroup": "massflow-ai-batches",
        "queryScope": "COLLECTION",
        "fields": [
          { "fieldPath": "user_id", "order": "ASCENDING" },
          { "fieldPath": "created", "order": "DESCENDING" },
          { "fieldPath": "id", "order": "ASCENDING" }
        ]
      },
      {
        "collectionGroup": "massflow-ai-batches",
        "queryScope": "COLLECTION",
        "fields": [
          { "fieldPath": "status", "order": "ASCENDING" },
          { "fieldPath": "created", "order": "ASCENDING" }
        ]
      },
      {
        "collectionGroup": "massflow-ai-batches",
        "queryScope": "COLLECTION",
        "fields": [
          { "fieldPath": "status", "order": "ASCENDING" },
          { "fieldPath": "updated", "order": "ASCENDING" }
        ]
      }
    ],
    "fieldOverrides": []
  }
  ```

  Deploy with `firebase deploy --only firestore:indexes` (or create each with
  `gcloud firestore indexes composite create`, or a Terraform
  `google_firestore_index` resource). The `collectionGroup` must match
  `MF_AI_SERVICE_BATCHES_COLLECTION` if you change it from the `massflow-ai-batches` default.

A batch's uploaded **files** live in **Google Cloud Storage**, one folder per
batch: `<bucket>/<batch id>/<filename>`. The bucket is configurable
(`MF_AI_SERVICE_STORAGE_BUCKET`, default `massflow-ai-batches`) and the GCP project is the same
one Firestore uses. This sits behind the `mf_ai_service.storage.BatchStorage`
interface (`GCSBatchStorage` is the default; an in-memory implementation backs
the tests), so the routes don't know the backend. Deleting a batch removes its
whole folder; an incomplete upload leaves whatever was written in place until the
batch is deleted.

Clients upload directly to the bucket through **V4 signed URLs** the create
endpoint mints (one per required file). On Cloud Run, signing goes through the IAM
[`signBlob`](https://cloud.google.com/iam/docs/reference/credentials/rest/v1/projects.serviceAccounts/signBlob)
API because the runtime credentials have no private key of their own (the exact
local-key-vs-IAM decision lives in [`gcs.py`](src/mf_ai_service/storage/gcs.py)).
Operationally that means the runtime service account needs the **Service Account
Token Creator** role (`roles/iam.serviceAccountTokenCreator`) **on itself**, and
the IAM Service Account Credentials API must be enabled. Locally, a service-account
key file (`GOOGLE_APPLICATION_CREDENTIALS`) signs directly with no extra role.
Browser clients `PUT`ting from another origin need a CORS policy on the bucket that
allows `PUT`.

## Configuration

Configuration is centralised in `mf_ai_service.core.config.Settings` (a
pydantic-settings model). Fields are overridable via an environment variable
with the `MF_AI_SERVICE_` prefix, or a `.env` file — no code reads the environment
directly. See `.env.example` for the available variables.

| Variable                                   | Default               | Description                                                   |
| ------------------------------------------ | --------------------- | ------------------------------------------------------------- |
| `MF_AI_SERVICE_HOST`                       | `0.0.0.0`             | Bind address for the server.                                  |
| `MF_AI_SERVICE_PORT`                       | `8000`                | Bind port for the server.                                     |
| `MF_AI_SERVICE_NAME`                       | package name          | Overrides the reported name.                                  |
| `MF_AI_SERVICE_DESCRIPTION`                | package summary       | Overrides the reported description.                           |
| `MF_AI_SERVICE_GCP_PROJECT`                | auto-detected         | GCP project (Firestore + Storage); blank = auto-detect (ADC). |
| `MF_AI_SERVICE_FIRESTORE_DATABASE`         | `(default)`           | Firestore database to use; set a name for a named one.        |
| `MF_AI_SERVICE_BATCHES_COLLECTION`         | `massflow-ai-batches` | Firestore collection batches are stored in.                   |
| `MF_AI_SERVICE_STORAGE_BUCKET`             | `massflow-ai-batches` | Cloud Storage bucket for uploaded batch files.                |
| `MF_AI_SERVICE_PROCESSING_TIMEOUT_SECONDS` | `3600`                | Age (s) after which a stuck in-progress batch is timed out.   |
| `MF_AI_SERVICE_LOG_FORMAT`                 | `text`                | Log output: `text` (readable) or `json` (structured logging). |

The reported `version` is **not** configurable: it is always read from the
package metadata so it reflects the build that is actually deployed. Setting
`MF_AI_SERVICE_VERSION` has no effect.

## Version

`mf_ai_service.__version__` is read from the installed package metadata (the single
source of truth is `pyproject.toml`). When the package is imported from a source
tree that has **not** been installed, the metadata is unavailable and the value
falls back to `"0.0.0"` — matching `mf_ai_engine`'s behaviour.

## Development

Install the dev tooling and run the checks:

```bash
pip install -e ".[dev]"
pytest         # tests (with coverage; see below)
ruff check .   # lint
ruff format .  # auto-format (optional; see `make format` — not gated by `make check`)
mypy           # type-check (config in pyproject.toml drives what's checked)
```

`pytest` runs with coverage by default (configured in `pyproject.toml`): it
prints the missing lines and fails if coverage drops below the 100% gate, so new
untested code fails the test run.

Or run all three at once with the bundled `Makefile`:

```bash
make check  # lint + type-check + tests
```

### Reproducible installs

`make install` (plain `pip install -e`) is the quick path for day-to-day work, and
`pyproject.toml` deliberately declares abstract version *ranges*. For
byte-identical dependencies across environments (CI, release builds), lock the
resolved graph with [uv](https://docs.astral.sh/uv):

```bash
make lock  # resolve deps (incl. the git-pinned engine) into uv.lock — commit it
make sync  # install exactly what uv.lock pins, into .venv (frozen)
```

Commit `uv.lock` and regenerate it (`make lock`) whenever the dependencies in
`pyproject.toml` change. CI and the Cloud Run build can then install from the lock
instead of re-resolving the ranges on each build — see
[DEPLOYMENT.md](DEPLOYMENT.md#reproducible-builds).

The default suite is cloud-free — it runs against in-memory fakes, so it needs no
GCP access. Two suites are **opt-in**. The Firestore-emulator integration tests
(`tests/test_firestore_integration.py`) verify the repository's transaction
atomicity against a real Firestore transaction engine (the fake the unit tests use
cannot); run them locally with the Google Cloud SDK's `cloud-firestore-emulator`
component installed:

```bash
make test-integration  # boots the emulator, runs the suite, tears it down
```

The engine contract test (`tests/test_engine_contract.py`) runs the pipeline over
the **real** `mf_ai_engine` processors (the default suite fakes them), so an engine
pin bump that changed the processor API is caught here rather than in production.
Run it after bumping the pin (CI runs it as its own step too):

```bash
make test-contract  # runs the pipeline over the real engine
```

## Continuous integration and deployment

Two layers: **GitHub Actions** (`.github/workflows/check.yml`) runs `make check`
on every push and pull request across Python 3.12 and 3.13, and **Google Cloud
Build** (`cloudbuild.yaml`) additionally runs the Firestore-emulator integration
tests and deploys to Cloud Run on green. Both are documented in
[DEPLOYMENT.md](DEPLOYMENT.md).

## Layout

The package uses the **src layout** (`src/mf_ai_service/`) so tests always run
against the installed package, not a stray copy on the path — matching
`mf_ai_engine`. It is organised by layer, each a subpackage whose own module
docstrings are the detailed reference:

- `domain/` — storage-agnostic entities (the `Batch` entity and its status), no
  framework or backend dependencies.
- `repository/` — the `BatchRepository` persistence contract, its Firestore
  implementation (the default), and an in-memory one for tests.
- `storage/` — the `BatchStorage` object-store contract, its Cloud Storage
  implementation (the default), and an in-memory one for tests.
- `processing/` — the batch processing pipeline that runs the engine.
- `schemas/` — the request/response models (the API contracts).
- `core/` — cross-cutting plumbing: config, the `mf_ai_engine` seam, the `Depends`
  providers, logging, the request-id context, and the shared background-job finaliser.
- `api/` — the HTTP layer: the routes under `api/v1/` (one module per resource,
  aggregated into one router), `errors.py` (the version-agnostic mapping of the
  repository/storage domain errors to HTTP responses), and `middleware.py` (the
  request-id correlation middleware).

Routes depend on the `repository`/`storage` *contracts*, never a concrete
backend, so the HTTP layer is unaware of how batches and files are stored (and
the in-memory implementations back the tests with no cloud access). Grouping
routes under `api/v1` lets a second API version (`api/v2`) slot in alongside the
first without disturbing it.

## Adding an endpoint

Routes are organised so the service grows without being reshaped:

1. Add the request/response models to a module under `schemas/` (one per
   resource) and export them from `schemas/__init__.py`.
2. Add the route to a new module under `api/v1/` with its own `APIRouter`, and
   include it in `api/v1/__init__.py`.
3. Put any shared plumbing (config, external-service seams, middleware) in
   `core/`. Values with a single source of truth — the service version, the
   engine version — are read through one function there and reused, never
   duplicated.

Cross-cutting concerns are registered in `create_app` (`app.py`), which marks the
spot: the request-id middleware is registered there, and the mapping of domain
errors to HTTP status codes lives in `api/errors.py`, wired up by
`register_exception_handlers` (CORS / timing middleware would go alongside them).

A route that does blocking work — a backend call, or the CPU-bound engine —
should stay `def` (not `async def`), so FastAPI runs it in a worker threadpool;
an event-loop-only route (like `/health`) is `async def`. A blocking `async def`
would stall the event loop. This is the project-wide convention; `/health` and
`/info` each note in their own module why they sit where they do.

## Related repositories

| Repository                                                | Role                                                        |
| --------------------------------------------------------- | ----------------------------------------------------------- |
| [mf_ai_app](https://github.com/tarcis-io/mf_ai_app)       | Browser frontend (Next.js) that talks to this service.      |
| [mf_ai_engine](https://github.com/tarcis-io/mf_ai_engine) | Core processing engine, used internally by `mf_ai_service`. |

`mf_ai_app` reaches `mf_ai_service` server-side over HTTP; its **About** page reads
`GET /info` to display the running `mf_ai_service` and `mf_ai_engine` identities.
