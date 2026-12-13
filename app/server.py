"""Observable HTTP service with health checks, structured JSON logs, and Prometheus metrics."""

from __future__ import annotations

import json
import os
import random
import signal
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5)
SAMPLE_ITEMS = [
    {"id": "rel-101", "name": "artifact-signing", "status": "active"},
    {"id": "rel-102", "name": "canary-verification", "status": "active"},
    {"id": "rel-103", "name": "slo-burn-alert", "status": "active"},
]


@dataclass
class ServiceConfig:
    """Runtime configuration loaded for a specific deployment stage."""

    service_name: str
    environment: str
    host: str
    port: int
    version: str
    log_level: str
    max_error_rate_percent: float
    max_p95_latency_ms: float
    simulate_failure_rate: float
    dependencies: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, config_path: str | Path | None = None) -> "ServiceConfig":
        """Load configuration from JSON file with environment variable overrides."""
        env_name = os.getenv("APP_ENV", "staging")
        resolved_path = Path(
            config_path or os.getenv("CONFIG_PATH", f"config/{env_name}.json")
        )
        raw: dict[str, Any] = {}
        if resolved_path.exists():
            raw = json.loads(resolved_path.read_text(encoding="utf-8"))

        port = int(os.getenv("PORT", raw.get("port", 8081)))
        failure_rate = float(
            os.getenv("SIMULATE_FAILURE_RATE", raw.get("simulate_failure_rate", 0.0))
        )
        return cls(
            service_name=str(raw.get("service_name", "release-pulse")),
            environment=str(os.getenv("APP_ENV", raw.get("environment", env_name))),
            host=str(os.getenv("HOST", raw.get("host", "0.0.0.0"))),
            port=port,
            version=str(os.getenv("APP_VERSION", "0.1.0-local")),
            log_level=str(os.getenv("LOG_LEVEL", raw.get("log_level", "INFO"))),
            max_error_rate_percent=float(raw.get("max_error_rate_percent", 5.0)),
            max_p95_latency_ms=float(raw.get("max_p95_latency_ms", 250.0)),
            simulate_failure_rate=failure_rate,
            dependencies=dict(raw.get("dependencies", {"feature_store": "ok"})),
        )


class StructuredLogger:
    """Writes single-line JSON logs to a stream for log aggregation."""

    def __init__(self, service: str, environment: str, version: str, stream: Any = None):
        self.service = service
        self.environment = environment
        self.version = version
        self.stream = stream if stream is not None else sys.stdout
        self._lock = threading.Lock()

    def log(self, level: str, message: str, **fields: Any) -> dict[str, Any]:
        record: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": level.upper(),
            "service": self.service,
            "environment": self.environment,
            "version": self.version,
            "message": message,
        }
        record.update(fields)
        line = json.dumps(record, separators=(",", ":"))
        with self._lock:
            self.stream.write(line + "\n")
            self.stream.flush()
        return record


