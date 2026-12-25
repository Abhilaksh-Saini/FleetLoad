# FleetLoad: Important Decisions

This document is written in Simplified Technical English (ASD-STE100 style).
Each decision has three parts: **Decision**, **Reason**, and **Result**.
Where a decision has a known limit, the text gives the limit.

---

## 1. Product shape

### 1.1 FleetLoad is a Python package, not a service

**Decision.** The user installs FleetLoad with `pip install fleetload` and uses `import fleetload`.
There is no server, no account, and no dashboard.

**Reason.**
- The user has nothing to deploy or operate.
- No server means no multi-user login system. This removes a large group of security risks.
- The package works in a CI step like any other Python test.

**Result.** The terminal is the user interface. The user reads results as text.

### 1.2 The test is a plain Python object

**Decision.** The user defines a test with `fleetload.Test(...)`. FleetLoad has no configuration language.

**Reason.**
- The user can use loops, variables, and environment variables.
- The editor can check the names and types.
- There is no new syntax to learn.

**Result.** The same object also gives early errors. `Test.__post_init__` rejects bad input before the run starts.

### 1.3 FleetLoad works at the protocol level

**Decision.** FleetLoad sends HTTP, WebSocket, or gRPC requests. It does not know the framework of the target.

**Reason.** The test works the same way for Flask, FastAPI, Express, or any other server.

---

## 2. Architecture

### 2.1 One coordinator and many identical workers

**Decision.** The coordinator runs in the user process. Each worker is the same program. The four worker types (local, host, Docker, SSH) differ only in how the coordinator reaches the worker.

**Reason.**
- One worker program means one code path to test.
- A new machine type needs a new launcher only. It does not need new load logic.

### 2.2 The coordinator pulls results. The workers do not push.

**Decision.** The coordinator asks each worker for new result windows every second (`GET /windows?after=N`).

**Reason.**
- A worker behind a firewall or NAT does not need to reach the coordinator.
- With an SSH tunnel, the remote machine needs no open port.
- The coordinator controls the speed of the data flow.

**Result.** A dead worker is easy to find. After three failed polls in a row, the coordinator marks the worker as dead.

### 2.3 Only the coordinator writes to SQLite

**Decision.** Workers never open the database file.

**Reason.** SQLite has one writer at a time. One writer prevents lock errors and corrupt data.

### 2.4 Workers send histograms, not raw samples

**Decision.** Each worker sends one window per second. A window contains counters and a sparse histogram with about 1% bucket resolution.

**Reason.**
- The data size is small, and it does not grow with the request rate.
- Memory use stays flat in a soak test of many hours.
- The coordinator can add histograms together. The result is correct.

**Result.** The coordinator never averages the percentiles of different workers. That calculation gives wrong values.

### 2.5 One engine for five test types

**Decision.** Each test type is a schedule of (time, level) points. The types are load, stress, spike, soak, and volume.

**Reason.** One load engine has less code and fewer bugs. The analysis step reads the same schedule to find the phases.

### 2.6 Protocols are classes behind one interface

**Decision.** A protocol class has these methods: `open`, `connect`, `execute`, `disconnect`, and `close`.

**Reason.** A new protocol (WebSocket, gRPC) is a new class. The coordinator, the store, and the report do not change.

---

## 3. Load model and accuracy

### 3.1 Two load models: closed loop and open loop

**Decision.**
- Closed loop (`vus=N`): each virtual user sends a request, waits for the reply, and sends again.
- Open loop (`mode="open", rate=N`): requests start at a fixed rate. The rate does not depend on the replies.

**Reason.** In a closed loop, a slow target slows the generator. Then the measured latency is too low. This error is called coordinated omission. In an open loop, FleetLoad measures latency from the planned start time. A slow target cannot hide its own delay.

**Limit.** Open loop is not available for WebSocket. A WebSocket connection is a state that belongs to one user.

### 3.2 The generator reports its own health

**Decision.** Each window contains the CPU use and the event-loop delay of the worker. The coordinator shows a warning if CPU is above 85% or the delay is above 100 ms.

**Reason.** The user must know if the tool is the limit, and not the target. Without this check, the user can blame the wrong system.

**Result.** A saturated generator makes the run `inconclusive`. See decision 9.2.

### 3.3 The warm-up period is optional and excluded from the result

