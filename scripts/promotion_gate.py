"""Automated release promotion gate checking health, readiness, and error-rate signals."""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

METRIC_LINE_RE = re.compile(
    r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(?P<labels>[^}]*)\})?\s+(?P<value>[-+0-9.eE]+)$"
)
LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="([^"]*)"')


@dataclass
class GateResult:
    passed: bool
    environment: str
    version: str
    total_requests: int
    error_requests: int
    error_rate_percent: float
    avg_latency_ms: float
    reasons: list[str]


def fetch_url(url: str, timeout: float = 5.0) -> tuple[int, str]:
    """Perform an HTTP GET and return (status_code, body_text) without raising on 4xx/5xx."""
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8")


def parse_prometheus_metrics(text: str) -> dict[str, list[tuple[dict[str, str], float]]]:
    """Parse Prometheus exposition lines into a mapping of metric_name -> [(labels, value)]."""
    parsed: dict[str, list[tuple[dict[str, str], float]]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = METRIC_LINE_RE.match(line)
        if not match:
            continue
        name = match.group("name")
        labels_raw = match.group("labels") or ""
        labels = dict(LABEL_RE.findall(labels_raw))
        value = float(match.group("value"))
        parsed.setdefault(name, []).append((labels, value))
    return parsed


def evaluate_gate(
    base_url: str,
    expected_version: str | None = None,
    max_error_rate_percent: float = 5.0,
    max_avg_latency_ms: float = 250.0,
    smoke_requests: int = 10,
    smoke_path: str = "/api/items",
) -> GateResult:
    """Run health, readiness, smoke traffic, and real-signal metric evaluation."""
    base = base_url.rstrip("/")
    reasons: list[str] = []
    detected_env = "unknown"
    detected_version = "unknown"

    # 1. Liveness check
    try:
        health_status, health_body = fetch_url(f"{base}/healthz")
        health_json: dict[str, Any] = json.loads(health_body)
        detected_env = str(health_json.get("environment", "unknown"))
        detected_version = str(health_json.get("version", "unknown"))
        if health_status != 200 or health_json.get("status") != "ok":
            reasons.append(f"/healthz unhealthy (status={health_status})")
        if expected_version and detected_version != expected_version:
            reasons.append(
                f"version mismatch: expected {expected_version}, got {detected_version}"
            )
    except Exception as exc:
        reasons.append(f"/healthz unreachable: {exc}")

    # 2. Readiness check
    try:
        ready_status, ready_body = fetch_url(f"{base}/readyz")
        ready_json: dict[str, Any] = json.loads(ready_body)
        if ready_status != 200 or not ready_json.get("ready"):
            reasons.append(f"/readyz not ready (status={ready_status})")
    except Exception as exc:
        reasons.append(f"/readyz unreachable: {exc}")

    # 3. Smoke requests to generate real post-deploy signal
    for _ in range(max(0, smoke_requests)):
        try:
            fetch_url(f"{base}{smoke_path}")
        except Exception as exc:
            reasons.append(f"smoke request failed: {exc}")
            break

    # 4. Query /metrics and evaluate error rate & latency signal
    total_requests = 0
    error_requests = 0
    error_rate_percent = 0.0
    avg_latency_ms = 0.0

    try:
        metrics_status, metrics_body = fetch_url(f"{base}/metrics")
        if metrics_status != 200:
            reasons.append(f"/metrics returned status {metrics_status}")
        else:
            parsed = parse_prometheus_metrics(metrics_body)
            for labels, value in parsed.get("http_requests_total", []):
                if labels.get("path") in ("/healthz", "/readyz"):
                    continue
                total_requests += int(value)
                if int(labels.get("status", "200")) >= 500:
                    error_requests += int(value)

            dur_sum = sum(
                v
                for labels, v in parsed.get("http_request_duration_seconds_sum", [])
                if labels.get("path") not in ("/healthz", "/readyz")
            )
            dur_count = sum(
                v
                for labels, v in parsed.get("http_request_duration_seconds_count", [])
                if labels.get("path") not in ("/healthz", "/readyz")
            )
            if total_requests == 0:
                reasons.append("no application traffic observed in /metrics")
            else:
                error_rate_percent = round((error_requests / total_requests) * 100.0, 2)
                if error_rate_percent > max_error_rate_percent:
                    reasons.append(
                        f"5xx error rate {error_rate_percent}% exceeds threshold {max_error_rate_percent}%"
                    )
            if dur_count > 0:
                avg_latency_ms = round((dur_sum / dur_count) * 1000.0, 2)
                if avg_latency_ms > max_avg_latency_ms:
                    reasons.append(
                        f"avg latency {avg_latency_ms}ms exceeds threshold {max_avg_latency_ms}ms"
                    )
    except Exception as exc:
        reasons.append(f"/metrics check failed: {exc}")

    return GateResult(
        passed=len(reasons) == 0,
        environment=detected_env,
        version=detected_version,
        total_requests=total_requests,
        error_requests=error_requests,
        error_rate_percent=error_rate_percent,
        avg_latency_ms=avg_latency_ms,
        reasons=reasons,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate release promotion gate.")
    parser.add_argument("--url", required=True, help="Base URL of target environment")
    parser.add_argument("--expected-version", default=None)
    parser.add_argument("--max-error-rate", type=float, default=5.0)
    parser.add_argument("--max-avg-latency-ms", type=float, default=250.0)
    parser.add_argument("--smoke-requests", type=int, default=10)
    parser.add_argument("--smoke-path", default="/api/items")
    args = parser.parse_args()

    result = evaluate_gate(
        base_url=args.url,
        expected_version=args.expected_version,
        max_error_rate_percent=args.max_error_rate,
        max_avg_latency_ms=args.max_avg_latency_ms,
        smoke_requests=args.smoke_requests,
        smoke_path=args.smoke_path,
    )
    print(json.dumps(result.__dict__, indent=2))
    if result.passed:
        print("PROMOTION GATE: PASS")
        return 0
    print("PROMOTION GATE: BLOCKED")
    return 1


if __name__ == "__main__":
    sys.exit(main())
