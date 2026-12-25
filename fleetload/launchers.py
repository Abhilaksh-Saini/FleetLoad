"""Worker launchers. All four machine types run the same worker; only the way to reach it differs.

    local(n)            n processes on this machine (one per core by default)
    host(url, token)    a worker you started yourself on another box (LAN, Raspberry Pi, ...)
    docker(n, image)    n containers, ports published on 127.0.0.1 only
    ssh("user@vps")     starts the worker over SSH and reaches it through a tunnel, so the VPS
                        needs no open port (only sshd and fleetload installed)
"""
from __future__ import annotations

import asyncio
import os
import re
import secrets
import shlex
import socket
import ssl
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import aiohttp


@dataclass
class Endpoint:
    url: str
    token: str
    name: str
    weight: float = 1.0
    # host a containerised worker must use to reach the coordinator's localhost
    rewrite_localhost: str | None = None
    ca_file: str | None = None  # custom CA for https workers
    client_cert: str | None = None  # mTLS: certificate and key the worker requires
    client_key: str | None = None

    def ssl_context(self):
        if not self.url.startswith("https://"):
            return None
        ctx = ssl.create_default_context(cafile=self.ca_file)
        if self.client_cert:
            ctx.load_cert_chain(self.client_cert, self.client_key)
        return ctx

    def target_for(self, target: str) -> str:
        if not self.rewrite_localhost:
            return target
        u = urlparse(target)
        if u.hostname in ("localhost", "127.0.0.1", "::1"):
            netloc = self.rewrite_localhost + (f":{u.port}" if u.port else "")
            return urlunparse(u._replace(netloc=netloc))
        return target


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def wait_healthy(ep: Endpoint, timeout: float = 20.0, proc=None):
    deadline = time.monotonic() + timeout
    last = None
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as s:
        while time.monotonic() < deadline:
            if proc is not None and proc.poll() is not None:
                raise RuntimeError(f"worker {ep.name} exited early (code {proc.returncode})")
            try:
                async with s.get(ep.url + "/health", ssl=ep.ssl_context()) as r:
                    if r.status == 200:
                        return
            except Exception as e:
                last = e
            await asyncio.sleep(0.2)
    raise RuntimeError(f"worker {ep.name} not reachable at {ep.url}: {last!r}")


class Launcher:
    async def start(self, max_workers: int | None = None) -> list[Endpoint]:
        raise NotImplementedError

    async def stop(self):
        pass


class _Local(Launcher):
    def __init__(self, n):
        self.n = n
        self.procs: list[subprocess.Popen] = []

    async def start(self, max_workers=None):
        n = self.n or min(os.cpu_count() or 1, 8)
        if max_workers:
            n = min(n, max_workers)
        token = secrets.token_urlsafe(24)
        env = {**os.environ, "FLEETLOAD_TOKEN": token}
        eps = []
        for i in range(n):
            port = free_port()
            p = subprocess.Popen(
                [sys.executable, "-m", "fleetload.worker", "--host", "127.0.0.1",
                 "--port", str(port)],
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self.procs.append(p)
            eps.append(Endpoint(f"http://127.0.0.1:{port}", token, f"local-{i}"))
        await asyncio.gather(*(wait_healthy(e, proc=p) for e, p in zip(eps, self.procs)))
        return eps

    async def stop(self):
        _terminate(self.procs)


class _Host(Launcher):
    def __init__(self, url, token, weight, ca_file, allow_plaintext, client_cert, client_key):
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("host() needs an http(s) worker URL")
        if (u.scheme == "http" and u.hostname not in ("127.0.0.1", "localhost", "::1")
                and not allow_plaintext):
            raise ValueError(
                "refusing to send the worker token over plain http to a remote host; use an "
                "https worker (--tls-cert), an SSH tunnel, or pass allow_plaintext=True on a "
                "network you fully trust")
        self.ep = Endpoint(url.rstrip("/"), token or os.environ.get("FLEETLOAD_TOKEN", ""),
                           u.netloc, weight, ca_file=ca_file, client_cert=client_cert,
                           client_key=client_key)

    async def start(self, max_workers=None):
        if not self.ep.token:
            raise ValueError("host() needs token=... or FLEETLOAD_TOKEN set for the coordinator")
        return [self.ep]


IMAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]*")
TARGET_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*@[A-Za-z0-9][A-Za-z0-9.-]*|[A-Za-z0-9][A-Za-z0-9.-]*")


