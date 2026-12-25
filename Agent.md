# Agent guide for FleetLoad

FleetLoad is a Python package for distributed load testing. A coordinator in the user's process
drives identical worker processes (local, LAN host, Docker, SSH/VPS), merges their one-second
histogram windows, stores history in SQLite, and writes `latest-run.md` and `latest-run.json`.
Read `README.md` first, then `decisions.md` (why things are built this way) and `execution.md`
(user workflows).

## Commands

```bash
uv sync                          # create .venv from the hash-pinned uv.lock (Python 3.11+)
uv run pytest -q                 # about 4 minutes; tests start the toy API and real worker processes
uv run ruff check .              # must pass (line length 115)
uv run pip-audit --skip-editable # dependency vulnerability scan
uv run python -m toy_api --port 8000   # sample target (add --grpc-port N for gRPC)
uv run fleetload doctor          # measure one worker process on this machine
```

Use a heredoc-free way to write multi-line files (the Write/Edit tools); shell heredocs have
broken in this environment.

## Layout

| path | role |
|---|---|
| `fleetload/api.py` | `Test` dataclass: validation, production guardrails, secret redaction, job spec |
| `fleetload/profiles.py` | the five test kinds as `(second, level)` schedules; per-worker splitting |
| `fleetload/coordinator.py` | preflight, barrier start, polling, rebalancing, abort, verdicts, reports |
| `fleetload/analysis.py` | stats, thresholds, per-kind findings, break/abort checks |
| `fleetload/wire.py` | validation of everything a worker sends back |
| `fleetload/config.py` | `fleetload.toml`: infer or validate the environment from the target host |
| `fleetload/store.py` | SQLite (`.fleetload/fleetload.db`), migrations, history |
| `fleetload/report.py`, `jsonreport.py` | `latest-run.md` and `latest-run.json` (schema_version 1) |
| `fleetload/launchers.py` | `local`, `host`, `docker`, `ssh` launchers and `Endpoint` |
| `fleetload/worker/` | worker server, load generator, `protocols/{http,ws,grpc}` |
| `fleetload/cli.py`, `doctor.py`, `nullserver.py` | CLI and capacity check |
| `toy_api/` | sample target with a built-in breaking point (`/limited`) |
| `tests/` | unit, end-to-end, protocol, security, hardening, TLS/mTLS |

## Rules that must not be broken

1. **Only the coordinator writes to SQLite.** Workers never touch the database file.
2. **Never average percentiles.** Merge histograms (`histogram.merge`), then compute.
3. **Workers are not trusted.** Validate every worker response through `wire.py`; never
   convert or index it outside the guarded `poll()` try block.
4. **No secrets in stored output.** URL credentials, query values, secret-looking headers and
   bodies are redacted in `Test.to_dict()` / `safe_target`. Do not write raw targets, headers
   or bodies to SQLite, `latest-run.md` or `latest-run.json`.
5. **Production guardrails live in code** (`Test._check_production`, resolved default abort
   limit, `config.validate_environment_policy`). With `fleetload.toml`, an omitted test
   environment is inferred from its hostname. Do not weaken the guardrails to make a test pass.
6. **Workers stay locked down by default:** loopback bind, token on every call except
   `/health`, validated and capped job specs, no redirects, no metadata/link-local targets.
   Anything that opens a worker further needs an explicit flag and a doc update.
7. **A run is `pass`, `fail` or `inconclusive`.** Never let a lost worker, saturated generator
   or shed arrival produce `pass`.
8. **Timeouts stay in the histogram** (status `-1`); shed arrivals (`-2`) do not.
9. Keep tokens out of argv (environment or stdin only).

## Conventions

- Match the surrounding code: short modules, docstrings that explain the why, no extra
  abstractions.
- New protocols: a class in `fleetload/worker/protocols/` with `open/connect/execute/
  disconnect/close`, registered in `PROTOCOLS`. Nothing else should change.
- Tests that run load against one worker must add `think_time`, or the generator saturates
  and the run is correctly `inconclusive`.
- When behaviour changes, update the relevant Markdown files, including `README.md`,
  `execution.md` and `decisions.md` (the last is written in Simplified Technical English: short
  sentences, active voice, one word per meaning).

## Known state

- Latest complete validation: 93 tests passed, 2 skipped; Ruff passed; `pip-audit --skip-editable`
  found no known vulnerabilities. TLS tests are skipped only when OpenSSL is unavailable.
- CI uses Python 3.13 on Ubuntu and Windows, disables fail-fast for the test matrix, uses
  `actions/checkout@v5` and `astral-sh/setup-uv@v6`, and keeps the locked dependency audit.
- **Not verified on real systems:** the Docker and SSH launchers (only their commands and
  validation are unit-tested), Ctrl-C cleanup, cross-machine runs, runs longer than seconds,
  and loads beyond a few thousand req/s.
- **Known product limits:** multi-step scenarios and response assertions; custom CA configuration
  for gRPC targets; HTTP/2 and time-to-first-byte; benchmark comparison with wrk/k6/Locust;
  Dockerfile is not in the wheel; no lock when two runs share a folder; automatic worker capacity
  weighting.
- The repository has Git and CI workflow files. Check current CI results before treating a
  workflow as verified.
