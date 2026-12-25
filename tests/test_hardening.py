import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import fleetload as fl
from fleetload import __version__, config, wire
from fleetload.launchers import free_port
from fleetload.store import Store
from fleetload.worker import server as worker_server
from fleetload.worker.server import make_app


def run(test, tmp_path, workers=None):
    return fl.run(test, workers or [fl.local(1)], root=tmp_path, progress=False)


# 1. abort limits ------------------------------------------------------------------------------
def test_production_gets_default_abort_limit():
    t = fl.Test("http://x.test/", environment="production", vus=5)
    assert t.abort_error_rate == 0.05
    assert fl.Test("http://x.test/").abort_error_rate is None


def test_abort_stops_run_early_and_fails(toy, tmp_path):
    t0 = time.time()
    r = run(fl.Test(toy + "/flaky", vus=5, duration=40, abort_error_rate=0.05), tmp_path)
    assert time.time() - t0 < 25
    assert r.verdict == "fail" and r.aborted and "aborted" in " ".join(r.reasons)
    assert "ABORTED" not in r.notes  # message is carried in FAILED note
    assert any("aborted at" in n for n in r.notes)


# 2. inconclusive ------------------------------------------------------------------------------
def test_shed_arrivals_make_run_inconclusive(toy, tmp_path):
    r = run(fl.Test(toy + "/slow", mode="open", rate=300, max_inflight=3, duration=5), tmp_path)
    assert r.verdict == "inconclusive" and not r.passed
    assert r.summary["status_codes"]["shed"] > 0
    assert "INCONCLUSIVE" in (tmp_path / "latest-run.md").read_text()


def test_lost_worker_is_inconclusive_and_load_is_rebalanced(toy, tmp_path):
    launcher = fl.local(2)
    threading.Timer(2.5, lambda: launcher.procs[0].kill()).start()
    r = run(fl.Test(toy + "/slow", vus=10, duration=16), tmp_path, [launcher])
    assert r.verdict == "inconclusive" and r.degraded
    assert any("REBALANCED" in n for n in r.notes)
    series = r.report["series"]
    assert series[-2]["level"] == 10  # full load kept on survivor
    assert r.report["flags"]["rebalanced"]
    db = sqlite3.connect(tmp_path / ".fleetload" / "fleetload.db")
    assert db.execute(
        "SELECT 1 FROM windows WHERE worker='local-1' AND seq >= 3 AND vus=10 LIMIT 1"
    ).fetchone()


# 3. stale job + dead-man timeout --------------------------------------------------------------
def start_worker(*extra):
    port = free_port()
    p = subprocess.Popen([sys.executable, "-m", "fleetload.worker", "--port", str(port), *extra],
                         env={**os.environ, "FLEETLOAD_TOKEN": "tok"},
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1).read()
            return p, port
        except OSError:
            time.sleep(0.2)
    p.kill()
    raise RuntimeError("worker did not start")


