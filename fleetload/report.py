"""latest-run.md: a plain-text snapshot of the newest run, overwritten each time.

Values are rounded so git diffs show real changes, not noise. Everything interpolated from
user or target input is sanitised (no credentials, no newlines) because this file is meant
to be committed and read by people and coding agents.
"""
from __future__ import annotations

import re
import time
from pathlib import Path


def _clean(s) -> str:
    return re.sub(r"[\x00-\x1f\x7f`|<>]", " ", str(s))


def _pct(new, old) -> str:
    if not old:
        return "n/a"
    return f"{(new - old) / old:+.0%}"


def render(test, run_id: int, s: dict, verdict: str, checks: list[dict], notes: list[str],
           flags: dict) -> str:
    level = f"{test.level} {test.unit}"
    if test.kind == "spike":
        level += f" (spike to {test.spike_vus} {test.unit})"
    L = [
        "# FleetLoad latest run", "",
        f"- **Result:** {verdict.upper()}",
        *([f"- **Why:** {_clean('; '.join(flags['reasons']))}"] if flags.get("reasons") else []),
        f"- **Target:** {_clean(test.safe_target)}",
        f"- **Test:** {test.kind} ({test.environment}, {test.mode}-loop, {test.protocol}), "
        f"run #{run_id}",
        f"- **Load:** {level}, {test.duration:g}s, {flags['workers']} worker(s)",
        f"- **When:** {time.strftime('%Y-%m-%d %H:%M:%S')}", "",
        "## Metrics", "",
        "| metric | value |", "|---|---|",
        f"| requests | {s['requests']} |",
        f"| throughput | {s['rps']:.0f} req/s |",
        f"| p50 | {s['p50_ms']:.0f} ms |",
        f"| p95 | {s['p95_ms']:.0f} ms |",
        f"| p99 | {s['p99_ms']:.0f} ms |",
        f"| error rate | {s['error_rate']:.2%} |", "",
    ]
    prev = flags.get("prev")
    if prev:
        L += [f"vs previous run #{prev['id']}: p95 {_pct(s['p95_ms'], prev.get('p95_ms'))}, "
              f"throughput {_pct(s['rps'], prev.get('rps'))}, error rate "
              f"{(s['error_rate'] - (prev.get('error_rate') or 0)) * 100:+.2f} pp", ""]
    if checks:
        L += ["## Thresholds", "", "| metric | limit | actual | |", "|---|---|---|---|"]
        for c in checks:
            L.append(f"| {c['metric']} | {c['limit']} | {c['actual']:.4g} | "
                     f"{'pass' if c['ok'] else 'FAIL'} |")
        L.append("")
    steps = s.get("steps")
    if steps:
        L += ["## Steps", "", f"| step | {test.unit} | req/s | p95 | errors |",
              "|---|---|---|---|---|"]
        for st in steps:
            L.append(f"| {st['step']} | {st['vus']} | {st['rps']:.0f} | "
                     f"{st['p95_ms']:.0f} ms | {st['error_rate']:.1%} |")
        L.append("")
    L += ["## Notes", ""] + [f"- {_clean(n)}" for n in notes] + [""]
    return "\n".join(L)


def write(root, text: str) -> Path:
    p = Path(root) / "latest-run.md"
    p.write_text(text, encoding="utf-8")
    return p
