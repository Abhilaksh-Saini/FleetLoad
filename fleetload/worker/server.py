"""Worker server: GET /health, POST /start, GET /windows?after=N, POST /stop.

The coordinator pulls windows, so workers behind NAT/firewalls only need an inbound control
port (or an SSH tunnel) and never need to reach the coordinator.

Security model (a worker is a remote load cannon, so it is locked down by default):
  * every endpoint except /health needs the shared token (X-Fleetload-Token), compared in
    constant time, with a delay on failure;
  * binds to 127.0.0.1 unless --host says otherwise, and a non-loopback bind refuses to start
    without either --allow-target patterns or an explicit --allow-any-target;
  * job specs are validated and capped (VUs, rate, duration, body, schedule length);
  * the cloud metadata address is never a valid target;
  * optional TLS (--tls-cert/--tls-key) so the token and headers are not sent in clear text.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import fnmatch
import hmac
import ipaddress
import os
import re
import secrets
import ssl
import sys
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

from aiohttp import web

from .. import __version__, wire
from .loadgen import LoadJob

LOOPBACK = ("127.0.0.1", "localhost", "::1")
METADATA_HOSTS = ("169.254.169.254", "fd00:ec2::254", "metadata.google.internal")
SCHEMES = {"http": "http", "https": "http", "ws": "ws", "wss": "ws", "grpc": "grpc", "grpcs": "grpc"}
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
MAX_REQUEST = 2 * 1024 * 1024
AUTH_FAILURE_DELAY = 0.5
LOCKOUT_FAILURES = 10  # wrong tokens from one address ...
LOCKOUT_SECONDS = 60  # ... within this window lock that address out


@dataclass
class Limits:
    max_vus: int = 20_000
    max_rate: int = 200_000
    max_duration: float = 24 * 3600
    max_body: int = 512 * 1024
    max_schedule: int = 100_000
    allow_targets: list[str] = field(default_factory=list)  # fnmatch patterns on the hostname
    allow_any_target: bool = False


def validate_spec(spec, lim: Limits) -> None:
    """Raise ValueError with a short reason if the job is malformed or outside limits."""
    if not isinstance(spec, dict):
        raise ValueError("job must be a JSON object")
    url = spec.get("url")
    u = urlparse(url) if isinstance(url, str) else None
    if not u or u.scheme not in SCHEMES or not u.hostname:
        raise ValueError("bad url")
    if spec.get("protocol", "http") != SCHEMES[u.scheme]:
        raise ValueError("protocol does not match url scheme")
    host = u.hostname.lower()
    if host in METADATA_HOSTS:
        raise ValueError("target is a cloud metadata address")
    try:
        if ipaddress.ip_address(host).is_link_local:
            raise ValueError("target is a link-local address")
    except ValueError as e:
        if "link-local" in str(e):
            raise
    if not lim.allow_any_target and lim.allow_targets and not any(
            fnmatch.fnmatch(host, p.lower()) for p in lim.allow_targets):
        raise ValueError(f"target host {host!r} is not in this worker's allow list")
    if spec.get("method", "GET") not in METHODS:
        raise ValueError("bad method")
    hdrs = spec.get("headers") or {}
    if not isinstance(hdrs, dict) or not all(
            isinstance(k, str) and isinstance(v, str) and "\n" not in k + v and "\r" not in k + v
            for k, v in hdrs.items()):
        raise ValueError("bad headers")
    try:
        body = base64.b64decode(spec.get("body_b64") or "", validate=True)
    except (binascii.Error, ValueError, TypeError):
        raise ValueError("bad body") from None
    if len(body) > lim.max_body:
        raise ValueError("body too large")
    mode = spec.get("mode", "closed")
    if mode not in ("closed", "open"):
        raise ValueError("bad mode")
    try:
        duration = float(spec["duration"])
        float(spec.get("timeout", 10)), float(spec.get("think_time", 0))
        int(spec.get("max_inflight", 10_000))
        idle = float(spec.get("idle_timeout", 30))
    except (KeyError, TypeError, ValueError):
        raise ValueError("bad duration/timeout") from None
    if not 0 < duration <= lim.max_duration:
        raise ValueError(f"duration must be in (0, {lim.max_duration:g}] seconds")
    if not 5 <= idle <= 3600:
        raise ValueError("idle_timeout must be between 5 and 3600 seconds")
    validate_schedule(spec.get("schedule"), mode, lim)


def validate_schedule(schedule, mode: str, lim: Limits) -> None:
    try:
        sched = [(float(t), int(v)) for t, v in schedule]
    except (TypeError, ValueError):
        raise ValueError("bad schedule") from None
    if not sched or len(sched) > lim.max_schedule:
        raise ValueError("bad schedule length")
    cap = lim.max_rate if mode == "open" else lim.max_vus
    if any(v < 0 or v > cap or t < 0 for t, v in sched) or sched[0][0] != 0:
        raise ValueError(f"schedule exceeds this worker's limit of {cap}")


def make_app(token: str, limits: Limits | None = None) -> web.Application:
    lim = limits or Limits()
    tok = token.encode()
    fails: dict[str, list] = {}  # remote address -> [count, window_start]

    @web.middleware
    async def auth(request, handler):
        lengths = request.headers.getall("Content-Length", [])
        if any(not re.fullmatch(r"[0-9]+", value) or len(value) > len(str(MAX_REQUEST))
               or int(value) > MAX_REQUEST for value in lengths):
            raise web.HTTPBadRequest(text="invalid Content-Length")
        if request.path != "/health":
            who = request.remote or "?"
            count, since = fails.get(who, [0, time.monotonic()])
            if time.monotonic() - since > LOCKOUT_SECONDS:
                count, since = 0, time.monotonic()
            if count >= LOCKOUT_FAILURES:
                raise web.HTTPTooManyRequests(text="too many failed attempts")
            sent = request.headers.get("X-Fleetload-Token", "").encode()
            if not hmac.compare_digest(sent, tok):
                fails[who] = [count + 1, since]
                await asyncio.sleep(AUTH_FAILURE_DELAY)
                raise web.HTTPUnauthorized(text="bad token")
        return await handler(request)

    async def health(request):
        return web.json_response({"ok": True, "version": __version__, "cpus": os.cpu_count()})

    async def start(request):
        try:
            spec = wire.parse_object(await request.read())
            validate_spec(spec, lim)
        except ValueError as e:  # includes json decode errors
            raise web.HTTPBadRequest(text=str(e)) from None
        job = request.app["job"]
        if job and not job.done:
            raise web.HTTPConflict(text="a job is already running")
        job = LoadJob(spec)
        request.app["job"] = job
        job.task = asyncio.create_task(job.run())
        return web.json_response({"started": True})

    async def windows(request):
        job = request.app["job"]
        if job is None:
            raise web.HTTPNotFound(text="no job")
        try:
            after = int(request.query.get("after", -1))
        except ValueError:
            raise web.HTTPBadRequest(text="bad after") from None
        return web.json_response(
            {"windows": job.take(after), "done": job.done, "error": job.error})

    async def go(request):
        job = request.app["job"]
        if job is None:
            raise web.HTTPNotFound(text="no job")
        try:
            body = wire.parse_object(await request.read() or b"{}")
            delay_ms = body.get("delay_ms", 0)
            if isinstance(delay_ms, bool) or not isinstance(delay_ms, (int, float)) or not 0 <= delay_ms <= 60_000:
                raise ValueError("bad delay_ms")
        except (ValueError, AttributeError) as e:
            raise web.HTTPBadRequest(text=str(e)) from None
        if delay_ms:
            await asyncio.sleep(delay_ms / 1000)
        job.go.set()
        return web.json_response({"go": True})

    async def schedule(request):
        job = request.app["job"]
        if job is None or job.done:
            raise web.HTTPNotFound(text="no running job")
        try:
            body = wire.parse_object(await request.read())
            validate_schedule(body.get("schedule"), "open" if job.open else "closed", lim)
        except (ValueError, AttributeError) as e:
            raise web.HTTPBadRequest(text=str(e)) from None
        job.update_schedule(body["schedule"])
        return web.json_response({"updated": True})

    async def stop(request):
        job = request.app["job"]
        if job:
            job.stop()
        return web.json_response({"stopped": True})

    app = web.Application(middlewares=[auth], client_max_size=MAX_REQUEST)
    app["job"] = None
    app.add_routes([
        web.get("/health", health), web.post("/start", start),
        web.get("/windows", windows), web.post("/stop", stop), web.post("/go", go),
        web.post("/schedule", schedule), web.post("/rebalance", schedule),
    ])
    return app


def _warn_fd_limit():
    try:
        import resource
        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft < 4096:
            print(f"WARNING: open-file limit is {soft}; raise it (ulimit -n 65535) for high "
                  "VU counts.", file=sys.stderr, flush=True)
    except ImportError:  # Windows
        pass


def main(argv=None):
    p = argparse.ArgumentParser(prog="fleetload worker")
    p.add_argument("--host", default="127.0.0.1", help="bind address (default loopback only)")
    p.add_argument("--port", type=int, default=8800)
    p.add_argument("--token", default=None, help="prefer FLEETLOAD_TOKEN env (argv is visible)")
    p.add_argument("--allow-target", action="append", default=[], metavar="HOSTGLOB",
                   help="only generate load against matching hostnames (repeatable)")
    p.add_argument("--allow-any-target", action="store_true",
                   help="required acknowledgement when binding beyond loopback with no allow list")
    p.add_argument("--max-vus", type=int, default=Limits.max_vus)
    p.add_argument("--max-rate", type=int, default=Limits.max_rate)
    p.add_argument("--max-duration", type=float, default=Limits.max_duration)
    p.add_argument("--tls-cert")
    p.add_argument("--tls-key")
    p.add_argument("--tls-client-ca", help="require client certificates signed by this CA (mTLS)")
    a = p.parse_args(argv)

    token = a.token or os.environ.get("FLEETLOAD_TOKEN")
    if not token:
        token = secrets.token_urlsafe(24)
        print(f"generated token: {token}", file=sys.stderr, flush=True)
    exposed = a.host not in LOOPBACK
    if exposed and not (a.allow_target or a.allow_any_target):
        sys.exit("refusing to listen on a non-loopback address without --allow-target HOSTGLOB "
                 "(or --allow-any-target if you accept that anyone with the token can aim this "
                 "worker at any host)")
    ctx = None
    if a.tls_cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(a.tls_cert, a.tls_key)
        if a.tls_client_ca:
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.load_verify_locations(a.tls_client_ca)
    elif exposed:
        print("WARNING: no TLS; the token and request headers cross the network in clear text. "
              "Use --tls-cert/--tls-key or an SSH tunnel.", file=sys.stderr, flush=True)
    _warn_fd_limit()
    lim = Limits(a.max_vus, a.max_rate, a.max_duration, allow_targets=a.allow_target,
                 allow_any_target=a.allow_any_target)
    try:
        import uvloop  # optional: pip install fleetload[fast]
        uvloop.install()
    except ImportError:
        pass
    web.run_app(make_app(token, lim), host=a.host, port=a.port, ssl_context=ctx,
                print=None, access_log=None)


if __name__ == "__main__":
    main()