class MetricsRegistry:
    """Thread-safe in-memory Prometheus metrics collector."""

    def __init__(self, config: ServiceConfig):
        self.config = config
        self._lock = threading.Lock()
        self._request_counts: dict[tuple[str, str, int], int] = {}
        self._error_counts: dict[tuple[str, str], int] = {}
        self._duration_sum: dict[tuple[str, str], float] = {}
        self._duration_count: dict[tuple[str, str], int] = {}
        self._duration_buckets: dict[tuple[str, str], list[int]] = {}
        self.started_at = time.monotonic()
        self.ready = True

    def observe_request(
        self, method: str, path: str, status_code: int, duration_seconds: float
    ) -> None:
        key_req = (method, path, status_code)
        key_route = (method, path)
        with self._lock:
            self._request_counts[key_req] = self._request_counts.get(key_req, 0) + 1
            if status_code >= 500:
                self._error_counts[key_route] = self._error_counts.get(key_route, 0) + 1
            self._duration_sum[key_route] = (
                self._duration_sum.get(key_route, 0.0) + duration_seconds
            )
            self._duration_count[key_route] = self._duration_count.get(key_route, 0) + 1
            buckets = self._duration_buckets.setdefault(
                key_route, [0] * len(DEFAULT_BUCKETS)
            )
            for idx, upper_bound in enumerate(DEFAULT_BUCKETS):
                if duration_seconds <= upper_bound:
                    buckets[idx] += 1

    def render_prometheus(self) -> str:
        """Render all metrics in Prometheus text exposition format."""
        env = self.config.environment
        ver = self.config.version
        svc = self.config.service_name

        lines: list[str] = [
            "# HELP app_info Static build and environment metadata for the service.",
            "# TYPE app_info gauge",
            f'app_info{{service="{svc}",environment="{env}",version="{ver}"}} 1',
            "# HELP app_ready Readiness state of the service (1 = ready, 0 = not ready).",
            "# TYPE app_ready gauge",
            f'app_ready{{environment="{env}",version="{ver}"}} {1 if self.ready else 0}',
            "# HELP http_requests_total Total HTTP requests processed.",
            "# TYPE http_requests_total counter",
        ]

        with self._lock:
            for (method, path, status), count in sorted(self._request_counts.items()):
                lines.append(
                    f'http_requests_total{{method="{method}",path="{path}",status="{status}",'
                    f'environment="{env}",version="{ver}"}} {count}'
                )

            lines.extend(
                [
                    "# HELP http_request_errors_total Total HTTP 5xx responses.",
                    "# TYPE http_request_errors_total counter",
                ]
            )
            for (method, path), count in sorted(self._error_counts.items()):
                lines.append(
                    f'http_request_errors_total{{method="{method}",path="{path}",'
                    f'environment="{env}",version="{ver}"}} {count}'
                )

            lines.extend(
                [
                    "# HELP http_request_duration_seconds HTTP request latency histogram in seconds.",
                    "# TYPE http_request_duration_seconds histogram",
                ]
            )
            for (method, path), buckets in sorted(self._duration_buckets.items()):
                for bound, count in zip(DEFAULT_BUCKETS, buckets):
                    lines.append(
                        f'http_request_duration_seconds_bucket{{method="{method}",path="{path}",'
                        f'environment="{env}",version="{ver}",le="{bound}"}} {count}'
                    )
                total_count = self._duration_count[(method, path)]
                total_sum = self._duration_sum[(method, path)]
                lines.append(
                    f'http_request_duration_seconds_bucket{{method="{method}",path="{path}",'
                    f'environment="{env}",version="{ver}",le="+Inf"}} {total_count}'
                )
                lines.append(
                    f'http_request_duration_seconds_sum{{method="{method}",path="{path}",'
                    f'environment="{env}",version="{ver}"}} {total_sum:.6f}'
                )
                lines.append(
                    f'http_request_duration_seconds_count{{method="{method}",path="{path}",'
                    f'environment="{env}",version="{ver}"}} {total_count}'
                )

        return "\n".join(lines) + "\n"


