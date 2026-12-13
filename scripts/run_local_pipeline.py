"""Local end-to-end delivery pipeline runner demonstrating staged promotion and gate blocking."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.promotion_gate import evaluate_gate, fetch_url  # noqa: E402


def wait_until_up(url: str, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            status, _ = fetch_url(f"{url}/healthz", timeout=1.0)
            if status == 200:
                return
        except Exception:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"Service at {url} did not become healthy within {timeout_s}s")


def start_stage(env_name: str, port: int, version: str, failure_rate: float) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env["APP_ENV"] = env_name
    env["CONFIG_PATH"] = str(ROOT / "config" / f"{env_name}.json")
    env["PORT"] = str(port)
    env["APP_VERSION"] = version
    env["SIMULATE_FAILURE_RATE"] = str(failure_rate)
    return subprocess.Popen(
        [sys.executable, "-m", "app.server"],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


def stop_stage(proc: subprocess.Popen[bytes] | None) -> str:
    if proc is None:
        return ""
    proc.terminate()
    try:
        out, _ = proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    return out.decode("utf-8", errors="replace")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run local staged delivery pipeline.")
    parser.add_argument("--version", default="1.0.0-rc1")
    parser.add_argument(
        "--simulate-bad-release",
        action="store_true",
        help="Inject 50%% 5xx error rate in staging to verify the promotion gate blocks production.",
    )
    args = parser.parse_args()

    print("=== Stage 1: Unit Tests ===")
    test_run = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
        cwd=str(ROOT),
    )
    if test_run.returncode != 0:
        print("Pipeline aborted: unit tests failed.")
        return 1

    staging_proc: subprocess.Popen[bytes] | None = None
    prod_proc: subprocess.Popen[bytes] | None = None
    try:
        print("\n=== Stage 2: Deploy to Staging ===")
        fail_rate = 0.5 if args.simulate_bad_release else 0.0
        staging_proc = start_stage("staging", 18081, args.version, fail_rate)
        wait_until_up("http://127.0.0.1:18081")
        print(f"Staging live at http://127.0.0.1:18081 (version={args.version}, fail_rate={fail_rate})")

        print("\n=== Stage 3: Promotion Gate (Staging -> Production) ===")
        gate = evaluate_gate(
            base_url="http://127.0.0.1:18081",
            expected_version=args.version,
            max_error_rate_percent=5.0,
            smoke_requests=20,
        )
        print(
            f"Gate metrics: requests={gate.total_requests}, errors={gate.error_requests}, "
            f"error_rate={gate.error_rate_percent}%, avg_latency={gate.avg_latency_ms}ms"
        )
        if not gate.passed:
            print(f"PROMOTION GATE BLOCKED: {gate.reasons}")
            return 2

        print("PROMOTION GATE PASSED -> Promoting to Production")
        print("\n=== Stage 4: Deploy & Verify Production ===")
        prod_proc = start_stage("production", 18082, args.version, 0.0)
        wait_until_up("http://127.0.0.1:18082")
        prod_gate = evaluate_gate(
            base_url="http://127.0.0.1:18082",
            expected_version=args.version,
            max_error_rate_percent=1.0,
            smoke_requests=10,
        )
        if not prod_gate.passed:
            print(f"PRODUCTION VERIFICATION FAILED: {prod_gate.reasons}")
            return 3
        print(
            f"Production verified (version={prod_gate.version}, "
            f"error_rate={prod_gate.error_rate_percent}%, avg_latency={prod_gate.avg_latency_ms}ms)"
        )
        return 0
    finally:
        staging_logs = stop_stage(staging_proc)
        prod_logs = stop_stage(prod_proc)
        if staging_logs:
            print("\n--- Sample Staging Structured Logs (last 3 lines) ---")
            for line in staging_logs.strip().splitlines()[-3:]:
                print(line)
        if prod_logs:
            print("\n--- Sample Production Structured Logs (last 3 lines) ---")
            for line in prod_logs.strip().splitlines()[-3:]:
                print(line)


if __name__ == "__main__":
    sys.exit(main())
