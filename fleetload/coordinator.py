"""Coordinator: plan -> check workers -> barrier start -> pull windows -> aggregate -> store ->
evaluate -> report (Markdown and JSON).

Only this process touches SQLite. Windows are merged across workers by second (histograms are
added, not averaged). Everything that comes back from a worker is validated first.

Run safety and honesty:
  * a worker that stops answering is marked lost and its share of the load is moved onto the
    survivors (`/rebalance`); the run still ends "inconclusive", never a silent pass;
  * non-stress runs can abort themselves on an error-rate or p95 limit (production defaults
    to 5% errors);
  * verdicts are pass | fail | inconclusive. A saturated generator, shed arrivals or a lost
    worker make a run inconclusive.
"""
from __future__ import annotations

import asyncio
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp

from . import __version__, analysis, config, jsonreport, report, wire
from .api import Test
from .histogram import merge
from .launchers import Endpoint, Launcher, local
from .profiles import build_schedule, split_schedule, vus_at
from .store import Store

POLL = 1.0
POLL_TIMEOUT = aiohttp.ClientTimeout(total=3)  # a silent worker must not stall every other one
DEAD_AFTER = 3  # failure points: 1 per bad/timed-out poll, 2 per refused connection


class JobRefused(RuntimeError):
    """A worker rejected the job spec (limits, allow list, validation)."""


@dataclass
class Result:
    run_id: int
    verdict: str  # pass | fail | inconclusive
    summary: dict
    checks: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    reasons: list = field(default_factory=list)
    degraded: bool = False
    generator_bound: bool = False
    aborted: bool = False
    report: dict = field(default_factory=dict)  # same content as latest-run.json
    report_path: Path | None = None
    json_path: Path | None = None

    @property
    def passed(self) -> bool:
        return self.verdict == "pass"


class _W:
    def __init__(self, ep: Endpoint, idx: int):
        self.ep = ep
        self.idx = idx
        self.last = -1
        self.fails = 0
        self.done = False
        self.dead = False
        self.error: str | None = None
        self.rtt = 0.0  # ms, best of 3 health pings


def _merge_second(parts: list[dict]) -> dict:
    out = {"seq": parts[0]["seq"], "count": 0, "errors": 0, "hist": {}, "codes": {},
           "vus": 0, "cpu": 0.0, "lag_ms": 0.0, "duration": 0.0}
    for p in parts:
        out["count"] += p["count"]
        out["errors"] += p["errors"]
        out["vus"] += p["vus"]
        out["cpu"] = max(out["cpu"], p["cpu"])
        out["lag_ms"] = max(out["lag_ms"], p["lag_ms"])
        out["duration"] = max(out["duration"], p.get("duration", 1.0))
        merge(out["hist"], p["hist"])
        for c, n in p["codes"].items():
            out["codes"][c] = out["codes"].get(c, 0) + n
    return out


async def arun(test: Test, workers=None, root=".", progress=True) -> Result:
    environment = config.validate_environment_policy(test, root)
    test.resolve_environment(environment)
    launchers: list[Launcher] = (
        [local()] if workers is None else list(workers) if isinstance(workers, (list, tuple))
        else [workers])
    started: list[Launcher] = []
    store = Store(root)
    try:
        eps: list[Endpoint] = []
        for ln in launchers:
            started.append(ln)
            eps += await ln.start(max_workers=test.peak_level)
        return await _run(test, eps, store, root, progress, environment)
    finally:
        for ln in started:
            await ln.stop()
        store.close()


async def _read_capped(r) -> bytes:
    buf = bytearray()
    async for chunk in r.content.iter_chunked(65536):
        buf += chunk
        if len(buf) > wire.MAX_RESPONSE:
            raise ValueError("response too large")
    return bytes(buf)