def api(port, method, path, body=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"X-Fleetload-Token": "tok",
                                          "Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=5).read())


def job(url, **kw):
    spec = {"url": url, "protocol": "http", "duration": 60, "schedule": [[0, 2]], "mode": "closed"}
    spec.update(kw)
    return spec


def test_new_run_clears_a_stale_job_on_a_host_worker(toy, tmp_path):
    p, port = start_worker()
    try:
        api(port, "POST", "/start", job(toy + "/fast"))  # a crashed coordinator left this behind
        launcher = fl.host(f"http://127.0.0.1:{port}", token="tok")
        r = run(fl.Test(toy + "/slow", vus=2, duration=3), tmp_path, [launcher])
        assert r.passed and r.summary["requests"] > 10
    finally:
        p.terminate()
        p.wait(timeout=5)


def test_worker_stops_itself_when_coordinator_goes_silent(toy):
    p, port = start_worker()
    try:
        api(port, "POST", "/start", job(toy + "/fast", idle_timeout=5))
        time.sleep(8)  # nobody polls /windows
        d = api(port, "GET", "/windows?after=-1")
        assert d["done"] and "silent" in d["error"]
    finally:
        p.terminate()
        p.wait(timeout=5)


def test_idle_timeout_is_bounded():
    with pytest.raises(ValueError, match="idle_timeout"):
        worker_server.validate_spec(job("http://x.test/", idle_timeout=1), worker_server.Limits())


# 4. untrusted worker responses ----------------------------------------------------------------
GOOD = {"seq": 0, "count": 10, "errors": 1, "hist": {"100": 9}, "codes": {"500": 1},
        "vus": 3, "cpu": 0.1, "lag_ms": 1.0}


@pytest.mark.parametrize("mutate", [
    {"seq": 5}, {"count": -1}, {"errors": 99}, {"count": "10"}, {"vus": True},
    {"hist": {"abc": 1}}, {"hist": {"99999999": 1}}, {"hist": {"1": 10**6}},
    {"hist": {str(i): 1 for i in range(5000)}}, {"codes": {"x": 1}}, {"cpu": 10**9},
    {"hist": []}, {"codes": None},
])
def test_wire_rejects_bad_windows(mutate):
    with pytest.raises(ValueError):
        wire.validate_window({**GOOD, **mutate}, 0)


def test_wire_accepts_good_window():
    w = wire.validate_window(GOOD, 0)
    assert w["hist"] == {100: 9} and w["codes"] == {"500": 1}


def fake_worker(windows_body, version=None, big=False):
    async def health(_):
        return web.json_response({"ok": True, "version": version or __version__})

    async def ok(_):
        return web.json_response({"ok": True})

    async def windows(_):
        if big:
            return web.Response(body=b'{"windows": [], "done": false, "pad": "' + b"x" * (9 * 2**20) + b'"}')
        return web.json_response(windows_body)

    app = web.Application()
    app.add_routes([web.get("/health", health), web.post("/stop", ok), web.post("/start", ok),
                    web.post("/go", ok), web.post("/schedule", ok), web.get("/windows", windows)])
    return app


def with_fake(app, fn):
    async def go():
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            return await fn(port)
        finally:
            await runner.cleanup()
    return asyncio.run(go())


@pytest.mark.parametrize("body, big", [
    ({"windows": [{**GOOD, "hist": {"abc": 1}}], "done": False}, False),
    ({"windows": "nope", "done": False}, False),
    (None, True),
])
def test_hostile_worker_cannot_crash_the_coordinator(tmp_path, body, big):
    async def go(port):
        launcher = fl.host(f"http://127.0.0.1:{port}", token="t")
        t = fl.Test("http://127.0.0.1:9/", vus=1, duration=10)
        return await fl.arun(t, [launcher], root=tmp_path, progress=False)

    r = with_fake(fake_worker(body, big=big), go)
    assert r.degraded and r.verdict == "fail" and r.summary["requests"] == 0
    assert any("bad data" in n or "stopped responding" in n for n in r.notes)


def test_version_mismatch_is_refused(tmp_path):
    async def go(port):
        launcher = fl.host(f"http://127.0.0.1:{port}", token="t")
        return await fl.arun(fl.Test("http://127.0.0.1:9/", duration=5), [launcher],
                             root=tmp_path, progress=False)

    with pytest.raises(RuntimeError, match="same minor version"):
        with_fake(fake_worker({}, version="9.9.0"), go)


# 5. start barrier and lockout -----------------------------------------------------------------
def test_job_waits_for_go_signal():
    async def go():
        async with TestClient(TestServer(make_app("t"))) as c:
            h = {"X-Fleetload-Token": "t"}
            spec = job("http://127.0.0.1:9/", duration=2, wait_for_go=True)
            assert (await c.post("/start", json=spec, headers=h)).status == 200
            await asyncio.sleep(1.5)
            d = await (await c.get("/windows?after=-1", headers=h)).json()
            assert d["windows"] == [] and not d["done"]  # still waiting
            await c.post("/go", headers=h)
            await asyncio.sleep(2.6)
            d = await (await c.get("/windows?after=-1", headers=h)).json()
            assert d["done"] and len(d["windows"]) == 2

    asyncio.run(go())


def test_ten_bad_tokens_lock_the_address_out(monkeypatch):
    monkeypatch.setattr(worker_server, "AUTH_FAILURE_DELAY", 0)

    async def go():
        async with TestClient(TestServer(make_app("right"))) as c:
            for _ in range(10):
                assert (await c.get("/windows", headers={"X-Fleetload-Token": "bad"})).status == 401
            r = await c.get("/windows", headers={"X-Fleetload-Token": "right"})
            assert r.status == 429

    asyncio.run(go())


# 6. config: environment must match the hostname -----------------------------------------------
def write_cfg(tmp_path):
    (tmp_path / "fleetload.toml").write_text(
        '[targets]\nstaging = ["*.staging.example.com", "127.0.0.1"]\n'
        'production = ["www.example.com"]\n')


def test_environment_label_must_match_host(tmp_path):
    write_cfg(tmp_path)
    config.check_target(fl.Test("http://api.staging.example.com/x"), tmp_path)
    with pytest.raises(ValueError, match="belongs to environment 'production'"):
        config.check_target(fl.Test("http://www.example.com/x", environment="staging"), tmp_path)
    with pytest.raises(ValueError, match="belongs to environment 'staging'"):
        config.check_target(fl.Test("http://api.staging.example.com/", environment="production"),
                            tmp_path)
    with pytest.raises(ValueError, match="not listed"):
        config.check_target(fl.Test("http://other.test/"), tmp_path)


def test_wrong_label_stops_the_run_before_anything_starts(toy, tmp_path):
    write_cfg(tmp_path)
    (tmp_path / "fleetload.toml").write_text('[targets]\nstaging = ["10.*"]\nproduction = ["127.0.0.1"]\n')
    with pytest.raises(ValueError, match="belongs to environment 'production'"):
        run(fl.Test(toy + "/fast", duration=3, environment="staging"), tmp_path)
    assert not (tmp_path / ".fleetload").exists()  # nothing was started or stored


def test_production_is_inferred_and_auto_abort_applies(toy, tmp_path):
    (tmp_path / "fleetload.toml").write_text(
        '[targets]\nstaging = ["*.staging.test"]\nproduction = ["127.0.0.1"]\n')
    r = run(fl.Test(toy + "/not-found", vus=3, duration=8), tmp_path)
    assert r.aborted and r.verdict == "fail"
    assert r.report["test"]["environment"] == "production"


@pytest.mark.parametrize("length", ["-1", "nope", str(worker_server.MAX_REQUEST + 1)])
def test_bad_content_length_returns_400(length):
    async def go():
        async with TestServer(make_app("t")) as server:
            await server.start_server()
            port = server.port
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(
                f"POST /start HTTP/1.1\r\nHost: localhost\r\n"
                f"Content-Length: {length}\r\nX-Fleetload-Token: t\r\nConnection: close\r\n\r\n"
                .encode())
            await writer.drain()
            status = await reader.readline()
            writer.close()
            await writer.wait_closed()
            return status

    assert b" 400 " in asyncio.run(go())


# 7. timeouts keep their latency ---------------------------------------------------------------
def test_timeouts_are_counted_and_not_hidden(toy, tmp_path):
    r = run(fl.Test(toy + "/slow", vus=4, duration=4, timeout="0.03s"), tmp_path)
    assert r.summary["status_codes"].get("timeout", 0) > 10
    assert r.summary["p95_ms"] >= 25  # timeouts sit in the histogram near the limit


# 8. JSON report -------------------------------------------------------------------------------
def test_json_report_and_export(toy, tmp_path, monkeypatch, capsys):
    r = run(fl.Test(toy + "/slow", vus=4, duration=4, name="json check",
                    headers={"Authorization": "Bearer SEKRET"}), tmp_path)
    doc = json.loads((tmp_path / "latest-run.json").read_text())
    assert doc["schema_version"] == 1 and doc["verdict"] == r.verdict == "pass"
    assert doc["summary"]["requests"] == r.summary["requests"]
    assert len(doc["series"]) in (3, 4, 5) and doc["series"][0]["second"] == 0
    assert doc["workers"][0]["status"] == "ok" and doc["test"]["headers"]["Authorization"] == "***"
    assert "SEKRET" not in json.dumps(doc)

    monkeypatch.chdir(tmp_path)
    from fleetload.cli import main
    assert main(["export", str(r.run_id)]) == 0
    assert json.loads(capsys.readouterr().out)["run_id"] == r.run_id
    assert main(["export", str(r.run_id), "--csv"]) == 0
    assert capsys.readouterr().out.startswith("second,level,requests")
    assert main(["export", "999"]) == 2


def test_store_migrates_old_database(tmp_path):
    d = tmp_path / ".fleetload"
    d.mkdir()
    db = sqlite3.connect(d / "fleetload.db")
    db.executescript("CREATE TABLE runs(id INTEGER PRIMARY KEY, started REAL, name TEXT, "
                     "target TEXT, kind TEXT, env TEXT, config_json TEXT, verdict TEXT, "
                     "summary_json TEXT);")
    db.close()
    st = Store(tmp_path)
    cols = [row[1] for row in st.db.execute("PRAGMA table_info(runs)")]
    assert "report_json" in cols
    assert st.db.execute("PRAGMA user_version").fetchone()[0] == 2
