# Observability & Delivery Note

## How We Tell Whether a Release Worked

A green CI build only proves the artifact compiled—not that the service works in an environment. This pipeline answers **"did the release work?"** by pairing staged deployment with automated signal verification:

1. **Liveness vs. Readiness (`/healthz` and `/readyz`)**
   - `/healthz` confirms the HTTP process is up and reports the running `environment` and `version` (`APP_VERSION`), catching misrouted deploys or stale containers.
   - `/readyz` verifies stage-specific dependencies (`config/<env>.json`) and returns `503 Service Unavailable` when degraded, preventing traffic from reaching an unready release.

2. **Structured JSON Logs (`stdout`)**
   - Every request emits a single-line JSON log containing `timestamp`, `level`, `service`, `environment`, `version`, `request_id`, `method`, `path`, `status`, and `latency_ms`.
   - Including `version` and `request_id` on every line lets an operator immediately correlate a spike in `ERROR` logs to a specific release SHA without SSH-ing into a container.

3. **Real Signal Gate & Alert (`http_requests_total`, `http_request_errors_total`, `http_request_duration_seconds`)**
   - Instead of checking only HTTP 200 on `/healthz`, `scripts/promotion_gate.py` drives real smoke requests against `/api/items`, scrapes `/metrics`, and computes the actual 5xx error rate and average latency.
   - If the staging 5xx error rate exceeds **5.0%** (or readiness/version checks fail), the pipeline exits non-zero and **blocks promotion to production**.
   - In runtime operation, Prometheus evaluates the same signal (`ReleaseHighErrorRate` in `observability/prometheus/alerts.yml`) over a rolling 1-minute window and surfaces it on the Grafana dashboard (`Release Pulse - Delivery Observability`).

## Key Design Decisions & Tradeoffs

- **Zero-dependency Python standard library service (`ThreadingHTTPServer`):**
  - *Decision:* Built the service and promotion gate with Python's standard library rather than FastAPI/Flask + `prometheus_client`.
  - *Why:* Reviewers and CI runners can run `unittest` and `run_local_pipeline.py` immediately without `pip install` or virtual environments, while Docker Compose still provides the full Prometheus + Grafana experience.
  - *Tradeoff:* Custom Prometheus text serialization is concise and tested for counters/gauges/histograms, though a larger multi-team service would switch to `prometheus_client` and Gunicorn/Uvicorn.

- **Build-once artifact flow (`docker save` / `docker load` across workflow jobs):**
  - *Decision:* The GitHub Actions workflow builds one Docker image tagged with `github.sha` and passes that exact image from `staging` to `production`.
  - *Why:* Rebuilding per stage risks drift between what passed the promotion gate and what ships to production.

- **Separate error thresholds per stage:**
  - *Decision:* Staging gates at `<= 5.0%` 5xx error rate while post-deploy production verification tightens to `<= 1.0%` (and Prometheus alerts fire at `> 5%` for 30s to avoid single-request noise).
  - *Why:* Staging catches broken builds early; production enforces stricter SLO verification right after rollout.

- **Excluding probe paths (`/healthz`, `/readyz`) from error-rate denominators:**
  - *Decision:* Both `promotion_gate.py` and the PromQL expressions filter out `/healthz` and `/readyz` when computing application 5xx error ratios.
  - *Why:* High-frequency kubelet/load-balancer health probes would otherwise dilute real user error rates and hide a broken `/api/*` endpoint.
