"""Turn merged 1s windows into summaries, threshold verdicts and per-kind findings."""
from __future__ import annotations

import math

from .histogram import merge, percentile_ms
from .profiles import phases


def stats(windows: list[dict], elapsed: float | None = None) -> dict:
    hist: dict = {}
    count = errors = 0
    for w in windows:
        count += w["count"]
        errors += w["errors"]
        merge(hist, w["hist"])
    secs = elapsed if elapsed is not None else sum(w.get("duration", 1.0) for w in windows)
    secs = max(secs, 1e-9)
    return {
        "requests": count, "errors": errors,
        "error_rate": errors / count if count else 0.0,
        "rps": count / secs,
        "p50_ms": percentile_ms(hist, 50), "p95_ms": percentile_ms(hist, 95),
        "p99_ms": percentile_ms(hist, 99),
    }


def evaluate(thresholds: dict, s: dict) -> list[dict]:
    out = []
    for key, limit in thresholds.items():
        actual = s["rps"] if key == "min_rps" else s[key]
        ok = actual >= limit if key == "min_rps" else actual <= limit
        out.append({"metric": key, "limit": limit, "actual": actual, "ok": ok})
    return out


def _slice(windows, t0, t1):
    return [w for w in windows if t0 <= w["seq"] < t1]


def _slack(base_p95):  # ignore sub-5ms wobble when comparing latencies
    return max(base_p95 * 1.5, base_p95 + 5)


def analyze(test, windows: list[dict], broke_at: dict | None) -> dict:
    """Return {"extras": {...}, "notes": [...], "failures": [...]} for this kind."""
    notes, failures, extras = [], [], {}
    k = test.kind
    if k == "stress":
        if broke_at:
            extras["breaking_point"] = broke_at
            notes.append(
                f"Breaking point: errors exceeded {test.break_error_rate:.0%} at about "
                f"{broke_at['vus']} {test.unit} (~{broke_at['rps']:.0f} req/s, p95 "
                f"{broke_at['p95_ms']:.0f} ms)."
                if broke_at.get("reason") == "errors" else
                f"Breaking point: p95 exceeded {test.break_p95_ms} ms at about "
                f"{broke_at['vus']} {test.unit}.")
        else:
            notes.append(f"No breaking point found up to {test.level} {test.unit}; raise the level or duration.")
    elif k == "volume":
        steps = []
        for name, t0, t1 in phases(test):
            ws = _slice(windows, t0, t1)
            if ws:
                s = stats(ws)
                steps.append({"step": name, "vus": ws[-1]["vus"], "rps": s["rps"],
                              "p95_ms": s["p95_ms"], "error_rate": s["error_rate"]})
        extras["steps"] = steps
        degr = None
        for st in steps[1:]:
            if st["p95_ms"] > _slack(steps[0]["p95_ms"]) * 1.33 or st["error_rate"] > 0.01:
                degr = st
                break
        if degr:
            extras["degradation_vus"] = degr["vus"]
            notes.append(f"Performance starts degrading at {degr['vus']} {test.unit} "
                         f"(p95 {degr['p95_ms']:.0f} ms vs {steps[0]['p95_ms']:.0f} ms at "
                         f"{steps[0]['vus']} {test.unit}).")
        elif steps:
            notes.append(f"No degradation through {steps[-1]['vus']} {test.unit}.")
    elif k == "spike":
        ph = {n: stats(_slice(windows, a, b)) for n, a, b in phases(test)}
        extras["phases"] = ph
        base, rec = ph["baseline"], ph["recovery"]
        if rec["requests"] and base["requests"]:
            ok = (rec["p95_ms"] <= _slack(base["p95_ms"])
                  and rec["error_rate"] <= max(base["error_rate"] * 2, 0.01))
            extras["recovered"] = ok
            if ok:
                notes.append("Recovered after the spike: recovery latency/errors match baseline.")
            else:
                failures.append("did not recover after the spike")
                notes.append(f"Did NOT recover: recovery p95 {rec['p95_ms']:.0f} ms vs baseline "
                             f"{base['p95_ms']:.0f} ms, errors {rec['error_rate']:.1%}.")
    elif k == "soak":
        if len(windows) >= 8:
            q = len(windows) // 4
            first, last = stats(windows[:q]), stats(windows[-q:])
            extras["drift"] = {"first_p95_ms": first["p95_ms"], "last_p95_ms": last["p95_ms"],
                               "first_error_rate": first["error_rate"],
                               "last_error_rate": last["error_rate"]}
            if (last["p95_ms"] > _slack(first["p95_ms"])
                    or last["error_rate"] > max(first["error_rate"] * 2, 0.01)):
                failures.append("degradation over time")
                notes.append(f"Degraded over time: p95 {first['p95_ms']:.0f} -> "
                             f"{last['p95_ms']:.0f} ms, errors {first['error_rate']:.1%} -> "
                             f"{last['error_rate']:.1%} (first vs last quarter).")
            else:
                notes.append("Stable over time: no latency or error drift detected.")
        else:
            notes.append("Soak run too short to assess drift (need >= 8 s of data).")
    return {"extras": extras, "notes": notes, "failures": failures}


def check_break(test, recent: list[dict], vus: int) -> dict | None:
    """Stress early-stop: errors (or p95) beyond the limit for 3 consecutive windows."""
    if test.kind != "stress" or len(recent) < 3:
        return None
    last3 = recent[-3:]
    s = stats(last3)
    if s["error_rate"] > test.break_error_rate:
        reason = "errors"
    elif test.break_p95_ms and s["p95_ms"] > test.break_p95_ms:
        reason = "latency"
    else:
        return None
    # report the load level where it started, not where we noticed
    return {"vus": last3[0]["vus"], "rps": stats(last3[:1])["rps"], "p95_ms": s["p95_ms"],
            "error_rate": s["error_rate"], "reason": reason, "stopped_at_vus": vus}


def clean(o):
    """Make summaries JSON-safe."""
    if isinstance(o, dict):
        return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    if isinstance(o, float) and (math.isnan(o) or math.isinf(o)):
        return None
    return o


CODE_LABELS = {"0": "connection_error", "-1": "timeout", "-2": "shed"}


def check_abort(test, merged: list[dict], warm: int, environment: str | None = None) -> dict | None:
    """Abort limits for non-stress runs: breach for 3 consecutive measured windows."""
    production = environment == "production" or test.environment == "production"
    if test.kind == "stress" or (
            test.abort_error_rate is None and test.abort_p95_ms is None and not production):
        return None
    recent = [m for m in merged if m["seq"] >= warm][-3:]
    if len(recent) < 3:
        return None
    s = stats(recent)
    error_limit = test.abort_error_rate
    if error_limit is None and production:
        error_limit = 0.05
    if error_limit is not None and s["error_rate"] > error_limit:
        reason = f"error rate {s['error_rate']:.1%} exceeded the abort limit {error_limit:.1%}"
    elif test.abort_p95_ms is not None and s["p95_ms"] > test.abort_p95_ms:
        reason = f"p95 {s['p95_ms']:.0f} ms exceeded the abort limit {test.abort_p95_ms:g} ms"
    else:
        return None
    return {"reason": reason, "at_second": recent[-1]["seq"] + 1}


def status_codes(windows: list[dict]) -> dict:
    """Error status codes seen, with readable names for the special ones."""
    out: dict = {}
    for w in windows:
        for c, n in w["codes"].items():
            label = CODE_LABELS.get(c, c)
            out[label] = out.get(label, 0) + n
    return out
