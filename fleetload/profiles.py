"""Load profiles: each test kind is a schedule of (start_second, vus) points.

One engine, five shapes. The schedule is also what analysis uses to slice phases.
"""
from __future__ import annotations

import math

from .api import Test


def build_schedule(t: Test) -> list[tuple[float, int]]:
    d = t.duration
    if t.kind in ("load", "soak"):
        if t.ramp <= 0:
            return [(0.0, t.level)]
        n = max(1, math.ceil(t.ramp))
        pts = [(float(i), max(1, round(t.level * (i + 1) / n))) for i in range(n)]
        return pts + [(float(n), t.level)]
    if t.kind == "stress":
        n = max(1, math.ceil(d))
        return [(float(i), max(1, round(t.level * (i + 1) / n))) for i in range(n)]
    if t.kind == "spike":
        return [(0.0, t.level), (d * 0.4, t.spike_level), (d * 0.6, t.level)]
    if t.kind == "volume":
        return [(d * i / t.steps, max(1, round(t.level * (i + 1) / t.steps)))
                for i in range(t.steps)]
    raise ValueError(t.kind)


def vus_at(schedule, sec: float) -> int:
    cur = schedule[0][1]
    for start, v in schedule:
        if start <= sec:
            cur = v
        else:
            break
    return cur


def phases(t: Test) -> list[tuple[str, float, float]]:
    """Named (name, start_s, end_s) slices used by spike/volume analysis."""
    d = t.duration
    if t.kind == "spike":
        return [("baseline", 0, d * 0.4), ("burst", d * 0.4, d * 0.6), ("recovery", d * 0.6, d)]
    if t.kind == "volume":
        return [(f"step{i + 1}", d * i / t.steps, d * (i + 1) / t.steps) for i in range(t.steps)]
    return [("all", 0, d)]


def split_schedule(schedule, weights: list[float]) -> list[list[tuple[float, int]]]:
    """Split total VUs across workers by weight; cumulative rounding keeps sums exact."""
    total_w = sum(weights)
    cum = [0.0]
    for w in weights:
        cum.append(cum[-1] + w / total_w)
    out: list[list[tuple[float, int]]] = [[] for _ in weights]
    for start, v in schedule:
        prev = 0
        for i in range(len(weights)):
            upto = round(v * cum[i + 1])
            out[i].append((start, upto - prev))
            prev = upto
    return out