**Decision.** `warmup` removes the first seconds from the summary and from the threshold check. The database keeps these windows.

**Reason.** Connection setup makes the first seconds slow. The data is not lost.

### 3.4 Stress tests stop when the target breaks

**Decision.** A stress test stops when the error rate (default above 5%) or p95 stays over the limit for three windows in a row. The report states the load level where the problem started.

**Reason.**
- The user gets the answer with less load and less time.
- Three windows prevent a false stop caused by one bad second.
- The start of the problem is the correct breaking point. The moment of detection is later.

### 3.5 Each test type has its own pass rule

| Type | Rule | Reason |
|---|---|---|
| spike | The recovery phase must match the baseline phase (p95 within 1.5 times plus 5 ms, errors under 1% or twice baseline) | The goal is recovery, not only survival |
| soak | The last quarter must not be worse than the first quarter by the same limits | The goal is to find slow decay |
| volume | The first step where p95 rises clearly or errors exceed 1% is the degradation point | The goal is capacity planning |

The 5 ms slack prevents false failures for very fast targets.

---

## 4. Storage and reporting

### 4.1 SQLite is the full history. `latest-run.md` is the latest snapshot.

**Decision.** FleetLoad writes `.fleetload/fleetload.db` and overwrites `latest-run.md` after each run.

**Reason.**
- SQLite has all structured data and needs no server.
- The Markdown file is plain text. A person or a coding agent can read it without tools.
- The file is in Git. A pull request shows a performance change as a text difference.

### 4.2 The report shows the change from the previous run

**Decision.** `latest-run.md` has one line with the percent change in p95, throughput, and error rate. FleetLoad finds the previous run by test name and test kind.

**Reason.** The reader sees a regression at once. A stable test name is therefore important.

### 4.3 The report rounds its values

**Decision.** The report shows whole milliseconds and whole requests per second.

**Reason.** Small random changes in latency must not create noisy Git differences.

---

## 5. Security decisions

The main risk is this: a worker is a remote tool that sends traffic. A person who controls a worker can aim it at a target. The decisions below reduce that risk.

### 5.1 Every worker call needs a token

**Decision.** All worker endpoints except `/health` need the header `X-Fleetload-Token`. FleetLoad compares the token in constant time. A wrong token causes a 0.5 second delay.

**Reason.** The first plan had no login system. A worker with an open port and no token is dangerous. The token is the smallest control that is sufficient. It is not a user account system.

**Result.** FleetLoad creates a new token for each run for local, Docker, and SSH workers. The token is not written to disk.

### 5.2 Workers listen on loopback by default

**Decision.** The default bind address is `127.0.0.1`. A bind to any other address needs `--allow-target HOSTGLOB`, or the explicit flag `--allow-any-target`. If neither is present, the worker refuses to start.

**Reason.** An exposed worker with no limit lets a person with the token attack any host. The user must make a clear decision before this risk exists.

### 5.3 Workers check every job

**Decision.** A worker rejects a job if it breaks a limit. The limits are:
- the URL scheme and the protocol must match;
- the method must be in the allowed list;
- headers must not contain a new-line character;
- the body, the VU count, the rate, the duration, and the schedule length must be inside the caps;
- the request size is at most 2 MB;
- the cloud metadata addresses and link-local addresses are never valid targets.

**Reason.** The worker does not trust the caller. If the token leaks, these limits keep the damage small.

**Limit.** FleetLoad checks the host name. It does not check the DNS result. A name on the allow list can resolve to an unexpected address.

### 5.4 Remote workers need TLS or a tunnel

**Decision.**
- `fl.host()` refuses plain `http` to a remote machine. The user can override this with `allow_plaintext=True`.
- Workers support TLS. The coordinator can use a private CA with `ca_file`.
- The SSH launcher uses a tunnel. It sends the token through standard input.

**Reason.** The token and the request headers can contain secrets. Plain HTTP shows them to every device on the network path.

**Result.** TLS was tested with a real certificate. A wrong CA is rejected.

### 5.5 Secrets do not reach the database or the report

**Decision.** Before storage, FleetLoad removes:
- the user name and password in the URL;
- all query values (the names stay);
- the value of each header whose name contains `auth`, `cookie`, `token`, `secret`, `key`, `password`, or `credential`;
- the request body (FleetLoad stores only the size).

