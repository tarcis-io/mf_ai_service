# Deployment

`mf_ai_service` deploys to **Google Cloud Run** from source, and its
`cloudbuild.yaml` is a **Google Cloud Build** pipeline that runs every check and
then deploys on green. This document covers both; the security posture a
deployment must preserve is in [SECURITY.md](SECURITY.md).

## Deploy to Google Cloud Run

The `Procfile` defines the web process Cloud Run runs when deployed from source
with [Google Cloud buildpacks](https://cloud.google.com/docs/buildpacks/overview):

```
web: uvicorn mf_ai_service:app --host 0.0.0.0 --port ${PORT:-8000}
```

Cloud Run injects a `PORT` environment variable and expects the container to
listen on it at `0.0.0.0`; the process binds `$PORT` (falling back to `8000`
locally). Note this is a different variable from `MF_AI_SERVICE_PORT` — the
Procfile invokes `uvicorn` directly rather than the `mf-ai-service` console script
precisely so it honours Cloud Run's `PORT`. Deploy with:

```bash
gcloud run deploy mf-ai-service --source .
```

Before serving traffic, create the Firestore composite indexes the queries depend
on (see the README's [Persistence](README.md#persistence) section), and keep the
service **private** behind its trust boundary — the `--ingress` /
`--no-allow-unauthenticated` / IAM-invoker setup is in [SECURITY.md](SECURITY.md).

**Probes and logging.** Point Cloud Run's **startup probe** at `GET /ready` — it
checks Firestore and Cloud Storage reachability (and all three required composite
indexes), so traffic is held until the instance can actually serve, surfacing a
missing index or bad credentials as a failed rollout rather than failing real
requests.
Point the **liveness probe** at `GET /health` (backend-free, so a transient blip
can't recycle a healthy instance). Set `MF_AI_SERVICE_LOG_FORMAT=json` so logs
reach Cloud Logging as structured records — each tagged with the request's
`X-Request-Id`, which also tags the post-response processing job, so a batch's
work can be traced back to the request that started it.

**Background jobs and CPU allocation.** The processing job runs in-process
(FastAPI `BackgroundTasks`), after the response is sent. Cloud Run's default
request-based CPU allocation throttles CPU to near-zero once a response returns,
which can stall the job and leave a batch wedged in `processing`, so deploy with
**CPU always allocated** (`gcloud run deploy ... --no-cpu-throttling`). The
`POST /process/timeouts` sweep ([the timeout
sweep](README.md#timing-out-stuck-batches)) is only a backstop for batches still
left stuck — a job whose instance was torn down mid-run, or a batch left in
`creating` because its client never confirmed its uploads — not a substitute for
allocating the CPU.

**Background jobs and the threadpool.** The pipeline is a synchronous
`BackgroundTasks` callable, so Starlette runs it in its shared worker threadpool
(AnyIO, 40 slots by default) — the same pool the synchronous route handlers use. A
run holds a slot for its whole duration, so concurrent `/process` jobs compete with
each other (the engine is largely CPU-bound, so the GIL caps real parallelism
regardless) and leave fewer slots to serve requests. The intended model — a
scheduler starting one batch at a time behind the trust boundary — stays well
inside this, but that threadpool is the ceiling to watch if `/process` is ever
driven hard; moving processing to a dedicated worker (a separate process or queue)
is the step to take if its throughput must scale independently of request serving.

## Reproducible builds

`pyproject.toml` declares abstract dependency *ranges* (only `mf_ai_engine` is
pinned, to a commit), so two builds a month apart can resolve to different
transitive versions. For a deployed service you usually want the exact graph
pinned. Lock it with [uv](https://docs.astral.sh/uv):

```bash
make lock  # resolve deps (the git-pinned mf_ai_engine included) into uv.lock
make sync  # install exactly what uv.lock pins, into .venv
```

Commit `uv.lock`, and regenerate it (`make lock`) whenever the dependencies in
`pyproject.toml` change. Two ways to consume it:

- **CI / checks.** Swap the `make install` step for `make sync` (needs `uv` on the
  runner) so the suite runs against the pinned graph, running the checks inside the
  synced environment — `uv run make check`, or `make check PYTHON=.venv/bin/python`.
- **Cloud Run source build.** The Google Python buildpack installs from a
  `requirements.txt` when one is present, so export a pinned, hashed file from the
  lock and commit it (regenerate alongside `uv.lock`); the build then resolves
  nothing:

  ```bash
  uv export --frozen --no-emit-project --format requirements-txt > requirements.txt
  ```

  Verify the first such deploy still imports `mf_ai_service` (the src-layout package
  must be installed by the build); leaving `requirements.txt` out keeps the current
  resolve-at-build-time behaviour.

## Continuous integration and deployment

Two complementary layers:

**GitHub Actions** (`.github/workflows/check.yml`) runs `make check` — lint +
type-check + the cloud-free test suite with its 100% coverage gate — on every push
to `main` and every pull request, across Python 3.12 and 3.13. It needs no GCP
access, so it is the fast gate on each GitHub update and runs automatically once the
workflow file is on the default branch (no setup beyond pushing it). It does **not**
run the Firestore-emulator integration tests. If the `mf_ai_engine` repo is private,
add a token or deploy key so the git-pinned install can clone it.

**Google Cloud Build** (`cloudbuild.yaml`) adds what Actions does not run: the
**Firestore-emulator integration tests**, which enforce the transaction-isolation
guarantees that are opt-in locally (a change that drops a repository transaction
keeps the unit suite green but fails this build). It is also the GCP-native path to
deployment — the same builder `gcloud run deploy --source .` uses.

Run Cloud Build on demand:

```bash
gcloud builds submit --config cloudbuild.yaml .
```

...or on every push / pull request by connecting the GitHub repository to Cloud
Build and adding a trigger that uses `cloudbuild.yaml`:

```bash
# One-time: connect the repo under Cloud Build > Triggers > Connect repository,
# then create the trigger:
gcloud builds triggers create github \
  --name=mf-ai-service-ci \
  --repo-owner=tarcis-io \
  --repo-name=mf_ai_service \
  --branch-pattern='^main$' \
  --build-config=cloudbuild.yaml
```

The build runs under the Cloud Build service account. The check steps touch no live
Firestore (the emulator runs inside the build), so they need no GCP resources or IAM.
Its final step then **deploys to Cloud Run** (service `mf-ai-service`, region
`us-central1`), reached only once every check — the cloud-free suite and the emulator
tests — has passed, so a red build never ships. The deploy is source-based (`gcloud
run deploy --source .`, buildpacks via the `Procfile`), so the Cloud Build service
account needs `roles/run.admin` and `roles/iam.serviceAccountUser`, with the Cloud
Run, Cloud Build, and Artifact Registry APIs enabled; it keeps the service private
(no `--allow-unauthenticated`) — see [SECURITY.md](SECURITY.md).
