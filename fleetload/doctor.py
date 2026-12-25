"""`fleetload doctor`: measure what one worker process on this machine can generate."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import urllib.request

from .launchers import free_port


def main() -> int:
    from . import Test, local, run

    try:
        import uvloop  # noqa: F401
        loop = "uvloop"
    except ImportError:
        loop = "asyncio default (pip install fleetload[fast] on Linux/macOS for ~2x)"
    print(f"cpus: {os.cpu_count()}   event loop: {loop}")
    try:
        import resource
        soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        print(f"open-file limit: {soft}" + ("  (LOW: ulimit -n 65535)" if soft < 4096 else ""))
    except ImportError:
        pass

    port = free_port()
    srv = subprocess.Popen([sys.executable, "-m", "fleetload.nullserver", "--port", str(port)])
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1).read()
                break
            except OSError:
                time.sleep(0.1)
        with tempfile.TemporaryDirectory() as tmp:
            res = run(Test(f"http://127.0.0.1:{port}/", vus=64, duration=6, warmup=1),
                      [local(1)], root=tmp, progress=False)
    finally:
        srv.terminate()
    s = res.summary
    print(f"one worker process vs a null server: {s['rps']:.0f} req/s, "
          f"p99 {s['p99_ms']:.1f} ms")
    print("This is a floor: the null server shares this machine's CPU. Plan roughly one worker "
          "process per core, and add machines when the report warns the generator is saturated.")
    return 0