**Reason.** `latest-run.md` is made for Git. A secret in this file becomes a leaked secret.

**Limit.** The rule uses name patterns. A secret in a URL path or in a header with an unusual name is not found.

### 5.6 Production has hard limits in code

**Decision.** With the effective environment set to `production`:
- stress and spike tests are refused;
- the default cap is 20 VUs, or 200 requests per second in open loop;
- the user can raise the cap only with `allow_production=True`;
- the run aborts if errors stay above 5% for three seconds (see decision 9.1).

If `fleetload.toml` is present and `environment` is omitted, FleetLoad infers the environment
from the target hostname before it starts workers. Without the file, the default is `staging`.

**Reason.** A document alone does not prevent a mistake. The code prevents it. The override is a clear and visible action.

### 5.7 FleetLoad does not follow redirects

**Decision.** The HTTP client sets `allow_redirects=False`.

**Reason.** A target must not send the load to a different host.

### 5.8 Input that goes to other programs is validated

**Decision.**
- The SSH target must match a strict pattern. FleetLoad puts `--` before the target in the `ssh` command line.
- The Docker image name and the memory value must match strict patterns.
- The report removes control characters and Markdown characters from names, targets, and notes.

**Reason.** These values go to a shell, to Docker, or to a Markdown file. A bad value can then run a command or change the structure of the report.

### 5.9 Docker workers are isolated

**Decision.** A Docker worker runs as a non-root user, with a read-only file system, all capabilities removed, `no-new-privileges`, a limit on processes, and a limit on memory. The launcher publishes the port on `127.0.0.1` only. The token goes through the environment and not through the command line.

Before it starts containers, the launcher inspects the requested image. If the image is missing
and building is enabled, it builds the image from the bundled `Dockerfile`.

**Reason.** The container processes input from the network. A container with fewer rights limits the damage from a bug.

**Limit.** The image flag `--allow-any-target` is safe only because the launcher publishes the port on loopback. A user who exposes the container in another way must use `--allow-target`.

### 5.10 A worker stops when no one collects its results

**Decision.** A worker keeps at most 20,000 windows. After that, it stops the job and reports an error.

**Reason.** If the coordinator is gone, the worker must not use memory without end.

### 5.11 Supply chain controls

**Decision.**
- The project uses `uv` and a lock file with hashes.
- CI runs `pip-audit`.
- A release uses PyPI trusted publishing. No long-term token is stored.

**Reason.** A bad dependency or a stolen publishing token is a common attack. Hash pins, a vulnerability scan, and short-term credentials reduce this risk.

---

## 6. Performance decisions

### 6.1 `aiohttp`, not `httpx`

**Decision.** The HTTP and WebSocket clients use `aiohttp`. The gRPC client uses `grpcio`. The connector has no connection limit. DNS answers are cached. There is no cookie store.

**Reason.** `aiohttp` uses less CPU for each request than `httpx`. In a load tool, the CPU cost of the generator decides how much load one process can make.

### 6.2 One process per core

**Decision.** `local(n)` starts one worker process for each core (maximum 8). The number is also limited by the VU count.

**Reason.** One Python process uses one core. Many processes use all cores.

### 6.3 Optional faster event loop

**Decision.** The worker uses `uvloop` if it is installed (`pip install fleetload[fast]`).

**Reason.** `uvloop` is faster than the default loop on Linux and macOS. It is optional because it is not available on Windows.

### 6.4 `fleetload doctor`

**Decision.** The command measures one worker against a local null server.

**Reason.** The user gets a number before a test. The number is a lower limit, because the null server uses the same CPU.

### 6.5 Python only

**Decision.** The project has no Rust or C extension.

**Reason.** A Python-only package is easy to install and to audit. A native core is a future option. Measure first. Then decide.

---

## 7. Tooling decisions

### 7.1 `uv` over `pip`

**Decision.** The project documents `uv sync` and keeps a `uv.lock` file.

**Reason.** `uv` makes a locked and hash-checked environment by default. It is fast.

### 7.2 Optional extras for heavy dependencies

**Decision.** gRPC support is in the extra `fleetload[grpc]`. `grpcio` is also in the developer group so the tests can run.

**Reason.** Most users do not need `grpcio`. A smaller default install has fewer dependencies and fewer risks.