class ObservableHTTPServer(ThreadingHTTPServer):
    """HTTP server carrying shared config, structured logger, and metrics registry."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        config: ServiceConfig,
        logger: StructuredLogger | None = None,
    ):
        self.config = config
        self.logger = logger or StructuredLogger(
            service=config.service_name,
            environment=config.environment,
            version=config.version,
        )
        self.metrics = MetricsRegistry(config)
        super().__init__(server_address, RequestHandler)


class RequestHandler(BaseHTTPRequestHandler):
    """Handles application endpoints, health probes, and Prometheus metrics."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress default BaseHTTPRequestHandler stderr logging in favor of JSON logs.
        return

    def do_GET(self) -> None:
        started = time.perf_counter()
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        request_id = self.headers.get("X-Request-Id") or str(uuid.uuid4())
        server: ObservableHTTPServer = self.server  # type: ignore[assignment]
        cfg = server.config

        status_code = HTTPStatus.OK
        content_type = "application/json; charset=utf-8"
        body_bytes = b""
        log_level = "INFO"
        message = "request completed"

        try:
            if path == "/healthz":
                payload = {
                    "status": "ok",
                    "service": cfg.service_name,
                    "environment": cfg.environment,
                    "version": cfg.version,
                    "uptime_seconds": round(
                        time.monotonic() - server.metrics.started_at, 3
                    ),
                }
                body_bytes = json.dumps(payload).encode("utf-8")
            elif path == "/readyz":
                deps_ok = all(v == "ok" for v in cfg.dependencies.values())
                is_ready = server.metrics.ready and deps_ok
                status_code = (
                    HTTPStatus.OK if is_ready else HTTPStatus.SERVICE_UNAVAILABLE
                )
                payload = {
                    "ready": is_ready,
                    "environment": cfg.environment,
                    "version": cfg.version,
                    "dependencies": cfg.dependencies,
                }
                body_bytes = json.dumps(payload).encode("utf-8")
            elif path == "/metrics":
                content_type = "text/plain; version=0.0.4; charset=utf-8"
                body_bytes = server.metrics.render_prometheus().encode("utf-8")
            elif path in ("/", "/api/items"):
                force_fail = query.get("fail", ["false"])[0].lower() == "true"
                probabilistic_fail = (
                    cfg.simulate_failure_rate > 0.0
                    and random.random() < cfg.simulate_failure_rate
                )
                if force_fail or probabilistic_fail:
                    status_code = HTTPStatus.INTERNAL_SERVER_ERROR
                    log_level = "ERROR"
                    message = "simulated downstream failure"
                    body_bytes = json.dumps(
                        {
                            "error": "internal_server_error",
                            "request_id": request_id,
                            "environment": cfg.environment,
                            "version": cfg.version,
                        }
                    ).encode("utf-8")
                else:
                    body_bytes = json.dumps(
                        {
                            "service": cfg.service_name,
                            "environment": cfg.environment,
                            "version": cfg.version,
                            "items": SAMPLE_ITEMS,
                        }
                    ).encode("utf-8")
            else:
                status_code = HTTPStatus.NOT_FOUND
                log_level = "WARN"
                message = "route not found"
                body_bytes = json.dumps({"error": "not_found", "path": path}).encode(
                    "utf-8"
                )
        except Exception as exc:  # pragma: no cover - defensive fallback
            status_code = HTTPStatus.INTERNAL_SERVER_ERROR
            log_level = "ERROR"
            message = f"unhandled exception: {exc}"
            body_bytes = json.dumps({"error": "internal_server_error"}).encode("utf-8")

        duration_s = time.perf_counter() - started
        if path != "/metrics":
            server.metrics.observe_request("GET", path, int(status_code), duration_s)

        self.send_response(int(status_code))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body_bytes)))
        self.send_header("X-Request-Id", request_id)
        self.send_header("X-Release-Version", cfg.version)
        self.end_headers()
        self.wfile.write(body_bytes)

        server.logger.log(
            log_level,
            message,
            request_id=request_id,
            method="GET",
            path=path,
            status=int(status_code),
            latency_ms=round(duration_s * 1000, 3),
        )


def main() -> None:
    config = ServiceConfig.load()
    server = ObservableHTTPServer((config.host, config.port), config)
    server.logger.log(
        "INFO",
        "service starting",
        host=config.host,
        port=config.port,
        max_error_rate_percent=config.max_error_rate_percent,
    )

    def _handle_signal(signum: int, _frame: Any) -> None:
        server.logger.log("INFO", "shutdown signal received", signal=signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        server.serve_forever()
    finally:
        server.server_close()
        server.logger.log("INFO", "service stopped")


if __name__ == "__main__":
    main()