async def _run(test, eps, store, root, progress, environment) -> Result:
    log = (lambda m: print(m, file=sys.stderr, flush=True)) if progress else (lambda m: None)
    ws = [_W(e, i) for i, e in enumerate(eps)]
    schedule = build_schedule(test)
    warm = int(test.warmup + 0.999) if test.warmup else 0
    run_id = store.create_run(test)
    prev = store.previous(test.name, test.kind, run_id)
    rebalances: list[str] = []
    per_worker: dict[int, list] = {}

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
        async def call(w: _W, method, path, **kw):
            async with http.request(method, w.ep.url + path, ssl=w.ep.ssl_context(),
                                    headers={"X-Fleetload-Token": w.ep.token}, **kw) as r:
                raw = await _read_capped(r)
                if r.status == 401:
                    raise PermissionError(f"worker {w.ep.name} rejected the token")
                if r.status == 400:
                    raise JobRefused(f"worker {w.ep.name} refused the job: "
                                     f"{raw.decode('utf-8', 'replace')[:200]}")
                if r.status >= 400:
                    raise aiohttp.ClientResponseError(r.request_info, r.history, status=r.status)
                return wire.parse_object(raw)

        async def preflight(w: _W):
            rtts, info = [], {}
            for _ in range(3):
                t0 = time.perf_counter()
                async with http.get(w.ep.url + "/health", ssl=w.ep.ssl_context()) as r:
                    info = wire.parse_object(await _read_capped(r))
                rtts.append((time.perf_counter() - t0) * 1000)
            w.rtt = min(rtts)
            theirs = str(info.get("version", "?")).split(".")[:2]
            if theirs != __version__.split(".")[:2]:
                raise RuntimeError(
                    f"worker {w.ep.name} runs fleetload {info.get('version')}, coordinator runs "
                    f"{__version__}; install the same minor version on both")

        res = await asyncio.gather(*(preflight(w) for w in ws), return_exceptions=True)
        for w, r in zip(ws, res):
            if isinstance(r, RuntimeError):
                raise r
            if isinstance(r, Exception):
                w.dead, w.error = True, f"unreachable: {r!r}"
        healthy = [w for w in ws if not w.dead]
        if not healthy:
            raise RuntimeError("no worker is reachable: " + "; ".join(w.error for w in ws))

        def plan(survivors, t0: float):
            """Split the schedule over the survivors; keep each one's history before t0."""
            parts = split_schedule(schedule, [w.ep.weight for w in survivors])
            for w, part in zip(survivors, parts):
                kept = [(t, v) for t, v in per_worker.get(w.idx, []) if t < t0]
                tail = [(t, v) for t, v in part if t > t0]
                per_worker[w.idx] = kept + [(t0, vus_at(part, t0))] + tail

        async def replan(survivors, t0: float, lost_name: str):
            remaining = list(survivors)
            while remaining:
                plan(remaining, t0)
                out = await asyncio.gather(
                    *(call(w, "POST", "/rebalance", json={"schedule": per_worker[w.idx]})
                      for w in remaining), return_exceptions=True)
                failed = []
                for w, result in zip(remaining, out):
                    if isinstance(result, Exception) or result.get("updated") is not True:
                        w.dead = True
                        w.error = f"failed to acknowledge rebalance: {result!r}"
                        failed.append(w)
                if not failed:
                    rebalances.append(
                        f"load moved onto {len(remaining)} worker(s) at {t0:.0f}s after "
                        f"losing {lost_name}")
                    return remaining
                remaining = [w for w in remaining if w not in failed]
            return []

        plan(healthy, 0.0)

        async def start_one(w: _W):
            try:
                await call(w, "POST", "/stop")  # clear a job left over by a crashed coordinator
            except (aiohttp.ClientError, ValueError, OSError, asyncio.TimeoutError):
                pass
            spec = test.job_spec(w.ep.target_for(test.target), per_worker[w.idx])
            for attempt in range(5):
                try:
                    await call(w, "POST", "/start", json=spec)
                    return
                except aiohttp.ClientResponseError as e:
                    if e.status == 409 and attempt < 4:
                        await asyncio.sleep(0.5)
                        continue
                    raise

        log(f"run #{run_id}: {test.name} | {len(healthy)} worker(s) | {test.duration:g}s")
        res = await asyncio.gather(*(start_one(w) for w in healthy), return_exceptions=True)
        for w, r in zip(healthy, res):
            if isinstance(r, (PermissionError, JobRefused)):
                raise r
            if isinstance(r, Exception):
                w.dead, w.error = True, f"failed to start: {r!r}"
        live = [w for w in ws if not w.dead]
        if not live:
            raise RuntimeError("no worker could start: " + "; ".join(w.error for w in ws))
        if len(live) < len(healthy):
            live = await replan(live, 0.0, "a worker that failed to start")

        # Relative delays compensate for each worker's half round-trip signal travel time.
        async def go(w: _W):
            delay_ms = max(0.0, (max(x.rtt for x in live) - w.rtt) / 2)
            await call(w, "POST", "/go", json={"delay_ms": delay_ms})

        res = await asyncio.gather(*(go(w) for w in live), return_exceptions=True)
        go_failed = []
        for w, r in zip(live, res):
            if isinstance(r, Exception):
                w.dead, w.error = True, f"failed to start: {r!r}"
                go_failed.append(w)
        if go_failed:
            live = [w for w in live if w not in go_failed]
            live = await replan(live, 0.0, "a worker that failed to start")
            res = await asyncio.gather(*(go(w) for w in live), return_exceptions=True)
            for w, r in zip(live, res):
                if isinstance(r, Exception):
                    w.dead, w.error = True, f"failed to start: {r!r}"
            live = [w for w in live if not w.dead]
        t_start = time.monotonic()

        pending: dict[int, list[dict]] = {}
        merged: list[dict] = []  # completed seconds, in order
        broke_at = aborted = None
        stopped_early = False
        next_seq = 0
        known_lost = {w.idx for w in ws if w.dead}
        deadline = t_start + test.duration + 30

        async def poll(w: _W):
            if w.dead or w.done:
                return []
            try:
                d = await call(w, "GET", f"/windows?after={w.last}", timeout=POLL_TIMEOUT)
                raw = d["windows"]
                if not isinstance(raw, list) or len(raw) > wire.MAX_WINDOWS_PER_POLL:
                    raise ValueError("bad window list")
                wins = [wire.validate_window(x, w.last + 1 + i) for i, x in enumerate(raw)]
                done, err = bool(d["done"]), d.get("error")
            except (PermissionError, JobRefused):
                raise
            except (aiohttp.ClientError, ValueError, KeyError, TypeError, OSError,
                    asyncio.TimeoutError) as e:
                # a refused connection means the process is gone: count it double
                w.fails += 2 if isinstance(e, aiohttp.ClientConnectorError) else 1
                if w.fails >= DEAD_AFTER:
                    w.dead, w.error = True, f"stopped responding or sent bad data ({e!r:.80})"
                return []
            w.fails = 0
            if wins:
                w.last = wins[-1]["seq"]
            if done:
                w.done = True
                if isinstance(err, str) and err:
                    w.dead, w.error = True, err
                elif not stopped_early and time.monotonic() - t_start < test.duration:
                    w.dead, w.error = True, "worker finished before the configured duration"
            return [(w, x) for x in wins]

        while True:
            await asyncio.sleep(POLL)
            got = [x for part in await asyncio.gather(*(poll(w) for w in ws)) for x in part]
            rows = []
            for w, x in got:
                pending.setdefault(x["seq"], []).append(x)
                rows.append((w.ep.name, x))
            if rows:
                store.add_windows(run_id, rows)
            lost_now = [w for w in ws if w.dead and w.idx not in known_lost]
            for w in lost_now:
                known_lost.add(w.idx)
            survivors = [w for w in ws if not (w.dead or w.done)]
            if lost_now and survivors and not stopped_early:
                survivors = await replan(survivors, max(1.0, time.monotonic() - t_start),
                                         ", ".join(w.ep.name for w in lost_now))
            live = survivors
            horizon = min((w.last for w in live), default=10**9)
            while next_seq in pending and (next_seq <= horizon or not live):
                m = _merge_second(pending.pop(next_seq))
                merged.append(m)
                next_seq += 1
                if progress and next_seq % 5 == 0:
                    s = analysis.stats(merged[-5:])
                    log(f"  t={next_seq:>4}s level={m['vus']:<5} rps={s['rps']:<7.0f} "
                        f"p95={s['p95_ms']:<6.0f}ms err={s['error_rate']:.1%}")
                if not stopped_early:
                    broke_at = analysis.check_break(test, merged, m["vus"])
                    aborted = None if broke_at else analysis.check_abort(
                        test, merged, warm, environment=environment)
                    if broke_at or aborted:
                        stopped_early = True
                        await asyncio.gather(*(call(w, "POST", "/stop") for w in live),
                                             return_exceptions=True)
            if not live and next_seq not in pending:
                break
            if time.monotonic() > deadline:
                for w in live:
                    w.dead, w.error = True, "timed out"
                break

    # ---- evaluate -------------------------------------------------------------------------
    degraded = any(w.dead or w.error for w in ws)
    measured = [m for m in merged if m["seq"] >= warm] or merged
    run_elapsed = min(test.duration, max(0.0, time.monotonic() - t_start))
    s = analysis.stats(measured, elapsed=max(0.0, run_elapsed - warm))
    an = analysis.analyze(test, measured if test.kind != "volume" else merged, broke_at)
    codes = analysis.status_codes(measured)
    checks = analysis.evaluate(test.thresholds, s)
    failures = list(an["failures"]) + [f"{c['metric']} {c['actual']:.4g} vs {c['limit']}"
                                       for c in checks if not c["ok"]]
    if aborted:
        failures.append(f"aborted at {aborted['at_second']}s: {aborted['reason']}")
    if not s["requests"]:
        failures.append("no requests completed")
    bad = sum(1 for m in measured if m["cpu"] > 0.85 or m["lag_ms"] > 100)
    gen_bound = bool(measured) and bad / len(measured) > 0.2
    shed = codes.get("shed", 0)
    inconclusive = []
    if degraded:
        inconclusive.append("a worker was lost or reported an error during the run")
    if gen_bound:
        inconclusive.append("the load generator looked saturated (CPU > 85% or event-loop lag "
                            "> 100 ms in over 20% of seconds)")
    if shed:
        inconclusive.append(f"{shed} arrivals were shed at the in-flight cap, so the offered "
                            "load was not delivered")
    verdict = "fail" if failures else ("inconclusive" if inconclusive else "pass")
    reasons = failures or inconclusive

    notes = [f"{s['requests']} requests, {s['rps']:.0f} req/s, p95 {s['p95_ms']:.0f} ms, "
             f"{s['error_rate']:.2%} errors."] + an["notes"]
    if codes:
        notes.append("Error codes: " + ", ".join(f"{k} x{v}" for k, v in sorted(codes.items())))
    if stopped_early and broke_at:
        notes.append("Run stopped early once the breaking point was confirmed.")
    for f in failures:
        notes.append(f"FAILED: {f}")
    notes += [f"REBALANCED: {r}." for r in rebalances]
    for w in ws:
        if w.dead or w.error:
            notes.append(f"DEGRADED: worker {w.ep.name} {w.error}; results cover surviving workers.")
    if verdict == "inconclusive":
        notes.append("INCONCLUSIVE: " + "; ".join(inconclusive) + ". Do not trust this result.")

    summary = analysis.clean({**s, **an["extras"], "status_codes": codes, "degraded": degraded,
                              "generator_bound": gen_bound, "checks": checks})
    flags = {"degraded": degraded, "generator_bound": gen_bound,
             "aborted": bool(aborted), "stopped_early": stopped_early,
             "shed_requests": shed, "rebalanced": rebalances}
    workers_info = [{"name": w.ep.name, "rtt_ms": round(w.rtt, 1),
                     "status": "lost" if w.dead else ("error" if w.error else "ok"),
                     "error": w.error} for w in ws]
    doc = jsonreport.build(test, run_id, verdict, reasons,
                           analysis.clean({**s, **an["extras"], "status_codes": codes}),
                           checks, notes, flags, merged, workers_info)
    store.finish_run(run_id, verdict, summary, doc)
    text = report.render(test, run_id, {**s, **an["extras"]}, verdict, checks, notes,
                         {"workers": len(ws), "prev": prev, "reasons": reasons})
    path = report.write(root, text)
    jpath = jsonreport.write(root, doc)
    log(f"{verdict.upper()}: {notes[0]} -> {path}")
    return Result(run_id, verdict, summary, checks, notes, reasons, degraded, gen_bound,
                  bool(aborted), doc, path, jpath)


def run(test: Test, workers=None, root=".", progress=True) -> Result:
    return asyncio.run(arun(test, workers, root, progress))
