"""Public test definition: a plain Python object, no config language."""
from __future__ import annotations

import base64
import re
from dataclasses import asdict, dataclass, field
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

KINDS = ("load", "stress", "spike", "soak", "volume")
ENVIRONMENTS = ("staging", "production")
MODES = ("closed", "open")
PRODUCTION_VU_CAP = 20
PRODUCTION_RATE_CAP = 200  # req/s, open-loop mode
PRODUCTION_ABORT_ERROR_RATE = 0.05
IDLE_TIMEOUT = 30  # workers stop their job if the coordinator is silent this long
THRESHOLD_KEYS = ("p50_ms", "p95_ms", "p99_ms", "error_rate", "min_rps")
SCHEMES = {"http": "http", "https": "http", "ws": "ws", "wss": "ws",
           "grpc": "grpc", "grpcs": "grpc"}
MAX_BODY = 512 * 1024
SENSITIVE = re.compile(r"auth|cookie|token|secret|key|password|credential", re.I)


def parse_duration(v) -> float:
    if isinstance(v, (int, float)):
        return float(v)
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*", str(v))
    if not m:
        raise ValueError(f"bad duration {v!r}; use e.g. 30, '30s', '5m', '2h'")
    mult = {"ms": 0.001, None: 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]
    return float(m.group(1)) * mult


def redact_url(url: str) -> str:
    """Drop credentials and query values so URLs are safe to store and commit."""
    u = urlparse(url)
    netloc = u.netloc.rsplit("@", 1)[-1]
    q = urlencode([(k, "***") for k, _ in parse_qsl(u.query, keep_blank_values=True)])
    return urlunparse(u._replace(netloc=netloc, query=q, fragment=""))


