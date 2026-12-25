"""CLI: fleetload run URL | worker | history"""
from __future__ import annotations

import argparse
import sys
import time


def _parse_worker(spec: str):
    from . import launchers as L
    kind, _, arg = spec.partition(":")
    if kind == "local":
        return L.local(int(arg) if arg else None)
    if kind == "docker":
        return L.docker(int(arg) if arg else 1)
    if kind == "host":
        return L.host(arg)  # token from FLEETLOAD_TOKEN
    if kind == "ssh":
        return L.ssh(arg)
    raise SystemExit(
        f"bad --workers value {spec!r}: use local[:N], docker[:N], host:URL, ssh:USER@HOST")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "worker":
        from .worker.server import main as worker_main
        return worker_main(argv[1:])
    p = argparse.ArgumentParser(prog="fleetload")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run a test against a URL")
    r.add_argument("url")
    r.add_argument("--kind", default="load", choices=["load", "stress", "spike", "soak", "volume"])
    r.add_argument("--vus", type=int, default=10)
    r.add_argument("--duration", default="30s")
    r.add_argument("--env", choices=["staging", "production"],
                   help="environment label (inferred from fleetload.toml when omitted)")
    r.add_argument("--allow-production", action="store_true")
    r.add_argument("--workers", action="append", default=[],
                   help="local[:N] | docker[:N] | host:URL | ssh:USER@HOST (repeatable)")
    r.add_argument("--p95", type=float, help="fail if p95 exceeds this many ms")
    r.add_argument("--error-rate", type=float, help="fail if error rate exceeds this (0-1)")
    r.add_argument("--warmup", default=0)
    r.add_argument("--mode", default="closed", choices=["closed", "open"],
                   help="open = fixed arrival rate (needs --rate)")
    r.add_argument("--rate", type=int, help="open mode: requests per second")
    r.add_argument("--spike-vus", type=int, help="spike VU level (closed-loop spike tests)")
    r.add_argument("--spike-rate", type=int, help="spike request rate (open-loop spike tests)")
    r.add_argument("--steps", type=int, default=5, help="number of volume levels")
    r.add_argument("--method", default="GET")
    r.add_argument("--header", action="append", default=[], metavar="'Name: value'",
                   help="repeatable; prefer FLEETLOAD_HEADER_<NAME> env for secrets")
    r.add_argument("--body")
    r.add_argument("--ws-message", help="WebSocket message (alternative to --body)")
    r.add_argument("--abort-error-rate", type=float, help="stop and fail above this (0-1) for 3 s")
    r.add_argument("--abort-p95-ms", "--abort-p95", dest="abort_p95_ms", type=float,
                   help="stop and fail above this p95 (ms) for 3 s")
    sub.add_parser("worker", help="start a worker (see: fleetload worker --help)")
    e = sub.add_parser("export", help="print a recorded run as JSON (or its per-second series as CSV)")
    e.add_argument("run_id", type=int)
    e.add_argument("--csv", action="store_true", help="per-second series as CSV")
    sub.add_parser("doctor", help="measure this machine's load-generation capacity")
    c = sub.add_parser("compare", help="compare two recorded runs")
    c.add_argument("a", type=int)
    c.add_argument("b", type=int)
    h = sub.add_parser("history", help="list recent runs")
    h.add_argument("-n", type=int, default=10)
    a = p.parse_args(argv)

    if a.cmd == "doctor":
        from .doctor import main as doctor_main
        return doctor_main()
    if a.cmd == "export":
        import csv
        import json

        from .store import Store
        doc = Store(".").get_report(a.run_id)
        if not doc:
            print("error: no JSON report for that run id", file=sys.stderr)
            return 2
        if a.csv:
            rows = doc["series"]
            w = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]) if rows else ["second"])
            w.writeheader()
            w.writerows(rows)
        else:
            print(json.dumps(doc, indent=2))
        return 0
    if a.cmd == "compare":
        from .store import Store
        st = Store(".")
        x, y = st.get(a.a), st.get(a.b)
        if not x or not y:
            print("error: unknown run id", file=sys.stderr)
            return 2
        print(f"{'':12}{'#' + str(a.a):>12}{'#' + str(a.b):>12}{'change':>10}")
        for k, label in (("rps", "req/s"), ("p50_ms", "p50 ms"), ("p95_ms", "p95 ms"),
                         ("p99_ms", "p99 ms"), ("error_rate", "error rate")):
            va, vb = x.get(k) or 0, y.get(k) or 0
            ch = f"{(vb - va) / va:+.0%}" if va else "n/a"
            print(f"{label:12}{va:>12.4g}{vb:>12.4g}{ch:>10}")
        return 0
    if a.cmd == "history":
        from .store import Store
        for x in Store(".").history(a.n):
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(x["started"]))
            print(f"#{x['id']:<4} {when}  {x['verdict']:<7} {x['kind']:<7} {x['env']:<10} "
                  f"rps={x['rps'] or 0:<7.0f} p95={x['p95_ms'] or 0:.0f}ms  {x['name']}")
        return 0

    import os

    from . import Test, run
    if a.body is not None and a.ws_message is not None:
        p.error("--body and --ws-message cannot be used together")
    body = a.ws_message if a.ws_message is not None else a.body
    headers = {}
    for h_ in a.header:
        k, _, v = h_.partition(":")
        headers[k.strip()] = v.strip()
    for k, v in os.environ.items():  # FLEETLOAD_HEADER_X_API_KEY -> X-API-KEY
        if k.startswith("FLEETLOAD_HEADER_"):
            headers[k[len("FLEETLOAD_HEADER_"):].replace("_", "-")] = v
    thresholds = {}
    if a.p95 is not None:
        thresholds["p95_ms"] = a.p95
    if a.error_rate is not None:
        thresholds["error_rate"] = a.error_rate
    try:
        test = Test(a.url, kind=a.kind, environment=a.env, vus=a.vus, duration=a.duration,
                    thresholds=thresholds, warmup=a.warmup, allow_production=a.allow_production,
                    mode=a.mode, rate=a.rate, spike_vus=a.spike_vus, spike_rate=a.spike_rate,
                    steps=a.steps, method=a.method, headers=headers, body=body,
                    abort_error_rate=a.abort_error_rate, abort_p95_ms=a.abort_p95_ms)
        res = run(test, [_parse_worker(w) for w in a.workers] or None)
    except (ValueError, RuntimeError, PermissionError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return {"pass": 0, "fail": 1, "inconclusive": 3}[res.verdict]


if __name__ == "__main__":
    sys.exit(main())
