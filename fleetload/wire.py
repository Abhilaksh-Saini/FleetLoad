"""Validation of data that comes back from workers. A worker is not trusted: a bug or a hostile
machine must not be able to crash the coordinator or make it use unbounded memory."""
from __future__ import annotations

import json

MAX_RESPONSE = 8 * 1024 * 1024
MAX_WINDOWS_PER_POLL = 10_000
MAX_HIST_BUCKETS = 4_000
MAX_BUCKET = 3_500  # ~1% buckets reach ~1e15 microseconds; anything higher is nonsense
MAX_CODES = 200


def _int(x: dict, key: str, lo: int, hi: int) -> int:
    v = x.get(key)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise ValueError(f"bad {key}")
    return v


def _num(x: dict, key: str, lo: float, hi: float) -> float:
    v = x.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
        raise ValueError(f"bad {key}")
    return float(v)


def parse_json(raw: bytes):
    if len(raw) > MAX_RESPONSE:
        raise ValueError("response too large")
    try:
        return json.loads(raw)
    except ValueError:
        raise ValueError("response is not JSON") from None


def parse_object(raw: bytes) -> dict:
    """Parse a bounded JSON object used by coordinator and worker control messages."""
    value = parse_json(raw)
    if not isinstance(value, dict):
        raise ValueError("JSON message must be an object")
    return value


def validate_window(x, expected_seq: int) -> dict:
    """Return a normalised window (int histogram keys) or raise ValueError."""
    if not isinstance(x, dict):
        raise ValueError("window is not an object")
    seq = _int(x, "seq", 0, 10**7)
    if seq != expected_seq:
        raise ValueError("windows out of order")
    count = _int(x, "count", 0, 10**10)
    errors = _int(x, "errors", 0, count)
    vus = _int(x, "vus", 0, 10**8)
    cpu = _num(x, "cpu", 0, 1000)
    lag = _num(x, "lag_ms", 0, 10**8)
    duration = x.get("duration", 1.0)
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not 0 < duration <= 1:
        raise ValueError("bad duration")
    raw_hist, raw_codes = x.get("hist"), x.get("codes")
    if not isinstance(raw_hist, dict) or len(raw_hist) > MAX_HIST_BUCKETS:
        raise ValueError("bad hist")
    if not isinstance(raw_codes, dict) or len(raw_codes) > MAX_CODES:
        raise ValueError("bad codes")
    hist, total = {}, 0
    for k, v in raw_hist.items():
        try:
            b = int(k)
        except (TypeError, ValueError):
            raise ValueError("bad hist key") from None
        if not 0 <= b <= MAX_BUCKET or isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError("bad hist entry")
        hist[b] = v
        total += v
    if total > count:
        raise ValueError("hist larger than count")
    codes = {}
    for k, v in raw_codes.items():
        try:
            int(k)
        except (TypeError, ValueError):
            raise ValueError("bad code key") from None
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError("bad code entry")
        codes[str(int(k))] = v
    return {"seq": seq, "count": count, "errors": errors, "hist": hist, "codes": codes,
            "vus": vus, "cpu": cpu, "lag_ms": lag, "duration": float(duration)}
