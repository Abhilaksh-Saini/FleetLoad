# Execution guide: how each kind of user runs FleetLoad

Pick the workflow that matches what you are doing. Each one says what to run, what happens, and
what to look at afterwards. All commands assume `uv sync` has been run in the project, so
prefix with `uv run` (or activate `.venv`).

| I want to... | Workflow |
|---|---|
| try it in five minutes | [1. First run](#1-first-run-on-your-laptop) |
| check my service while I develop | [2. Developer loop](#2-developer-loop) |
| block bad deploys in CI | [3. CI gate](#3-ci-gate) |
| let an agent or reviewer read results | [4. Agent and PR review](#4-agent-and-pr-review) |
| find the breaking point | [5. Stress](#5-find-the-breaking-point-stress) |
| test a traffic burst | [6. Spike](#6-test-a-burst-spike) |
| catch leaks and slow decay | [7. Soak](#7-catch-slow-decay-soak) |
| plan capacity | [8. Volume](#8-plan-capacity-volume) |
| generate more load than one machine can | [9. Distributed runs](#9-distributed-runs) |
| test WebSocket or gRPC | [10. Other protocols](#10-websocket-and-grpc) |
| touch production safely | [11. Production](#11-production-safely) |
| compare runs over time | [12. History](#12-history-and-regressions) |
| handle secrets and tokens | [13. Secrets](#13-secrets-and-tokens) |
| stop a wrong environment label | [15. Environment guard](#15-environment-guard-fleetloadtoml) |
| understand an inconclusive result | [16. Verdicts](#16-reading-the-verdict) |
| operate a worker I started myself | [14. Standalone workers](#14-running-workers-yourself) |

---

## 1. First run on your laptop

**Who:** anyone evaluating the tool.

```bash
uv run python -m toy_api --port 8000                  # terminal 1: sample target
uv run fleetload doctor                               # optional: what can this machine generate?
uv run fleetload run http://127.0.0.1:8000/slow --vus 50 --duration 20s --workers local:4 --p95 300
```

**What happens:** four worker processes start on random loopback ports with a fresh token, the
coordinator splits 50 VUs across them, pulls their results each second, prints progress to
stderr, then stops the workers. **Read:** the PASS/FAIL line, then `latest-run.md`. Exit code is
`0` for pass.

## 2. Developer loop

**Who:** an engineer with a Flask/FastAPI/Express/anything service running locally or in staging.

```python
# perf_check.py
import fleetload as fl

r = fl.run(fl.Test("http://localhost:8000/api/orders", vus=20, duration="20s", warmup="3s",
                   thresholds={"p95_ms": 250, "error_rate": 0.01}))
print(r.verdict, r.summary["p95_ms"])
```

```bash
uv run python perf_check.py
```

Run it before and after a change. `latest-run.md` ends with `vs previous run #N: p95 +12%, ...`
for the same test name, so a regression is visible without opening the database. Use `warmup`
to exclude connection setup from the numbers. Nothing needs deploying: the framework is
irrelevant because the test speaks HTTP.

## 3. CI gate

**Who:** a team that wants a failed threshold to fail the pipeline.

```bash
uv run python examples/ci_gate.py https://staging.example.com/health   # exit 0 pass / 1 fail
```

or without writing Python:

```bash
uv run fleetload run https://staging.example.com/health --vus 50 --duration 60s \
    --warmup 5s --p95 300 --error-rate 0.01 --workers local:2
```

Use `environment="staging"` (the default without `fleetload.toml`; a configured target's
environment is inferred when omitted). Exit codes: `0` pass, `1` thresholds, analysis or an
abort limit failed, `2` the run itself could not happen (bad token, worker refused the job,
version mismatch, no reachable worker), `3` inconclusive (see section 16). Decide in your
pipeline whether `3` blocks the deploy; the safe default is to treat it like a failure. `.github/workflows/ci.yml` shows a commented `load-gate` job that uploads
`latest-run.md` as an artifact. Keep the gate's load modest so it is stable on shared runners;
if the run comes back `inconclusive` because the generator looked saturated, lower VUs or use more workers.

## 4. Agent and PR review

**Who:** a coding agent or reviewer investigating a regression.

Commit `latest-run.md` after a run. It is plain Markdown: result, target, test kind, load,
p50/p95/p99, error rate, threshold table, notes in plain English, and the delta from the
previous run. In a PR, the diff of that one file shows the performance change. An agent needs
no special tooling: it reads the file, and can query `.fleetload/fleetload.db` (SQLite) when it
needs the per-second windows. Programs should read `latest-run.json` (versioned schema:
`verdict`, `reasons`, `summary`, `checks`, `flags`, `workers`, and one `series` row per second);
`fleetload export N` prints it for any past run and `fleetload export N --csv` prints the series
for a spreadsheet. The Markdown file contains no credentials (URL secrets, secret-looking
headers and bodies are redacted), so it is safe to commit; `.fleetload/` stays gitignored.

## 5. Find the breaking point (stress)

**Who:** someone who wants to know "how much can this take?" **Staging only.**

```python
fl.run(fl.Test("https://staging.example.com/api/search", kind="stress", vus=500, duration="2m"))
```

Load ramps linearly from 1 to `vus`. When the error rate exceeds `break_error_rate` (default 5%)
or p95 exceeds `break_p95_ms`, sustained for 3 consecutive seconds, the run **stops early** and
reports the load level where it began, e.g. "Breaking point: errors exceeded 5% at about 62
VUs (~410 req/s)". If nothing breaks, it says so; raise `vus` or `duration`. For honest tail
latency use `mode="open", rate=1500` so the ramp is in req/s and a slow target cannot throttle
the generator.

## 6. Test a burst (spike)

**Who:** teams expecting a launch, a sale, a retry storm. **Staging only.**

```python
fl.run(fl.Test(url, kind="spike", vus=20, spike_vus=200, duration="90s"))
```

Phases are 40% baseline, 20% burst, 40% recovery. The verdict fails if the recovery phase's p95
or error rate has not returned to about baseline ("did not recover after the spike"). The
`phases` block in the summary has the numbers for each phase. In open-loop mode use `rate` for
the baseline and `spike_rate` for the burst.

## 7. Catch slow decay (soak)

**Who:** anyone worried about leaks, pool exhaustion, log growth. Needs an uninterrupted window,
usually overnight, in staging.

```bash
uv run fleetload run https://staging.example.com/api --kind soak --vus 30 --duration 4h \
    --workers local:2 --p95 400
```

Memory use is flat for the whole run (workers keep histograms, not samples). The result compares
the first and last quarter: a clear rise in p95 or errors fails the run with "degradation over
time". Run it where a laptop sleeping will not kill it; use a VPS or CI runner with
`fl.ssh(...)`. If a worker dies, its load moves to the survivors and the run finishes `inconclusive`.

## 8. Plan capacity (volume)

**Who:** someone deciding how many instances to run.

```python
r = fl.run(fl.Test(url, kind="volume", vus=200, steps=8, duration="4m"))
print(r.summary["steps"], r.summary.get("degradation_vus"))
```

The run climbs in `steps` equal stages. The report has a per-step table (VUs, req/s, p95,
errors) and a note like "Performance starts degrading at 100 VUs". Throughput that stops
growing while p95 climbs is your saturation point. Run it at the same time of day against the
same environment when comparing across releases.

## 9. Distributed runs

**Who:** anyone whose target can handle more traffic than one machine can generate. Check with
`fleetload doctor` and an `inconclusive` verdict caused by a saturated generator. All launchers run the same
worker; mix them freely.

```python
fl.run(test, workers=[fl.local(4), fl.docker(2), fl.host("https://10.0.0.7:8800", ca_file="ca.pem"),
                      fl.ssh("deploy@vps.example.com")])
```

| type | setup | what to know |
|---|---|---|
| **Local processes** | none | default is one per core, capped at 8 and at your VU count |
| **Real machines (LAN)** | install fleetload there; run a worker (section 14) with TLS | the coordinator refuses plain `http` to remote hosts unless `allow_plaintext=True` |
| **Docker** | Docker running; first use builds the image from the bundled `Dockerfile` | containers reach your machine's `localhost` targets via `host.docker.internal` automatically; each container is locked down (read-only, non-root, no capabilities) |
| **VPS / cloud** | `fleetload` installed on the VPS and SSH key login working (connect once by hand so the host key is trusted) | uses an SSH tunnel: no public port, no firewall change, token sent over stdin |

All workers must run the same `major.minor` fleetload version as the coordinator; otherwise the
run stops with a clear message. Jobs start on a barrier (all workers ready, then released
together, compensating for round-trip differences). If a worker dies mid-run, the coordinator
moves its share of the load onto the survivors and the run finishes `inconclusive`. A job left
behind by a crashed coordinator is stopped automatically at the next run, and a worker stops
its own job after 30 seconds without coordinator contact.

Sizing: one worker process is roughly one core. Spreading 400 VUs over 8 processes is better
than one process with 400. Workers are weighted equally unless you pass `weight=` to `host()`.
The target must be reachable **from each worker**, not from the coordinator.

## 10. WebSocket and gRPC

**Who:** teams whose service is not plain REST.

```python
fl.run(fl.Test("wss://staging.example.com/ws", vus=100, duration="30s", body='{"op":"ping"}'))
fl.run(fl.Test("grpcs://staging.example.com:443/pkg.Service/Method", vus=50, duration="30s",
               body=serialized_request_bytes))      # pip install fleetload[grpc]
```

WebSocket: each VU holds one connection; a request is one message out and one reply in, so the
target must reply to each message. gRPC: unary calls only; `body` is the already-serialized
protobuf request, headers become call metadata, and a failed RPC counts as an error (status
code 1000 + gRPC code, e.g. `1014` = UNAVAILABLE). Both support every test kind; open-loop mode
works for HTTP and gRPC but not WebSocket.

## 11. Production, safely

**Who:** someone confirming a deploy looks the same in production.

```python
fl.run(fl.Test("https://example.com/health", environment="production", vus=10, duration="60s",
               thresholds={"p95_ms": 300}))
```

Guardrails are enforced in code, not in docs: production is capped at 20 VUs (200 req/s open
loop), and `stress`/`spike` are refused outright. Going above the cap needs
`allow_production=True`, which is your explicit decision. A production run also **aborts itself**
and fails if the error rate stays above 5% for 3 seconds; change it with `abort_error_rate=` or
`abort_p95_ms=` (`--abort-error-rate`, `--abort-p95-ms` on the CLI). Any non-stress test can use the
same limits. Add a `fleetload.toml` (section 15) so a wrong `environment=` label cannot bypass
these rules. Rules of thumb: keep it small, run it
off-peak, watch your own dashboards while it runs, and only test systems you are authorised to
load. Ctrl-C interrupts the run and the launcher tries to clean up its workers; afterwards check
that no stray `fleetload.worker` processes remain.

## 12. History and regressions

```bash
uv run fleetload history -n 10         # recent runs: verdict, kind, req/s, p95
uv run fleetload compare 7 9           # side by side: req/s, p50/p95/p99, error rate, % change
uv run fleetload export 7              # the full JSON report of run 7
uv run fleetload export 7 --csv        # its per-second series, for a spreadsheet
```

`compare` and the "vs previous run" line in `latest-run.md` match runs by test name and kind,
so give recurring tests stable names (`name="checkout load"`). Latency numbers are noisy: look at
trends and use thresholds with headroom instead of reacting to single-digit percentage changes.

## 13. Secrets and tokens

- **API keys in requests:** set them via environment, not code:
  `FLEETLOAD_HEADER_AUTHORIZATION="Bearer ..." uv run fleetload run ...` (becomes
  the header `AUTHORIZATION`; underscores become dashes; header names are case-insensitive). In Python, read from `os.environ`. They are sent
  to workers, which is why remote workers need TLS or an SSH tunnel.
- **What gets stored:** URL credentials and query values, secret-looking headers
  (`auth|cookie|token|secret|key|password|credential`) and request bodies are redacted before
  anything reaches SQLite or `latest-run.md`. Do not put secrets in URL paths or custom header
  names that do not match those words.
- **Worker token:** generated per run for local/Docker/SSH workers and never written to disk.
  For workers you start yourself, set `FLEETLOAD_TOKEN` in the environment (argv is visible to
  other users); give the coordinator the same value with `FLEETLOAD_TOKEN` or `token=`.
- **Rotate** the token whenever someone who knew it leaves. Do not share one token between
  environments.

## 14. Running workers yourself

For a machine you manage (old laptop, Raspberry Pi, VM) instead of letting FleetLoad start it:

```bash
# on the worker machine (fleetload installed)
export FLEETLOAD_TOKEN='long-random-string'
fleetload worker --host 0.0.0.0 --port 8800 \
    --tls-cert worker.crt --tls-key worker.key --tls-client-ca coordinator-ca.crt \
    --allow-target '*.staging.example.com' --max-vus 2000 --max-duration 8h
```

```python
# on the coordinator
fl.run(test, workers=[fl.host("https://192.168.1.20:8800", ca_file="worker.crt",
                              client_cert="coordinator.crt", client_key="coordinator.key")])
```

`--tls-client-ca` is optional: it makes the worker demand a client certificate (mutual TLS), so
the token alone is not enough. Without it, the token is the only credential and whoever holds it
can start and stop jobs on that worker; rotate by restarting the worker with a new token. After
10 wrong tokens from one address, the worker locks that address out for 60 seconds.

The worker refuses to listen beyond loopback unless you give `--allow-target` (hostname globs it
may load) or explicitly accept the risk with `--allow-any-target`. It never targets cloud
metadata or link-local addresses. It rejects malformed, negative, and oversized
`Content-Length` headers with HTTP 400. Then firewall the port to the coordinator's IP only.
Raise `ulimit -n` (for example `65535`) on Linux before high-VU runs; the worker warns when it
is low. If you cannot do TLS, prefer an SSH tunnel (`fl.ssh`) over `allow_plaintext=True`.

## 15. Environment guard (`fleetload.toml`)

**Who:** any team that runs both staging and production tests. The resolved environment enables
production guardrails, so it must not be possible to get it wrong silently.

```toml
# fleetload.toml, next to where you run FleetLoad
[targets]
staging    = ["*.staging.example.com", "localhost", "127.0.0.1"]
production = ["www.example.com", "api.example.com"]
```

With this file present, every run checks the target host before anything starts. If
`environment=` is omitted, the matching host entry supplies the effective environment and its
guardrails. An explicitly mismatched label fails with a message naming the configured and
requested environments. An unlisted host fails too. Without this file, the effective default is
`staging`.

### `fleetload run` options

The `run` command accepts `--kind`, `--env`, `--allow-production`, `--vus`, `--duration`,
`--workers`, `--p95`, `--error-rate`, `--warmup`, `--mode`, `--rate`, `--spike-vus`,
`--spike-rate`, `--steps`, `--method`, repeatable `--header`, `--body`, `--ws-message`,
`--abort-error-rate`, and `--abort-p95-ms` (`--abort-p95` is an alias). `--ws-message` is an
alternative to `--body`; do not combine them. The corresponding Python `Test` fields are
`target`, `kind`, `environment`, `allow_production`, `vus`, `duration`, `name`, `mode`, `rate`,
`spike_vus`, `spike_rate`, `steps`, `method`, `headers`, `body`, `warmup`, `thresholds`,
`abort_error_rate`, and `abort_p95_ms`. Python also supports `ramp`, `timeout`, `think_time`,
`break_error_rate`, `break_p95_ms`, and `max_inflight`, which do not have `run` CLI flags.

## 16. Reading the verdict

| verdict | meaning | what to do |
|---|---|---|
| `pass` | thresholds and analysis passed on trustworthy data | nothing |
| `fail` | a threshold failed, the analysis found a problem (no recovery, drift), or an abort limit stopped the run | read `reasons` in `latest-run.md` or `.json` |
| `inconclusive` | no failure was found, but the data cannot be trusted: a worker was lost, the generator looked saturated (CPU over 85% or loop lag over 100 ms in more than 20% of seconds), or open-loop arrivals were shed at `max_inflight` | add workers or lower the load, then run again; do not treat it as a pass |

Timeouts are counted as errors **and** kept in the latency histogram at about the timeout value,
so p95 and p99 are not flattered when requests time out. The `status_codes` field lists error
counts by name (`timeout`, `connection_error`, `shed`, or the HTTP/gRPC code).

---

## Troubleshooting

| symptom | cause and fix |
|---|---|
| `worker ... rejected the token` | coordinator and worker tokens differ; check `FLEETLOAD_TOKEN` / `token=` |
| `worker ... refused the job: target host ... not in this worker's allow list` | add the host to the worker's `--allow-target`, or aim at an allowed host |
| `refusing to send the worker token over plain http` | use an https worker, `fl.ssh`, or accept the risk with `allow_plaintext=True` |
| `production runs are capped ...` / `... refused against production` | by design; lower the load, or `allow_production=True` for load/soak/volume only |
| verdict `inconclusive` / `INCONCLUSIVE:` note | see section 16: the tool, not your target, may be the bottleneck, or a worker was lost; add workers or reduce load |
| `DEGRADED: worker X stopped responding or sent bad data` | a worker died, lost network or returned invalid data; its load was moved to the survivors and results are inconclusive |
| `runs fleetload X, coordinator runs Y` | install the same `major.minor` version on the worker and the coordinator |
| `belongs to environment ... in fleetload.toml` | the `environment=` label does not match the host; fix the label or the file |
| `aborted at Ns: error rate ...` | an abort limit stopped the run (default on production); look at the target, or raise `abort_error_rate` on purpose |
| HTTP 429 from a worker | too many wrong tokens from this address; wait 60 s and fix the token |
| Docker workers cannot reach `localhost` | handled automatically via `host.docker.internal`; for other private addresses make sure the container network can route to them |
| `gRPC needs the optional extra` | `pip install fleetload[grpc]` |
