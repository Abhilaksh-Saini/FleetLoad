import fleetload as fl


def run(test, tmp_path, n=1):
    return fl.run(test, [fl.local(n)], root=tmp_path, progress=False)


def test_open_loop_holds_arrival_rate(toy, tmp_path):
    r = run(fl.Test(toy + "/fast", mode="open", rate=200, duration=6, warmup=1), tmp_path, 2)
    assert 170 < r.summary["rps"] < 230 and r.passed
    assert "open-loop" in (tmp_path / "latest-run.md").read_text()


def test_open_loop_exposes_overload(toy, tmp_path):
    # /limited serves ~400 req/s; offering 800 req/s must show queueing or shedding.
    r = run(fl.Test(toy + "/limited", mode="open", rate=800, duration=6, warmup=1), tmp_path, 2)
    assert r.summary["error_rate"] > 0.2 or r.summary["p95_ms"] > 150


def test_open_loop_stress_breaking_point(toy, tmp_path):
    r = run(fl.Test(toy + "/limited", kind="stress", mode="open", rate=1500, duration=30),
            tmp_path, 2)
    assert r.summary["breaking_point"]["vus"] > 100
    assert "req/s" in " ".join(r.notes)


def test_websocket(toy, tmp_path):
    r = run(fl.Test(toy.replace("http", "ws") + "/ws", vus=5, duration=4, body="hello",
                    think_time="10ms"), tmp_path)
    assert r.passed and r.summary["requests"] > 100 and r.summary["error_rate"] == 0


def test_websocket_failure_is_counted(toy, tmp_path):
    r = run(fl.Test(toy.replace("http", "ws") + "/nope", vus=2, duration=3,
                    thresholds={"error_rate": 0.01}), tmp_path)
    assert not r.passed and r.summary["error_rate"] == 1.0


def test_grpc(toy_grpc, tmp_path):
    r = run(fl.Test(toy_grpc, vus=8, duration=4, body=b"\x0a\x03abc", think_time="10ms"), tmp_path)
    assert r.passed and r.summary["requests"] > 100 and r.summary["error_rate"] == 0


def test_grpc_bad_method_is_error(toy_grpc, tmp_path):
    r = run(fl.Test(toy_grpc.replace("Say", "Nope"), vus=2, duration=3,
                    thresholds={"error_rate": 0.01}), tmp_path)
    assert not r.passed and r.summary["error_rate"] == 1.0


def test_previous_run_delta_in_report(toy, tmp_path):
    def t():
        return fl.Test(toy + "/fast", vus=4, duration=3, name="same")

    run(t(), tmp_path)
    run(t(), tmp_path)
    assert "vs previous run #1" in (tmp_path / "latest-run.md").read_text()
