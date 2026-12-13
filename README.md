# Release Pulse — Delivery Pipeline with Observability

A minimal, production-style delivery pipeline and observable microservice built to answer one question after every deploy: **did the release actually work?**

## What's Included

- **Staged Environments & Promotion Gate**
  - Separate environment configs in [config/staging.json](config/staging.json) (port `8081`, 5% error budget gate) and [config/production.json](config/production.json) (port `8082`, 1% error budget gate).
  - CI/CD workflow in [.github/workflows/delivery.yml](.github/workflows/delivery.yml): `test` → `build` (Docker image artifact) → `deploy-staging` → automated `promotion-gate` → `deploy-production` (GitHub `production` environment).
  - Automated gate evaluator in [scripts/promotion_gate.py](scripts/promotion_gate.py) and local pipeline simulator in [scripts/run_local_pipeline.py](scripts/run_local_pipeline.py).
- **Health Checks & Structured Logs**
  - Observable HTTP service in [app/server.py](app/server.py) exposing `/healthz` (liveness), `/readyz` (dependency readiness), `/api/items` (application endpoint), and `/metrics` (Prometheus exposition format).
  - Single-line JSON logs to `stdout` with `timestamp`, `level`, `service`, `environment`, `version`, `request_id`, `method`, `path`, `status`, and `latency_ms`.
- **Dashboard & Alert on Real Signals**
  - Prometheus scrape config ([observability/prometheus/prometheus.yml](observability/prometheus/prometheus.yml)) and alert rules ([observability/prometheus/alerts.yml](observability/prometheus/alerts.yml)) firing `ReleaseHighErrorRate` when 5xx error ratio exceeds 5%, `ServiceDownOrUnready` on failed readiness/scrapes, and `ReleaseHighLatencyP95` above 250ms.
  - Auto-provisioned Grafana dashboard ([observability/grafana/dashboards/release-observability.json](observability/grafana/dashboards/release-observability.json)) tracking 5xx error rate (%), request rate, p95 latency, and readiness across `staging` and `production`.
- **Observability Note**
  - Design rationale and decisions documented in [docs/observability-note.md](docs/observability-note.md).

## Quick Start (Python Only — Zero External Dependencies)

Requires Python 3.10+.

1. **Run unit and promotion gate tests:**
   ```bash
   python -m unittest discover -s tests -v
   ```

2. **Run the full local delivery pipeline (healthy release):**
   ```bash
   python scripts/run_local_pipeline.py --version 1.0.0-rc1
   ```
   This runs unit tests, starts `staging`, sends smoke traffic, checks `/healthz`, `/readyz`, and `/metrics` via `promotion_gate.py`, and promotes to `production`.

3. **Simulate a broken release (verify the promotion gate blocks production):**
   ```bash
   python scripts/run_local_pipeline.py --version 1.0.1-bad --simulate-bad-release
   ```
   Staging injects a 50% HTTP 500 error rate; the promotion gate detects the 5xx breach from `/metrics` and aborts before `production` is touched.

## Quick Start (Docker Compose + Prometheus + Grafana)

Requires Docker Desktop / Docker Engine with Compose.

1. **Start staged services and observability stack:**
   ```bash
   docker compose up --build -d
   ```

2. **Verify endpoints & generate traffic:**
   ```bash
   curl http://localhost:8081/healthz
   curl http://localhost:8081/readyz
   curl http://localhost:8081/api/items
   curl http://localhost:8082/healthz
   ```

3. **Run the promotion gate against Docker staging:**
   ```bash
   python scripts/promotion_gate.py --url http://localhost:8081 --max-error-rate 5.0 --smoke-requests 20
   ```

4. **Trigger a real alert / error spike in staging:**
   ```bash
   for i in $(seq 1 20); do curl -s "http://localhost:8081/api/items?fail=true" > /dev/null; done
   ```
   (On PowerShell: `1..20 | ForEach-Object { Invoke-WebRequest -Uri "http://localhost:8081/api/items?fail=true" -SkipHttpErrorCheck | Out-Null }`)

5. **Inspect the dashboard & alerts:**
   - **Grafana:** `http://localhost:3000` (login: `admin` / `admin`, dashboard: *Release Pulse - Delivery Observability*)
   - **Prometheus Alerts:** `http://localhost:9090/alerts`
   - **Structured Logs:** `docker logs release-pulse-staging`

6. **Stop the stack:**
   ```bash
   docker compose down
   ```