### 7.3 A toy API in the repository

**Decision.** `toy_api/` is a small server with an endpoint that fails at about 50 concurrent requests (`/limited`). It also has `/ws` and an optional gRPC echo.

**Reason.** Tests for stress, volume, and recovery need a target with a known breaking point. The tests start the toy API themselves.

### 7.4 Tests use real processes

**Decision.** The end-to-end tests start real worker processes and a real server. One test kills a worker during a run.

**Reason.** Mocks cannot show real network and process errors. The kill test proves that a dead worker makes the run inconclusive, moves its load to the survivors, and does not hang the run.

---

## 8. Known limits (stated on purpose)

| Limit | Effect |
|---|---|
| Docker and SSH launchers were not run against a real container or remote machine | Only their commands and validation are tested |
| Workers have equal weight unless the user sets `weight=` | FleetLoad does not measure the capacity of a worker |
| WebSocket targets must reply to each message | Open loop is not available for WebSocket |
| gRPC supports unary calls only | The body must already be serialized |
| Ctrl-C cleanup was not tested | The user must check for stray `fleetload.worker` processes |
| When a worker dies, FleetLoad loses its data from the last poll to its death. Detection takes a few seconds | The run is `inconclusive` |
| A worker token is a full credential | Whoever holds it can start and stop jobs on that worker. The user must restart the worker with a new token to rotate it |
| `fleetload.toml` is optional | Without the file, FleetLoad does not check that the environment label matches the host |
| Capacity of a worker is still not measured | The user sets `weight=` by hand |
| Redaction uses name patterns | The user must not put secrets in URL paths |
| The host name is checked, but the DNS result is not | A name on the allow list can resolve to an unexpected address |

---

## 9. Correctness and safety round

These decisions came from a review of the first release. Each one closes a gap that the review found.

### 9.1 A run can stop itself (abort limits)

**Decision.** Every test type except stress can have `abort_error_rate` and `abort_p95_ms`. If the value is above the limit for three windows in a row, the coordinator stops all workers. The verdict is `fail`. A production run gets `abort_error_rate=5%` by default.

**Reason.** A load test on production must stop when the service starts to fail. Before this change, only a stress test could stop early. A test that harms a real service must not continue.

**Result.** The user can change the limit on purpose. The default is a safety net, not a block.

### 9.2 A run has three verdicts: pass, fail, inconclusive

**Decision.** A run is `inconclusive` when no check failed but the data is not safe to trust. The causes are:
- a worker was lost;
- the generator was saturated (CPU above 85% or loop delay above 100 ms in more than 20% of the seconds);
- open-loop arrivals were shed at the in-flight limit.

Only `pass` counts as passed. The command line returns exit code 3 for `inconclusive`.

**Reason.** A green pipeline must mean that the test measured the target. A saturated tool or a missing worker gives numbers that look good and are wrong. The 20% rule prevents one slow second from changing the verdict.

### 9.3 The coordinator clears old jobs, and a worker stops by itself

**Decision.**
- Before each start, the coordinator sends `/stop`. If the worker is still busy, it tries again up to five times.
- A worker stops its job if no one asks for results for 30 seconds. The limit is between 5 and 3600 seconds.

**Reason.** A crashed coordinator left a job on a `host()` worker for up to 24 hours. The next run then failed with a conflict. The worker also kept using the target and its own resources with no owner.

### 9.4 Data from a worker is not trusted

**Decision.** FleetLoad checks JSON control messages and every response from a worker. The
coordinator checks each response:
- the size is at most 8 MB;
- the data is JSON of the expected shape;
- numbers have the right type and range;
- the histogram has a limited number of buckets, and the sum of its counts is not larger than the request count;
- window numbers are in order, with no gaps.

A response that fails a check counts as a failed poll. After enough failed polls, the worker is marked lost.

The worker also rejects malformed, negative, and oversized `Content-Length` request headers with
HTTP 400.

**Reason.** A bug or a hostile machine must not crash the coordinator or fill its memory. Before this change, a bad histogram key stopped the whole run.

### 9.5 The effective environment must match the host name

**Decision.** If the file `fleetload.toml` exists, it lists the host names of each environment. If the user omits `environment`, FleetLoad infers it from the matching host list. If the user sets `environment`, the host must match that list. An unlisted host or an explicit mismatch is refused before any worker starts.

