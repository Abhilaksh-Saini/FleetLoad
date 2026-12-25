"""CI gate: run in a pipeline against staging; exit code 1 fails the build.

    uv run python examples/ci_gate.py https://staging.example.com/health
"""
import sys

import fleetload as fl

target = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000/slow"

result = fl.run(
    fl.Test(target, kind="load", environment="staging", vus=50, duration="60s", warmup="5s",
            thresholds={"p95_ms": 300, "p99_ms": 800, "error_rate": 0.01}),
    workers=[fl.local()],
)
sys.exit(0 if result.passed else 1)
