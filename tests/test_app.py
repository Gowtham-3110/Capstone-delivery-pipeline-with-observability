"""Tests for the observable service, structured logs, metrics, and promotion gate."""

from __future__ import annotations

import io
import json
import threading
import unittest
from pathlib import Path

from app.server import ObservableHTTPServer, ServiceConfig, StructuredLogger
from scripts.promotion_gate import evaluate_gate, fetch_url, parse_prometheus_metrics

ROOT = Path(__file__).resolve().parent.parent


class TestObservableServiceAndGate(unittest.TestCase):
    def _start_test_server(
        self, env_name: str = "staging", failure_rate: float = 0.0, deps: dict[str, str] | None = None
    ) -> tuple[ObservableHTTPServer, threading.Thread, io.StringIO]:
        cfg = ServiceConfig.load(ROOT / "config" / f"{env_name}.json")
        cfg.version = "test-v1"
        cfg.simulate_failure_rate = failure_rate
        if deps is not None:
            cfg.dependencies = deps
        log_buf = io.StringIO()
        logger = StructuredLogger(cfg.service_name, cfg.environment, cfg.version, stream=log_buf)
        server = ObservableHTTPServer(("127.0.0.1", 0), cfg, logger=logger)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread, log_buf

    def _stop_test_server(self, server: ObservableHTTPServer, thread: threading.Thread) -> None:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    def test_healthz_readyz_and_structured_json_logs(self) -> None:
        server, thread, log_buf = self._start_test_server("staging")
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            status, health_raw = fetch_url(f"{base}/healthz")
            self.assertEqual(status, 200)
            health = json.loads(health_raw)
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["environment"], "staging")
            self.assertEqual(health["version"], "test-v1")

            r_status, ready_raw = fetch_url(f"{base}/readyz")
            self.assertEqual(r_status, 200)
            self.assertTrue(json.loads(ready_raw)["ready"])

            api_status, api_raw = fetch_url(f"{base}/api/items")
            self.assertEqual(api_status, 200)
            self.assertEqual(len(json.loads(api_raw)["items"]), 3)

            log_lines = [json.loads(line) for line in log_buf.getvalue().strip().splitlines()]
            self.assertEqual(len(log_lines), 3)
            for entry in log_lines:
                self.assertIn("timestamp", entry)
                self.assertIn("request_id", entry)
                self.assertEqual(entry["environment"], "staging")
                self.assertEqual(entry["version"], "test-v1")
                self.assertIn("latency_ms", entry)
        finally:
            self._stop_test_server(server, thread)

    def test_unready_dependency_returns_503_and_blocks_gate(self) -> None:
        server, thread, _ = self._start_test_server(
            "production", deps={"feature_store": "degraded"}
        )
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            r_status, ready_raw = fetch_url(f"{base}/readyz")
            self.assertEqual(r_status, 503)
            self.assertFalse(json.loads(ready_raw)["ready"])

            result = evaluate_gate(base, expected_version="test-v1", smoke_requests=3)
            self.assertFalse(result.passed)
            self.assertTrue(any("/readyz not ready" in r for r in result.reasons))
        finally:
            self._stop_test_server(server, thread)

    def test_promotion_gate_passes_healthy_staging(self) -> None:
        server, thread, _ = self._start_test_server("staging", failure_rate=0.0)
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            result = evaluate_gate(
                base,
                expected_version="test-v1",
                max_error_rate_percent=5.0,
                smoke_requests=10,
            )
            self.assertTrue(result.passed, msg=f"Unexpected failure: {result.reasons}")
            self.assertEqual(result.total_requests, 10)
            self.assertEqual(result.error_requests, 0)
            self.assertEqual(result.error_rate_percent, 0.0)
        finally:
            self._stop_test_server(server, thread)

    def test_promotion_gate_blocks_high_error_rate(self) -> None:
        server, thread, _ = self._start_test_server("staging", failure_rate=1.0)
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            result = evaluate_gate(
                base,
                expected_version="test-v1",
                max_error_rate_percent=5.0,
                smoke_requests=10,
            )
            self.assertFalse(result.passed)
            self.assertEqual(result.error_rate_percent, 100.0)
            self.assertTrue(any("5xx error rate" in r for r in result.reasons))
        finally:
            self._stop_test_server(server, thread)

    def test_prometheus_metrics_format(self) -> None:
        server, thread, _ = self._start_test_server("staging")
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            fetch_url(f"{base}/api/items")
            fetch_url(f"{base}/api/items?fail=true")
            m_status, m_raw = fetch_url(f"{base}/metrics")
            self.assertEqual(m_status, 200)
            parsed = parse_prometheus_metrics(m_raw)
            self.assertIn("http_requests_total", parsed)
            self.assertIn("http_request_errors_total", parsed)
            self.assertIn("http_request_duration_seconds_bucket", parsed)
            self.assertIn("app_ready", parsed)
        finally:
            self._stop_test_server(server, thread)


if __name__ == "__main__":
    unittest.main()