**Reason.** The effective environment turns the production guards on. A wrong label must not remove those guards. The label alone is a claim, so FleetLoad checks it when the file exists.

**Limit.** The file is optional, to keep the first use simple. Without the file, FleetLoad uses `staging` when `environment` is omitted and cannot check whether the label matches the target host.

### 9.6 Timeouts stay in the latency data

**Decision.** A timed-out request counts as an error. FleetLoad also records its latency, which is about the timeout value. Error codes have names: `timeout`, `connection_error`, `shed`.

**Reason.** If timeouts are removed from the histogram, the percentiles look better when the target is worse. A connection that is refused at once is different. It has no useful latency, and FleetLoad does not record it.

### 9.7 Workers and coordinator must have the same version

**Decision.** Before each run, the coordinator reads the worker version from `/health`. If the major or minor number differs, the run stops with a clear message.

**Reason.** The messages between the coordinator and the worker can change between versions. A mismatch gives wrong results or errors that are hard to find.

### 9.8 The token is protected against guessing, and mTLS is available

**Decision.**
- After 10 wrong tokens from one address, the worker refuses that address for 60 seconds.
- A worker can require a client certificate (`--tls-client-ca`). The coordinator sends one with `client_cert` and `client_key`.

**Reason.** A token on a network port can be guessed. The lockout limits guessing. A client certificate gives a second credential that is not a shared word.

**Not done, on purpose.** FleetLoad does not bind jobs to a run identifier. A person who has the token can already start and stop jobs. A run identifier does not protect against this person, and it would stop the coordinator from clearing old jobs (decision 9.3). The documents state that the token is a full credential.

### 9.9 Lost worker load moves to the survivors

**Decision.** When the coordinator marks a worker as lost, it sends an updated schedule to each surviving worker (`POST /rebalance`). The new schedule keeps the past and splits the remaining load among the survivors. The coordinator reports the rebalance only after every survivor acknowledges the update. A worker that cannot acknowledge is marked lost, and the coordinator retries the split over the remaining workers.

**Reason.** Without this, the load fell without notice and the test shape was wrong. With this, the target still receives the planned load.

**Limit.** The data from the lost worker (from its last poll to its death) is lost. The run is `inconclusive` even when the remaining workers accept the new load.

### 9.10 Workers start on a barrier

**Decision.** Each worker builds its job and waits. The coordinator measures the round-trip time of each worker (best of three). It sends `/go` to all workers with a relative delay of `max_rtt / 2 - worker_rtt / 2` (clamped at zero). Each worker waits that delay before starting. The coordinator does not use a shared wall clock.

**Reason.** Starting workers one by one gives a different start time on each machine. A far VPS then starts late. The ramp and the windows do not line up. Relative delay compensates for signal travel without synchronized clocks.

**Limit.** The signal still has network jitter. Windows are lined up by number, not by clock time.

### 9.11 JSON report with a version number

**Decision.** FleetLoad writes `latest-run.json` after each run and stores the same document in SQLite. It has `schema_version`, the verdict and reasons, the redacted test, the summary, checks, flags, workers, and one row for each second. The command `fleetload export N` prints it. The option `--csv` prints the rows.

**Reason.** A program must not read Markdown. A version number lets the format change in a safe way. The same redaction rules apply as for the Markdown file.

### 9.12 The database has a version and a migration

**Decision.** The SQLite file uses `PRAGMA user_version`. Version 2 adds the column `report_json`. FleetLoad adds the column to an older file when it opens it.

**Reason.** A user who upgrades must keep the old history.

### 9.13 Python 3.11 or newer

**Decision.** The minimum Python version is 3.11.

**Reason.** The config file uses `tomllib`, which is in the standard library from 3.11. This avoids a new dependency.

### 9.14 Partial windows use elapsed time

**Decision.** The worker does not emit a partial trailing window when it contains no requests. It includes the actual elapsed duration on a non-empty partial window. The coordinator uses elapsed run time, not the number of windows, to calculate the overall request rate.

**Reason.** A zero-traffic window after shutdown lowers the reported request rate. Counting a partial window as a full second also gives the wrong rate.

**Limit.** The result is still aggregated into one-second windows. Per-window rates are not exact for a partial final second.
