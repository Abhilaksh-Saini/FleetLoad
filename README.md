# FleetLoad

Distributed load testing as a Python package. No server to deploy, no accounts, no dashboard:
you `import fleetload`, define a test as a plain Python object, run it, and read the result in
your terminal, in SQLite, or in `latest-run.md`.

```python
import fleetload as fl

result = fl.run(
    fl.Test("http://localhost:8000/slow", kind="load", vus=50, duration="30s",
            thresholds={"p95_ms": 300, "error_rate": 0.01}),
    workers=[fl.local(4)],
)
assert result.passed
```

```bash
uv run python -m toy_api --port 8000            # the bundled sample target
uv run fleetload run http://127.0.0.1:8000/slow --vus 50 --duration 20s --workers local:4 --p95 300
```

For step-by-step recipes for every kind of user, see [execution.md](execution.md).

## How it works

```
 your process: Coordinator                     workers (same program everywhere)
 ├─ planner     splits load per worker   ───►  local processes · LAN machines
 ├─ aggregator  merges 1s histograms     ◄───  Docker containers · VPS (via SSH)
 ├─ evaluator   thresholds → pass/fail         each: async load generator → your target
 └─ store       SQLite + latest-run.md         (HTTP, WebSocket, gRPC)
```

- The **coordinator** runs inside your Python process and is the only thing that writes to
  SQLite. It pulls one-second result windows from each worker, so a worker never needs to reach
  you; it only needs to be reachable (or tunnelled).
- Workers send **histograms, not raw samples**. Percentiles are computed from merged
  histograms (~1% resolution), never by averaging per-worker percentiles. Bandwidth and memory
  stay flat even on multi-hour soak tests.
- Every worker reports its own CPU and event-loop lag. If the generator looks saturated, the
  run is marked **inconclusive** instead of blaming your target.
- Runs start on a **barrier**: every worker builds its job and waits; the coordinator releases
  them with per-worker relative delays that compensate for half of each worker's measured
  round-trip time. No synchronized host clocks are required.
- If a worker dies, its share of the load is **moved onto the survivors**. The run still ends
  `inconclusive`, because part of the data is missing. The coordinator marks the rebalance only
  after the surviving workers acknowledge their updated schedules.
- Everything that comes back from a worker is validated (types, ranges, size, order), and a
  worker whose coordinator vanishes stops its own job.

## Test kinds

| kind | what it does | what you get |
|---|---|---|
| `load` | steady expected traffic | pass/fail against thresholds |
| `stress` | ramps up until errors (or p95) cross a limit for 3 s, then stops | the breaking point, in VUs or req/s |
| `spike` | baseline → 5x burst (or `spike_vus` / `spike_rate`) → baseline | whether latency and errors recover |
| `soak` | long steady load | whether p95 or errors drift between the first and last quarter |
| `volume` | `steps` increasing levels | the level where performance starts to degrade (capacity planning) |

Two load models: **closed loop** (`vus=N`: N virtual users each send, wait, repeat) and
**open loop** (`mode="open", rate=N`: N requests per second on the clock regardless of how the
target responds, with latency measured from the intended start, so a stalling target cannot
hide its own latency). Use open loop for spike and stress tests when you want honest tails.

Protocols: HTTP/HTTPS, WebSocket (`ws://`, `wss://`, echo-style request/reply), and gRPC unary
(`grpc://` or TLS `grpcs://` with `host:port/pkg.Service/Method`; needs
`pip install fleetload[grpc]`).

