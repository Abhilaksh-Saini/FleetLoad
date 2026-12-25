import subprocess
import sys
import time
import urllib.request

import pytest

from fleetload.launchers import free_port


@pytest.fixture(scope="session")
def _toy():
    port, gport = free_port(), free_port()
    p = subprocess.Popen([sys.executable, "-m", "toy_api", "--port", str(port),
                          "--grpc-port", str(gport)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            urllib.request.urlopen(base + "/health", timeout=1).read()
            break
        except OSError:
            time.sleep(0.2)
    else:
        p.kill()
        raise RuntimeError("toy api did not start")
    yield base, gport
    p.terminate()
    p.wait(timeout=5)


@pytest.fixture(scope="session")
def toy(_toy):
    return _toy[0]


@pytest.fixture(scope="session")
def toy_grpc(_toy):
    return f"grpc://127.0.0.1:{_toy[1]}/toy.Echo/Say"
