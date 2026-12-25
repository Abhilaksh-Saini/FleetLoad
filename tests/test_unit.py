import random

import pytest

from fleetload import Test
from fleetload.histogram import bucket, merge, percentile_ms
from fleetload.launchers import Endpoint, _Ssh
from fleetload.profiles import build_schedule, phases, split_schedule


def _hist(vals_us):
    h = {}
    for v in vals_us:
        b = bucket(v)
        h[b] = h.get(b, 0) + 1
    return h


def test_histogram_percentiles_and_merge():
    vals = [random.uniform(1_000, 100_000) for _ in range(20_000)]
    exact = sorted(vals)[int(0.95 * len(vals))] / 1000
    a, b = _hist(vals[:7000]), _hist(vals[7000:])
    assert percentile_ms(merge(a, b), 95) == pytest.approx(exact, rel=0.03)


def test_production_guardrails():
    with pytest.raises(ValueError, match="capped"):
        Test("http://x.test/", environment="production", vus=50)
    Test("http://x.test/", environment="production", vus=50, allow_production=True)
    with pytest.raises(ValueError, match="refused"):
        Test("http://x.test/", kind="stress", environment="production", allow_production=True)
    with pytest.raises(ValueError, match="refused"):
        Test("http://x.test/", kind="spike", environment="production")


def test_validation():
    with pytest.raises(ValueError):
        Test("ftp://x")
    with pytest.raises(ValueError):
        Test("http://x", thresholds={"p97": 1})
    assert Test("http://x", duration="2m").duration == 120


def test_split_schedule_sums_exact():
    sched = [(0, 10), (5, 7), (9, 1)]
    parts = split_schedule(sched, [1, 1, 1])
    for i in range(3):
        assert sum(p[i][1] for p in parts) == sched[i][1]


def test_profile_shapes():
    assert build_schedule(Test("http://x", vus=7))[0][1] == 7
    s = build_schedule(Test("http://x", kind="stress", vus=10, duration=10))
    assert s[0][1] == 1 and s[-1][1] == 10
    sp = build_schedule(Test("http://x", kind="spike", vus=4, duration=10))
    assert [v for _, v in sp] == [4, 20, 4]
    vol = build_schedule(Test("http://x", kind="volume", vus=50, steps=5, duration=10))
    assert [v for _, v in vol] == [10, 20, 30, 40, 50]
    assert len(phases(Test("http://x", kind="volume", steps=5))) == 5


def test_ssh_command_keeps_token_off_argv():
    cmd = _Ssh("me@vps", "python3", 8800, []).command(9999)
    assert "9999:127.0.0.1:8800" in " ".join(cmd) and "FLEETLOAD_TOKEN" in cmd[-1]
    assert "=" not in cmd[-1].split("export")[0].replace("read -r FLEETLOAD_TOKEN;", "")


def test_docker_rewrites_localhost_only():
    ep = Endpoint("http://x", "t", "d", rewrite_localhost="host.docker.internal")
    assert ep.target_for("http://localhost:8000/a") == "http://host.docker.internal:8000/a"
    assert ep.target_for("http://api.example.com/a") == "http://api.example.com/a"
