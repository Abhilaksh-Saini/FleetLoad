import json
import sqlite3
import threading
import time

import pytest

import fleetload as fl


def run(test, tmp_path, workers=None):
    return fl.run(test, workers or [fl.local(2)], root=tmp_path, progress=False)


def test_load_pass_and_artifacts(toy, tmp_path):
    r = run(fl.Test(toy + "/slow", vus=10, duration=5,
                    thresholds={"p95_ms": 500, "error_rate": 0.01}), tmp_path)
    assert r.passed and r.summary["requests"] > 100
    assert 20 < r.summary["p50_ms"] < 110
    md = (tmp_path / "latest-run.md").read_text()
    assert "PASS" in md and "p95" in md
    db = sqlite3.connect(tmp_path / ".fleetload" / "fleetload.db")
    assert db.execute("select verdict from runs").fetchone()[0] == "pass"
    assert db.execute("select count(distinct worker) from windows").fetchone()[0] == 2


def test_workers_match_single_worker_totals(toy, tmp_path):
    def t():
        return fl.Test(toy + "/slow", vus=8, duration=5)

    one = run(t(), tmp_path, [fl.local(1)]).summary["rps"]
    four = run(t(), tmp_path, [fl.local(4)]).summary["rps"]
    assert four == pytest.approx(one, rel=0.25)


def test_threshold_fail(toy, tmp_path):
    r = run(fl.Test(toy + "/flaky", vus=5, duration=4, thresholds={"error_rate": 0.01}), tmp_path)
    assert not r.passed and r.summary["error_rate"] > 0.03
    assert "FAIL" in (tmp_path / "latest-run.md").read_text()


def test_stress_finds_breaking_point_and_stops_early(toy, tmp_path):
    t0 = time.time()
    r = run(fl.Test(toy + "/limited", kind="stress", vus=200, duration=40), tmp_path)
    bp = r.summary["breaking_point"]
    assert 30 <= bp["vus"] <= 120, bp  # toy API saturates around 50 concurrent
    assert time.time() - t0 < 35  # stopped early


def test_volume_reports_degradation(toy, tmp_path):
    r = run(fl.Test(toy + "/limited", kind="volume", vus=150, steps=5, duration=25), tmp_path)
    assert len(r.summary["steps"]) == 5 and r.summary.get("degradation_vus")


def test_spike_recovers(toy, tmp_path):
    r = run(fl.Test(toy + "/slow", kind="spike", vus=4, spike_vus=30, duration=15), tmp_path)
    assert r.summary["recovered"] is True


def test_soak_stable(toy, tmp_path):
    r = run(fl.Test(toy + "/slow", kind="soak", vus=5, duration=12), tmp_path)
    assert "drift" in r.summary and r.passed


def test_killed_worker_marks_degraded_not_hung(toy, tmp_path):
    launcher = fl.local(2)
    threading.Timer(2.5, lambda: launcher.procs[0].kill()).start()
    t0 = time.time()
    r = run(fl.Test(toy + "/slow", vus=10, duration=8), tmp_path, [launcher])
    assert r.degraded and r.summary["requests"] > 0
    assert time.time() - t0 < 30
    assert any("DEGRADED" in n for n in r.notes)


def test_bad_token_rejected(toy, tmp_path):
    from fleetload.launchers import Endpoint, Launcher

    class Fake(Launcher):
        def __init__(self, inner):
            self.inner = inner

        async def start(self, max_workers=None):
            eps = await self.inner.start(max_workers)
            return [Endpoint(e.url, "wrong", e.name) for e in eps]

        async def stop(self):
            await self.inner.stop()

    with pytest.raises(PermissionError):
        run(fl.Test(toy + "/fast", duration=3), tmp_path, [Fake(fl.local(1))])
    json.dumps({})
