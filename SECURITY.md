# Security

## Reporting a vulnerability

Please report suspected vulnerabilities privately to **t@rcis.io** rather than
opening a public issue. Include steps to reproduce and the version in use (from
`GET /info`). You'll get an acknowledgement and, once confirmed, a fix and
disclosure timeline.

## The trust boundary

**This service performs no authentication of its own, and must not be exposed
directly to the public internet.** It is designed to run behind a trusted
boundary (the `mf_ai_app` backend, which authenticates end users), and its access
model relies on that:

- **`X-User-Id` is trusted, not verified.** Every batch route takes the caller's
  identity from the `X-User-Id` header and scopes all data to it (one user's
  batches are invisible to another). The service does not validate that header
  against any token or session — it trusts the upstream caller to set it
  correctly. Anything that can reach the service can therefore claim to be any
  user, so **only a trusted upstream may be allowed to call it**, and that
  upstream must set `X-User-Id` from the authenticated end user — never from
  client-supplied input.
- **`POST /process` and `POST /process/timeouts` are unauthenticated and
  unscoped.** They take no `X-User-Id` and can act on any user's batches
  (`/process` starts a batch; `/process/timeouts` moves stuck in-progress batches
  to `error`). They are maintenance/trigger endpoints meant to be driven by a
  trusted scheduler, not by end users.

Enforce the boundary at the deployment layer, not in application code. On Cloud
Run, the standard approach is to keep the service private and require an
authenticated caller:

- Restrict ingress to internal traffic (and your load balancer) with
  `gcloud run deploy mf-ai-service --ingress=internal` (or `internal-and-cloud-load-balancing`).
- Require IAM-authenticated invocations (`--no-allow-unauthenticated`) and grant
  `roles/run.invoker` only to the `mf_ai_app` service account and the scheduler's
  service account.
- Drive `POST /process/timeouts` (and any scheduled `POST /process`) from Cloud
  Scheduler using an OIDC token for a service account that holds `run.invoker`,
  so the sweep endpoint is reachable only by that schedule.

If the service is ever deployed in a context without such a boundary, add an
authenticating layer (a reverse proxy, or a FastAPI dependency that verifies a
bearer token / mTLS and derives `X-User-Id` from it) before serving traffic —
`create_app` ([`app.py`](src/mf_ai_service/app.py)) is where such middleware or a
global dependency would be registered.

See [DEPLOYMENT.md](DEPLOYMENT.md) for the full Cloud Run / Cloud Build deployment,
which keeps the service private as described here.