@dataclass
class Test:
    __test__ = False  # not a pytest class
    target: str
    kind: str = "load"
    environment: str | None = None
    vus: int = 10  # closed loop: steady VUs (stress/volume: peak; spike: baseline)
    duration: float | str = "30s"
    name: str = ""
    method: str = "GET"
    headers: dict = field(default_factory=dict)
    body: str | bytes | None = None
    timeout: float | str = "10s"
    think_time: float | str = 0
    warmup: float | str = 0  # leading seconds excluded from summary/thresholds
    ramp: float | str = 0  # load/soak ramp-up
    thresholds: dict = field(default_factory=dict)
    spike_vus: int | None = None  # spike level; default 5x the base level
    spike_rate: int | None = None  # open-loop spike level; default 5x the base rate
    steps: int = 5  # volume steps
    break_error_rate: float = 0.05  # stress stops when this holds for 3s
    break_p95_ms: float | None = None
    mode: str = "closed"  # "open": fixed arrival rate (req/s), immune to coordinated omission
    rate: int | None = None  # open mode: req/s (stress/volume: peak; spike: baseline)
    max_inflight: int = 10_000  # open mode: arrivals beyond this are counted as errors
    abort_error_rate: float | None = None  # stop the run (verdict fail) above this for 3 s
    abort_p95_ms: float | None = None  # same, for p95 latency
    allow_production: bool = False

    def __post_init__(self):
        self._environment_explicit = self.environment is not None
        if self.environment is None:
            self.environment = "staging"
        u = urlparse(self.target)
        if u.scheme not in SCHEMES or not u.netloc or not u.hostname:
            raise ValueError(f"target must be one of {sorted(SCHEMES)}://..., got "
                             f"{redact_url(self.target)!r}")
        if self.kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        if self.environment not in ENVIRONMENTS:
            raise ValueError(f"environment must be one of {ENVIRONMENTS}")
        if self.mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        if self.mode == "open":
            if not self.rate or self.rate < 1:
                raise ValueError("open mode needs rate=<req/s>")
            if self.protocol == "ws":
                raise ValueError("open mode is not supported for WebSocket targets")
        elif self.vus < 1:
            raise ValueError("vus must be >= 1")
        for f in ("duration", "timeout", "think_time", "warmup", "ramp"):
            setattr(self, f, parse_duration(getattr(self, f)))
        if self.duration <= 0:
            raise ValueError("duration must be > 0")
        unknown = set(self.thresholds) - set(THRESHOLD_KEYS)
        if unknown:
            raise ValueError(f"unknown thresholds {sorted(unknown)}; use {THRESHOLD_KEYS}")
        if not isinstance(self.headers, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in self.headers.items()):
            raise ValueError("headers must be a dict of str to str")
        if any("\n" in k + v or "\r" in k + v for k, v in self.headers.items()):
            raise ValueError("header names/values may not contain newlines")
        if len(self.body_bytes) > MAX_BODY:
            raise ValueError(f"body larger than {MAX_BODY} bytes")
        if self.spike_vus is None:
            self.spike_vus = int(self.level * 5)
        if self.spike_rate is None:
            self.spike_rate = int(self.level * 5)
        if self.kind == "volume" and (
                isinstance(self.steps, bool) or not isinstance(self.steps, int) or self.steps < 2):
            raise ValueError("steps must be >= 2")
        spike_level = self.spike_rate if self.mode == "open" else self.spike_vus
        if self.kind == "spike" and (
                isinstance(spike_level, bool) or not isinstance(spike_level, int) or spike_level < 1):
            raise ValueError("spike level must be an integer >= 1")
        if not self.name:
            r = urlparse(self.safe_target)
            self.name = f"{self.kind} {r.netloc}{r.path}"
        self._check_production()
        if (self.environment == "production" and self.abort_error_rate is None
                and self.abort_p95_ms is None):
            self.abort_error_rate = PRODUCTION_ABORT_ERROR_RATE  # safety net, override to change

    @property
    def protocol(self) -> str:
        return SCHEMES[urlparse(self.target).scheme]

    @property
    def level(self) -> int:
        """The load level the schedule is built from: VUs (closed) or req/s (open)."""
        return int(self.rate) if self.mode == "open" else self.vus

    @property
    def unit(self) -> str:
        return "req/s" if self.mode == "open" else "VUs"

    @property
    def peak_level(self) -> int:
        spike_level = self.spike_rate if self.mode == "open" else self.spike_vus
        return max(self.level, spike_level) if self.kind == "spike" else self.level

    @property
    def spike_level(self) -> int:
        return self.spike_rate if self.mode == "open" else self.spike_vus

    def resolve_environment(self, environment: str) -> None:
        """Apply the config-resolved environment and its production guardrails."""
        if environment not in ENVIRONMENTS:
            raise ValueError(f"environment must be one of {ENVIRONMENTS}")
        if self._environment_explicit and self.environment != environment:
            raise ValueError(f"configured target is {environment!r}, but the test says "
                             f"environment={self.environment!r}")
        self.environment = environment
        if environment == "production":
            self._check_production()
            if self.abort_error_rate is None and self.abort_p95_ms is None:
                self.abort_error_rate = PRODUCTION_ABORT_ERROR_RATE

    @property
    def safe_target(self) -> str:
        return redact_url(self.target)

    @property
    def body_bytes(self) -> bytes:
        if self.body is None:
            return b""
        return self.body.encode() if isinstance(self.body, str) else bytes(self.body)

    def _check_production(self):
        if self.environment != "production":
            return
        if self.kind in ("stress", "spike"):
            raise ValueError(
                f"{self.kind} tests are refused against environment='production'; use staging"
            )
        cap = PRODUCTION_RATE_CAP if self.mode == "open" else PRODUCTION_VU_CAP
        if self.peak_level > cap and not self.allow_production:
            raise ValueError(
                f"production runs are capped at {cap} {self.unit} "
                f"(asked for {self.peak_level}); pass allow_production=True to override"
            )

    def job_spec(self, url: str, schedule) -> dict:
        """What a worker receives. Bodies travel as base64 so binary (gRPC) survives JSON."""
        return {"url": url, "protocol": self.protocol, "method": self.method,
                "headers": self.headers, "body_b64": base64.b64encode(self.body_bytes).decode(),
                "timeout": self.timeout, "think_time": self.think_time, "mode": self.mode,
                "max_inflight": self.max_inflight, "duration": self.duration,
                "schedule": schedule, "wait_for_go": True, "idle_timeout": IDLE_TIMEOUT}

    def to_dict(self) -> dict:
        """Storable config: credentials, secret-looking headers and body contents are redacted."""
        d = asdict(self)
        d["target"] = self.safe_target
        d["headers"] = {k: ("***" if SENSITIVE.search(k) else v) for k, v in self.headers.items()}
        d["body"] = f"<{len(self.body_bytes)} bytes>" if self.body is not None else None
        return d
