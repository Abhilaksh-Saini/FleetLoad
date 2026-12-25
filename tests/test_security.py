import asyncio
import json
import sqlite3

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import fleetload as fl
from fleetload.launchers import _Docker, _Ssh
from fleetload.worker import server as worker_server
from fleetload.worker.protocols.http import HttpProtocol
from fleetload.worker.server import Limits, main, make_app, validate_spec


def good(**kw):
    spec = {"url": "http://example.test/", "protocol": "http", "duration": 5,
            "schedule": [[0, 10]], "mode": "closed"}
    spec.update(kw)
    return spec


@pytest.mark.parametrize("bad, why", [
    ({"url": "http://169.254.169.254/latest"}, "metadata"),
    ({"url": "http://169.254.1.1/"}, "link-local"),
    ({"url": "http://metadata.google.internal/"}, "metadata"),
    ({"url": "file:///etc/passwd"}, "bad url"),
    ({"url": "grpc://h:1/a.B/C"}, "protocol does not match"),
    ({"method": "TRACE"}, "bad method"),
    ({"headers": {"X": "a\r\nInjected: 1"}}, "bad headers"),
    ({"body_b64": "!!notbase64"}, "bad body"),
    ({"duration": 10 ** 9}, "duration"),
    ({"schedule": [[0, 10 ** 9]]}, "exceeds"),
    ({"schedule": [[5, 10]]}, "exceeds"),
    ({"schedule": []}, "schedule"),
    ({"mode": "weird"}, "bad mode"),
])
def test_worker_rejects_bad_specs(bad, why):
    with pytest.raises(ValueError, match=why):
        validate_spec(good(**bad), Limits())


def test_worker_allow_list():
    lim = Limits(allow_targets=["*.staging.example.com"])
    validate_spec(good(url="http://api.staging.example.com/x"), lim)
    with pytest.raises(ValueError, match="allow list"):
        validate_spec(good(url="http://api.example.com/x"), lim)
    with pytest.raises(ValueError):  # even "any target" never reaches the metadata endpoint
        validate_spec(good(url="http://169.254.169.254/"), Limits(allow_any_target=True))


def test_worker_auth_and_limits_over_http():
    async def go():
        async with TestClient(TestServer(make_app("s3cret"))) as c:
            assert (await c.get("/health")).status == 200
            assert (await c.post("/start", json=good())).status == 401
            assert (await c.get("/windows", headers={"X-Fleetload-Token": "wrong"})).status == 401
            h = {"X-Fleetload-Token": "s3cret"}
            r = await c.post("/start", json=good(url="http://169.254.169.254/"), headers=h)
            assert r.status == 400
            assert (await c.post("/start", data=b"{not json", headers=h)).status == 400
            assert (await c.post("/start", data=b"x" * (3 * 1024 * 1024), headers=h)).status == 400
            assert (await c.get("/windows?after=abc", headers=h)).status in (400, 404)

    asyncio.run(go())


def test_worker_refuses_exposed_bind_without_allow_list():
    with pytest.raises(SystemExit, match="refusing"):
        main(["--host", "0.0.0.0", "--token", "x"])


def test_worker_allows_exposed_bind_with_target_allow_list(monkeypatch):
    called = {}
    monkeypatch.setattr(worker_server.web, "run_app",
                        lambda app, **kwargs: called.update(kwargs))
    main(["--host", "0.0.0.0", "--token", "x", "--allow-target", "*.staging.example.com"])
    assert called["host"] == "0.0.0.0"


def test_remote_plaintext_worker_refused():
    with pytest.raises(ValueError, match="plain http"):
        fl.host("http://192.168.1.20:8800", token="t")
    fl.host("https://192.168.1.20:8800", token="t")
    fl.host("http://127.0.0.1:8800", token="t")
    fl.host("http://192.168.1.20:8800", token="t", allow_plaintext=True)


@pytest.mark.parametrize("bad", ["-oProxyCommand=evil", "a b@host", "host;rm -rf /", "$(x)@h"])
def test_ssh_target_injection_rejected(bad):
    with pytest.raises(ValueError):
        _Ssh(bad, "python3", 8800, [])


def test_ssh_command_has_option_terminator():
    cmd = _Ssh("me@vps", "python3", 8800, []).command(1234)
    assert cmd[-3:-1] == ["--", "me@vps"]


@pytest.mark.parametrize("bad", ["--privileged", "img; rm", "a b"])
def test_docker_image_validated(bad):
    with pytest.raises(ValueError):
        _Docker(1, bad, True, "1g")


def test_secrets_never_reach_db_or_report(toy, tmp_path):
    url = toy.replace("http://", "http://user:hunter2@") + "/fast?api_key=SEKRET"
    t = fl.Test(url, vus=2, duration=3, body="password=SEKRET",
                headers={"Authorization": "Bearer SEKRET", "X-Plain": "ok"})
    fl.run(t, [fl.local(1)], root=tmp_path, progress=False)
    blob = (tmp_path / "latest-run.md").read_text()
    db = sqlite3.connect(tmp_path / ".fleetload" / "fleetload.db")
    blob += json.dumps(db.execute("select * from runs").fetchall())
    assert "SEKRET" not in blob and "hunter2" not in blob
    assert "X-Plain" in blob


def test_report_strips_markdown_injection():
    from fleetload import report
    t = fl.Test("http://x.test/a", name="evil\n# Injected `heading` | col")
    s = {"requests": 1, "rps": 1, "p50_ms": 1, "p95_ms": 1, "p99_ms": 1, "error_rate": 0}
    md = report.render(t, 1, s, "pass", [], ["bad\n## x"], {"workers": 1})
    assert "\n## x" not in md


def test_redirects_are_not_followed():
    async def go():
        app = web.Application()

        async def redirect(_):
            raise web.HTTPFound("http://127.0.0.1:9/elsewhere")

        app.router.add_get("/r", redirect)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        p = HttpProtocol({"url": f"http://127.0.0.1:{port}/r"})
        await p.open()
        status = await p.execute()
        await p.close()
        await runner.cleanup()
        return status

    assert asyncio.run(go()) == 302


def test_validation_rejects_header_injection():
    with pytest.raises(ValueError):
        fl.Test("http://x.test", headers={"A": "b\r\nC: d"})