class _Docker(Launcher):
    def __init__(self, n, image, build, memory):
        if not IMAGE_RE.fullmatch(image) or image.startswith("-"):
            raise ValueError(f"bad docker image name {image!r}")
        if not re.fullmatch(r"\d+[kmg]?", memory):
            raise ValueError(f"bad memory limit {memory!r}")
        self.n, self.image, self.build, self.memory = n, image, build, memory
        self.ids: list[str] = []

    def _docker(self, *args, check=True, env=None):
        return subprocess.run(["docker", *args], capture_output=True, text=True, check=check,
                              env=env)

    async def start(self, max_workers=None):
        n = min(self.n, max_workers) if max_workers else self.n
        if await asyncio.to_thread(lambda: self._docker("image", "inspect", self.image,
                                                         check=False).returncode):
            root = Path(__file__).resolve().parent.parent
            if not self.build or not (root / "Dockerfile").exists():
                raise RuntimeError(f"docker image {self.image!r} not found; build it first")
            await asyncio.to_thread(self._docker, "build", "-t", self.image, str(root))
        token = secrets.token_urlsafe(24)
        eps = []
        for i in range(n):
            port = free_port()
            # token goes through the environment, not argv; the container is locked down
            r = await asyncio.to_thread(
                self._docker, "run", "-d", "--rm", "-p", f"127.0.0.1:{port}:8800",
                "-e", "FLEETLOAD_TOKEN", "--read-only", "--tmpfs", "/tmp",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--pids-limit", "512", "--memory", self.memory, self.image,
                env={**os.environ, "FLEETLOAD_TOKEN": token})
            self.ids.append(r.stdout.strip())
            eps.append(Endpoint(f"http://127.0.0.1:{port}", token, f"docker-{i}",
                                rewrite_localhost="host.docker.internal"))
        await asyncio.gather(*(wait_healthy(e, timeout=30) for e in eps))
        return eps

    async def stop(self):
        if self.ids:
            await asyncio.to_thread(self._docker, "rm", "-f", *self.ids, check=False)


class _Ssh(Launcher):
    def __init__(self, target, python, remote_port, extra):
        if not TARGET_RE.fullmatch(target):
            raise ValueError(f"bad ssh target {target!r}; use user@host or a ~/.ssh/config alias")
        self.target, self.python, self.remote_port, self.extra = target, python, remote_port, extra
        self.procs: list[subprocess.Popen] = []

    def command(self, local_port: int) -> list[str]:
        remote = (f"read -r FLEETLOAD_TOKEN; export FLEETLOAD_TOKEN; "
                  f"exec {shlex.quote(self.python)} -m fleetload.worker "
                  f"--host 127.0.0.1 --port {int(self.remote_port)}")
        return ["ssh", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                "-L", f"{local_port}:127.0.0.1:{int(self.remote_port)}",
                *self.extra, "--", self.target, remote]

    async def start(self, max_workers=None):
        token = secrets.token_urlsafe(24)
        port = free_port()
        p = subprocess.Popen(self.command(port), stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        p.stdin.write(token + "\n")  # token travels on stdin, not argv/env
        p.stdin.flush()
        ep = Endpoint(f"http://127.0.0.1:{port}", token, f"ssh-{self.target}")
        try:
            await wait_healthy(ep, timeout=30, proc=p)
        except RuntimeError as e:
            err = p.stderr.read() if p.poll() is not None else ""
            raise RuntimeError(f"{e}\n{err}".strip()) from None
        return [ep]

    async def stop(self):
        _terminate(self.procs)


def _terminate(procs):
    for p in procs:
        if p.poll() is None:
            p.terminate()
    for p in procs:
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.kill()


def local(n: int | None = None) -> Launcher:
    return _Local(n)


def host(url: str, token: str | None = None, weight: float = 1.0, ca_file: str | None = None,
         allow_plaintext: bool = False, client_cert: str | None = None,
         client_key: str | None = None) -> Launcher:
    return _Host(url, token, weight, ca_file, allow_plaintext, client_cert, client_key)


def docker(n: int = 1, image: str = "fleetload-worker", build: bool = True,
           memory: str = "1g") -> Launcher:
    return _Docker(n, image, build, memory)


def ssh(target: str, python: str = "python3", remote_port: int = 8800,
        extra_args: list[str] | None = None) -> Launcher:
    return _Ssh(target, python, remote_port, extra_args or [])
