"""Log-bucketed latency histogram (~1% resolution), stored as a sparse {bucket: count} dict.

Dicts merge by addition, so percentiles over many workers/windows are exact to the bucket
resolution (never average percentiles).
"""
from __future__ import annotations

import math

_LOG = math.log(1.01)
K = 1.0 / _LOG


def bucket(us: float) -> int:
    return int(math.log(max(1, us)) * K)


def value_ms(b: int) -> float:
    return math.exp((b + 0.5) * _LOG) / 1000.0


def merge(dst: dict, src: dict) -> dict:
    for k, v in src.items():
        dst[k] = dst.get(k, 0) + v
    return dst


def percentile_ms(hist: dict, q: float) -> float:
    total = sum(hist.values())
    if not total:
        return 0.0
    target = max(1, math.ceil(q / 100.0 * total))
    seen = 0
    for b in sorted(hist):
        seen += hist[b]
        if seen >= target:
            return value_ms(b)
    return value_ms(max(hist))
