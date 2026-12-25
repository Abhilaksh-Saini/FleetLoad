"""Worker-side load generator, driven by a schedule, emitting 1s windows.

Two modes:
  closed  the schedule is a VU count; each VU sends, waits for the reply, repeats.
  open    the schedule is an arrival rate (req/s); requests start on the clock whether or not
          earlier ones finished, and latency is measured from the *intended* start time, so a
          stalled target cannot hide its own latency (no coordinated omission).

Windows carry only counters + a sparse histogram, so bandwidth is tiny regardless of RPS and
memory stays flat on soak tests. The worker also reports its own CPU and event-loop lag so
the coordinator can flag "generator-bound" runs.
"""
from __future__ import annotations

import asyncio
import math
import time
from bisect import bisect_right

from ..histogram import bucket
from .protocols import make_protocol

TICK = 0.05
TIMEOUT = -1  # a request that timed out: counted as an error, latency IS recorded
SHED = -2  # open loop: arrival dropped at the in-flight cap
GO_WAIT = 60.0
MAX_BUFFERED_WINDOWS = 20_000  # coordinator went away; stop instead of growing without bound


class LoadJob:
    def __init__(self, spec: dict):
        self.spec = spec
        self.schedule = [(float(t), int(v)) for t, v in spec["schedule"]]
        self._starts = [t for t, _ in self.schedule]
        self.duration = float(spec["duration"])
        self.think = float(spec.get("think_time", 0))
        self.open = spec.get("mode") == "open"
        self.max_inflight = int(spec.get("max_inflight", 10_000))
        self.wait_for_go = bool(spec.get("wait_for_go", False))
        self.idle_timeout = float(spec.get("idle_timeout", 30))
        self.go = asyncio.Event()
        self.last_touch = time.monotonic()
        self.windows: list[dict] = []
        self.done = False
        self.error: str | None = None
        self._stop = False
        self._win = self._new_window()

    @staticmethod
    def _new_window():
        return [0, 0, {}, {}]  # count, errors, hist, status codes

    def stop(self):
        self._stop = True

    def _level_at(self, sec: float) -> int:
        i = bisect_right(self._starts, sec) - 1
        return self.schedule[max(i, 0)][1]

    def update_schedule(self, schedule):
        """Replace the schedule (used when the coordinator rebalances after a worker loss)."""
        sched = [(float(t), int(v)) for t, v in schedule]
        self.schedule, self._starts = sched, [t for t, _ in sched]

    def take(self, after: int) -> list[dict]:
        """Return windows newer than `after`; the coordinator has everything <= after."""
        self.last_touch = time.monotonic()
        self.windows = [w for w in self.windows if w["seq"] > after]
        return list(self.windows)

    async def run(self):
        proto = make_protocol(self.spec)
        try:
            await proto.open()
            if self.wait_for_go:
                try:
                    await asyncio.wait_for(self.go.wait(), GO_WAIT)
                except asyncio.TimeoutError:
                    raise RuntimeError("no go signal from the coordinator") from None
            self.last_touch = time.monotonic()
            await self._loop(proto)
        except Exception as e:  # reported to the coordinator, never crashes the worker
            self.error = repr(e)
        finally:
            await proto.close()
            self.done = True

    def _record(self, status: int, us: int):
        w = self._win
        w[0] += 1
        if status <= 0 or status >= 400:
            w[1] += 1
            c = w[3]
            c[status] = c.get(status, 0) + 1
        if status and status != SHED:
            b = bucket(us)
            h = w[2]
            h[b] = h.get(b, 0) + 1

    async def _vu(self, proto):
        ctx = await proto.connect()
        execute, think, perf, rec = proto.execute, self.think, time.perf_counter_ns, self._record
        try:
            while True:
                t0 = perf()
                status = await execute(ctx)
                rec(status, (perf() - t0) // 1000)
                if think:
                    await asyncio.sleep(think)
        finally:
            await proto.disconnect(ctx)

    async def _arrival(self, proto, intended_ns: int, inflight: set, task_ref: list):
        try:
            status = await proto.execute(None)
            self._record(status, (time.perf_counter_ns() - intended_ns) // 1000)
        finally:
            inflight.discard(task_ref[0])

    def _emit(self, seq, level, cpu, lag, duration=1.0):
        c, e, h, codes = self._win
        self._win = self._new_window()
        self.windows.append({
            "seq": seq, "count": c, "errors": e, "hist": h,
            "codes": {str(k): v for k, v in codes.items()},
            "vus": level, "cpu": round(cpu, 3), "lag_ms": round(lag * 1000, 1),
            "duration": duration,
        })
        if len(self.windows) > MAX_BUFFERED_WINDOWS:
            self.error = "coordinator stopped collecting results"
            self._stop = True

    async def _loop(self, proto):
        n_windows = math.ceil(self.duration)
        start = time.perf_counter()
        workers: list[asyncio.Task] = []  # closed: one task per VU
        inflight: set[asyncio.Task] = set()  # open: one task per request
        seq, lag, owed = 0, 0.0, 0.0
        next_tick, prev = start + TICK, start
        last_cpu, last_wall = time.process_time(), start
        while True:
            await asyncio.sleep(max(0.0, next_tick - time.perf_counter()))
            now = time.perf_counter()
            lag = max(lag, now - next_tick)
            next_tick = max(next_tick + TICK, now + TICK / 2)
            t = now - start
            if time.monotonic() - self.last_touch > self.idle_timeout and not self._stop:
                self.error = "coordinator silent; job stopped"
                self._stop = True
            ending = self._stop or t >= self.duration
            level = 0 if ending else self._level_at(t)
            if self.open:
                owed += level * (now - prev)
                n, owed = int(owed), owed - int(owed)
                for i in range(n):
                    if len(inflight) >= self.max_inflight:
                        self._record(SHED, 0)  # shed: counted as an error, never queued
                        continue
                    intended = now - (now - prev) * (n - 1 - i) / n
                    ref: list = [None]
                    task = asyncio.create_task(
                        self._arrival(proto, int(intended * 1e9), inflight, ref))
                    ref[0] = task
                    inflight.add(task)
            else:
                while len(workers) < level:
                    workers.append(asyncio.create_task(self._vu(proto)))
                while len(workers) > level:
                    workers.pop().cancel()
            prev = now
            while seq < n_windows and t >= seq + 1:
                cpu_now = time.process_time()
                cpu = (cpu_now - last_cpu) / max(now - last_wall, 1e-6)
                last_cpu, last_wall = cpu_now, now
                self._emit(seq, self._level_at(seq + 0.5), cpu, lag)
                seq, lag = seq + 1, 0.0
            if ending:
                break
        for task in list(inflight):
            task.cancel()
        await asyncio.gather(*workers, *inflight, return_exceptions=True)
        if seq < n_windows and self._win[0]:
            self._emit(seq, 0, 0.0, lag, min(t, self.duration) - seq)
