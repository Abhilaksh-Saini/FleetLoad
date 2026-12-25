import asyncio
import os
import shutil
import subprocess
import sys

import pytest

import fleetload as fl
from fleetload.launchers import Endpoint, free_port, wait_healthy

openssl = shutil.which("openssl")
pytestmark = pytest.mark.skipif(not openssl, reason="openssl not available")


@pytest.fixture()
def cert(tmp_path):
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(tmp_path / "k.pem"),
         "-out", str(tmp_path / "c.pem"), "-days", "1", "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
        check=True, capture_output=True, env=env)
    return str(tmp_path / "c.pem"), str(tmp_path / "k.pem")


def test_tls_worker_end_to_end(toy, tmp_path, cert):
    port = free_port()
    p = subprocess.Popen(
        [sys.executable, "-m", "fleetload.worker", "--port", str(port), "--tls-cert", cert[0],
         "--tls-key", cert[1]],
        env={**os.environ, "FLEETLOAD_TOKEN": "tls-token"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ep = Endpoint(f"https://127.0.0.1:{port}", "tls-token", "tls-test", ca_file=cert[0])
        asyncio.run(wait_healthy(ep, timeout=10, proc=p))
        launcher = fl.host(f"https://127.0.0.1:{port}", token="tls-token", ca_file=cert[0])
        t = fl.Test(toy + "/fast", vus=3, duration=3, think_time="10ms")
        r = fl.run(t, [launcher], root=tmp_path, progress=False)
        assert r.passed and r.summary["requests"] > 50
        # without the right CA the coordinator must refuse to talk to it
        bad = fl.host(f"https://127.0.0.1:{port}", token="tls-token")
        with pytest.raises(RuntimeError):
            fl.run(fl.Test(toy + "/fast", vus=3, duration=3), [bad], root=tmp_path, progress=False)
    finally:
        p.terminate()
        p.wait(timeout=5)


def test_mtls_requires_the_client_certificate(toy, tmp_path, cert):
    port = free_port()
    p = subprocess.Popen(
        [sys.executable, "-m", "fleetload.worker", "--port", str(port), "--tls-cert", cert[0],
         "--tls-key", cert[1], "--tls-client-ca", cert[0]],  # the self-signed cert is its own CA
        env={**os.environ, "FLEETLOAD_TOKEN": "tok"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t = fl.Test(toy + "/fast", vus=3, duration=3, think_time="10ms")
    try:
        url = f"https://127.0.0.1:{port}"
        ep = Endpoint(url, "tok", "mtls-test", ca_file=cert[0],
                      client_cert=cert[0], client_key=cert[1])
        asyncio.run(wait_healthy(ep, timeout=10, proc=p))
        good = fl.host(url, token="tok", ca_file=cert[0], client_cert=cert[0], client_key=cert[1])
        assert fl.run(t, [good], root=tmp_path, progress=False).passed
        no_cert = fl.host(url, token="tok", ca_file=cert[0])
        with pytest.raises(RuntimeError):
            fl.run(t, [no_cert], root=tmp_path, progress=False)
    finally:
        p.terminate()
        p.wait(timeout=5)