With `fleetload.toml`, `environment` is inferred from the target host when omitted. Without the
file, it defaults to `staging`. The [execution guide](execution.md#fleetload-run-options)
documents the CLI flags and matching Python `Test` options.

## Workers

| launcher | where it runs | notes |
|---|---|---|
| `fl.local(n)` | n processes here, one per core by default | zero setup |
| `fl.host(url, token, ca_file=)` | a machine you started `fleetload worker` on | needs https, or `allow_plaintext=True` |
| `fl.docker(n, image=)` | n locked-down containers | builds the bundled `Dockerfile` if needed |
| `fl.ssh("user@vps")` | a VPS reached through an SSH tunnel | no open port on the VPS |

Run `fleetload doctor` to measure what one worker process on this machine can generate.

## Results

- `.fleetload/fleetload.db`: full history in SQLite (gitignored). `fleetload history`,
  `fleetload compare 3 4`.
- `latest-run.md`: overwritten after every run (target, kind, load, p50/p95/p99, error rate,
  thresholds, plain-English notes, delta versus the previous run of the same test). Commit it:
  it is git-diffable and readable by coding agents without any tooling.
- `latest-run.json`: the same run for programs, with a versioned schema (`schema_version: 1`):
  verdict and reasons, redacted test config, summary, status-code counts, checks, notes, flags
  (degraded, generator-bound, aborted, shed, rebalanced), per-worker status and a per-second
  series. `fleetload export N` prints any past run as JSON, `--csv` prints its series.
- Verdicts: `pass`, `fail` (thresholds, analysis findings, abort) and `inconclusive` (a worker
  was lost, the generator looked saturated, or open-loop arrivals were shed). Only `pass` counts
  as passed (`result.passed`).
- Exit code of `fleetload run`: `0` pass, `1` fail, `2` error, `3` inconclusive.

## Security

A load tool is, by nature, a way to send a lot of traffic somewhere. FleetLoad is built so it
cannot easily be turned against the wrong target or by the wrong person.

| risk | what FleetLoad does |
|---|---|
| Someone aims a worker at a target | every worker call needs a per-run token (constant-time compare, delay on failure); workers bind to `127.0.0.1` by default |
| Exposed worker becomes a load cannon | a non-loopback bind **refuses to start** without `--allow-target HOSTGLOB` (or an explicit `--allow-any-target`); the cloud metadata address and link-local IPs are never valid targets |
| Token sniffed on the network | `fl.host()` refuses plain `http` to remote machines; workers support TLS (`--tls-cert/--tls-key`) and the coordinator pins a CA with `ca_file=`; SSH workers use a tunnel and receive the token on stdin |
| Oversized or malicious job specs | validated and capped on the worker: VUs, rate, duration, body, schedule length, header newlines, method, URL scheme; request bodies limited to 2 MB |
| Invalid worker control requests | malformed, negative, or oversized `Content-Length` values are rejected with HTTP 400 before request handling |
| Accidental load on production | The effective `environment="production"` caps at 20 VUs (200 req/s open loop) unless `allow_production=True`, **refuses stress and spike**, and **aborts the run** (verdict fail) if errors stay above 5% for 3 s (`abort_error_rate`, `abort_p95_ms` to change it); with `fleetload.toml`, omitting `environment` infers it from the target host |
| Wrong `environment=` label | with a `fleetload.toml` listing each environment's hostnames, an explicitly mismatched label (or an unlisted host) is refused before anything starts |
| Stale or runaway jobs | the coordinator stops any leftover job before starting; a worker stops its own job after 30 s with no coordinator contact |
| Hostile or buggy worker answers | responses are size-capped and schema-checked; a bad worker is marked lost and cannot crash the coordinator or fill its memory |
| Version drift | the coordinator refuses workers running a different `major.minor` version |
| Token guessing | 10 wrong tokens from one address lock that address out for 60 s; workers can also require client certificates (mTLS, `--tls-client-ca`) |
| Secrets in stored results | URL credentials and query values, secret-looking headers (`Authorization`, `Cookie`, `*token*`, `*key*`…) and request bodies are redacted before they reach SQLite or `latest-run.md` |
| Injection through target names | SSH targets and Docker image names are validated, `ssh` is given `--`, report text is stripped of control characters and Markdown table/HTML characters |
| Target redirects load elsewhere | redirects are never followed |
| Container escape | Docker workers run as non-root, read-only, all capabilities dropped, `no-new-privileges`, pids and memory limited, port published on `127.0.0.1` only; the token goes through the environment, not argv |
| Runaway memory | a worker whose coordinator vanished stops itself instead of buffering forever |
| Supply chain | `uv.lock` pins hashes; CI runs `pip-audit`; releases use PyPI trusted publishing (no stored token) |
| Local data exposure | `.fleetload/` is created `0700` on POSIX and gitignored |

What it does **not** protect against: someone who holds the token and can reach the worker can
still send load to any host the worker's allow list permits; only point `--allow-target` at what
you own. Redaction is pattern-based, so do not put secrets in header names or URL paths. Only
test systems you are authorised to load. Hostnames are checked, not their DNS results, so an
allow-listed name that resolves somewhere unexpected is not caught.

## Install and develop

Requires Python 3.11 or newer.

```bash
uv sync                      # creates .venv from the hash-pinned lockfile
uv run pytest -q             # starts the toy API itself
uv run ruff check .
uv run pip-audit --skip-editable
pip install fleetload[fast]  # uvloop on Linux/macOS, roughly 2x event-loop speed
pip install fleetload[grpc]  # gRPC support
```

Layout: `fleetload/` (api, profiles, coordinator, analysis, wire, config, store, report,
jsonreport, launchers, cli, doctor), `fleetload/worker/` (server, loadgen, `protocols/{http,ws,grpc}`), `toy_api/` (sample
target with a built-in breaking point), `tests/`, `examples/`.

## Known limits

- One worker process is one Python event loop (a few thousand req/s per core). Use
  `local(n)` or more machines for more; `fleetload doctor` and the saturation warning tell you
  when.
- Workers are weighted equally unless you set `weight=` on `host()`; capacity is not measured
  automatically.
- When a worker dies, the seconds between its last successful poll and its death are lost,
  and detection takes a few seconds; the run is `inconclusive` for that reason.
- A worker token is a full credential: whoever holds it can start and stop jobs on that
  worker. Restart the worker with a new token to rotate it.
- WebSocket targets must reply to every message; open-loop mode is not available for WebSocket.
- The Docker and SSH launchers and cross-machine runs are covered by unit tests of their
  commands and validation, not by automated runs against real remote machines.
