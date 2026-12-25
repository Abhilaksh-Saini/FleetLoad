"""latest-run.json: the machine-readable twin of latest-run.md (stable, versioned schema).

Top level: schema_version, run_id, verdict, reasons, test (redacted), summary, checks, notes,
flags, workers, series (one row per second). The same document is stored in SQLite so any past
run can be exported with `fleetload export N`.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .analysis import clean, stats

SCHEMA_VERSION = 1


def _round(o, nd=4):
    if isinstance(o, float):
        return round(o, nd)
    if isinstance(o, dict):
        return {k: _round(v, nd) for k, v in o.items()}
    if isinstance(o, list):
        return [_round(v, nd) for v in o]
    return o


def series(merged: list[dict]) -> list[dict]:
    rows = []
    for m in merged:
        s = stats([m])
        rows.append({"second": m["seq"], "level": m["vus"], "requests": s["requests"],
                     "errors": s["errors"], "p50_ms": s["p50_ms"], "p95_ms": s["p95_ms"],
                     "p99_ms": s["p99_ms"], "worker_cpu_max": m["cpu"],
                     "loop_lag_ms_max": m["lag_ms"]})
    return rows


def build(test, run_id: int, verdict: str, reasons: list[str], summary: dict, checks: list[dict],
          notes: list[str], flags: dict, merged: list[dict], workers: list[dict]) -> dict:
    doc = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "verdict": verdict,
        "reasons": reasons,
        "test": test.to_dict(),
        "summary": summary,
        "checks": checks,
        "notes": notes,
        "flags": flags,
        "workers": workers,
        "series": series(merged),
    }
    return _round(clean(doc))


def write(root, doc: dict) -> Path:
    p = Path(root) / "latest-run.json"
    p.write_text(json.dumps(doc, indent=2, sort_keys=False), encoding="utf-8")
    return p
