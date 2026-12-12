# Production readiness — tested checkpoints

Bessemer now has a bounded application runtime and process supervisor.
Bessemer 1.0.0 established the [1.x public API](#10-release-scope).
The original specification is broader than this implementation, and
formal performance acceptance is still open.

The six-hour engineering push started on 4 November 2026 at 09:48 UTC. This
record tracks tested checkpoints rather than treating newly written code as
production proof. The specification and decisions live in Git so continuation
does not depend on a conversation remaining available.

## Implemented core

- Installable Rust/Python wheel, validated configuration and supervised CLI.
- App/Router registration, startup route/signature compilation, typed path/query,
  header/cookie/body inputs and constraints, dependency DAGs with request caching,
  app-scoped resources, sync/async/yield dependencies and lifespan.
- Explicit JSON/text/HTML/redirect responses, repeated cookies, safe headers,
  optional Pydantic input and response validation, filtered serialization,
  exception handlers, Request/State/context and request-scoped background work.
- OpenAPI 3.1 generated once, native schema delivery and optional bundled docs.
- Native routing/JSON, bounded body/response copying, admission limits,
  request deadlines, cancellation and native health/static replies.
- Per-worker retained request/response payload budgets, separately configurable
  from individual body/response limits and held through cleanup/transport ownership.
- Explicit HTTP/1 connection/header-read/count/buffer/target bounds, strict Host
  and framing checks, exact JSON integers, and canonical cookie parsing.
- Re-exec workers sharing a parent-owned listener, readiness and loop heartbeats,
  cgroup CPU sizing, bounded crash backoff, rolling reload, request/lifetime/RSS
  recycling, and TERM/drain/KILL shutdown with Linux process-group cleanup.
- Native CORS, env-configured API keys, allowed hosts, trusted proxy client IPs,
  bounded rate limits, request IDs, security headers, protected Prometheus
  metrics and bounded redacted access logging.
- Installed-wheel HTTP tests, actual process failure tests, reproducible Linux
  subreaper tests, CI wheel artifacts, container packaging and qualification tools.

Python application routes remain Tier 2. Native health, static documentation and
native control rejections do not execute a Python handler. The specified Tier 1
batching/native coroutine path and its performance targets are not qualified.

## 12 December 2026 preparation for 1.1.0

The 1.1.0 build starts from `10a20e5`. It includes the delivery and cleanup
fixes from [#163](https://github.com/CodeHalwell/bessemer/pull/163) and the
FastAPI migration and lifecycle changes from
[#165](https://github.com/CodeHalwell/bessemer/pull/165). The
[upgrade notes](../CHANGELOG.md#110---2026-12-12) cover form binding and
dependency cleanup. The [candidate evidence](release-evidence.md) separates
local package checks from the cross-platform release workflow.

The GCP results below compare two builds labelled 1.0.0. The 1.1.0
release artifacts have no separate performance measurements.

## 12 December 2026 application migrations and request lifecycle

Review builds from `cc373be` plus local changes address the twelve findings
from the application review. On an external asyncio host, a previous
disconnect poll no longer strands an idle stream. The deadline starts at
admission and includes body reads in middleware. Single-slot probes
confirmed that the next request returned 200 after the disconnect or
504, with cancellation cleanup still inside the slot. Changing dependency
overrides keeps unchanged application resources alive. An override
cancelled during setup closes its resources in the original context.

The [compatibility suite](fastapi-parity.md#compatibility-check-on-12-december-2026)
covers Pydantic scalar parameters, nullable unions, repeated form values,
attribute-backed responses and preflight before native routing. WebSocket
handshakes respect dependency order and registered HTTP exception handlers.
Typed sends check the connection state. Named client schemas retain body
constraints and computed outputs. Custom operation IDs work with password
forms, including IDs whose normalised component names collide.

| Application | Observed result on the installed macOS wheel |
| --- | --- |
| [FastAPI full-stack backend](https://github.com/fastapi/full-stack-fastapi-template/tree/a727535488542228dc19b13f217a104ad317c122/backend) | Changing imports only passed 48/48 route tests and matched 23/23 HTTP statuses on both native and hosted Bessemer. The allowed origin, malformed-email 422 and complete OpenAPI document matched FastAPI, including 15 paths, 23 operation IDs and 18 schemas. |
| [Barcode API](https://github.com/sahilrupani/barcode-api/tree/effa6c1ed64ceeca40e12d0ce868e5a4c8d56333) | With an explicit origin for credentialed CORS, all 14 hosted tests passed and 15 native comparisons matched, including preflight. |
| FastAPI 0.165.0 examples | SQLModel, OAuth, WebSocket chat and router examples matched all 28 checks on each transport. |

The full-stack fixture used in-memory SQLite with adapted UUID binding
and intercepted email delivery. It did not exercise PostgreSQL, SMTP,
the frontend or deployment. Bessemer retains strict scalar JSON body
types and requires nullable annotations for `None` defaults. The default
1.x schema remains inline. Native health stays Tier 0 and Python bridge
routes stay Tier 2.

### Final installed-wheel checks

Each cell gives passed and skipped or ignored counts. The Linux runs
used release builds. macOS used the development wheel. The three strict
io_uring regressions also passed on Linux.

| Local arm64 platform | Rust | Python | Benchmark tests |
| --- | ---: | ---: | ---: |
| macOS CPython 3.13.18 | 430 / 2 | 1,737 / 26 | 95 / 3 |
| Linux CPython 3.13.11 | 453 / 2 | 1,754 / 9 | 98 / 0 |
| Linux CPython 3.14.3t, GIL disabled | 453 / 2 | 1,735 / 28 | 98 / 0 |

The forced asyncio tests passed separately on both Linux builds. The
timing-dependent GIL test skipped in the 3.13 Linux run and passed on
its own. Together these runs exercised 1,759 of the 1,763 distinct
Python tests. The remaining four supervisor tests subsequently passed
in Windows virtual environments on [Python 3.12](https://github.com/CodeHalwell/bessemer/actions/runs/48992594719/job/150690343503)
and [3.13](https://github.com/CodeHalwell/bessemer/actions/runs/48992594719/job/150690343530)
at `a8e76e6`.
Two startup timing tests failed in an earlier macOS run during concurrent
builds. Both passed in the final complete `scripts/check.sh` run, as did
Ruff, Clippy, formatting and shell syntax checks.

All 385 focused compatibility and regression checks passed on the three
platforms with Starlette 1.7.0. They also passed on macOS with Starlette
1.10.0, the benchmark version. The full application probes used 1.7.0.

### GCP comparison of the local build

On 12 December the local review build and the PyPI 1.0.0 wheel ran
alongside FastAPI 0.165.0 and Rust Axum 0.8.9. The source archive SHA-256
was `da409537a7e331670848f746763b6c7e154709e3cc2ef53a42941ae8110b9b7c`.
Both Bessemer builds report version 1.0.0. The harness checked separate
wheel and live native binary digests for each Python build.

The table covers typed path and query binding with 64 persistent clients.
Rates are median HTTP 200 replies per second. Comparisons are medians of
three paired ratios, so they can differ from the ratio of median rates.

| CPython | CPUs | Local replies/s | vs PyPI 1.0.0 | / FastAPI | Share of Axum |
| --- | ---: | ---: | ---: | ---: | ---: |
| Standard 3.14.7 | 1 | 121,745 | +2.6% | 13.83× | 81.9% |
| Free-threaded 3.14.7t | 1 | 115,814 | −1.2% | 13.59× | 79.5% |
| Standard 3.14.7 | 4 | 227,106 | +1.2% | 6.76× | 99.8% |
| Free-threaded 3.14.7t | 4 | 232,174 | +1.9% | 7.15× | 97.2% |

The c3-standard-8 server exposed four physical cores. A separate
e2-highcpu-16 generated load over the private network in us-central1-a.
Python used a process per assigned core. Axum used one Tokio scheduler
thread per core in the same locked binary across passes. Each scored
observation used one second of warmup and four timed seconds, with
16 or 64 clients depending on the workload.

All 88 smoke and 528 scored observations qualified. The scored runs
recorded 98,556,806 HTTP 200 responses and zero other responses or
transport errors. The free-threaded progress stream stalled after 240
observations. The controller reported the SSH failure. The client had
completed the run. A separate transfer verified the remote digest and
the entire streamed prefix, and both copies matched byte for byte.
All 792 round pairs were independently checked against the raw data.
An independent GCP inventory at 15:28 UTC confirmed removal of the study
VMs, disks, firewall rules, subnet and network.

Across 44 cases the median throughput change from the published wheel
ranged from −2.6% to +4.9%. The largest decrease was the free-threaded
single-worker 256-model response with 16 clients. The three rotating
rounds leave one of the four starting positions unused. These short
HTTP comparisons leave the formal M0 performance gate open.

## 12 December 2026 FastAPI compatibility checks

Local development wheels from `cc373be` with the review changes passed
the initial 95 shared scenarios
against FastAPI 0.165.0 and Starlette 1.7.0. Each interpreter ran both
frameworks. Another 81 checks reused existing contracts through Starlette's
ASGI client. Separate checks cover public callables, status constants,
constructor keywords and generated schemas. The Python 3.13 CI job
requires the pinned reference packages.

The review covers registration, request and form limits, dependency
concurrency and cleanup, JSON Lines and SSE, documentation, callbacks,
webhooks, CORS, gzip and test client streaming. The
[external ASGI adapter](application-api.md#external-asgi-hosting) adds
HTTP and WebSocket dispatch on an asyncio host, lifespan resources,
middleware before routing and bounded admission through cancellation.
Native WebSockets can return HTTP denials and receive ASGI messages.
Shutdown now distinguishes cancellation of a completed response from
exceptions raised inside dependency cleanup. Native health remains Tier 0
and Python bridge routes remain Tier 2.

| Targeted local checks | Passed | Skipped |
| --- | ---: | ---: |
| macOS arm64 CPython 3.13.18 installed wheel, Pydantic 2.14.4, reference packages | 596 | 0 |
| Additional macOS WebSocket, HTTP/2 and CLI run, with some overlap | 51 | 0 |
| macOS with Pydantic 2.10.6 | 105 | 12 |
| macOS without optional dependencies | 43 | 25 |
| Linux arm64 CPython 3.13.11 installed wheel | 319 | 0 |
| Linux arm64 CPython 3.14.3t installed wheel | 319 | 0 |
| Rust WebSocket library tests, including denial budgets | 15 | 0 |

Each Linux run used 15 modules and two shutdown regressions. The GIL was
disabled before and after the 3.14t tests. Optional packages account for
the skips in the smaller macOS environments. Ruff, Rust formatting and
library Clippy passed. These were focused local runs. The full repository
suite and remote CI were outside this check.

A Uvicorn 0.56.0 loopback run exercised lifespan, typed requests, 422
errors, JSON Lines, idle-stream disconnect cleanup, a WebSocket upgrade
and a 429 denial with a retry header. Two Python clients generated from
the [inventory schemas](fastapi-parity.md#generated-clients) parsed all
12 expected responses against Bessemer. The native HTTP/2 probe
confirmed that a denied extended CONNECT left the connection usable.

A short Linux arm64 diagnostic compared an earlier review wheel with an
intermediate build of these changes. One worker and one persistent client
on separate CPUs exercised a typed request and a four-row JSON Lines
stream on both interpreters. All 30,464 measured responses matched the
expected status, media type and bytes. Three 0.6-second samples per case
varied too much to infer a performance change. The formal performance
gate remains open. See [remaining improvements](fastapi-parity.md#remaining-improvements).

## 12 December 2026 follow-up on main

Body limits still apply when Pydantic validators replace container validation. Validator type errors on explicit JSON null use the same request validation response as other inputs. Process-worker HTTP exceptions retain subclass slots, and TestClient HTTPS simulation is scoped to its server. The benchmark teardown accepts a verified run ID to retry deletion of a placement policy after its VMs are gone.

An installed macOS arm64 CPython 3.13 wheel passed 241 focused tests with Pydantic 2.14.4 and 122 validation, parity and model tests with Pydantic 2.10.6. Ten mocked remote-script tests passed.

## 11 December 2026 follow-up to the RC13 review

The fixes first tested on `d433f4b` have been rebased onto the 1.0.0
release (`1d199e9`). The local results below describe the original
RC13-based test builds. See the
[candidate evidence index](release-evidence.md) for artifacts and open gates,
and the [request lifecycle](request-lifecycle.md) for the ownership of cancellation,
dependency exits, delivery and retained response bytes.

| Area | Regression coverage |
| --- | --- |
| Delivery | Direct, buffered and streaming HTTP/1 writers flush within the send deadline. Tests exercise TLS backpressure, a failed flush and ordinary responses to declined upgrades. Deferred work depends on local transport completion. |
| Cleanup | A separate executor with up to eight threads runs synchronous generator exits. Tests cover saturated pools, cancellation, falsey exceptions, child-task context and replacement of an unused stream with and without queued work. Blocking user code still needs its own timeouts. |
| CPU work | HTTP exception reconstruction preserves response fields across process boundaries. Multi-loop shutdown waits for CPU work while the executors it needs are still available. |
| Middleware and streams | Tests cover cancelled ASGI producers, synchronous iterator construction and cleanup in a shared context off the loop, and HTTPS simulation through nested mounts. |
| Binding | Differential tests use Pydantic to check optional validator placement. Other cases cover explicit null with a factory, transformed length limits, float overflow and falsey providers. |
| HTTP metadata | Tests compare HEAD with GET for validation failures and compressed responses, account for compression scratch space and match quoted commas and repeated ETag fields. |
| Qualification | Linux CI requires the HTTP/2 client. The Linux 3.13 check installs FastAPI and multipart support. The benchmark summary checks matching settings. Callgrind resets and dumps counters on the selected worker using `vgdb`. |

Both development and optimized CPython 3.12 wheels passed the eight external
review reproductions. The optimized wheel delivered all 65,536 bytes to both
TLS clients. With Pydantic 2.10.6 the installed optimized wheel passed 168
focused repository tests and six additional validation cases.

The installed 3.12 wheel passed `scripts/check.sh` with native, Redis and
AG-UI coverage required. Rust passed 450 tests with two ignored. Python
passed 1,331 tests with eight conditional skips. All 95 benchmark tests
passed. CPython 3.13, 3.14 and free-threaded 3.14 each passed the focused
154-test run. See the index for additional loop and cleanup checks.

The optimized wheel passed a ten-minute two-worker soak with 60,002
requests and no unexpected errors. A separate SIGKILL exercise lost six
requests and observed recovery after 1.84 seconds. The runtime image passed
all five scenarios at both 256 and 512 MiB. The reload probe now signals
the old request to finish after observing overlapping workers, avoiding a
race between a fixed sleep and the Docker process census. The rolling
reload checks still require the original worker to finish that request.
The production image passed 13 HTTP and configuration checks and the
ten-minute low-rate soak with 597 completed requests and zero errors.

Qualification of the next patch release remains open. Native health remains Tier 0
and Python routes remain Tier 2. Same-host tests cannot establish the formal
M0 throughput or tail-latency targets.

## 9 December 2026: the 1.0.0 release

Bessemer 1.0.0 is RC14 with the version, package metadata and documentation
changed, plus the paced health probes in the GIL-hold test from pull
request 161, which change no shipped code. `git diff v1.0.0rc14` shows no change under `src`, `crates` or
`python` other than `__version__`, and `Cargo.lock` differs only in the
package's own version. The classifier moves to `Development Status :: 5 -
Production/Stable`. The published benchmark figures were measured on the
RC14 wheels and were not repeated on 1.0.0 wheels.

**Review before the bump.** `main` at `2c039d5` had no open issues or pull
requests, and every check on that commit had passed, including the
sanitizer, Miri, h2spec, container qualification and cross-platform jobs.
The weekly soak last passed on 5 December at `d433f4b`, which precedes the
RC14 dependency update. The review found these points:

- `cargo audit` 0.22.2 reports no vulnerabilities in the lockfile. It warns
  that serde, serde_core and serde_derive 1.0.229 were yanked on 8 December.
  The maintainer recorded no reason. The linked upstream issue concerns
  Cargo's fallback resolver choosing dependencies that need Rust 1.71 on
  older toolchains, which does not affect a build that requires Rust 1.92.
  The lockfile is left as RC14 tested it; serde 1.0.230 is a candidate for
  the next patch release.
- The FastAPI parity table listed `app.middleware("http")` as "Same" although
  it wraps Python routes only (security assessment L-14). The table now says
  so. The start-up warning L-14 also asked for is not implemented.
- Security findings M-6 remainder, M-7 remainder and L-13 remain open as
  recorded in the [security assessment](security-assessment.md).
- The release guide still described PyPI's pending-publisher setup for a
  project that did not exist. It now describes the existing publisher.
- The CLI has no `--version` flag. Adding one is an additive change left for
  a later 1.x release.

The gates under [remaining release and specification gates](#remaining-release-and-specification-gates)
are unchanged and stay open. In particular, the production-image soak
recorded in [deployment](deployment.md) was stopped early on the 0.2.0a3
image and has not been repeated, and no external audit or penetration test
has been done.

**Local validation.** The 1.0.0 wheel was built with maturin 1.16.0 and
Rust 1.92.0 for CPython 3.13.18 and installed into a clean virtual
environment with the CI optional runtimes (Pydantic, OpenTelemetry API
1.45.2, Starlette 1.7.0, itsdangerous 2.2.0, AG-UI 1.0.0). It reported
`1.0.0`. `BESSEMER_REQUIRE_NATIVE=1 BESSEMER_REQUIRE_REDIS=1
BESSEMER_REQUIRE_AG_UI=1 ./scripts/check.sh` passed on Linux kernel
`6.18.44`. The Rust suites passed 447 tests with 2 ignored. The Python suite
ran 1,315 tests with 16 skipped, and the second Python suite ran 90 tests
with 1 skipped. Ruff 0.17.6 lint and format checks passed. The README quick
start served its documented reply, a `422` for an out-of-range quantity,
the docs page and the OpenAPI document from the installed wheel. The sdist
and wheel carry both licence files and `py.typed`, and the sdist excludes
recorded qualification evidence. The wheel was built before the parity
table, classifier list and this record were edited; none of those change
the installed package's code. After merging `main` at `3cdd9b8`, which
brought pull request 161's test change, `tests/python/test_event_loop.py`
and `tests/python/test_release_version.py` passed again against the same
installed wheel, with the Ruff checks. The release dry run, the manylinux, macOS and
Windows wheels, free-threaded Python, the container image and performance
measurements are left to the pull request's CI.

## 8 December 2026 RC14 dependency update

Bessemer 1.0.0rc14 is RC13 plus the Dependabot updates from pull requests
154, 155 and 156, a serde_json security update and a Windows test fix.
The release pull request's `cargo audit` reported RUSTSEC-2026-0649, -0650
and -0659 against serde_json 1.0.154, published on 6 December. The lockfile
now has serde_json 1.0.157 and moves pin-project-lite off the yanked
0.2.17 to 0.2.19. Hyper moves to 1.13.0; its release
notes list HTTP/1 and HTTP/2 framing and shutdown bug fixes and one additive
API. The other seven Rust crates are patch releases. Ruff 0.17.6 and
`astral-sh/setup-uv` 10.4.0 change development and CI tooling only.
Dependabot moved the Ruff pin in `pyproject.toml` but not the separate pins
in the check and release workflows, so its CI still linted with 0.17.3.
Ruff 0.17.6 reports SIM102 in `response_spec`. The nested `if` is merged
into its `elif`, which is the final branch before `return None`, so
behaviour is unchanged. Both workflows now pin 0.17.6. There are no other
source changes, and the public API and configuration are unchanged.

Each Dependabot pull request passed its full CI matrix before merging into
the release branch, including the sanitizer, Miri, h2spec, cross-platform
performance and release dry-run jobs for the Cargo update. On 9 December, the
published RC14 and RC13 wheels ran alongside FastAPI on standard CPython 3.14.7
and free-threaded CPython 3.14.7t. All 396 scored samples qualified.
[RC14 GCP benchmark report](../benchmarks/results/2026-12-09/gcp-rc14-published/report.md)

**Local validation.** The rc14 wheel was built with maturin 1.16.0 for
CPython 3.13.18 and installed into a clean virtual environment with the CI
optional runtimes (Pydantic, OpenTelemetry API 1.45.2, Starlette 1.7.0,
itsdangerous 2.2.0, AG-UI). It reported `1.0.0rc14`.
`BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` then passed on Linux kernel
`6.18.44`, including after the serde_json update. The Rust suites passed 447 tests with 2 ignored. The Python suite
ran 1,315 tests with 16 skipped, and the second Python suite ran 90 tests with
1 skipped. Ruff 0.17.6 lint and format checks passed. The release dry run,
macOS and Windows wheels, free-threaded Python and performance measurements
are left to the pull request's CI.

## 1 December 2026 published RC13 on GCP

The published RC13 and RC12 wheels ran alongside FastAPI on standard and
free-threaded CPython 3.14.7. All 396 scored samples qualified. RC13's
throughput was within 3% of RC12 in 43 of 44 configurations. The separate
256-connection check qualified all 16 samples on a second VM pair of the
same types. Every worker census accounted for all 256 connections.
[Report, matrix and verification receipts](../benchmarks/results/2026-12-01/gcp-rc13-published/report.md)

## 1 December 2026 RC12 code review fixes

Bessemer 1.0.0rc13 includes the 31 fixes from the 1 December review of
RC12 at `95e85e1`. The numbers below identify the original findings.

| Findings | Change and regression coverage |
| --- | --- |
| 1, 3 | CPU work is submitted outside the executor lock with its pool generation and cancellation state captured. Query and header sequence defaults are copied per request. Tests cover the first broken-pool callback racing with submission and mutations across two requests. |
| 2, 4 | HTTP/2 after-response work waits for data consumption and a transport flush. A reset or failed write cancels it. An unrecoverable io_uring pump error wakes its listeners and reaches the worker's fatal accept path. Tests cover a cancelled flow-controlled send and a failed ring with a waiting listener. |
| 5, 6, 31 | Benchmarks track resource ownership, isolate both remote workspaces and build each wheel in a fresh directory. Mocked commands cover collisions, partial startup, reused policies, bootstrap failure and stale wheels. |
| 7, 8, 11, 30 | File validators come from the opened descriptor, range and cache conditions respect the method, redirects include the external mount prefix, and pre-epoch mtimes no longer prevent delivery. Tests cover a replaced file, HEAD and POST conditions, directory redirects and historical timestamps. |
| 9, 10, 12, 13 | The ASGI bridge preserves known HEAD lengths, represents unknown lengths, supplies the native HTTP version and composes proxy and mount prefixes. Mounted applications finish post-body work after transport completion. Tests cover the native file middleware path, mounted Starlette routes, HTTP/2, delivery and cancellation. |
| 14, 15, 23, 26, 29 | Injected headers preserve the response class's default status. Router hooks compose with parent lifespans. WebSocket JSON reads enforce frame mode. The AG-UI adapter emits an error for a missing terminal event. CLI precedence resolves an explicit argument before parsing the overridden environment value. Each has a regression. |
| 16, 17, 18 | Concurrent sync-pool shutdown callers wait for running work. Socket sends accept contiguous signed-byte buffers. Orderly io_uring teardown releases the buffer ring and slab once kernel access has ended. An unconfirmed kernel cancellation retains the affected allocation for safety. Tests cover concurrent joins, socket content and idle/active ring teardown. |
| 19 | Stream pulls follow available response capacity without charging idle streams. Produced chunks enter the byte budget or bounded private-file staging. Staging, including queued writes, is limited to one additional response budget and 64 files per worker. Reloads reserve memory before reading. HTTP/1 keeps the owning buffers through the write. Tests cover concurrent production, transport-held permits, blocked writes, storage exhaustion, and sync/async generator cleanup. |
| 20, 21, 22 | The OTLP exporter accounts for collector-rejected spans. Dropping the last application owner stops the JWKS refresher, including a long refresh sleep. WebSocket compression honours a client's offered window size. Tests use a loopback collector, a long-interval key set and client window negotiation. |
| 24, 25 | Release publication reserves or verifies the tested commit's version tag before uploading and rechecks it before attaching assets. The frozen container context includes both declared licence files. Tests exercise conflicting and annotated Git tags in a temporary repository and compare the packaged licence inputs byte-for-byte. |
| 27, 28 | Native response encoding reads the current mutable model default. Request decoding preserves shared references within each fresh default. A differential test compares Pydantic and the compiled codec before and after mutation. |

**Local verification.** A freshly built macOS arm64 wheel on CPython 3.13.15
passed the affected installed-package and tooling checks. The combined run
passed 131 tests, and the additional legacy-GCP-ownership regression passed
in the seven-test benchmark-script module. The focused Rust run passed 48 tests
and ignored one opt-in microprofile. Workspace Clippy, Cargo formatting, pinned
Ruff lint and formatting, and the diff whitespace check passed. The frozen
container context generated both declared licence entries and matching files.

The full macOS arm64 check before the version bump passed 424 Rust tests
(two opt-in profiles ignored), 1,289 Python tests (26 skipped) and 87
benchmark-harness tests (three Linux-only skips). A fresh CPython 3.13
RC13 wheel reported `1.0.0rc13` in its installed metadata and module
and passed 19 release, native HTTP, ASGI and streaming tests.

**Linux verification.** All three io_uring regressions ran on Ubuntu
with kernel `7.0.0-1020-azure`. The pump failure woke the listener, and both
idle and pending-receive teardown released their buffer mappings. All three
passed with zero ignored. The full installed-wheel suite passed on CPython
3.12, 3.13, 3.14 and free-threaded 3.14. The 3.13 run collected 1,315 Python
tests (16 skipped) and 90 benchmark-harness tests (one skipped).
[Linux test log](https://github.com/CodeHalwell/bessemer/actions/runs/46685782421/job/142779476970)

The [RC13 pull request](https://github.com/CodeHalwell/bessemer/pull/153)
tracks the full installed-package suite and release dry run. The GCP
benchmark results below apply to the published RC12 wheel.

## 30 November 2026 published RC12 on GCP

The published RC12 and RC11 manylinux wheels ran alongside FastAPI 0.165.0
on Ubuntu 24.04 x86-64. Standard and free-threaded CPython 3.14.7 both
qualified all 198 timed and 33 smoke samples. The scored runs served
75,010,997 timed HTTP 200 replies with zero HTTP or transport failures.
Every worker passed its readiness probe, and live probes checked GIL
state, installed native artifacts and matching response bodies.

At four workers and 16 clients, RC12's large typed-echo paired p99 was
18.1% lower on standard and 15.2% lower on free-threaded Python versus
RC11. Its paired throughput was 3.75× and 3.40× FastAPI, respectively.
The formal M0 performance gate remains open.
[Published-wheel comparison and verified GCP teardown](../benchmarks/results/2026-11-30/gcp-rc12-published/report.md)

## 30 November 2026 Linux shared-port placement

Supervised Linux workers share per-generation open connection counts. A
worker that is ahead of an accepting peer can briefly pause before the
next accept. The pause budget grows as the least-loaded peer accepts
connections. Admission uses the existing connection permits. TLS,
HTTP/2, streaming, and upgraded WebSockets retain their connection
count until transport cleanup. The supervisor clears a dead
generation's record after reaping it.

When request-count recycling is off, HTTP/1.1 skips a per-reply atomic
increment. In the 256-client census on both Python builds, four-worker
JSON and path/query CPU per reply stayed within 0.5% of main. The
largest worker socket spread was four connections with the revised
policy and 38 on main. The fresh GCP pair qualified 396 timed samples
with zero HTTP or transport errors. With four workers and 16 clients,
large typed-echo p99 fell 15.7% on standard Python and 10.8% on
free-threaded Python at the paired median. Throughput for this workload
was 3.44× and 3.33× FastAPI, respectively. The
[GCP report](../benchmarks/results/2026-11-30/linux-shared-port/report.md)
records round-level timing and worker lifecycle evidence.

The four-worker system CPU cost remains open. Native health shows the
increase without Python execution. At matched JSON goodput the extra
system CPU time was 1.17–1.47 µs per reply on the tested GCP guest.
The default epoll benchmark and the opt-in io_uring measurements are
reported separately. Formal M0 performance acceptance remains open.

## RC11 io_uring recovery and PyPI display

The opt-in Linux backend checks for completions after 10 ms without an
eventfd wake while connections are open. The timer supplements eventfd
notifications. The default backend is epoll.
The README uses absolute HTTPS URLs for the PyPI description.

On the fix commit `eb06eca`, the new Rust regression timed out against the
previous implementation and passed with the fix on Linux 7.0 ARM64. All 14
io_uring tests and the full installed-wheel project check passed locally.
The installed CPython 3.12 and 3.13 wheels each passed all 111 event-loop
tests. On the affected Ubuntu runner image, the Linux Rust-loop jobs and
the forced-asyncio job passed with the real io_uring backend active. The
source distribution passed `twine check --strict` with the updated README.

## 30 November 2026 Linux worker scaling and typed echo

The owned JSON encoder now retains up to 64 KiB for the next response
when the current output fits within that limit. It skips allocating a
replacement scratch buffer for larger outputs. The previous growth
allowance made the 60,403-byte typed-echo response allocate a replacement
that the retention check immediately discarded.

The [GCP comparison](../benchmarks/results/2026-11-30/linux-scaling-tail/report.md)
qualified 396 timed samples with zero HTTP or transport errors on standard
and free-threaded Python 3.14.7. For the four-worker, 16-client large echo,
p99 was effectively flat on standard Python versus RC11 and improved 5.3%
at the paired median on free-threaded Python. The candidate delivered
3.16× and 3.30× FastAPI's throughput for the workload.

Separate RC11 controls exposed two contributors to the scaling results.
At an average of 64 clients per worker, JSON throughput scaled 2.70×
and 2.94× from one to four workers. With only 16 total large-echo
connections, uneven worker ownership contributed to higher tail latency.
Four independently supervised ports with four connections each reduced
p99 from 5.22 to 3.04 ms on standard Python and from 4.42 to 3.34 ms on
free-threaded Python. The controls used closed-loop HTTP/1.1 on one
cloud host pair. The remaining four-worker CPU overhead and a
production shared-port balancing policy remain open.

The installed Linux x86_64 candidate wheel passed the full source and
installed-package check on each Python build, including the active
io_uring integration test.

## 23 November 2026: free-threaded typed bodies and model responses

The [RC10 GCP report](../benchmarks/results/2026-11-23/rc10-gcp-python314/report.md)
measured free-threaded CPython 3.14 at 0.81× to 0.90× of standard 3.14 on
typed echo, the 1,000-item typed upload and 256-model responses. Local
`perf` profiles of the running server attribute most of the difference to
uncontended object locks and atomic reference counts:

- Building one four-field model took nine critical sections: one for each
  `PyDict_SetItem` on its new `__dict__`, one for each `PyMember_SetOne` on
  its three Pydantic slots, one to install the dict and one to copy the
  field-name set. None could be contended, since nothing else had a
  reference to the instance.
- Encoding a response took two critical sections for each item (its dict and
  its `tags` list) and a strong reference to each. A handler that returns
  module-level data returns objects the import thread owns, so each
  reference taken on the event loop thread is an atomic update. `_Py_IncRef`
  and `_Py_DecRefShared` were 14% of the 256-model route and the critical
  sections 16%.
- PyO3's `is_exact_instance` takes and releases a reference to the type. For
  an application's model class that is the same shared, atomic count.

**Decoding.** A free-threaded build now makes a new instance's `__dict__`
in one call: a keyword call to an object that has `tp_call` and no
vectorcall, for which CPython collects the keywords into a fresh, presized
dict without locking it. The standard build keeps the item sets, which are
cheaper there. On both builds a class without its own `__new__` is allocated
through `tp_alloc`, as `object.__new__` does, and its three slots are written
with plain stores while the instance is still private. A class with its own
`__new__` keeps `tp_new`, `PyMember_SetOne` and the generic sets. Installing
the dict and copying the field-name set still lock, inside CPython.

**Encoding is unchanged.** A second change was built and measured: under a
container's critical section, the model encoder wrote nested lists and
response dicts in place, taking each nested lock with a compare-and-swap
only when it was free and never waiting for one (a thread that blocks gives
up the critical sections it holds, so a value borrowed from a locked
container cannot be waited on). It removed every reference count and
out-of-line critical section from the 256-model profile, and passed the full
installed check on both builds. Against the decoding change alone, eight
interleaved pairs on free-threaded 3.14 gave 0.959× (0.853–1.100) for typed
echo, 0.990× (0.912–1.133) for the large upload and 1.000× (0.798–1.150) for
256-model responses: the two inline atomic operations it kept for each
nested container cost what the calls they replaced did. It also put a lock
taken outside a critical section in the encoder, which a debug build of
CPython asserts against. With no measured gain it was not kept.

**Remaining free-threaded cost.** Model responses still take two critical
sections and two references for each item of this shape, and the references
are atomic for objects another thread owns; reading a nested container
safely through the public C API needs its lock either way. The field-name
set copied into each instance is one object shared by every thread of a
worker, so its lock is a point of contention for several event loops in one
process, which these one-thread workers do not measure. Object allocation
and CPython's own locking when it installs a `__dict__` are outside this
code.

**Measurements.** The [local report](../benchmarks/results/2026-11-23/ft-typed-json-local/report.md)
compares wheels built from `main` (`eef777e`) and from this change on CPython
3.14.6 and 3.14.6t, with the GCP run's harness, routes and package versions,
on one core of a shared four-CPU host. It is not the two-machine GCP
comparison, the four-core configuration was not run, and identical rounds
moved by up to 10%. All 240 matrix samples qualified, with 35,367,013 timed
HTTP 200 replies and no errors.

| Free-threaded 3.14.6t, one core | Interleaved, 8 pairs | Matrix, 3 rounds | Matrix over Axum |
| --- | ---: | ---: | ---: |
| Typed echo | 1.101× (0.986–1.206) | 1.105× (1.059–1.128) | 1.083× (1.040–1.133) |
| 1,000-item typed upload | 1.188× (1.033–1.228) | 1.200× (1.187–1.223) | 1.153× (1.112–1.238) |
| 256-model response | 0.989× (0.940–1.049) | 1.033× (0.985–1.049) | 1.007× (0.979–1.083) |

Ratios are the candidate over `main`. Typed echo improved in 7 of 8
interleaved pairs and the upload in all 8, where median p99 fell from 20.9 ms
to 16.3 ms in the matrix. Model responses did not change. On standard 3.14.6
the four interleaved ratios all cross parity (small JSON 1.007×, typed echo
0.978×, upload 0.993×, 256 models 0.995×). Free-threaded over standard
throughput in the matrix moved from 0.879× to 0.926× for typed echo and from
0.773× to 0.894× for the upload; FastAPI measured 0.934× and 0.959×.

**Validation.** With each installed wheel, `BESSEMER_REQUIRE_NATIVE=1
./scripts/check.sh` passed on Linux x86_64 for CPython 3.14.6 and for
3.14.6t with the GIL disabled: formatting, Clippy, 431 Rust tests (two
ignored), 1,293 Python tests (39 skipped on 3.14.6, 58 on 3.14.6t) and 83
harness tests (one skipped). The new tests cover the keyword-built dict,
classes with their own `__new__`, and nested response values with every
kind of string: their bytes and byte limits, their reference counts, and
their mutation by other threads during encoding.

**Open.** The GCP two-machine comparison has not been rerun with this
change; its runner installs the published RC10 wheels by hash. The
free-threaded slowdown of model responses is unchanged, and typed bodies
remain below standard Python. The formal M0 gate and performance acceptance
remain open.

## RC10 CPU admission and typed JSON

- With separate I/O threads and adaptive admission, a congested loop can drain
  briefly if its CPU measurements show that it is making progress. The wait
  uses an existing admission permit and is bounded by the request's original
  deadline and the loop recovery window (at most 80 ms). Blocked loops and
  exhausted permits return HTTP 503.
- Typed JSON decoding carries the result of ASCII validation to Python string
  construction and avoids repeating lookahead on list and nullable values.
- Ordered response model encoding precompiles field separators. On
  free-threaded Python, it reads each matching dictionary under its critical
  section and takes strong references before releasing the lock for nested
  values. Short unescaped strings can be copied with their quotes in one step.

On Apple Silicon, `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` with the
installed CPython 3.14.7 wheel passed formatting, linting and 414 Rust tests
(two ignored). The final standard Python run passed 1,263 of 1,290 tests,
with 26 skips and one supervisor replacement timing failure. That test
passed twice on the final RC10 wheel and once on RC9 in isolated reruns.
The benchmark harness passed 79 tests with four skips. On the CPython
3.14.7t wheel, 55 focused tests passed with the GIL disabled, including
Pydantic fallbacks, response byte bounds, and concurrent mutation of model
dictionaries and nested lists.

The local benchmark used an Apple M5 Max, one worker per server, IPv6
loopback HTTP/1.1, and Pydantic 2.14.4 on both CPython builds. RC8 and RC9
were rebuilt from verified PyPI source distributions. FastAPI 0.165.0 used
Uvicorn 0.54.0, uvloop 0.23.0 and httptools 0.9.0. Three rotated rounds
per case used one second of warmup, two measured seconds and a drain
after the deadline. The host was shared. The harness qualified 135 of
144 samples and counted 6,343,037 successful responses with zero transport
or response-length errors. Nine samples returned 503s.

Standard Python RC10 served all 2,300 timed CPU requests at 16 clients
without a 503 in warmup or measurement. RC8 returned 3,781 timed 503s and
RC9 returned 5,953. Their CPU throughput ratios were excluded. RC10
delivered 376 successful req/s with 77.9 ms p99. FastAPI delivered 385
req/s with 92.8 ms p99. One free-threaded RC10 CPU trial returned 95
503s and was excluded from throughput comparisons.

| Python and 64-client workload | RC10 req/s | vs RC8 | vs RC9 | vs FastAPI |
| --- | ---: | ---: | ---: | ---: |
| 3.14, typed echo | 47,537 | 0.974× | 1.022× | 6.452× |
| 3.14, 256-model response | 29,683 | 1.070× | 1.008× | 8.589× |
| 3.14t, typed echo | 32,987 | 1.054× | 1.066× | 5.317× |
| 3.14t, 256-model response | 19,290 | 1.021× | 0.957× | 8.018× |

Ratios are medians of matched rounds. On 3.14t, the 64-client typed echo
throughput ratio against RC9 ranged from 1.041× to 1.118×, and server CPU
per reply was 0.913×. The model response throughput ratio ranged from
0.779× to 1.075×, with 0.927× server CPU per reply and 1.106× p99. In
six alternating direct encoder pairs, the same 256-model payload used
0.822× RC9 thread CPU (0.777× to 0.983×).

## 20 November 2026: RC8 file response fixes

Bessemer `1.0.0rc9` includes these two RC8 fixes. The tests and measurements
below cover the runtime changes in [PR #141](https://github.com/CodeHalwell/bessemer/pull/141).

- For buffered static files and `FileResponse`, HEAD and conditional replies
  use the actual gzip or Brotli result to choose the encoding and validators.
  The preview reads the open file under a whole-file response byte permit and
  uses the existing bounded compression pool. If the whole file cannot be
  reserved, the headers follow the same streamed compression policy as GET.
- HTTP/2 file reads take a 64 KiB chunk slot before allocating their buffer.
  Each connection has two slots and the worker shares `max_connections`
  additional slots. A read and the transport's last retained slice both keep
  the slot alive. The worker therefore holds at most
  `3 × max_connections × 64 KiB` of raw streamed file buffers. Whole-file
  compression uses its existing response byte budget. General streaming
  response accounting remains a separate follow-up.

The new compression regression test failed all eight combinations on the
RC8 baseline and passed on the candidate. It covers static mounts and
`FileResponse`, gzip and Brotli, and files small enough to compress inline
or large enough to use the blocking pool. Rust tests verify permit lifetime
through the last byte slice and whole-file collection across multiple
chunks. Installed-wheel HTTP/2 tests deliver the complete file with
identity, buffered gzip and streamed gzip.

On Apple Silicon, `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` passed with
the candidate wheel on CPython 3.13.18. Rust passed 411 tests (two ignored).
The installed Python suite ran 1,290 tests (26 skipped), and the benchmark
harness suite ran 83 tests (four skipped). The CPython 3.14.7t candidate
passed 32 focused tests with the GIL disabled.

The Apple Silicon loopback benchmark compared a rebuild of RC8
(`4a0f104`) with the candidate. Both wheels used Rust 1.98.0 and
CPython 3.13.18. One worker served IPv6 loopback. Each workload ran
three alternating pairs with 500 ms warmup, two seconds of measured
traffic and a drain. All 42 measured samples qualified and returned
401,882 correct replies with zero transport, status or byte-count errors.
Preflight checks verified the protocol, complete file bytes and the
compression validators.

| Workload | Candidate/RC8 throughput (paired median and range) | Candidate/RC8 CPU per reply (paired median) |
| --- | ---: | ---: |
| HTTP/1.1 static 1 MiB, 2 connections | 0.988× (0.697–1.146) | 1.011× |
| HTTP/2 static 1 MiB, 1 connection and 1 stream | 1.039× (0.769–1.160) | 1.001× |
| HTTP/2 static 1 MiB, 2 connections and 4 streams each | 1.025× (0.962–1.067) | 0.989× |
| HTTP/2 `FileResponse` 1 MiB, 2 connections and 4 streams each | 0.951× (0.751–0.965) | 1.111× |
| Tiny file GET, gzip requested, 4 connections | 0.966× (0.847–1.037) | 1.020× |
| Gzip HEAD for 19 KiB file, 4 connections | 0.765× (0.734–0.978) | 1.290× |
| Gzip revalidation for 19 KiB file, 4 connections | 0.924× (0.495–0.985) | 1.264× |

The HEAD and revalidation paths now perform the compression check. The
HTTP/2 `FileResponse` case had higher CPU per reply and its median p99
rose from 13.8 to 16.5 ms. In the separate GIL-held handler control,
the worst native health response was 2.43–4.62 ms on RC8 and
1.91–4.14 ms on the candidate across three trials each.

## 19 November 2026: the review's remaining findings

The findings the review left after its six blockers were fixed in the same
way, group by group: uploads and forms, static files, the event loop,
response compression, the codec, tokens and scopes, the transport and TLS,
the native controls, and a batch of smaller Python faults. The
[security assessment](security-assessment.md#remediation-of-the-remaining-findings--2026-11-19)
lists each finding with its status; the [changelog](../CHANGELOG.md) says
what an application or operator will see. This section records the
performance items, what CI found on other platforms, and what is still
open.

### Open follow-ups

Fixes identified during this work that are not in this branch, or not
finished. Each was found by an independent review or the pull request's
reviewer bot and reproduced; the reproductions were run against wheels
built here and are described closely enough to rebuild.

Regressions present in RC8 and addressed by the 20 November changes:

1. **File chunks held by stalled HTTP/2 streams.** Since file bodies share
   one descriptor per file, nothing bounds how many exist, and they are
   outside `max_response_bytes_in_flight`. hyper 1.12 asks a body for its
   next frame before the stream has flow-control capacity
   (`PipeToSendStream::poll`), so each stream whose client never opens its
   window holds one 64 KiB chunk: 2,000 such streams of a 1 MiB static file
   held about 169 MiB. The prefetch counter in `src/static_files.rs`
   (`first_chunks`) does not bound it. Intended fix: on HTTP/2 a file body
   holds a place while a chunk is outstanding, from a small per-connection
   allowance and then a worker-wide pool of `max_connections`, waiting
   rather than failing when neither has room; reuse `budget::ConnectionWaits`.
2. **Bodyless responses assume compression was applied.** For a static
   file or `FileResponse` whose type and size qualify but whose compressed
   form would be no smaller (a tiny file with `min_size=0`, incompressible
   text), the `200` is sent uncompressed with a strong `ETag`, but the
   `304`/`HEAD` path decides from type, length and `Accept-Encoding` alone:
   a revalidation with the strong tag gets `200` every time and `HEAD`
   advertises gzip. Fix: decide from the actual compression outcome, or
   compress (or estimate) before choosing the validators.

Repaired since this list was first written: the `304`/`206`/`HEAD`
validators, a failed WebSocket write discarding what the client had sent,
the Redis limiter ignoring an unblock, Entra v1.0 tokens against the v2.0
key set, the process pool rebuilt for every job, and the bound on requests
waiting for their bodies (each HTTP/2 connection now has 8 places of its
own before the shared pool, and HTTP/1.1 takes none).

Started but not finished, and not kept: a second attempt at L-13, a third
at M-13, a second at WebSocket keepalive, and a per-connection bound for
item 1. The approaches and their pitfalls are described below.

Findings from the review that remain open because their fixes did not pass
independent review in time:

7. **L-13, validation before authentication.** A first fix deferred native
   refusals to Python and split validation around dependencies. Review
   found that a dependency could then run with a default in place of a value
   the client sent wrong (a second refusal in the same request was
   dropped), that the native invoker's invalid-JSON answer was not
   deferred, and that routes with only generated dependencies (`list[...]`
   query parameters, parameter models) changed their answers.
8. **M-13, streamed chunks outside the response budget.** The working
   design: wait for room before pulling a chunk without reserving it,
   charge the chunk's real size once it exists, keep the permit until the
   socket write completes. Reserving before the pull made idle
   server-sent-event streams exhaust the budget, and bounding a wait for
   budget by the per-chunk timeout truncated healthy clients' streams; both
   must be avoided. The same work moves stream pulls and background-task
   starts off the I/O threads and stops `HEAD` on a streaming route
   answering `Content-Length: 0`.
9. **M-6 remainder, WebSocket keepalive** (`websocket_ping_interval`,
   default 20 s). The Pong deadline must run from when the Ping was
   actually written, and a session must not be judged before the socket has
   been read: a first version closed clients that read slowly and clients
   that answered while the event loop was stalled. The same work answers
   `client_max_window_bits` with the offered value and moves message
   compression off the I/O thread.

Known and left as they are:

10. **M-7 remainder.** About 150 KB a connection retained by the HTTP/2
    library after 100 streams; see the security assessment.
11. **Spool slots are one shared pool**, so parked multipart uploads on
    HTTP/2 can take all `max_in_flight` of them. Present before this work.
12. **The open-file table is shared** by every static mount and
    `FileResponse` route: a client holding `max_connections` distinct files
    open makes requests for other files `503` until its streams end.
13. **The native multipart parser is lenient** in three ways an RFC-strict
    proxy may read differently: a parameter without `=` is folded into the
    next key (`name="a"; junk; filename="q"` is a text field), control
    characters other than NUL, CR and LF are accepted in `name` and
    `filename`, and a token may contain `"`.
14. **An inbound trace context is ignored** unless the peer is in
    `trusted_proxies` or `trust_inbound_context=True`; and a near miss of a
    setting name such as `BESSEMER_HOSTS` stops start-up. Both are
    deliberate; either default can be reversed.
15. The formal M0 performance gate, an external audit, the container
    image's qualification, and ThreadSanitizer on free-threaded CPython
    (informational only, since CPython is not instrumented).

### Performance items

- **P-3, access log.** Records are encoded straight into a buffer and
  written in batches of whole records. On one pipelined connection to a
  trivial route, server CPU per request with the log on fell from 26 to
  30 µs to 10 to 12 µs (about 9 µs without it), and `futex` and `write`
  calls per 40,000 requests from about 65,000 and 40,000 to 83 and 3,100.
- **P-4, compression.** Bodies and frames of 16 KiB or more are compressed
  on the blocking pool, at most one job per CPU. Native `/healthz` during
  eight compressed downloads of a 48 MB file went from a median of 50 to
  150 ms to about 1 ms.
- **P-5, static files.** Resolving, opening and the first read are one
  blocking-pool task; server CPU per small static response fell to between
  a third and a quarter.
- **P-6, wide models.** Plans with more than 16 fields find a key through
  an index: a 1 MiB body for a 256-field model went from 382 million
  instructions to 79 million with keys reversed and from 686 to 62 million
  with unknown keys.
- **P-7, `require_scope`.** It runs on the event loop and no longer counts
  as synchronous work, so an all-async application using it keeps the
  single-thread layout. The scoped route in the probe went from 124 to
  215 µs a request to 37 to 41 µs, on a busy host.
- The loop writes one wake-up for a burst of `call_soon_threadsafe` calls
  (51 for 50 bursts of 200, from 9,005) and sets its high-resolution timer
  once rather than twice per wake (275 `timerfd_settime` calls for 1,000
  round trips with a timer pending, from 2,072).

CI's instruction gate was run against every group before it was integrated;
the largest change on any gated row was within 2% either way, on a host
loaded enough that single rows moved by half a percent between runs.

### What CI found on macOS and Windows

Nothing in this work can be run on macOS or Windows here, so three faults
were found by CI and then fixed:

- An HTTP/1.1 request answered before its body was read had its connection
  closed on the unread body. That resets the connection, and Windows then
  discards a response its client had already received: the test client saw
  an aborted connection in place of the `413` for an oversize upload. The
  server now reads and discards what the client is still sending, until it
  closes, sends nothing for half a second, or five seconds pass. Locally an
  8 MiB upload against a 1 MiB limit was reset after 4 MB before, and is
  now sent in full with the `413` read.
- Two new event-loop tests assumed what epoll does with a closed
  descriptor. kqueue forgets it, so a pending socket operation is never
  woken there, as on asyncio's own loop; the tests now assert each
  poller's outcome and, on both, that the next owner's data is untouched.
- A new test compared a listening socket's inode, which Windows does not
  have, and an older one relied on the server's close arriving before the
  next request.

A reviewer bot on the pull request also found that a `FileResponse` for a
file its `yield` dependency removes during cleanup answered `500` after the
static-file rewrite; the file is opened when the handler returns it again.

## 19 November 2026: the review's six blockers fixed

The six items the review below asked for before the candidate are fixed:
M-5, M-6, M-7 and M-12, recorded in the
[security assessment](security-assessment.md#remediation--2026-11-19), and
P-1 and P-2, recorded here. Each fix was made in its own worktree with its
own tests, read as a diff, cherry-picked, and then checked on the combined
build against the probe that first reproduced the fault. The figures below
are from that combined build (`acc147a`) on the same shared four-vCPU VM as
the review, so they are comparisons within one machine and not acceptance
evidence.

### P-1: the loop polls for I/O by time

The loop body waits through `Driver::wait_paced`
(`crates/bessemer-loop/src/driver.rs`). A zero-timeout wait is still a bare
self-wake while the runtime's driver was polled within 200 µs; after that it
awaits `tokio::task::yield_now`, whose waker Tokio's current-thread scheduler
wakes only once it has polled the driver. The poller descriptor's readiness
is taken in the same iteration, so asyncio readers are dispatched within the
bound as well as server sockets. The clock starts at the first zero-timeout
wait after one that suspended, so a request served between blocking waits
never reaches a forced poll. The blocking wait, `run_once` and the two-thread
layout are untouched.

| Slice between yields | Endpoint | Before p50 | After p50 |
| --- | --- | ---: | ---: |
| 1 ms | native `/healthz` | 57 ms | 2.1 ms |
| 1 ms | Python route | 60 ms | 3.1 ms |
| 20 ms | native `/healthz` | 962 ms | 40 ms |
| 20 ms | Python route | 842 ms | 61 ms |

The loop is still one to three slices behind asyncio's loop here, by its
design: accept, the first read and the hand-off to Python each wait for a
poll, which can only happen between slices. In the fix's own run, system
calls per sequential keep-alive request were unchanged at 1.003 `epoll_wait`,
a forced poll measured about 0.45 µs, and CPython's own asyncio tests passed
against the loop (2,011 of 2,016, five skipped). Not run on macOS's kqueue or
with io_uring.

### P-2: connections leave the loop's thread when an application has sync work

The maintainer chose to change the default layout rather than document the
fault. Under `event_loop="auto"`, a worker with one Rust loop now serves
connections on that loop's thread only when the compiled application has no
synchronous work it can see at start: no `def` route handler, no
request-scoped `def`, generator or class dependency at any depth (mounted
apps and WebSocket routes included) and no `def` exception handler
(`_connection_layout` and `_sync_work` in `python/bessemer/worker.py`).
Otherwise it keeps Bessemer's loop and serves connections on the server's two
I/O threads, the path a worker with `loops` above 1 already takes for each
loop. An explicit `event_loop="bessemer"`, `io_backend="io_uring"` and a
free-threaded build with the GIL disabled keep the single-thread layout;
all-async applications, `loops` above 1 and asyncio's loop are unchanged. No
setting, flag or public name was added. Each worker writes one start-up line
naming its layout and the reason.

With one `def` handler inside a single 0.88 s C call, the worst wait for
native `/healthz` during the hold:

| Configuration | Before | After |
| --- | ---: | ---: |
| default settings | 420–705 ms | 2.4–2.6 ms |
| `event_loop="bessemer"` | as default | 489–648 ms, as intended |
| `event_loop="asyncio"` | 2.4–5.0 ms | 3.1–3.4 ms |

The cost falls on applications that have sync work. With the worker pinned
to one core and the clients on the other three, for an application with one
async and one `def` route, two rounds each, as CPU per request and requests
a second:

| Route | Load | Before | After |
| --- | --- | ---: | ---: |
| async | one connection, sequential | 26.0–27.0 µs, 18.5–19.4k | 32.0–32.5 µs, 17.5k |
| async | one connection, pipelined | 8.2 µs, 119k | 12.1 µs, 81k |
| async | 64 connections | 10.8–11.2 µs, 88–90k | 14.1–14.3 µs, 69–70k |
| sync | one connection, sequential | 36.0–39.5 µs, 15.6–16.3k | 48.0–50.0 µs, 13.7–14.0k |
| sync | one connection, pipelined | 31.3–31.6 µs, 31k | 34.6–35.9 µs, 27–29k |
| sync | 64 connections | 14.4–14.6 µs, 67–68k | 14.3–14.7 µs, 68–69k |

So on one core an async route of such an application costs 20 to 48% more
CPU and a sync route nothing to 39% more, most at one connection. The fix's
own measurements, unpinned on four cores, had the same worker serve more
requests a second at 32 and 64 connections than before, on more CPU, and far
fewer on one pipelined connection, as asyncio's layout does. **The sections
of 17 and 18 November that measure `def` handlers under default settings
describe the single-thread layout, which such an application now gets only
by naming `event_loop="bessemer"`.**

Still waiting on the GIL, on the single-thread layout only: work the worker
cannot see when it starts, which is `asyncio.to_thread`, `run_in_threadpool`
and executors, sync background tasks and sync iterators given to
`StreamingResponse`, a mounted ASGI application that runs sync code in
threads, and threads of the application's own or of a C extension. The
application API names `event_loop="asyncio"` for an all-async application
that does such work.

### Instructions per request

CI's gate, run here between the unmodified `91dd18f` wheel and the combined
build (callgrind, one connection, 2,000 requests, fails above +2%):

| Loop | Route | Base | Head | Change |
| --- | --- | ---: | ---: | ---: |
| asyncio | `/json` | 45,714 | 45,817 | +0.23% |
| asyncio | `/items/7?q=abc` | 48,933 | 48,902 | −0.06% |
| asyncio | `/echo` | 176,345 | 176,238 | −0.06% |
| bessemer | `/json` | 30,045 | 30,113 | +0.23% |
| bessemer | `/items/7?q=abc` | 33,060 | 33,155 | +0.29% |
| bessemer | `/echo` | 160,552 | 160,266 | −0.18% |

The gated application has only async routes and the gate names its loop, so
it does not see P-2's change of layout. In the fix's own measurements an
all-async application was unchanged: 8.0–8.2 µs a request on one pipelined
connection before and after, and three system calls a request.

### Validation

On the combined build: formatting, Clippy with warnings denied, 369 Rust
tests (two ignored; six new), Ruff, the 83 harness tests and the shell
checks. The installed Python suite's 1,231 tests (26 new) passed on CPython
3.13.18 and 3.14.6 with 30 skips each and on free-threaded 3.14.6t with the
GIL disabled and 48 skips. The fix for P-2 also ran the whole suite with
every default single-loop worker forced onto I/O threads: four tests failed,
each one asserting the layout that the hook overrode. GitHub's check workflow
passed on the branch with the first five fixes (`a9a58cd`). Nothing ran on
macOS or Windows here, and no container was built.

### Still open

- M-8 to M-10, and with them the cost of answering 100 streams a connection
  to HTTP/2 clients that do not read, which is what remains of M-7's
  measurement (211 MiB before, 76 to 86 MiB after).
- M-6's remainder: a peer that fills the 16 KiB buffer and the kernel's
  before it leaves, or vanishes without FIN or RST, is noticed only when the
  handler next sends. It needs a server ping or an idle timeout.
- M-11, M-13, the Low findings and P-3 to P-8.
- Items 3 to 6 of the review's list below: the stale fuzz harness, the six
  performance commits missing from the changelog, a free-threaded sanitizer
  job, and the loop README and qualified-interpreter list.
- The formal M0 gate, as before.

## 19 November 2026: pre-release security and performance review

A whole-tree review of `main` `91dd18f` before the next candidate: 1.0.0rc7
plus the nine commits since its tag, which change response encoding, typed
body parsing, sync dispatch and admission accounting in eleven files (1,901
lines added). Nothing in the runtime was changed by the review. The security
findings, what was found sound and the validation are in the
[security assessment](security-assessment.md#assessment-at-91dd18f--2026-11-19);
this section records the performance findings and what the candidate needs.

**Result.** The tree is not ready to be the final candidate as it stands.
No High security finding was made, capacity accounting held on every path
tried, and the suites pass on CPython 3.13, 3.14 and free-threaded 3.14t. But
three denials of service work against default settings (M-5, M-6 and M-7 in
the assessment), one control fails open silently (M-12), and the default
event loop has two latency faults that the asyncio loop does not (P-1 and P-2
below). Those six should be fixed, or for P-2 at least documented, in one
more candidate.

### Performance findings

Measured on a shared four-vCPU Linux VM with CPython 3.13.18, the installed
wheel, one worker and a client on the same host. They are ratios between
configurations of the same build, not capacity figures, and none of them is
acceptance evidence. "Re-run" means the review reproduced the first
measurement a second time with a separate probe.

- **P-1. The default loop polls for I/O about every 61st iteration while its
  ready queue is non-empty.** With an embedded runtime a zero-timeout wait is
  a bare self-wake (`crates/bessemer-loop/src/driver.rs:153-165`), so the
  reactor that watches both the loop's descriptors and the server's own
  sockets is polled at Tokio's `event_interval`. One handler doing work in
  slices separated by `await asyncio.sleep(0)` delays every other request,
  native health included. Re-run:

  | Slice between yields | Endpoint | `event_loop=bessemer` p50 | `event_loop=asyncio` p50 |
  | --- | --- | ---: | ---: |
  | 1 ms | native `/healthz` | 57 ms | 0.36 ms |
  | 1 ms | Python route | 60 ms | 1.7 ms |
  | 20 ms | native `/healthz` | 962 ms | 0.26 ms |
  | 20 ms | Python route | 842 ms | 0.23 ms |

  Idle `/healthz` was 0.14 ms. The delay is about 61 slices, so slices of
  33 ms would outlast a two-second liveness probe. Bound the gap by time:
  poll without
  blocking on the zero-timeout path, or force a driver poll once about
  100 µs have passed since the last one.
- **P-2. On the default single-thread layout the I/O thread waits for the
  GIL.** The loop body attaches to the interpreter on every wake
  (`crates/bessemer-loop/src/core.rs:572`) on the runtime that also serves
  every connection (`src/lib.rs:2214-2217`). While a pool thread holds the
  GIL nothing is accepted, read or written. Re-run with one sync handler
  inside a single 0.87 s C call: native `/healthz` waited up to 420–705 ms
  on the default loop and 2.4–5.0 ms on asyncio's.
  [Production controls](production-controls.md#adaptive-request-admission)
  says native health "remains independent of Python loop congestion", which
  holds only for the two-thread layout. Keep accept, native routes and the
  deadline sweeper off the thread that takes the GIL, or select the
  two-thread layout when an app has sync handlers; until then correct the
  statement and name `event_loop="asyncio"` as the remedy.
- **P-3. `access_log=True` quadruples server CPU per request.** Each record
  builds a JSON value, sends it through a channel and is written with its own
  `write` (`src/telemetry.rs:197-243`). Re-run on one pipelined connection to
  a trivial route: 8.6 µs to 34.0 µs of server CPU a request, and 114,000 to
  32,000 requests a second. The production example enables it. Format the
  line directly, wake the writer only when the queue goes from empty, and
  write queued records in batches.
- **P-4. Compressed files are never offloaded.** Bodies are compressed on
  the blocking pool only above 64 KiB (`src/compression.rs:478`, `>`), and
  file chunks are exactly 64 KiB (`src/static_files.rs:28`). With
  `compression=True`, eight downloads of a 48 MB text file took `/healthz`
  from 0.08 ms to a median of 81 ms with gzip and 125 ms with Brotli.
  WebSocket deflate and inflate are inline too. Opt-in; threshold confirmed
  by reading, timings not re-run.
- **P-5. A native static file costs more than a Python route.** Resolving,
  probing siblings, opening and reading make five to seven separate
  blocking-pool round trips (`src/static_files.rs:193-250`): 190 µs of server
  CPU and 13 context switches for a seven-byte file against 27 µs and one
  for a Python handler, and 96–122 µs for a handler returning
  `FileResponse`. Do them in one blocking task. Not re-run.
- **P-6. The typed body parser scans every field for each key that is out
  of order or unknown** (`crates/bessemer-codec/src/model.rs:980`). Re-run
  with a 1 MiB body: a 64-field model took 6.4 ms in order, 11.7 ms reversed
  and 14.7 ms with unknown keys; a 256-field model 5.5, 26.9 and 46.3 ms,
  where Pydantic took 5.0 ms. The client chooses the order. Use a key index
  above about 16 fields.
- **P-7. `require_scope` is a sync dependency**, so every scope-checked
  route takes a pool hop (`python/bessemer/auth.py:422`): 139–144 µs a
  request against 73–90 µs for the same check written `async def`. Not
  re-run.
- **P-8. Smaller costs.** The embedded loop makes three `epoll_wait` calls
  for each blocking wake and two `timerfd_settime` when a timer is due within
  10 ms. `sock_sendall` copies any payload that is not exact `bytes` (a
  256 MiB `bytearray`: 343 ms and 259 MiB against 130 ms and 2 MiB on
  asyncio). In the two-thread layout the I/O threads take the GIL to deliver
  background-task responses and stream chunks (`src/deferred.rs:25`,
  `src/streaming.rs:156`). Streamed frames are coalesced without a cap on the
  asyncio loop (`src/http1.rs:1816-1838`). Configuring CORS turns off the
  HTTP/1 JSON fast path for every response (`src/controls.rs:1325`).

Found in order: an HTTP/1 request costs one `recvfrom` and one `sendto`
under load with no per-request `epoll_wait`, completion batching coalesces
about 2.7 requests a wake on the two-thread layout, adaptive admission
samples the CPU clocks on almost no request, and nothing in routing,
parameters or in-flight tracking is linear in the request count.

The formal M0 gate is unchanged and open. The latest report, the 256-model
responses of 18 November, was measured on one shared host under a one-minute
load average of 17.7 to 25.3. Its typed-echo and small-JSON controls cross
parity, with small JSON at 0.961× main and 1.041× CPU per reply.

### Before the candidate

1. Fix M-5, M-6, M-7 and M-12, and P-1. Bound M-8 to M-10 with M-7, since
   all four are the same 100-streams-a-connection multiplier.
2. Fix or document P-2, and reduce P-3 before recommending `access_log` in
   the production example.
3. Repair `tests/security/fuzz_transport.py` (its cookie property asserts the
   old `400` contract and its `--wheel` check rejects `py.typed`) and record
   a run against the candidate wheel; the last recorded run is 4 November.
4. Add the six performance commits since the tag to the changelog: the
   `[Unreleased]` section lists two fixes only.
5. Add a free-threaded job to the sanitizer workflow. It builds CPython 3.13
   only, so the `Py_GIL_DISABLED` encoder paths are never compiled under
   AddressSanitizer or ThreadSanitizer.
6. Correct `crates/bessemer-loop/README.md`, which still says the standard
   loop is the default and that the loop is not built on free-threaded
   CPython, and settle whether CPython 3.14 is in the qualified list: the
   README and [releasing](releasing.md) include it, the
   [release scope](#10-release-scope) below does not.

### Validation

Wheels built here from `91dd18f` for CPython 3.13.18, 3.14.6 and
free-threaded 3.14.6t on Linux x86_64. The installed suite's 1,205 Python
tests passed on 3.14 (30 skips) and on 3.14t with the GIL disabled (49
skips). On 3.13 one test errored for want of Starlette, which this
environment had not installed; its 57-test module passed once it was, and
the full 3.13 suite was not repeated. Formatting, Clippy with warnings
denied, 363 Rust tests (two ignored), Ruff, the 83 harness tests and the
shell checks passed. `cargo-audit` and `pip-audit` reported nothing, the
HTTP/1 fuzzer ran about 200 million iterations clean, and six Hypothesis
properties passed at 2,000 examples each. The two GC tests recorded on
18 November as failing on ARM64 Linux with CPython 3.14.3 pass here on
x86_64 with 3.14.6.
No container was built or scanned, nothing ran on macOS or Windows, and no
dedicated-host performance run was made.

## 18 November 2026 — Standard Python 3.14 model response encoding

The standard-GIL encoder walks compatible ordered model dictionaries once,
matching the expected key identities as it writes scalar and list values.
An order mismatch rewinds the output and resumes through the general
response-model path. Native-owned JSON stays compact up to the configured
response limit. HTTP/1 writes replies larger than 8 KiB as headers and body
without copying the body into the connection buffer. The retained-byte
permit covers the write and the general-response conversion.

The [audited report](../benchmarks/results/2026-11-18/models256-314/report.md)
compares main `e745a7b` with the candidate and FastAPI 0.162.2 on standard
CPython 3.14.7. All 84 IPv6 loopback runs qualified, with 6,654,122 successful
replies and zero request errors. The initial IPv4 baseline had local socket
setup errors and remains in the record with its comparison withheld.

At 64 clients the 256-model candidate reached 18,110 req/s, a paired median
1.120× main (0.931–1.272×) and 7.463× FastAPI. CPU per reply was 0.901×
main and p99 latency was 0.860×. Five of six paired throughput runs improved.
At 16 clients the candidate was 1.109× main and 7.556× FastAPI. The direct
encoder used 0.892× main's CPU (0.826–0.909×) with all six pairs improving.
The fresh throughput baseline and both HTTP controls crossed parity with
their references. Small JSON had a 0.961× candidate/main throughput median.

The installed macOS 3.14.7 run passed 352 Rust tests with two ignored.
Its full Python suite hit local socket setup errors and related client-loss
assertions. All 69 installed 3.14t focused cases passed with the GIL
disabled. ARM64 Linux passed 363 Rust tests with two ignored, and the
3.14.3 wheel's 1,205 Python cases had 15 skips and four failing GC
subtests. Those same assertions reproduced on unchanged main in the same
Linux environment. The benchmark harness and shell checks passed on macOS.

## 18 November 2026 — Typed echo on standard Python 3.14

Typed JSON decoding writes matching ordered fields into consecutive empty
slots, then resumes general parsing at the first mismatch without rebuilding
the accepted prefix. Standard-GIL model encoding uses the known dictionary
size to avoid a terminal cursor call. Native body-only routes skip an unused
argument allocation, and a complete single-frame body skips a piece allocation
and another poll after its size and byte permit have been checked.

The [audited report](../benchmarks/results/2026-11-18/typed-echo-314/report.md)
retains all 108 HTTP samples on standard CPython 3.14.7, with 20,224,545
successful replies and zero request errors. The fresh baseline measured
current main `7225e6d` at 0.955× prior main for 64-client echo, with a range
from 0.843× to 1.049×. Profiles and direct probes leave the historical
throughput difference unattributed.

At 16 clients the candidate's paired throughput was 1.091× main and 5.719×
FastAPI 0.162.2, with 0.924× server CPU per reply against main. At 64 clients
it measured 1.003× main and 6.259× FastAPI in the matrix. The separate
64-client recheck measured 1.080× main (0.861–1.132×). Echo ranges crossed
parity. The 256-model control measured 0.933× main in the matrix and 0.970×
in the recheck. Its recheck CPU per reply was higher in all six pairs.
The direct encoder probe crossed parity, leaving the model control's CPU
cost and high-concurrency throughput qualification open.

Rust passed 351 workspace tests with two ignored. The full installed 3.14
Python run had seven local socket setup errors, and all affected methods
passed on isolated reruns. The 83 harness cases (three skips) and six shell
syntax checks passed afterward. The installed 3.14t wheel passed 69 focused
cases with the GIL disabled.

## 18 November 2026 — Typed echo and free-threaded model responses

The JSON scanner accumulates short numbers as it visits their digits. Native
argument binding moves the parsed body into the call arguments and gives it to
the Python fallback when a later scalar binding requires that path.

Free-threaded model encoding writes bounded runs of exact scalars under the
container's critical section. Nested values retain strong references and are
encoded after unlocking. Short scalar lists use their own critical section.
Speculative output is rolled back when the ordered shape or scalar shortcut
fails. The borrowed ASCII path requires CPython 3.14 or later.

The [matched benchmark report](../benchmarks/results/2026-11-18/typed-echo-ft-response/report.md)
compares main `ea96c87`, the candidate and FastAPI 0.162.2. All 144 runs
qualified with 24,636,070 successful replies and zero request errors.
GIL-disabled 3.14t served the 256-model response 1.261× as fast as main and
used 0.806× CPU per reply at the paired medians. All six pairs improved, and
the candidate served 8.307× FastAPI throughput. Its paired throughput relative
to standard Python 3.14 rose from 0.759× on main to 0.968×. The direct
free-threaded encoder used around 25% less CPU on this workload.

Typed echo paired throughput improved 5.3% on 3.13 and 6.8% on GIL-disabled
3.14t. All four echo ranges crossed parity, including the standard 3.14 and
GIL-enabled 3.14t medians below main. The direct parser also crossed parity in
each configuration. The local results leave repeatable typed-echo throughput
and production scaling qualification open.

Rust passed 351 workspace tests with two ignored. All five focused installed
wheel configurations passed, and nine GIL-disabled stress cases passed. The
full installed Python check had 14 local socket setup errors across nine
methods. All nine passed on rerun, followed by the 83 harness cases (three
skips) and six shell syntax checks. The first overlapping 3.13 focused run
also hit client socket loss and passed unchanged in a serial rerun.

## 18 November 2026: sync CPU and typed echo

The native sync pool signals only when a worker is waiting. The invoker reuses
interned names for sync dispatch methods. The typed model parser matches an
expected plain field name and colon together, with the general parser covering
escaped keys, reordered fields and whitespace before the colon.

[The audited benchmarks](../benchmarks/results/2026-11-18/cpu-typed-echo/report.md)
compare current main `bbc07ca` with prior main `f0ec5d3`, then the candidate
with current main and FastAPI 0.162.2. The corrected baseline, candidate matrix
and standard-Python echo recheck qualified all 240 samples, with 30,830,653
successful replies and zero request errors. An earlier 72-sample run is
retained as ineligible because the recorder lost its warmup counters.

The candidate's 64-client sync CPU paired throughput median was 1.029× main,
with 0.988× CPU per reply. Both ranges crossed parity. Typed echo medians
varied across runs: standard 3.13 and 3.14 measured 0.960× and 0.957× in the
matrix, then 1.037× and 1.010× in the separate recheck. Free-threaded 3.14
measured 0.989× in the matrix. These shared-host measurements leave the
remaining CPU and typed-body throughput qualification open.

Four installed wheels were checked, including 3.12 with minimum Pydantic
and 3.14t with the GIL on and off. Rust passed 350 cases with two ignored.
The full Python check ran 1,205 cases with 25 skips and eight local socket
setup errors. The eight unchanged cases passed in isolation, followed by
83 benchmark harness cases with three skips and six shell syntax checks.
The first 3.12 focused run also hit socket setup errors. All five focused
configurations passed their 254-case runs after the retry, with two skips per
standard configuration and 21 per free-threaded GIL mode.

## 18 November 2026: synchronous dispatch, URL and model encoding

Synchronous native calls without bindings now use the existing `PoolInvoke`
fixed-argument calling pattern, avoiding an unused vector, reference clones
and a bound `Context.run` method. Native `Request.url` and `base_url` read only
Host while headers remain lazy. Assigned headers, falsey mappings, `None`,
subclasses, descriptors and custom attribute hooks retain their lookup behavior.
Typed exact-float fields skip repeated generic type dispatch and retain depth,
finite-value, byte-budget and cached-format checks, including signed zero and
integer-to-float coercion. The public API, dependencies and admission policy
are unchanged.

**Installed validation:** four release wheels match runtime manifest `a5a72b6f`
and the six-file source/test diff `c1d49772`. Rust passed 350 tests (two ignored).
Two full check invocations each ran 1,205 Python cases (25 skips), with five
and seven client `OSError(49)` setup errors. These failures remain recorded;
no uninterrupted `scripts/check.sh` pass is claimed. The seven unchanged cases
all passed as an isolated retry group, followed by 83 harness cases (three
skips) and six shell syntax checks. The same 512-connection setup errors also
occurred on unchanged main in a reversed-order control, before a local port
was assigned. Their underlying cause remains unknown. Source, test and native
bytes matched throughout. Five focused configurations each ran 209 cases:
207 passed/two skipped on Python 3.12/minimum Pydantic, 3.13 and 3.14;
188 passed/21 skipped on the 3.14t build with GIL on/off.

**Measurements:** [the audited report](../benchmarks/results/2026-11-18/four-workload-performance/report.md)
records 395 fresh samples against exact main `f0ec5d3` and FastAPI 0.162.2.
393 qualified, with 40,317,608 successful measured replies and zero Bessemer
request errors. Sixteen FastAPI timeouts occurred in two 64-client typed-upload
runs; that comparison is withheld. Status, body-length and recorded warmup
status/transport checks had zero failures; all 871 tracked identities exited.
The four original configurations' paired candidate/main throughput medians
were 0.965x CPU-sync 3.13/c64, 1.128x Request/FT-GIL-on, 0.947x typed20/3.14,
and 1.008x models256/3.14. Six configurations were lower in every primary
round, including typed20 on 3.13, 3.14 and GIL-disabled 3.14t.

A separate six-round, 72-sample comparison qualified every sample with
11,520,379 successful replies and zero errors. Request throughput was 6.5%
higher and CPU/success 6.8% lower in paired medians, with every pair improving;
models256 paired-median CPU/success was 3.2% lower; all six pairs improved.
CPU-sync and typed20 ranges crossed parity. Native-count windows confirmed
the typed parser/encoder paths;
a 500-request census changed full-header conversions from 500 to zero, with
500 native Host reads. Those counts do not measure speed or allocations.

A further 36-sample constructor/buffer experiment qualified all samples with
6,538,537 successful replies and zero errors, but showed no reliable gain and
is excluded from the published implementation. In that same study the
unchanged first candidate's typed20/main median was 1.042x (0.895–1.193), so
the earlier typed20 loss did not consistently reproduce across studies.
Private-codec CPU diagnostics and disassembly did not establish its cause.
All experimental source, wheels, failures and results are retained separately.

These changes remove confirmed avoidable work; the shared-host results do
not establish four resolved throughput regressions, a broad 10x advantage or
production-cost savings. CPU/typed-body qualification, free-threaded snapshot
costs, large uploads and Mac worker scaling remain open. The formal M0 gate
and Tier 2 classification remain unchanged. Raw caches are
`four-workload-performance-2026-11-18` and
`four-workload-followup-2026-11-18`.

## 18 November 2026: JSON and bytes regression investigation

The queue-boundary correction added a second wall-clock read before a native
handoff: one for expiry and another for the actual queue edge. Handoffs now use
the queue timestamp for both purposes. Expired work is rejected before process
CPU sampling; its owned rejection returns request/input capacity after the
batch lock is released. Closed queues skip the queue clocks and retain timeout
precedence on the exceptional caller path. The absolute deadline, cancellation
ownership, admission bounds and public API are unchanged.

The earlier JSON/bytes losses were not consistently reproduced before this
optimisation. A six-round, 48-sample comparison of the unchanged old fix with
main, using default admission and a separate fixed-cap control, qualified every
sample: 15,666,994 successful replies, zero errors and all 96 tracked process
identities gone. Default old-fix/main paired throughput was 1.007x for JSON
and 1.052x for bytes; both ranges crossed parity. Four native stack captures
showed mostly socket operations. Four separate count-only windows recorded
1,385,481 bridge submissions, including runtime/validation probes, with zero
queue/batch CPU-clock getter attempts. These diagnostics do not establish the
cause of the earlier throughput differences or measure a speedup.

**Installed validation:** four release wheels match runtime manifest `f2198d56`.
The full native check passed 346 Rust tests (two ignored), 1,201 Python cases
(25 skipped) and 83 harness cases (three skipped). All 16 new Rust regressions
passed, including queue expiry boundaries, returned capacity ownership and
closed/expired error precedence. Each of five focused gates ran 184 cases
without failures on Python 3.12/minimum Pydantic, 3.13, 3.14 and 3.14t with
GIL on/off; expected skips were two on standard builds and 21 on free-threaded
builds. Native/Python bytes and GIL state matched before/after.

**Measurements:** [the audited report](../benchmarks/results/2026-11-18/json-bytes-performance/report.md)
separates the 48 initial controls, 72 follow-up controls, 24 paused scheduling
controls and 395 natural samples. All 72 follow-up samples qualified with
22,637,378 successful replies, zero errors and 144 tracked identities gone.
Default candidate/main paired medians were +3.7% JSON and +2.8% bytes, with
ranges crossing parity. The paused controls returned 5,784/5,976 candidate/main
HTTP 200 replies without errors; all 48 tracked identities exited.

The natural matrix qualified 392 of 395 samples and recorded 42,046,247
successful replies. Bessemer had zero measured errors. FastAPI had 13 timeouts
across its three 64-client upload runs; affected throughput/CPU comparisons
are withheld. Measured body lengths and recorded warmup status/transport
counters had zero failures. All 871 tracked process identities exited.
Standard 3.13 JSON/256 KiB bytes medians were 130,900/29,639 req/s;
candidate/main paired throughput was 1.018x (0.942–1.032) / 1.004x
(0.949–1.088). Neither establishes a consistent gain over main. Against
FastAPI the paired ratios were 6.107x/2.298x. Four other configurations were
below main in every round and remain explicit in the report.

This removes a redundant operation while preserving the accounting correction;
the shared-host measurements do not attribute the observed recovery to that
operation. The formal M0 and production-cost gates remain open. Raw evidence
is retained in `json-bytes-performance-2026-11-17`, the study started on
17 November and completed on 18 November. The reviewed four-file source/test
diff is `c4875ba1`.

## 17 November 2026: queue-boundary CPU accounting

Adaptive admission previously charged loop CPU from before a request queued to
that request's wait. Queue timestamps and mark selection now occur under the
batch-insertion lock. While tracking, insertion captures process CPU after that
queue edge. Release/acquire mark publication and process-before-thread endpoint
reads support conservative bounds without a remote loop-clock reading.
Untracked and fixed-cap queues do not read CPU clocks during insertion.

Late observations can be attributed to other threads, counted toward congestion,
or neutral where queue-time CPU placement remains uncertain. Neutrality requires
the loop-CPU lower bound to stay at or below the existing target, while its
upper bound exceeds it. Post-queue other-thread CPU's lower bound must reach
the target, twice the loop-CPU upper bound and a quarter of the full recorded
handler interval. Existing per-sample and whole-run blocked-handler guards
remain. Missing or invalid marks/clocks retain the counting fallback.

A neutral sample resets an unproven streak, but retains established congestion
and holds it through the current batch. Expiry rechecks the hold under the state
lock. An actually busy interval can be observationally ambiguous and therefore
deferred; this is an explicit uncertainty policy rather than exact attribution.
The five-millisecond target cap, request deadlines, cancellation ownership and
public API are unchanged. The earlier intermittent Intel CI failure's cause
remains unproved.

**Installed validation:** four Rust 1.92 release wheels were built and installed.
`BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` passed 344 Rust tests (two ignored),
1,201 Python cases (25 skipped) and 83 harness cases (three skipped). Fourteen
new Rust regressions cover the pre-queue edge, genuine loop work/blocking,
invalid evidence, congestion retention and queue-lock ordering. Each of five
focused gates ran 184 cases with no failures: Python 3.12/minimum Pydantic,
3.13, 3.14 and 3.14t
with GIL on/off (two skips on standard builds, 21 on free-threaded builds).
Installed Python/native bytes and source manifests matched before/after.

**Measurements:** [the audited report](../benchmarks/results/2026-11-17/cpu-accounting-edge/report.md)
records 395 fresh samples against exact main `a4d5b79` and FastAPI 0.162.2;
393 qualified, with 31,154,378 successful replies. Bessemer had zero measured
errors. FastAPI had 20 timeouts in two 64-client typed-upload samples; the
affected comparisons are withheld. All warmups passed, and all 871 tracked
process identities exited. Separate balanced scheduling controls passed all
24 runs: candidate/main returned 6,126/6,159 HTTP 200 responses, zero errors,
and all 48 tracked process identities exited.

All 43 candidate/main comparisons qualified, with per-workload paired median
throughput ratios spanning 0.857–1.152x. Results were mixed: GIL-disabled CPU
workers measured +14.3%, while standard 3.13 JSON and 256 KiB bytes responses
measured -5.4%/-14.3% with +9.8%/+14.3% CPU per successful reply. Five cases
were below main in every round; the report retains their full ranges. Standard
3.13 JSON/model responses measured 5.777x/6.902x FastAPI paired throughput.
The shared, unpinned host does not establish causes, production cost or the
formal M0 performance gate. Candidate runtime manifest: `e777af7e`; reviewed
source/test diff: `2436ba3b`. Raw evidence remains in local cache
`cpu-accounting-edge-2026-11-17`.

## 17 November 2026: generic dispatch and free-threaded investigation

Generic sync pool calls now borrow fields from their owned, immutable work
tuple, use vectorcall for the usual keyword-only bindings, and invoke the exact
native Invocation's start/end gates directly. Custom invocation objects retain
their dynamic method calls. Positional generator cleanup and work without an
invocation retain their existing paths. Request cancellation and cleanup still
hold request capacity until settlement.

The Python worker avoids an additional result-wrapper coroutine for ordinary
sync results, and calls a flattened async handler directly, as it already did
for async dependencies. It still inspects every sync result once, preserves
custom and virtual awaitables, and closes an unstarted coroutine on cancellation.
The common generic dependency request allocates two fewer wrapper coroutines;
a generic sync Request handler allocates one fewer. Separate 500-request loop
censuses confirmed the corresponding call-entry reductions in standard 3.13
and GIL-disabled 3.14t; resume entries are not object-allocation counts.

**Installed validation.** Fresh wheels passed the full
`BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` on CPython 3.13: 330 Rust tests
passed/two ignored, 1,201 Python executions/25 skipped, and 83 benchmark-harness
executions/three skipped. Each of five focused modes ran 184 tests successfully:
Python 3.12 with Pydantic 2.10.6, standard 3.13/3.14, and 3.14t with the GIL
enabled/disabled. The free-threaded modes skip 21 GC-allowance tests because that
allowance is disabled on those builds. All five new awaitable/cancellation unit
cases also pass against unchanged main. Native, Python and source fingerprints
remained unchanged through validation and measurement.

**Measurements.** The separate native-dispatch experiment retained all 36 c16
samples and 3,779,139 successful replies. Paired generic Depends throughput was
1.089x main on 3.13 (range 1.040–1.107) and 1.097x on GIL-disabled 3.14t
(1.057–1.176). Server CPU per successful reply was 0.926x and 0.874x main,
respectively. Request throughput was mixed; the untouched model control stayed
near parity. These samples are separate from the final combined candidate's
c64 generic comparisons.

The combined rerun retained 395 natural-load samples across standard 3.13/3.14
and free-threaded 3.14 with both GIL settings, comparing the source candidate
with main `523932a` and FastAPI 0.162.2. It recorded 32,464,979 successful replies;
393 samples qualified. Every candidate/main sample qualified. For generic
Depends, paired candidate/main throughput gains were 5.3%, 4.4%, 5.7% and 16.6%
on 3.13, standard 3.14, GIL-enabled 3.14t and GIL-disabled 3.14t, respectively.
Server CPU per success fell 8.1%, 9.1%, 11.0% and 18.0%. The GIL-disabled
candidate served a median 40,252 requests/s versus main's 34,839; its paired
throughput ratio ranged from 1.155x to 1.223x. GIL-disabled Request throughput
improved by a paired 7.9%, with 9.5% less CPU per successful reply.

Fourteen FastAPI c64 large-upload timeouts in two samples withhold that entire
FastAPI configuration's comparison. The separate 24 paused-process controls returned
6,446 candidate successes with no 503s, versus 6,116 main successes and 49 503s;
they do not establish capacity or a causal admission improvement. All tracked
processes exited without fallback cleanup.

**Remaining work.** Pool-drain controls measured less than 0.5 microseconds per
job and did not justify changing queue locking or Python detach/attach policy.
Native model-response profiles identified mutable-container snapshots and
shared reference accounting as remaining free-threaded costs. The codec and
pool are unchanged. GIL-disabled 3.14t still reached only 0.809x standard 3.14
Request throughput, 0.880x generic Depends throughput and 0.801x model-response
throughput. Its four-thread Python CPU workload reached 2.844x standard 3.14
throughput (range 2.566–2.900), while consuming 1.435x CPU per successful reply.
Concurrency and CPU efficiency therefore remain separate measurements.
Broader results were mixed: all three paired throughput ratios were below
parity for 3.13 inline CPU (median 0.971x), GIL-enabled 3.14t inline CPU (0.983x)
and sync CPU (0.980x),
3.13 byte responses (0.962x), and GIL-disabled JSON (0.987x). These observations
are retained alongside the targeted generic gains.
The final diagnostic work-thread CPU windows were mixed,
including a slower GIL-disabled Request window, and are reported separately
from repeated throughput measurements. The host remains shared and unpinned;
the observed one-minute load average ranged from 11.9 to 24.3. The formal M0
gate and production cost/scaling acceptance remain open.

The full tables, repeat ranges, CPU per successful reply, host-load ranges and
qualification receipts are in the
[generic/free-threaded report](../benchmarks/results/2026-11-17/generic-ft-performance/report.md).
Complete raw databases, wheel provenance and profiling receipts are retained
in `~/Library/Caches/bessemer-bench/generic-ft-performance-2026-11-17/`.

## 17 November 2026: queued generic calls and benchmark qualification

A sync call whose request has already been answered now uses the same native
start gate on both invocation paths. The gate checks whether the reply receiver
has gone before it marks sync work running; it takes the pending and control
locks separately. This extends RC7's check to handlers using dependencies,
Request injection or HTTP middleware. Cancellation cleanup and admission still
belong to the request until its queued work settles.

The deterministic held-loop regressions exercise deadlines and client disconnects
on lean and generic routes, and check that admission is held through cleanup.
Against the published RC7 CPython 3.13 wheel eight generic assertions fail
and the two lean controls pass. All ten route/cancellation combinations pass
on the candidate in each of five interpreter/GIL modes.

The CI throughput harness now drains in-flight requests after its load deadline,
retains warmup and measured status/error distributions, reports successful
throughput separately, and carries explicit qualification reasons. The shared
summary withholds comparisons when either side is errored, client-limited,
unmeasured or missing. CPU reads that fail remain unavailable. These changes
qualify the informational throughput output; the separate instruction-count
and M0 gates retain their existing scope.

**Validation on the installed candidate wheels.** The full CPython 3.13
`BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` passed: 330 Rust tests, two
ignored; 1,195 Python test executions, 25 skipped; and 83 harness test
executions, three skipped. Each of CPython 3.12/Pydantic 2.10.6, 3.13, 3.14,
and 3.14t with its GIL on/off passed 178 focused executions with expected GC
skips. Runtime/native bytes stayed unchanged and every cancellation regression
ran in every mode. All 32 latest CI checks (42 raw push/PR runs) passed on
implementation commit `ab9f47a`.

**Fresh measurements.** The broad 260-sample candidate/RC7/FastAPI matrix
and a separately frozen 54-sample generic sync follow-up completed, with
independent SQL audits of all 314 databases. They recorded 17,761,710 successful
HTTP 200 replies. Every candidate and RC7 natural-load sample qualified.
FastAPI had 16 timeouts across all three 1,000-item upload c64 rounds, so
that comparison is withheld. No measured non-200, wrong-length, warmup,
runtime, lifecycle or client-bound failure was recorded in either local study.
On CPython 3.13 candidate JSON/typed-echo/256-model rates were 120,031/65,331/
33,297 req/s, with paired 6.257/5.346/7.312 times FastAPI 0.162.2. Results
versus RC7 are mixed: generic dependencies on 3.13 were paired 0.939 times
RC7; the free-threaded GIL-off Request path was 1.180 times RC7. Disabling
the GIL did not improve the short generic workloads over standard 3.14.

Both Bessemer variants use fresh source builds, Rust 1.92 and release
`strip=none`, exact matched dependencies and checked native/package identities.
CPU work spans standard 3.13/3.14 and 3.14t GIL-on/off; the broad HTTP matrix
uses 3.13 and the separate generic follow-up adds the three 3.14 modes.
One worker and a local two-thread client run on a shared, unpinned M5 Max.
These results do not establish production scaling or the formal M0 gate.

Twenty-four separate paused-worker diagnostics also passed validation:
candidate 6,792 correct replies and zero overload responses; RC7 6,635 correct
replies and five overload responses. They are excluded from capacity claims.
The CI reporting fix was exercised by all six Performance jobs: 72 fresh
rows had zero measured/warmup errors, 40 qualified and 32 were client-bound.
The committed formatter recomputes 20 qualified pairs and withholds 16.

The [report, per-sample data and audit receipts](../benchmarks/results/2026-11-17/rc7-fixes/report.md)
retain all outcomes and comparison ranges. The complete local execution
harness and raw databases remain outside Git at
`~/Library/Caches/bessemer-bench/rc7-fixes-2026-11-17/` and the separate
`rc7-generic-ft-2026-11-17/` directory; the committed subset is not a standalone
reproduction harness. Public API names, settings and the release version are
unchanged.

## 15 November 2026: the 1.0.0rc7 candidate

1.0.0rc7 is 1.0.0rc6 with its adaptive admission corrected and two older
faults fixed. The admission work is the merge of 14 November (`a65a7f8`), the
review of it (`2206945`), and the changes to how long a loop stays marked and
to what ends a run of late requests. The two faults are a sync handler that
could start after its request had been answered and a refused request head
whose answer Windows could lose, found by this candidate's own CI runs. Each
has a section below. Between the `v1.0.0rc6` tag and this candidate the
server differs in five files and the Python package in the one version line
of `__init__.py`: 1,185 lines added and 80 removed. The admission
policy went from 182 lines to 422 and its tests from 179 to 833.

**What changes for an application on 1.0.0rc6.** The first six are under the
default `max_in_flight="auto"`.

- CPU-bound work in sync handlers is not refused on a host that gives the
  process a small share of a core, or pauses it. 1.0.0rc6 asked other
  threads to have run for half of a wait before it excused the loop, and
  refused 366 to 424 of about 690 requests with the worker stopped for 5 ms
  in every 7.
- A loop blocked in its handlers is refused while other threads use less
  than a quarter as much CPU time as it spends there. In 1.0.0rc6 the line
  was half of the whole wait, so a blocked loop beside threads between a
  quarter and a half is refused by 1.0.0rc6 and not by this.
- A loop marked congested stays marked while it is inside the batch that
  made it late, and for 20 ms after. Under handlers that each block for
  longer than 20 ms, 1.0.0rc6 let the mark lapse between requests. An
  application with such handlers gets `503` where it had requests queued
  behind a blocked loop: throughout on the asyncio loop, and for bursts on
  the Rust loop, which did not refuse them at all.
- Inside a batch that has counted a late request, a request started on time
  no longer ends the run of late ones. A loop whose handlers block after
  their first `await` is refused where 1.0.0rc6, under some patterns of
  arrival, never refused it.
- Where the host gives the process less than about a quarter of a core, a
  handler on the loop that waits to have the GIL back is counted as blocked,
  and some requests are refused that 14 November's rule would not have
  refused: 265 to 437 of about 800 with the worker stopped for 6 ms in every
  7 on the asyncio loop, 103 to 273 on the Rust loop, in the most recent
  session (those figures vary between sessions here). With it stopped for
  5 ms in every 7, 1.0.0rc6 refused 429 to 602 of about 1,100 on the
  asyncio loop and this candidate none.
- A worker with an explicit `max_in_flight` no longer makes four
  `clock_gettime` system calls a request.
- A sync handler waiting for a pool thread does not start once its request
  has been answered, by its deadline or because its client went. On a busy
  host 1.0.0rc5 and 1.0.0rc6 sometimes started it, and did its work for no
  one.
- After an error response to a request head (`400`, `414`, `431`) a
  connection keeps reading what its client sends, until the client closes,
  for at most 500 ms and 64 KiB. Its client then gets the answer and not a
  reset. Such a connection holds its slot for that long.
- Nothing was added to the public API, removed from it or renamed.
  `tests/python/test_release_version.py` still pins `__all__` and the
  settings.

**Validation.** Wheels built from this tree with every version declaration
at 1.0.0rc7, on Linux x86_64:

- `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` on CPython 3.13.18: 341
  Rust tests (2 ignored), 1,190 Python tests (9 skipped), 66 harness tests
  (1 skipped).
- Clippy with warnings denied, the Rust workspace and the Python suite on
  CPython 3.12 (341; 1,190 with 9 skipped), 3.14.6 (341; 1,190 with 9
  skipped) and free-threaded 3.14.6 (340; 1,190 with 28 skipped).
- The two admission test modules repeated with four busy processes on the
  four cores, eight runs on each of the four interpreters: none of the 32
  failed. The pool's sync tests and the two refused-head tests, thirty runs
  with six busy processes: none failed.
- The sanitizer workflow's steps: AddressSanitizer with leak detection on
  the three crates (49 tests) and on the server crate (292),
  ThreadSanitizer on the crates (49), and the Miri subsets. No reports.
- Instructions a request under Callgrind against `a65a7f8`, CPython 3.14.6:
  `/json` +0.24% on the asyncio loop and +0.51% on the Rust loop,
  `/items/7?q=abc` −0.34% and +0.51%, `/echo` −0.04% and +0.18%. The gate
  in CI is 2%.
- At `3de38b7`, before the change to what ends a run: the two admission
  test modules repeated with four busy processes on the four cores, eight
  runs on each of the four interpreters, none of the 32 failed; the
  sanitizer workflow's steps (AddressSanitizer with leak detection on the
  three crates, 49 tests, and on the server crate, 289; ThreadSanitizer on
  the crates, 49; the Miri subsets) with no reports; and instructions a
  request under Callgrind against `a65a7f8`, CPython 3.14.6: `/json` −0.12%
  on the asyncio loop and +0.14% on the Rust loop, `/items/7?q=abc` +0.38%
  and +0.25%, `/echo` −0.08% and +0.09%, where the gate in CI is 2%.
- The same three at `43af5ee`: none of the 32 repeats failed; no sanitizer
  report, with 290 tests on the server crate; and `/json` +0.37% on the
  asyncio loop and +0.23% on the Rust loop, `/items/7?q=abc` +0.22% and
  +0.14%, `/echo` −0.04% and 0.00%.
- On GitHub's runners at `46d83cf`, which differs from this candidate in the
  two fixes above and this record: all 54 checks, two of them after one
  re-run, the failures that the two fixes are for.
- `scripts/release_version.py` reads 1.0.0rc7 from every declaration, and
  the package installed on each of the four interpreters reports 1.0.0rc7.
- On GitHub's runners, on the working branch at `571078e`, with the hold
  and before the changes that followed it: the macOS and Windows workflow,
  six of six jobs.

**Not done.**

- macOS and Windows have run the suite on GitHub's runners and nothing
  else. The measurements in the sections below are from one four-core
  Linux host with its load generators on the same cores.
- The benchmark that raised the change of 14 November was not run against
  this candidate.
- The Rust loop of a one-loop worker still counts a request's wait from
  when it reads it, and a handler there that blocks after it has first
  suspended is not refused. Later steps of handlers that take the request,
  background tasks or dependencies are not timed on either loop.
- The formal M0 performance gate was not run and remains open.

**Releasing.** Merging the version change to `main` starts the release run,
which builds and re-tests every artifact and then waits for approval of the
`pypi` deployment before anything is uploaded ([releasing](releasing.md)).

## 15 November 2026: two older faults found by the candidate's CI

With the admission changes below in place, one CI run of the candidate
(`46d83cf`) failed two jobs, each in code that none of this work had
touched. Both passed on a re-run. Each was then traced to its cause and
fixed for 1.0.0rc7.

### A sync handler that started after its request was answered

`Linux x86_64 wheel / Python 3.13`, release dry run:
`test_cancelled_queued_native_sync_never_starts_and_keeps_admission`. Its
sync handler waits for the one pool thread, times out at 50 ms and is
answered `504`, and must then never run. It ran.

**Reproduced.** The test alone, sixty interleaved runs on each build with
six busy processes on the four cores, CPython 3.14.6: 3 failures on
1.0.0rc5, 2 on `a65a7f8` and 4 on this branch before the fix.

**Cause.** A sync call given to the pool learns that its request was
cancelled from the event loop, when the loop next takes its batch and sees
the cancellation. The test frees the pool thread a couple of round trips
after the `504`. On a busy host the pool thread can take the call before the
loop has run, and it started the call, whose work then went to no one. The
`504` itself, and the admission capacity, were right.

**Change.** Before it starts a call the pool thread now asks whether the
request's reply is still waited for. If not, the call is refused as though
the loop had cancelled it first, by the same path. The cost is one look at
the reply channel for each sync call.

**Test.** A new one makes the order certain: the event loop is held in an
async handler while the queued call's deadline passes and the pool thread is
freed. On the build before the fix the handler ran in three runs of three;
with it, in none. The original test, sixty runs with every core busy: no
failure.

### A refused head whose answer Windows lost

`windows-2022 / Python 3.13`: `test_parser_bounds_header_count`. The client
sent a head with 110 headers, where 100 are allowed, and got
`ConnectionResetError` instead of `431`.

**Cause.** httparse reports too many headers as soon as it has seen them,
so a head can be refused before all of it has arrived. The server wrote its
error response, closed its side and dropped the socket. Input still unread,
or arriving after that, makes the operating system reset the connection,
and Windows then discards a response its client had already received. On
Linux the same order fails the client's next write instead: twenty runs
here of a head of 110 headers, a pause, and the rest of it gave a broken
pipe on the second write in all twenty, though the `431` could still be
read.

**Change.** After an error response to a head, a connection now reads and
discards what its client still sends, until the client closes, for at most
500 ms and 64 KiB. A client that reads its answer and closes ends it at
once. One that keeps the connection open costs its slot for 500 ms at most,
and one that keeps sending, 64 KiB.

**Tests.** Two unit tests over an in-memory pipe smaller than the rest of
the head: the client's further write is read and succeeds, where without
the change it fails; and the time and byte bounds. A test through the
installed package sends 110 headers, reads the `431`, then sends the rest:
on the build before the fix the second write failed with a broken pipe in
three runs of three, and with it the write succeeds and the connection then
closes. Nothing here ran Windows.

## 15 November 2026: a mark that lapsed under slow handlers

After the change below was merged (`2206945`), `macos-15 / Python 3.12`
failed `test_overload_sheds_then_recovers` on `main`: 256 answers of `200`
on the asyncio loop, the server at 1% of a core. Single macOS jobs had
failed the same test on two commits of the pull request, and the accounts
given of those below were wrong. This is what was happening.

### What the macOS runners were doing

The test's client was made to record when each wave left and when each
answer came back. Answers arrive in groups, one for each batch the loop
ran, so the record shows the batches. The burst was then run twenty times
on each loop on each of the four macOS jobs, on a working branch.

On those runners a handler that sleeps 4 ms takes 13 to 33. One burst, the
asyncio loop, Apple Silicon: 5 answers at 132 ms, 155 more at 3,921 ms, 96
more at 6,187 ms, which is 26, 24 and 24 ms a request, and nothing refused.
On the Windows job that was read, and on Linux, the same handler takes 4.

A loop stayed marked for four targets, 20 ms, after its last late request.
A late request is seen when it is started, so under a handler that takes
longer than 20 ms the mark lapsed before the next one was. A wave that
arrived in the gap was admitted, and the admission that found the mark
lapsed also ended the run of late requests, so the next mark needed
another 100 ms. On the Rust loop of a one-loop worker, which reads its
connections between batches, the reading always came a handler's length
after the last late request, and so after the mark.

| | asyncio loop | Rust loop |
| --- | ---: | ---: |
| macOS runners, the test's handler: bursts answered in full | 8 of 80 | 9 of 80 |
| Windows runner, the same | 0 of 20 | 0 of 20 |
| Linux here, a handler that sleeps 22, 25 or 30 ms | 2 of 18 | 18 of 18 |
| Linux here, the test's handler | 0 of more than 40 | 0 of more than 90 |

This is not only the test. Every release since 1.0.0rc2 marks a loop this
way, and a loop blocked by handlers of 25 ms is more overloaded than one
blocked by handlers of 4.

### The change

A loop marked congested now stays marked while it is inside the batch in
which it last started a request late, and for four targets after that batch
ends. Inside the batch it is busy with what made it late and has not shown
that it can start a request on time. (As first made, a request started on
time inside the batch let the mark lapse as before. That changed after the
release dry run, below.) A healthy loop does nothing more for this: the end
of a batch already made one atomic load, and the rest happens only while
requests are late.

Refused of 256 in each of six bursts, Linux, CPython 3.14.6:

| Handler sleeps | Loop | `2206945` | This tree |
| ---: | --- | --- | --- |
| 22 ms | asyncio | 96, 96, 0, 96, 0, 30 | 96 in each |
| 22 ms | Rust | 0 in each | 192 to 224 |
| 25 ms | asyncio | 96 in each | 96 in each |
| 25 ms | Rust | 0 in each | 193 to 224 |
| 30 ms | asyncio | 96 in each | 64 to 96 |
| 30 ms | Rust | 0 in each | 193 to 224 |

The same twenty bursts on each loop were then run on the runners with the
change. None of 160 on macOS was answered in full: the asyncio loop refused
96 to 128 of 256 in those shown, the Rust loop 189 to 242. None of 80 on
Windows was either.

### Tests

- A unit test: a loop marked by six requests started 25 ms apart is still
  marked 24 ms, and five seconds, into the sixth handler, and for four
  targets from the end of the batch. It fails without the change. Two older
  tests that let a mark lapse without ending the batch now end it.
- `test_overload_sheds_then_recovers` is on both loops again and has a
  second handler, which sleeps 25 ms, so that Linux sees what macOS sees.
  On a build from before the change that case fails on the Rust loop in
  three runs of three, with every request answered `200`. The failure
  message carries the timeline.
- That second case at first sent eight waves, and failed on the asyncio
  loop on both Intel macOS jobs: there a sleep of 25 ms lasts about 120, the
  loop is marked when two requests have been late, 240 ms in, and the waves
  had all left by 222. The loop was marked as soon as it could be; the
  burst was too short for the runner. It is now twelve waves of 32 for the
  4 ms handler and twenty-four of 4 for the 25 ms one, 350 and 720 ms.
  With that the macOS and Windows workflow passed on the working branch in
  all six of its jobs.

### The release dry run: on-time requests at the end of a late batch

The release dry run of the pull request, at `3de38b7`, failed in the suite
against the CPython 3.14 wheel: the handler that sleeps 4 ms after it has
awaited once, on the asyncio loop, with 32 connections and a thread of the
process at a tenth of a core, answered 2,434 requests in ten seconds and
refused none. The case came in with the review below; it had passed in
every earlier run.

**Reproduced.** Four seconds of that load, refusals counted by the half
second, eight runs on each build here. On `2206945` two runs began with no
refusal for 1 and 4.5 seconds; on this tree before the change below one of
eight did for 0.5 seconds, and earlier one of four for 5 seconds. Then
twenty traced runs, which print each batch as a string of late (`L`) and
on-time (`o`) requests in the order they were started. Two of the twenty
refused nothing at the start, and every batch of theirs looked like this:

```
DRAIN 2  LL
DRAIN 30 LLLLLLLLLLLLoooooooooooooooooo
DRAIN 2  LL
DRAIN 30 LLLLLLLLLLLLLLLLLLLLLLLLLooooo
```

In the runs that refused from the start such batches were rare: of eight
whose batches were counted, two had one in about sixty and six had none.

**Cause.** A batch takes the requests in the order they came. With
handlers that block after their first step, the loop starts a batch quickly
and blocks afterwards, so a batch holds what came during the last round of
blocked handlers: the early ones late, the last ones on time because they
came in the 5 ms before the batch. An on-time request ended the run of late
ones, so every batch of 30 ended the run that the batch of 2 began, and no
run lasted the 100 ms that marks the loop. It was blocked in all but a few
milliseconds of every 128. With the handler blocking in its first step the
same does not happen, because every request in a batch waits for the
handlers before it.

**Change.** An on-time request no longer ends a run of late ones when a late
one was counted earlier in the same batch. It may be on time only because
it came just before the batch, which says nothing about the loop. One first
in a batch, or in a batch of its own, still ends the run, and so does an
excused late one. This is the reasoning that keeps the loop marked through
the batch that made it late, applied to the run.

Refused of answered in four seconds, Linux, CPython 3.14.6, the build
before the change and this one interleaved:

| Case | Before | After |
| --- | --- | --- |
| The failing case: runs with refusals in the first half second | 18 of 20 (6 of 8 on `2206945`) | 20 of 20 |
| The same, 32 connections, three runs | 1,161, 58, 120 | 1,264, 1,249, 1,079 |
| Handler that sleeps 4 ms at once, 64 connections, a thread at 0%, 5%, 10%, 20%, 30% of a core | 2,070 to 4,995; 0 at 30% | 1,811 to 4,182; 0 at 30% |
| CPU-bound sync handler, 16 connections, worker stopped 5 ms in 7, both loops | 0 | 0 |
| The same with 16 to the async handler that writes, six runs a loop | not run in this session | 0 |
| Eight busy processes: sync, and sync with the writing handler, both loops | 0 | 0 |
| Worker stopped 6 ms in 7, writing and sync handlers, four runs, asyncio | 224 to 448 of about 800 | 265 to 437 |
| The same, Rust loop | 40 to 238 | 103 to 273 |
| Handler computing 12 ms on the loop, 64 connections | 2,244 to 3,894 | 891 to 3,494 |

The worker stopped for 6 ms in every 7 refused more in this session than
in the one recorded under Limits below, on both builds: those figures vary
from session to session here, and the two builds were run in turn.

Two unit tests: the batches of the trace, which never mark the loop
without the change; and an on-time request after a late one in its batch,
which ends nothing, where one first in a batch of its own ends the run.
Both fail without the change.

### What the accounts below got wrong

- **The first CI run** (both loops, client in the server's process) was put
  down to the client's own work excusing the loop within short windows.
  That fault is real, was reproduced and is fixed, and the test over the
  whole run stands. But a burst to handlers of 22 to 30 ms is not refused
  whatever its client does, and those runners' handlers were that slow. How
  much of that failure was which is not known.
- **The second CI run** (the Rust loop, client elsewhere) was put down to
  how a burst falls into batches, which was a guess, and wrong. More than
  ninety bursts here had all been refused because here the handler takes
  4 ms. With one of 22 ms the Rust loop refused none of eighteen.
- The burst test was then kept for the asyncio loop only, on the argument
  that it was sound there. It failed there on `main`.
- The sustained-load tests passed on every macOS job throughout. They ask
  for one refusal in ten seconds, which a mark that lapses and returns
  supplies.

### Limits

- The Rust loop of a one-loop worker still reads its connections between
  batches and counts a wait from the reading. What changes is that a batch
  which ends marked refuses what the loop reads in the four targets after
  it. A handler that blocks after it has first suspended is still not
  refused there.
- A handler that blocks the loop for a long time holds the mark for as
  long: while it runs, new requests are refused. That is the intent, and it
  is a change for an application that has such a handler.
- The macOS figures are from GitHub's runners. Nothing here ran macOS.
- Why a sleep lasts four or five times what it asks for on those runners
  was not looked into. The test no longer depends on it.

The full checks on this tree are recorded with the 1.0.0rc7 candidate,
above.

## 15 November 2026: review of the 14 November admission change

The change below was reviewed after it merged (`a65a7f8`). The review made
ten findings. The first is a fault in the rule; the others follow from it or
concern the tests and this record.

### The fault

The 14 November rule excuses a late request when the loop thread has used at
most one target of CPU (5 ms at the default timeout) and other threads have
used at least one target and twice the loop's. Nothing in that grows with the
wait, so 5 ms of work anywhere in the process excuses a wait of any length. A
loop blocked in its handlers stopped being refused as soon as something else
in the process did a little work. 1.0.0rc6 asked other threads to have run
for half the wait, and refused it.

**Measured** on CPython 3.14.6, Linux x86_64, four cores, one worker, the
asyncio loop. Sixty-four connections from another process for four seconds,
to an async handler that sleeps 4 ms on the loop, while a thread of the
application is busy for a share of every 20 ms. Requests refused in each of
three runs; every run answered between 758 and 995:

| The thread's share of a core | 1.0.0rc6 | `a65a7f8` | This tree |
| ---: | ---: | ---: | ---: |
| No thread | 2,365–2,941 | 1,129–1,195 | 1,575–2,809 |
| 5% | 2,264–3,078 | 0 | 1,542–1,777 |
| 10% | 2,384–2,996 | 0 | 1,901–1,995 |
| 20% | 2,371–3,168 | 0 | 1,661–1,828 |
| 30% | 2,149–3,707 | 0 | 0 |

With the 10% thread on the Rust loop: 778 to 989, none, and 605 to 732. With
the handler awaiting once before it sleeps, thirty-two connections and the
10% thread: 924 to 935, none, and 908 to 1,353. With no thread, and native
health checks arriving at 1,500 a second on one more connection, whose work
is done by the server's own I/O threads: `a65a7f8` refused none in three
runs and this tree 1,968 to 2,600.

The review put the halving in the first row down to the sample that the
14 November change stopped taking at the end of a batch (its fourth finding).
That was wrong. This tree does not take that sample either and refuses as
1.0.0rc6 did, which leaves the fault above: the only other threads at work
in that row are the server's own.

### The change

The loop now keeps a third reading beside its own CPU time and the
process's: the wall-clock time its thread has spent running request handlers.
A late request is excused only if, as well as the two tests above, other
threads used at least a quarter as much CPU time as the loop spent inside
handlers since the reading the request is judged against. A handler that
sleeps or waits in a blocking call takes time there which nothing else in the
process has to match. A handler kept waiting for the GIL takes it while
another thread runs. A loop handing sync work to worker threads spends next
to none there, so the 14 November result for CPU-bound sync handlers is
untouched.

- A batch times the handlers it starts with the clock reading it already
  takes for each job, and adds the time up only where a late request will be
  judged by it. A healthy request makes no clock call for this and no
  subtraction. A sync route's function runs on a worker thread and is not
  counted.
- A later step of a handler that takes only declared inputs is timed by two
  clock readings, and only while late requests are being judged. A healthy
  loop reads no clock for it.
- CPU work added up across short samples (the 14 November aggregate) now has
  to have continued through the request's own wait, at no less than half the
  rate it had over the run. The review's second finding was that work done
  before a request was queued could excuse it, which a temporary test
  confirmed. A unit test now has 6 ms of work in the first 10 ms of a window
  and a request that then waits 85 ms with nothing running.
- An excused request ends the run of late ones that leads to shedding, so
  the third test is also made over the whole of that run. Without it a
  short burst of work elsewhere could end a run through which the loop had
  sat blocked (see the first CI run, below).

**Cost.** Instructions a request under Callgrind, CPython 3.14.6, one
connection, `a65a7f8` then this tree: `/json` 44,950 and 45,033 on the
asyncio loop (+0.18%), 29,448 and 29,512 on the Rust loop (+0.22%);
`/items/7?q=abc` +0.18% and +0.27%; `/echo` +0.02% and +0.03%. The gate in
CI is 2%. Before the time was added up only where it is needed, the same
routes cost +0.13% to +0.48%.

**Why a quarter.** The line was first drawn at half, as 1.0.0rc6 drew it for
the whole wait. That refused requests it should not have. An async handler
that lets go of the GIL, to write a log line for one, waits inside the
handler to have it back, and on a host that gives the process a third of a
core other threads run for a third of that wait. With the worker stopped for
5 ms in every 7, sixteen connections to such a handler and sixteen to a
CPU-bound sync handler, four seconds a run:

| Line | Runs with a refusal | Blocked loop, thread at 20% | At 30% |
| --- | ---: | --- | --- |
| Half | 14 of 26, 16 to 67 of about 1,100 | refused | refused |
| A third | 0 of 8 | refused | refused |
| A quarter | 1 of 44 | refused | 0 and 55 refused in two runs |
| An eighth | 0 of 8 | not refused | 0 and 24 |

1.0.0rc6 refused 56 to 602 of about 1,100 in each of twelve such runs and
`a65a7f8` none in twelve. A quarter keeps that, and still refuses a blocked
loop beside a thread using a fifth of a core. Its one run with a refusal
was on the Rust loop, 42 of 815 requests to the sync handler and none to
the other; `a65a7f8` has such runs too (under Limits). Those builds did not
yet make the test over the whole run. This tree does, and in twelve more
runs had one like it: 15 of 802 to the sync handler, the Rust loop again.

### What is still not refused, and what still is

Refused of answered, three runs unless said, the asyncio loop then the Rust
loop:

| Case | 1.0.0rc6 | `a65a7f8` | This tree |
| --- | --- | --- | --- |
| CPU-bound sync handler, 16 connections, worker stopped 5 ms in 7 | 366–424 of about 690; 195–317 of about 670 | 0; 0 | 0; 0 |
| The same with 16 more to the async handler that writes | 429–602; 56–286 (six runs each) | 0; 0 (six each) | 0; 0 (six each; see the 15 above) |
| CPU-bound sync handler, 32 connections, eight busy processes (four runs) | not run | 0; 0 | 0; 0 |
| Sync and writing handlers, 16 each, eight busy processes | not run | 0; 0 | 0; 0 |
| Async handler computing 12 ms on the loop, 64 connections, asyncio only | 455–2,944 | 381–4,003 | 2,515–3,499 |

### Tests

- Seven unit tests of the rule: a loop blocked in its handlers beside a
  thread at a fifth of a core, and the same readings with the time spent
  outside handlers; the line at a quarter from both sides; a two-second
  block beside 6 ms of work; a batch queued before anything was late; small
  batches beside bursts of work at 15% and at 30% of a core; work that
  stopped before the request was queued; and the counter's arithmetic. With
  the one for fixed caps below, thirty-two tests of the policy in all.
- A server test, `test_a_blocked_loop_is_refused_while_other_threads_work`:
  a thread of the test's process at a tenth of a core, load from another
  process, the blocking handler on both loops and the handler that awaits
  first on asyncio. Against `a65a7f8` it failed in each of six runs, in all
  three cases in four of them, with 2,338 to 2,392 requests answered and
  none refused. Against a build of this tree without the timing of later
  steps the third case failed in both of two runs and the others passed.
- `test_overload_sheds_then_recovers` is back (third finding), for the
  asyncio loop and with its client in a process of its own. The 14 November
  change removed it after two Linux CI jobs on its first commit got 256
  answers of `200` from it. Its client ran in the server's process, so the
  client's own threads were work done elsewhere in that process: the test
  had found the fault. It passed against `a65a7f8` in sixty of sixty runs
  here, which is why it is not the only test of this. Why the client moved,
  and why the Rust loop is left out of it, are the next two sections. (It
  is on both loops again since the entry above.)
- The recovery check in the other module is again one request, 150 ms after
  the load ends, which must be admitted. It had become a poll of up to two
  seconds (seventh finding).
- The load generator replaces a connection that fails and goes on, and a
  test fails only if more than one exchange in fifty was lost. One failed
  exchange had ended the load and failed the test (eighth finding).
- The CPU sampler left in that module as a diagnostic is gone. The failure
  message of the sync-handler test gives the server's share of a core from
  two clock readings (ninth finding).

The changelog and [the design note](performance-design.md) said what the
rule was before 14 November, and the changelog said that genuine overload
was still bounded (fifth and sixth findings). Both now give the rule as it
is, and [the controls](production-controls.md#adaptive-request-admission)
list what it does not see.

### The first CI run: a burst client in the server's process

*Corrected in the entry above. The fault found here is real and its fix
stands, but these runners' handlers were slow enough for the burst not to
be refused whatever its client did.*

The first commit of this change restored that test as it was, client in
the server's process. In CI `macos-15 / Python 3.13` failed it on both
loops with 256 answers of `200`; the three other macOS jobs, and every Linux
and Windows job, passed. Nothing here runs macOS, so the failure was
reproduced by its mechanism: the same test with its client made to compute
for 5 ms before each wave, which is 16% to 19% of a core while the waves are
sent. On the asyncio loop that client got 256 answers of `200` in five of
six runs.

**Cause.** A burst arrives as several small batches. A request queued
before anything was late is judged against its batch's first late reading,
which in a small batch is a few milliseconds old, and 5 ms of work elsewhere
fills a window that short however long the loop has been blocked. A trace
of each judgement showed one: a request excused over a window of 5.6 ms
holding 5.8 ms of other threads' work, 27 ms into a run through which the
loop had been asleep. One such a wave is enough. An excused request ends the
run of late ones, and no run then reaches the 100 ms that sheds before the
last wave has been sent. (The traced run, slowed by its tracing, had the one
and went on to refuse 128.)

**Change.** The third test is now also made over the whole run that an
excused request would end. Refused of 256 in each run, the Rust loop then
the asyncio loop, four runs after the change and six to eleven before:

| Client in the server's process | Its share of a core while sending | Before | After |
| --- | ---: | --- | --- |
| As the test had it | 2% to 5% | 160–192; 128 | 131–195; 128 |
| Computing 5 ms more a wave | 16% to 19% | 131–192; 0 in five runs and 128 in one | 132–163; 64–128 |
| Computing 10 ms more a wave | 26% to 27% | not run | 121–128; 0 |

The last row is over the line, and is excused as the rule says. A unit test
has small batches beside bursts at 15% and 30% of a core, and fails without
the change.

**What is not known.** How much work the client did on that runner. Here it
is 2% to 5% of a core. It would have to do about four times that, in bursts
of 5 ms, for the fault above, and more than five times for the rule itself
to excuse it. So the client now runs in another process, as the load of the
other admission module does: work done in the server's process by its own
test client is an amount no test controls. The amount that is controlled is
the tenth of a core in the test above, which passed on all four macOS jobs.
The failure message now gives the server's share of a core.

### The second CI run: a burst on the Rust loop

*Corrected in the entry above. The explanation given here was a guess, and
was wrong.*

With the client in another process, `macos-15-intel / Python 3.13` failed
the same test on the Rust loop alone: 256 answers of `200`, and by the new
failure message the server had used 3% of a core. Nothing excused that loop.
The other three macOS jobs passed, the one that failed the first run among
them, and the asyncio case passed in all four.

**What the Rust loop does with a burst.** With one loop a worker it reads
its connections itself, and only between batches. It counts a request's wait
from the reading, so requests that arrive while it is blocked wait unread
and uncounted. A wave is refused only if the loop reads it while still
marked congested, which is within 20 ms of the last late request of a batch
that ran late for 100 ms. The batches of one burst here (Linux, eight waves
of 32, 192 refused):

| Batch | Requests | Began | Ended | Congested when it ended |
| ---: | ---: | ---: | ---: | --- |
| 1 | 32 | 0 ms | 134 ms | yes: the four waves read next were refused |
| 2 | 2 | 151 ms | 160 ms | no |
| 3 | 30 | 160 ms | 285 ms | yes: the last two waves were refused |

In ten traced bursts every batch of 27 or more requests left the loop
congested and none of 21 or fewer did. Which batch a request falls into
depends on when the loop wakes among the client's writes: the first wave
was read whole in most of these, and as 5, 6, 8 or 21 requests and then the
rest in others. Every burst run here on that loop, more than ninety in
several variants, was refused in part, 121 to 196 of 256. The runner's
burst must have fallen so that nothing was read just after a long batch.
That was not reproduced here: one core, busy processes on it and a first
wave sent in two parts all still refused 131 or more.

**What was done.** Nothing in the loop. The burst test is now for the
asyncio loop, where other threads read each request as it arrives and its
wait is counted from then. The Rust loop's shedding stays tested under
sustained load, sixty-four connections until the first refusal, in both
tests of the other module that block the loop; those passed on all eight
macOS jobs of the two runs. The gap is under Limits.

### Found on the way: a fixed cap read the CPU clocks

A worker with an explicit `max_in_flight` has no delay target. The deadline
a request is given when queued was then the moment it was queued, so every
request was late, and since 1.0.0rc6 a late request reads the loop thread's
CPU clock and the process's before anything asks whether there is a target.
Counted with `strace` over 2,000 requests on one connection with
`max_in_flight=128`: 8,002 `clock_gettime` system calls on 1.0.0rc6, 4,002
on `a65a7f8` and 2 on this tree, which is what the automatic cap makes on
`a65a7f8` and on this tree. Without a target the deadline is now a year
away. A unit test gives such a `Delay` a clock that panics. No admission
decision changed: the readings were discarded.

### Limits

- Threads that use more than a quarter as much CPU as the loop spends
  blocked still hide the block: the 30% row above, and any blocking call in
  an async handler beside CPU-bound sync handlers.
- Where the host gives the process less than about a quarter of a core, a
  handler waiting inside itself for the GIL is counted as blocked. With the
  worker stopped for 6 ms in every 7 and the mixed load above, this tree
  refused 51 to 215 of about 700 in each of six runs. `a65a7f8` refused 49 in
  one of six.
- With the worker stopped for 5 ms in every 7 and the Rust loop, a run now
  and then refuses a few dozen requests to the CPU-bound sync handler on
  either build: 20 in one of fourteen runs of `a65a7f8`, 42 and 15 in two
  of thirty-seven with the line at a quarter. On the asyncio loop neither did
  in any run. This was not looked into.
- Later steps of a handler that takes the request, background tasks or
  dependencies are not timed, nor are callbacks that serve no request. A
  block there is judged as it was on 14 November.
- With the Rust loop and one loop a worker, the loop reads its connections
  itself, between batches, and counts a request's wait from the reading.
  Requests that arrive while it is blocked wait unread and uncounted. A
  handler that blocks after it has first suspended therefore delays the
  reading of later requests, not their start, and no build refuses for it:
  1.0.0rc6, `a65a7f8` and this tree each answered all of 1,031 to 1,234
  requests to such a handler, with and without a busy thread. And a burst to
  a handler that blocks at once is refused only if the loop reads part of it
  within 20 ms of a batch that ran late for 100 ms (the second CI run,
  above); sustained load is refused. Counting a wait from the request's
  arrival, or keeping the loop marked until it has next read, would close
  this. Neither is attempted here. (The entry above keeps the loop marked
  until the batch has ended and for four targets after, which covers what
  it reads then.)
- One four-core Linux machine, with its load generators on the same cores.
  Nothing here was run on macOS or Windows; Windows keeps the delay-only
  rule.
- The formal M0 performance gate was not run and remains open.

### Validation

Wheels built from this tree, on Linux x86_64:

- `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` on CPython 3.13.18: 336
  Rust tests (2 ignored), 1,188 Python tests (9 skipped), 66 harness tests
  (1 skipped).
- Clippy with warnings denied, the Rust workspace and the Python suite on
  CPython 3.12 (336; 1,188 with 9 skipped), 3.14.6 (336; 1,188 with 9
  skipped) and free-threaded 3.14.6 (335; 1,188 with 28 skipped).
- The two admission test modules repeated with four busy processes on the
  four cores, eight runs on each of the four interpreters: none of the 32
  failed.
- Against `a65a7f8` on CPython 3.14.6 the new server test fails as described
  under Tests, and the other nine tests of the two modules pass.
- The sanitizer workflow's steps: AddressSanitizer with leak detection on
  the three crates (49 tests) and on the server crate, which holds the
  admission policy (287); ThreadSanitizer on the crates (49); the Miri
  subsets (4 and 1). No reports.
- CI on the first commit of this change, before the test over the whole run
  and with the burst test's client in the server's process: every job
  passed except `macos-15 / Python 3.13`. On the second, with that test and
  the client in another process: every job passed except
  `macos-15-intel / Python 3.13`, on the Rust-loop case then removed. Both
  are described above, and both are corrected in the entry on the mark that
  lapsed, where the Rust-loop case is back.

## 14 November 2026: CPU contention and adaptive admission

The local RC6 comparison found 112 measured CPU-sync `503` replies on standard
Python 3.14 and 228 CPU-inline warmup refusals on Python 3.13. Admission still
required other threads to use half the elapsed wall time before their CPU work
could explain a delayed loop. Scheduling contention can stretch that wait
without adding work to the loop. The first batch also had no CPU mark, batch
numbers were reused after healthy periods, and a second observation after a
batch included handler execution in the first request's queue delay.

On Linux and macOS, an attributable wait now requires no more than one target
interval of loop CPU, at least one target of other-thread CPU, and at least
twice as much other-thread CPU as loop CPU. Short valid samples also consult
CPU work accumulated in the current late streak, so repeated brief CPU slices
do not each have to reach the evidence threshold alone. Insufficient evidence
restarts after twenty target intervals without clearing the delay signal;
incidental background CPU cannot accumulate indefinitely across short marks
into an exemption. This bounds aggregate fallback, not a single valid CPU
interval, which can be longer.
For requests queued before tracking starts, the batch keeps its first late
reading until it finishes. The first reading alone excuses nothing. Later
requests can use rolling CPU evidence only if the loop's total CPU since the
batch's first late reading stays within the target. This accounts for loop
work they waited behind even when successful attribution advances the rolling
baseline. Mark numbers survive healthy resets.
Stale nonzero marks and missing, regressing, inconsistent or future clock
evidence still count as delay. Each request is sampled immediately before it
starts, without the duplicate post-batch observation. No healthy-path CPU
clock reads were added.

The persistence threshold, 4,096-request automatic ceiling, explicit limits,
request deadlines and cancellation ownership remain. A blocked loop with
enough background CPU work can still look like one waiting for the GIL,
including when the process receives little host CPU. Actual loop CPU overload
and a blocked loop in an otherwise idle process still shed. Windows keeps its
delay-only classification.

**Validation.** Same-toolchain release wheels were installed before testing on
the local Apple Silicon Mac. The full `BESSEMER_REQUIRE_NATIVE=1
./scripts/check.sh` passed on Python 3.13.18: 315 Rust tests passed, two ignored;
1,187 Python tests ran, 25 skipped; and 66 harness tests ran, three skipped.
Expanded installed-wheel suites each ran 171 tests on standard Python 3.14.7
(two skips) and free-threaded 3.14.7 with its GIL on and off (21 skips each).
The GIL state was unchanged through each suite. All twelve admission cases
passed without skips and exercise both event loops, including genuine CPU
overload and blocked-loop overload. The suites also cover cancellation,
deadlines and fixed caps.
Twenty-two deterministic adaptive-policy tests passed; nine of those failed
against unchanged RC6 policy code. Local Linux/Windows execution and the formal
M0 performance gate were not run.

Two Linux CI jobs missed the overload response in a fixed burst driven from
the server process. The sustained load test now checks recovery after its
separate client process has drained. It verifies the overload response and
then checks that a Python route is admitted on each supported loop. All eight
targeted tests passed against the installed benchmark wheel on Python 3.13.

The regression for cumulative loop CPU in the first batch failed on the
pre-review build. All 24 adaptive-policy tests passed after the fix.
Repeating the scheduling reproduction with freshly built wheels returned
6,222 successful replies and zero overload refusals on the fix, against
4,502 refusals on RC6. All 24 samples passed runtime, response and cleanup
validation.

**Scheduling reproduction.** Twenty-four separate samples paused each owned
worker for 5 ms and let it run for 2 ms, with sixteen clients and four sync
threads: six rounds on each of Python 3.13 and standard 3.14, against RC6 and
the corrected wheel. RC6 returned 4,409 overload `503` replies; the fix returned
none and completed 5,975 correct responses. Every response body, runtime
identity and cleanup check passed, with no transport failures. These synthetic
scheduling controls are separate from unpaused throughput measurements.

**Benchmark rerun.** The [report and samples](../benchmarks/results/2026-11-14/cpu-admission/report.md)
cover 242 measurements against RC6 and FastAPI 0.162.2 on a shared M5 Max.
All samples passed and returned 18,446,190 successful measured replies in
total, with zero unexpected statuses, transport failures, body-length
mismatches or lifecycle failures. Both Bessemer builds were clean under
unpaused load. On standard Python 3.14 with 16 clients, CPU-sync throughput
was 839 req/s with the fix and 840 req/s with RC6. The 256 KiB response
control ran 5.2% slower than RC6 by the paired median across three rounds.

## 13 November 2026: the 1.0.0rc6 candidate

1.0.0rc6 is 1.0.0rc5 with the three merges made since its tag: the
collection accounting (`54573ae`) and the review of it (`4965777`), under
12 November below, and the admission, encoder and executor changes of the
next section (`b25cab1`). Between the `v1.0.0rc5` tag and this candidate the
server, the crates and the Python package differ in eleven files, with 727
lines added and 150 removed, and in the one version line of `__init__.py`.

**What changes for an application on 1.0.0rc5.**

- Under the default `max_in_flight="auto"`, on Linux and macOS, CPU-bound
  work in sync handlers, or in any other thread that holds the GIL, no
  longer makes a worker answer `503` "Server event loop is overloaded".
  That work is bounded by `sync_workers`, the 4,096-request ceiling and
  `request_timeout`; an explicit `max_in_flight` refuses it sooner. A loop
  blocked in a call while other threads keep the process busy is not
  refused either.
- On free-threaded Python, `run_cpu` without an `executor` runs in spawned
  processes, as it does with the GIL: the function and its arguments must
  pickle, a job starts with a fresh context, and it does not see the
  worker's objects. `App(executor=ThreadPoolExecutor())` restores threads.
  The specification names threads as the default there; this departs from
  it.
- On free-threaded Python, model responses take fewer instructions. Their
  bytes are unchanged; the tests compare them with Pydantic's.
- With `gc_allowance="body"`, `gc.get_threshold()[0]` returns to its base
  when a collection runs and not only when the request ends, through an
  entry Bessemer appends to `gc.callbacks`. No allowance is made on a
  free-threaded build whose GIL is switched on, and a server logs a warning
  when none can be made because `gc` functions were replaced.
- Nothing was added to the public API, removed from it or renamed.
  `tests/python/test_release_version.py` still pins `__all__` and the
  settings.

**Validation.** Wheels built from this tree (`8e8eee4`) with every version
declaration at 1.0.0rc6, on Linux x86_64:

- `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` on CPython 3.13.18: 314
  Rust tests (2 ignored), 1,187 Python tests (9 skipped), 66 harness tests
  (1 skipped).
- Clippy with warnings denied, the Rust workspace and the Python suite on
  CPython 3.12 (314; 1,187 with 9 skipped), 3.14.6 (314; 1,187 with 9
  skipped) and free-threaded 3.14.6 (313; 1,187 with 28 skipped).
- The sanitizer workflow's steps, against CPython 3.13.18:
  AddressSanitizer with leak detection on the three crates with `unsafe`
  code (49 tests) and on the server (265), and ThreadSanitizer on the three
  crates (49), with no report; Miri, the four `bessemer-ffi` tests and the
  `bessemer-codec` scanner test.
- `scripts/release_version.py` reads 1.0.0rc6 from every declaration and
  extracts the changelog section as release notes, and the package
  installed on each of the four interpreters reports 1.0.0rc6.
- On GitHub's runners, on `8e8eee4`: "Check and build", 10 jobs, passed;
  and a release dry run started by hand passed in all 12 of its jobs, which
  check the version, build the source distribution and the ten wheels (four
  for Linux, four for macOS, two for Windows) and run the suite against
  each, with the two publishing jobs skipped as a dry run skips them.
- On `main` at `b25cab1`, which this candidate differs from in its version
  declarations, the changelog and this record alone, all 32 checks that run
  on a merge passed: the Linux, event loop, macOS and Windows suites, the
  sanitizer and Miri jobs, the instruction-count gate on six interpreters,
  the cross-platform performance jobs, the container qualification, the
  HTTP/2 conformance run and the dependency audit.

**The pull request's first CI run.** One of its 54 checks failed: the
suite against the CPython 3.12 wheel on Intel macOS, a runner that took 375
seconds over a suite the others finish in about 255. Two admission tests
failed there, and both were changed. Neither fault is in the server, and the
candidate's code is as validated above.

- *An older test of overload.* It sent eight waves of 32 requests to a
  handler that sleeps on the loop, each wave after the one before had been
  answered, and expected a `503` among the answers. Requests are admitted
  before the overload they cause is seen, and the loop stays marked for 20
  ms after its last late request, so a later wave is refused only if it
  arrives inside those 20 ms. With a pause between waves of 0, 15 and 40 ms
  the server refused 192 to 224, 92 to 128 and none of the 256, six runs
  each, on the build before the admission change exactly as on this one; the
  runner's client was that slow. The waves now overlap: every socket is
  opened first and a wave is sent every 30 ms, so the fifth arrives while
  the first four are still being served. Then 128 to 192 of 256 are refused,
  64 or more with the waves 100 ms apart, and as many on one core shared
  with four busy processes.
- *The test for CPU-bound sync handlers.* 20 of 434 requests were refused,
  with the server process at 0.86 of a core over the load: the first limit
  under admission in the next section. Its guard took a refusal for
  inconclusive only below 0.8 of a core over the whole load. It now samples
  the process's CPU time while the load runs and takes one for inconclusive
  when the process had less than 0.75 of a core over any 100 ms of it. That
  share was never below 0.94 in eight runs on a quiet machine and was 0.50
  to 0.54 in six with every core occupied. Against a build of `4965777` the
  test still fails on both loops, in each of four runs.
- Both admission test modules, as they now are, on the four interpreters:
  23 runs on a quiet machine and 23 with every core occupied. None failed
  and none was inconclusive.

**Not done.**

- The benchmark that raised the three changes of the next section was not
  run against this candidate. The measurements there are from one four-core
  Linux host with its load generator on the same cores.
- The admission change reads CPU clocks that macOS also has. There it has
  been run by the suite on GitHub's runners and by nothing else.
- The encoder's free-threaded path was not run under ThreadSanitizer, which
  the workflow builds against CPython 3.13.
- The formal M0 performance gate was not run and remains open.
- The macOS worker-scaling plateau reported in the comparison of 1.0.0rc4
  with 1.0.0rc3 was not looked at; it cannot be reproduced on Linux.

**Releasing.** Merging the version change to `main` starts the release run,
which builds and re-tests every artifact and then waits for approval of the
`pypi` deployment before anything is uploaded ([releasing](releasing.md)).

## 13 November 2026: admission under the GIL, free-threaded responses and the CPU executor

A local benchmark of `main` at `4965777` against 1.0.0rc5 and FastAPI (its
report and harness are not in this repository) left three things to look at:
CPU-bound sync routes answering `503` at low concurrency on interpreters with
the GIL, `run_cpu` on free-threaded CPython 3.14 at a tenth of the rate of
the build with the GIL (228 against 2,265 requests a second), and model
responses there at 0.54 times. Each was reproduced here on Linux x86_64 with
four cores before anything was changed.

### Admission

**Cause.** With `max_in_flight="auto"` a loop is marked congested when
requests wait more than a target (5 ms at the default timeout) to be started,
for twenty targets running. Nothing asked why they waited. With the GIL, a
thread running Python keeps it for a switch interval, 5 ms by default, so
with four sync handler threads computing, the loop thread waits 5 ms or more
each time it wants to start a request. Every sample is late, the loop is
marked congested, and every route of the worker answers `503` although the
loop has next to nothing to do.

**Measured** (CPython 3.14.6, one worker, `sync_workers=4`, a sync route
that computes for about 2.5 ms, closed-loop clients in another process):

| Route | Connections | Before: answered, refused | After: answered, refused |
| --- | ---: | ---: | ---: |
| Sync, CPU-bound | 4 | 1,404, 0 | 1,425, 0 |
| Sync, CPU-bound | 8 | 1,581, 35 | 1,491, 0 |
| Sync, CPU-bound | 16 | 1,490, 421 | 1,439, 0 |
| Sync, CPU-bound | 32 | 1,613, 511 | 1,546, 0 |
| Async, computes on the loop | 16 | 1,819, 0 | 1,601, 0 |
| Async, computes on the loop and yields | 64 | 1,679, 126 | 1,561, 63 |
| Async, sleeps 4 ms on the loop | 64 | 922, 857 | 940, 823 |

Four seconds a row, "before" a build of `4965777` and "after" this tree.
Every refusal was `503` with "Server event loop is overloaded". The fall
from 1,819 to 1,601 in the fifth row is not the change: with the two builds
run in turn three times, that row was 1,644, 1,737 and 1,514 before and
1,524 and 1,656 after (a third run of the scratch harness did not reach its
server; six more runs of that case all did), and the sync route at sixteen
connections answered 1,435, 1,373 and 1,406 before, refusing 303, 209 and
211 more, and 1,412, 1,304 and 1,443 after, refusing none.

After the change the sync route at sixteen connections also refused nothing
on CPython 3.12 (1,426 answered) and 3.13.18 (1,447), nor on free-threaded
3.14.6 with `PYTHON_GIL=1` (1,548), where a build of `4965777` had refused
568 of 2,220. With the GIL off it answered 6,182, as it did before.

Before the change no request was refused with an explicit `max_in_flight`,
which has no delay signal, or with the GIL off.

**Change.** A request records, when queued, the number of the batch its loop
last finished. A loop that starts it late reads `CLOCK_THREAD_CPUTIME_ID` and
`CLOCK_PROCESS_CPUTIME_ID` and compares them with their values at the end of
that batch. If the loop thread used no more than one target of CPU and the
other threads of the process used at least half of the wall time, the request
is not counted and a run of late samples ends. Marks are kept only while
requests are running late: a healthy request costs one atomic load when
queued and one per batch. Linux and macOS; Windows keeps the old rule.

**What still sheds.** A loop behind on its own work and a loop blocked in a
call are refused as before, and the test module asserts both through a
server. For the first it uses a handler that computes on the loop in one
piece for 12 ms of the loop thread's CPU time. Sixty-four connections to a
handler of that kind (150,000 steps, about 10 ms) were first refused within
0.75 seconds in each of twelve runs on free-threaded 3.14.6, six on each
loop, and between 438 and 5,463 times in each of sixteen four-second runs
across the four interpreters and both loops. The handler of the sixth row,
which yields between shorter pieces, is not evidence either way (see the
limits). A unit test covers each branch of the rule, including a process
that ran for less than half of the wait.

**Limits.**

- CPU-bound work in sync handlers is no longer refused early by this signal.
  It is bounded by `sync_workers`, the 4,096-request ceiling and
  `request_timeout`; an explicit `max_in_flight` refuses it sooner.
- A loop blocked in a call while other threads keep the process busy cannot
  be told from one waiting for the GIL, and is not counted either.
- Where the host gives the process less than half a core while the loop
  waits, late requests count as they did before. With every core occupied by
  another process the server got 0.59 to 0.67 of one, against 0.99 to 1.02 on
  a quiet machine, and the sync route at thirty-two connections was then
  refused in two runs of six of its test on CPython 3.14.6, and in none of
  twelve further runs of the same load.
- A handler that yields between pieces shorter than the target is refused
  only while its clients' requests arrive out of step. Closed-loop clients
  fall into rounds, each round begins with a request started on time, and
  that ends the run of late ones. Sixty-four connections to such a handler,
  for six seconds, eight runs each: refused 46 to 1,508 times before this
  change and 55 to 1,311 times after it on free-threaded 3.14.6, and 61 to
  1,632 before and 259 to 1,580 after on 3.14.6 with the GIL. One run of 28
  on the free-threaded build after the change, and two CI runs, went ten
  seconds without a refusal; none of 28 local runs of the builds before it
  did, and those builds were not run in CI. The loop computes throughout in
  this case, so every late request has more than a target of the loop's own
  CPU time behind it and is counted exactly as before the change: this
  belongs to the rule that a delay must persist, which is not altered and
  not addressed here.
- macOS has the same clocks and builds the same code. Nothing was run on it
  locally; the pull request's checks run the suite there.

### Model responses on free-threaded builds

**Profile.** Callgrind, one connection, 200 measured requests, a response of
256 models of four fields (`int`, `str`, `float`, `list[str]`) built once at
import: 535,114 instructions a response on CPython 3.14.6 and 792,919 on
3.14.6t. Of the difference, 110,458 were in `PyDict_GetItemRef`, one call a
field; about 41,000 in releasing references; 25,658 in holding list items;
18,000 in critical sections. The same response returned as dicts cost
594,813 and 963,088: there the free-threaded build copied each dict (about
130,000 in the copy and its release) and then looked each field up in the
copy (121,000).

**Change.** When the keys of a dict are the plan's own string objects in
field order, a free-threaded build now reads it in one pass under the dict's
critical section and holds a reference to each value: an instance's
`__dict__` against the field names, a dict written as the model against its
response keys. Nothing is encoded inside the section. Any other dict (fields
out of order, a key that is an equal but different string, a field missing
or an extra one) is read as before, by name or from a copy.

Instructions per response (Callgrind, one connection, 200 measured after
30 to warm up):

| Response | 3.14.6 before | 3.14.6 after | 3.14.6t before | 3.14.6t after |
| --- | ---: | ---: | ---: | ---: |
| 256 models | 535,002 | 533,115 | 792,919 | 681,079 (−14.1%) |
| The same as dicts | 594,935 | 594,859 | 963,088 | 696,965 (−27.6%) |
| `{"message": "hello"}` | 28,377 | 28,387 | | 29,570 |

The free-threaded build now costs 28% more than the build with the GIL for
models, where it cost 48% more, and 17% more for dicts, where it cost 62%
more. The ten instructions added to the last row on 3.14.6 are the admission
change above.

**What is left.** About 70,000 instructions a response in taking and
releasing 2,048 references, and 18,000 in 513 critical sections. Numbers and
`None` could be written while the dict's section is held, without a
reference; strings could not without knowing they need no lock of their own.
That was not attempted.

### The automatic CPU executor

**Measurement.** `run_cpu` through `ThreadPoolExecutor` and
`ProcessPoolExecutor`, four pool workers each, eight connections from
another process on the same four cores, one server worker, CPython 3.14.6;
each figure is a new server:

| Function | 3.14t, threads | 3.14t, processes | 3.14, processes | 3.14, threads |
| --- | ---: | ---: | ---: | ---: |
| Arithmetic on local values, 20,000 steps | 1,603–1,843 (9 runs) | 1,315–1,466 (3) | 1,350 | 480 |
| The same, its module compiled from source | 270–287 (5) | | | |
| The same loop reading a module-level list | 266–289 (6) | 1,074–1,186 (3) | 1,219 | 396 |
| `zlib.crc32` over a 256 KiB argument, 40 times | 1,132–1,326 (6) | 801–857 (3) | 792 | 1,062 |

**The second row.** The first run of the first row measured 270 requests a
second, and later ones about 1,650. The difference was the bytecode cache.
Compiled from source, the function's constant `0xFFFFFFFF` is an ordinary
object (`sys._is_immortal` is false); loaded from the module's `.pyc` it is
immortal. Outside Bessemer, four threads running the function together
finished 71 to 77 runs a second with the cache and 14 to 16 without it,
against 25 to 34 for one thread (four runs of each).

**Decision.** The automatic executor is a process pool on every
interpreter. In processes the three functions run at the rate of the build
with the GIL; in threads the result ranged from a quarter faster to four
times slower, and depended on whether a module had been compiled or loaded.
`App(executor=ThreadPoolExecutor())` remains for work measured in threads.

This departs from [the specification](technical-specification.md), which
names the thread pool as the default on a free-threaded build, and changes
what 1.0.0rc5 does there: a function or argument that cannot be pickled, a
context variable read in the job, or state shared with the worker needs the
thread executor named explicitly.

### Validation

Wheels built from this tree, on Linux x86_64:

- `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` on CPython 3.13.18: 314
  Rust tests (2 ignored), 1,186 Python tests (9 skipped), 66 harness tests
  (1 skipped).
- Clippy with warnings denied, the Rust workspace and the Python suite on
  CPython 3.12 (314; 1,186 with 9 skipped), 3.14.6 (314; 1,186 with 9
  skipped) and free-threaded 3.14.6 (313; 1,186 with 28 skipped). Only the
  last compiles the encoder's new path.
- The test of reference counts was written after those runs, which makes
  1,187, and passes on all four interpreters.
- Against a build of `4965777` on CPython 3.14.6, the test for CPU-bound
  sync handlers fails on both event loops, in each of ten runs, and the two
  tests of what is still refused pass, as they should. It holds thirty-two
  requests in flight for four seconds. As first written, with sixteen for
  two seconds, it failed there in only two of three later runs: that build
  first refused at sixteen connections after 0.2 to 5.2 seconds on
  asyncio's loop and not within ten seconds in four runs of eight on
  Bessemer's, and at thirty-two within 1.9 seconds in all sixteen. Against
  that build's Python package, the executor test fails for an interpreter
  without the GIL (`ThreadPoolExecutor is not ProcessPoolExecutor`).
- Against a free-threaded build changed to take one reference more than it
  gives back in the one-pass read, the test of reference counts fails
  (2,008 against 8 for the first value).
- The admission, executor and encoder tests repeated with every core
  occupied by four busy processes, and by a release build as well for some
  of the time: eight runs on each of CPython 3.12, 3.13.18, 3.14.6 and
  free-threaded 3.14.6. None of the 32 failed.
- The pull request's first CI run failed in three jobs, each in a test
  added here, and both faults were reproduced before the tests were changed.
  - On free-threaded 3.14 on Linux and on CPython 3.12 on Intel macOS, the
    test of a loop behind on its own work, then using the yielding handler,
    saw no refusal in ten seconds (2,112 and 1,024 answered). Locally one
    run of twelve did the same (2,883 answered). The handler was replaced
    by the one described above.
  - On arm64 macOS with CPython 3.12 the test that moves fields while
    another thread encodes encoded the instance in none of 20,000 rounds.
    With the GIL the moving thread is stopped where the interpreter next
    looks for a waiting thread, most often just after removing a field, and
    a machine that finishes the rounds in a few turns can find that state
    in all of them. With the switch interval raised to 30 ms and 100 ms the
    test failed the same way in 7 and 11 runs of 40 on CPython 3.12; it now
    sleeps every 250 rounds so the dicts are seen in eighty states, and
    failed in none of 40 at 5, 30 or 100 ms.
- The admission tests as they now are, on the same four interpreters: 28
  runs on a quiet machine and 34 with every core occupied. None failed.
  The test for sync handlers reported a refusal as inconclusive, not as a
  failure, when the server process had less than 0.8 of a core during the
  load (the first limit under admission); none of the 62 runs needed that.
  The candidate's entry above has what became of that guard.
- On the free-threaded build the encoder's tests under concurrent mutation
  (values replaced, fields moved and removed, nested lists and dicts
  changed) are part of the suite above and of those repeats.
- The sanitizer workflow's steps, run locally with its flags against CPython
  3.13.18: AddressSanitizer with leak detection on the codec, FFI and loop
  crates (49 tests) and on the server crate (265), ThreadSanitizer on the
  three crates (49), and the Miri tests of the FFI crate (4) and of the
  codec's scanner (1). No report and no failure.

### Limits

- Nothing here was run on macOS or Windows.
- The throughput figures are from one four-core machine with its load
  generator on the same cores. They show direction and size, not acceptance.
- The benchmark that raised these was not re-run; its `checksum_work`
  function is not in this repository, and the shared-table function above is
  a stand-in for it.
- The encoder's new path was not run under ThreadSanitizer. The sanitizer
  workflow builds against CPython 3.13, which does not compile it.
- The formal M0 performance gate was not run and remains open.

## 12 November 2026: review of the collection accounting

The change in the next section was reviewed after it merged. Its repair is
right. 1.0.0rc5 assumed the young count and the raised threshold always move
together, which holds only while no collection runs; after one, the body's
objects are promoted, the count is reset and the threshold stayed raised.
Retiring every grant at the start of a collection, and giving each grant the
epoch it was made in, is what that needed.

**Checks made on the merged change** (`54573ae`, Linux x86_64, wheels built
from it):

- Its 21 allowance tests pass on CPython 3.12, 3.13.18, 3.14.6 and
  free-threaded 3.14.6, and passed 105 further runs with every core occupied
  (30 on each of the first three, 15 on the last).
- Its five regression tests fail against the published 1.0.0rc5 wheel from
  PyPI, in all 14 of their subtests, on CPython 3.13.18.
- The tests that read a grant in flight would fail if an unrelated collection
  landed in between. On CPython 3.13 the young count reaches at most 15,649 in
  any of them, against their threshold of 50,000.
- Six client threads sending bodies of 20 to 1,000 items to sync, async,
  failing and retaining handlers, with a threshold of 700 and explicit
  collections in a tenth of the sync requests: about 11,000 requests and
  6,000 collections a run, on CPython 3.12, 3.13 and 3.14 and both event
  loops. At each of 20 to 24 pauses with nothing in flight the threshold was
  the base and nothing was granted; no error, no thread left running.
- The hook costs about 550 ns a collection (93 ns to 643 ns for an empty
  young collection on CPython 3.13).

**What the review found, and what was done.**

- *A free-threaded build with its GIL on.* The allowance was switched on by
  `sys._is_gil_enabled()`, which is true on a free-threaded build started
  with `PYTHON_GIL=1` or after an extension re-enables the GIL. That build
  still has its own collector, which does not start a collection on the
  young count alone: with a threshold of 2,500 a bare interpreter allocated
  15,360 cyclic lists before one ran, and the test server's 32,768 started
  none. Two allowance tests failed there, one of them from 1.0.0rc5. The
  allowance now follows the build: on a free-threaded one nothing is
  measured and neither the threshold nor `gc.callbacks` is touched, GIL on
  or off. With the GIL on, an allowance had been made there since 1.0.0rc5.
- *Installing the hook during a collection.* The hook was inserted at the
  front of `gc.callbacks`. CPython walks that list by index while a
  collection's callbacks run, so an application callback that let another
  thread in during "start", while that thread installed the hook, was called
  again for the same phase: it saw start, start, stop. The hook is now
  appended. It is then reached by the walk already under way, which also
  retires a grant made in between.
- *A status that said enabled.* `_gc_allowance()` reported the setting, not
  whether bodies were measured, and the change added a reason for them not
  to be: `gc` functions replaced before the first server starts. The status
  now reports what is measured, and such a server logs a warning that
  `gc_allowance='body'` has no effect. A free-threaded build, where the
  setting is documented to do nothing, logs nothing.
- *Text that described 1.0.0rc5.* `App.run`'s docstring and the
  `--gc-allowance` help still said the threshold stays raised for as long as
  the request runs, and the changelog listed as fixed a fault no release had
  (a finished request reducing a newer one's allowance, which only
  retirement makes possible). All three are corrected.
- *Paths with no test.* The hook being removed and put back, replaced `gc`
  functions, and an untouched callback list on a free-threaded build each
  have a test now, the last also with the GIL on.
- *Evidence that is not here.* The eight probes and the benchmark harness of
  the next section are not in this repository, only their hashes. Its report
  says so now. What the repository can re-run is the five regression tests.
- *A guard described as reachable.* The comment in `apply` said that reading
  the threshold or building a tuple can start a collection. On CPython 3.12
  to 3.14, free-threaded included, a collection starts only at the eval
  breaker: one C call that made 40,000 lists was followed by its collection,
  not interrupted by it. The comparison is kept, as a defence against an
  interpreter that collects inside an allocation, and the comment says that.
- *Names with two meanings.* `serial` had come to mean both "has the GIL"
  and "the gc functions are the interpreter's own", and `collecting` named
  both a function and a field with different senses. The first is now
  `usable` and the function `measuring`; the field keeps its name.

**Validation of the changes.** Wheels built from this tree, on Linux x86_64:

- `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` on CPython 3.13.18: 306
  Rust tests (2 ignored), 1,179 Python tests (9 skipped), 66 harness tests
  (1 skipped).
- Rust workspace and Python suite on CPython 3.12 (306; 1,179 with 9
  skipped), 3.14.6 (306; 1,179 with 9 skipped) and free-threaded 3.14.6 (305;
  1,179 with 28 skipped).
- `tests/python/test_gc_allowance.py`, now 25 tests. On CPython 3.12,
  3.13.18 and 3.14.6, 23 run and the two for a free-threaded build are
  skipped. On free-threaded 3.14.6, 4 run and 21 are skipped, the same with
  the GIL off and with `PYTHON_GIL=1`; before this change the run with
  `PYTHON_GIL=1` failed four subtests of two tests.
- That module repeated with every core occupied: 30 runs on each of CPython
  3.12, 3.13 and 3.14, and 15 on free-threaded 3.14 with the GIL off and 15
  with it on. None of the 120 failed.
- Against a build of `54573ae`, the new test for the hook's installation
  fails with `['start', 'start', 'stop'] != ['start', 'stop']` and the one
  for replaced `gc` functions with `[True, 0] != [False, 0]`. The test that
  removes the hook passes there too: that path worked and had no test.

**Limits.**

- Removing the hook, replacing `gc.callbacks` or calling `gc.freeze()` during
  a request still leaves a threshold raised until the next large body or the
  request's end, as the guide says.
- An application callback that reads the threshold during "start" now runs
  before the allowances are retired and sees the raised value.
- Nothing here was run on macOS or Windows; the pull request's checks cover
  them.
- The formal M0 performance gate was not run and remains open.

## 12 November 2026: retire body allowances when the collector resets its budget

The published 1.0.0rc5 wheel retained a body's GC allowance until its request
ended, even after a collection reset the young allocation count. With a base
threshold of 2,500 and a live 1,000-item typed body, an explicit collection left
the threshold at 6,475 with a 3,975-object allowance. Subsequent waves of
unreachable cyclic lists therefore received extra allocation budget. Both the
asyncio and Bessemer event loops reproduced delayed collection; this probe did
not measure RSS growth or an out-of-memory failure.

The correction retires existing grants at the start of each collection and
restores the application's threshold base. Grants carry a collection epoch, so
an older request ending cannot subtract a newer request's allowance. New grants
are suspended between Bessemer's start and stop hooks. Threshold reads and
argument allocation run outside the state mutex; state changes during those
operations invalidate the pending update. The public API, configuration names,
`body` default and `none` option are unchanged; no dependency was added.

Five new regression tests cover explicit collection of generations 0, 1 and 2
with the body still live; automatic collection through ordinary cyclic
allocations; an application-selected threshold; the exception being handled;
and overlapping requests across a collection, including release of an old
request while a newer grant remains active. Each exercises both event loops
where the native loop is available. Existing allowance and cleanup tests remain
in place.

Applications must keep the collection hook installed and use `gc.freeze()`
before serving requests. Mid-request freezing and manipulation of global GC
functions or callbacks are outside the immediate restoration guarantee; see
[the application guide](application-api.md#large-request-bodies-and-the-garbage-collector)
for the `gc_allowance="none"` alternative.

**Validation on macOS arm64, using installed wheels:**

- The release-built CPython 3.13.18 wheel passed
  `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`: 295 Rust tests passed
  (2 ignored), 1,151 Python tests passed (24 skipped), and 63 benchmark
  harness tests passed (3 skipped), plus formatting, Clippy and Ruff.
- The 21-case GC module passed six separate runs on that installed wheel:
  20 passed and one GIL-disabled-only case skipped each time. The three
  collection/overlap regressions exercised before the correction failed
  against the published RC5 wheel.
- An unoptimised compatibility wheel on CPython 3.12.16 with Pydantic
  2.10.6 passed the same 20 tests with the same one skip. A separately built
  free-threaded 3.14.7 compatibility wheel passed three applicable cases
  with 18 GIL-only cases skipped, with the GIL confirmed disabled before
  and after. A fresh-process guard check confirmed enabling the option
  neither installed a callback nor changed thresholds without the GIL.
- The original eight isolated collection probes now produce one young
  collection in each of three allocation waves on both loops, with both
  the default and `none`, after explicit and ordinary automatic collection.
  All requests still held their complete bodies and all probes exited zero.
  The probes are not in this repository; `receipts.json` holds their hashes.

**Matched local performance:** 34 samples and 1,675,038 successful measured
responses. Large typed echo medians were 1,165 requests/sec for the correction,
1,092 for published RC5 and 750 for RC4; median paired ratios were 1.0757 and
1.5789 respectively. The small JSON/typed-echo paired ratios versus RC5 were
1.0691/0.9629, with ranges crossing parity. The shared Mac had 89–97% median
host CPU across groups, so these are observations rather than causal speed
or regression proof. All Bessemer samples had zero errors; FastAPI's large-body
ratio is withheld after 229 timeouts. Every server session cleaned up without
fallback signals or surviving tracked processes. The correction was measured
as a local release-built wheel, distinct from the published RC5 binary.

[Benchmark report and machine-readable receipts](../benchmarks/results/2026-11-12/gc-collection-accounting/report.md).
Formal M0 and production-cost acceptance remain open; these local checks do
not replace Linux production qualification.

## 11 November 2026: the 1.0.0rc5 candidate

1.0.0rc5 is 1.0.0rc4 with the large-input work described two sections below,
merged as `9ed25fb`. Between the `v1.0.0rc4` tag and this candidate the
server, the crates and the Python package differ in that work and the
version declaration, and nothing else: nine files with 814 lines added and
43 removed, and the one line in `__init__.py`. The workflows also install
their packages differently (next section), which changes what CI does and
not what is published.

**What changes for an application on 1.0.0rc4.**

- On an interpreter with the GIL, `gc.get_threshold()[0]` is higher while a
  request is being served whose body of 4 KiB or more Bessemer parsed for a
  Pydantic model, by the number of containers the parse allocated. It
  returns when the request ends. `gc_allowance="none"` restores what
  1.0.0rc4 did.
- Typed request bodies are parsed in fewer steps. What they parse to is
  unchanged; the tests compare it with Pydantic's own result.
- `gc_allowance` is a new setting. Nothing was removed or renamed, and
  `tests/python/test_release_version.py` still pins `__all__` and the
  settings.

**Validation.** Wheels built from this tree with every version declaration
at 1.0.0rc5, on Linux x86_64:

- `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` on CPython 3.13.18: 306
  Rust tests (2 ignored), 1,170 Python tests (8 skipped), 66 harness tests
  (1 skipped). The 8 Python tests more than the last count are the
  installer's.
- Rust workspace and Python suite on CPython 3.12 (306; 1,170 with 8
  skipped), 3.14 (306; 1,170 with 8 skipped) and free-threaded 3.14 (305;
  1,170 with 20 skipped).
- The skips on CPython 3.13 are the forced-loop test without its variable,
  the free-threaded stress test, the test that no body gets an allowance
  without the GIL, the four Windows supervisor tests and one test that needs
  the optional `h2` package; in the harness, the framework matrix without
  FastAPI installed.
- The sanitizer workflow's steps: AddressSanitizer with leak detection on
  the three crates with `unsafe` code (48 tests) and on the server (258
  tests), and ThreadSanitizer on the three crates (48 tests), with no
  report; Miri, the four `bessemer-ffi` tests and the `bessemer-codec`
  scanner test.
- `scripts/release_version.py` reads 1.0.0rc5 from every declaration, and
  the suite's check that the installed package carries the repository's
  version passed on each interpreter.
- On GitHub's runners, on `3873802`: "Check and build", 10 jobs, passed; and
  a release dry run started by hand passed in all 12 of its jobs, which
  build the source distribution and the ten wheels and run the suite against
  each, with the two publishing jobs skipped as a dry run skips them.
- The new install step on those runners: Redis in 9 to 12 seconds in each of
  the four Linux jobs of both workflows, and the performance workflow's
  step, which installs Valgrind and downloads the load generator, in 12 to
  15 seconds in each of its six jobs.
- GitHub's status page reported a major outage of Actions at 20:48 UTC; the
  records of this branch's runs stopped changing at 20:17 and moved again at
  21:01. A first dry run and a performance run, both on `f5bd126`, were
  caught by it: every
  build, install and test step passed in all 11 and all 6 jobs, the
  performance run's instruction gate included, and each job then failed or
  was cancelled at its artifact upload. A check run on the branch head was
  marked failed with nine of its jobs never started. That run was re-run
  once and the dry run started again; those are the two passes above.

**Not done.**

- The performance workflow has not finished cleanly on this branch: its one
  run passed its gate and then lost its artifact upload to the outage. The
  pull request that carries this candidate runs it again.
- The formal M0 performance gate was not run and remains open.
- The macOS worker-scaling plateau reported in the comparison of 1.0.0rc4
  with 1.0.0rc3 was not looked at; it cannot be reproduced on Linux.
- Nothing was measured for speed on free-threaded Python, macOS or Windows.
  The figures for the large-input path are from one shared Linux host, one
  worker and one connection.

**Releasing.** Merging the version change to `main` starts the release run,
which builds and re-tests every artifact and then waits for approval of the
`pypi` deployment before anything is uploaded ([releasing](releasing.md)).

## 11 November 2026: package installs in the workflows

The push of `02800b8` ran "Check and build", and all four Linux jobs failed
at "Install Redis for shared rate limit tests" before a test had run. From
16:06 until at least 16:13 UTC the runners could not resolve
`azure.archive.ubuntu.com`, `archive.ubuntu.com` or `security.ubuntu.com`,
while `packages.microsoft.com` answered in the same step. `apt-get update`
took 3 minutes 20 seconds over it and still exited 0; `apt-get install` took
as long again and exited 100. The same jobs passed on the same commit when
the pull request opened two and a half hours later, and again on a re-run.

The step was `apt-get update && apt-get install` on one line. The release
workflow's Linux wheel job had the same line, and the performance workflow
installed Valgrind the same way. All three now call
`scripts/ci_apt_install.sh`:

- An index refresh is limited to 45 seconds and a download to 90, so a
  resolver that hangs costs a little over two minutes an attempt, not
  nearly seven.
- A refresh that fails does not end the attempt. The index on the runner
  still works while the mirrors hold the versions it names.
- When the runner's mirrors fail, the packages are tried from
  `mirrors.edge.kernel.org`, which shares neither a domain nor servers with
  Ubuntu's hosts. apt checks that mirror's index against Ubuntu's archive
  key and each package against the index, so the mirror is relied on to
  answer, not to be honest. The fallback reads an index of its own and
  leaves the runner's as it was.
- Attempts repeat for five minutes, 15, 30 and then 60 seconds apart. Then
  the step fails and says that no test has run.
- Downloading and installing are separate. The install needs no network and
  has no time limit, because interrupting dpkg leaves packages half
  configured.

A cache of the packages was considered and left out, for two reasons found
on the way. apt takes a file already in its archive directory when the size
matches, without checking the hash: with one byte of a downloaded package
altered, apt reported nothing to fetch. A cached package would therefore
need verifying before apt saw it. And restoring a cache in the release
workflow's wheel job would let any job able to write the repository's caches
place files in the job that builds what is published.

Validation, on Ubuntu 24.04 with apt 2.8.3, as root, against the real
archive:

- A package not yet present is installed; a second call finds it installed
  and contacts nothing.
- With the configured mirror refusing connections, the fallback supplied the
  package and the install that followed fetched nothing (28 seconds, most of
  it the fallback's index).
- With every mirror refusing, two attempts and then a failure, nothing
  installed.
- With every connection accepted and never answered, the limits (5 seconds
  in that run) ended each apt call, no apt process was left behind, and the
  step failed the same way.
- `tests/python/test_ci_apt_install.py`, 8 tests on Linux with stand-ins for
  `apt-get`, `dpkg` and `sleep`: one request to a working archive; nothing
  asked when the packages are installed; the fallback, and the install
  reading the fallback's index; a failed refresh; repeated attempts with
  their pauses; the deadline; no fallback when none is configured; no
  packages named. Each of five deliberately broken copies of the script
  fails at least one of them.

Limits:

- If nothing can be reached for more than five minutes, or Ubuntu's hosts and
  the fallback are both down, the job still fails.
- The fallback is for amd64 runners only.
- The fallback has run against the real mirror from this container, not from
  a GitHub runner. After this the stand-in tests are what exercise it.
- The image build installs its own packages from Debian's archive inside
  `docker build` and is unchanged.

## 11 November 2026: the large-input path

1.0.0rc4 was published from `add3380` on 10 November. Its comparison with
1.0.0rc3 put the large typed echo last among the workloads that improved, so
that path was profiled. This section is the profile, what was changed, and
what was measured. The changes are in 1.0.0rc5.

**Workload.** `POST /echo` of `benchmarks/compare/bessemer_app.py`,
`echo(order: Order) -> Order`, with a body of 1,000 items: 69,403 bytes in,
60,403 out. One worker, one keep-alive connection, CPython 3.13.18, Pydantic
2.14.3, on a shared 4-core Linux x86_64 host.

**Method.** User-space instructions of the worker under Callgrind, counted
over 60 or 120 requests after a warm-up. The native parse alone is counted
with collection switched on only inside `bessemer_codec::model::parse_model`,
over 50 calls. Timed runs alternate the two builds, 4,000 requests each, and
take the worker's CPU from `/proc`. Counts differ by about 1% between the two
hosts this was done on, so each comparison below is from one host.

**Where a request went in 1.0.0rc4.** Of about 10.0M instructions:

| Part | Share |
| --- | --- |
| Native parse, more than half of it building Python objects | about 50% |
| Native encode of the response | about 17% |
| The cyclic garbage collector | about 17% |
| Freeing the request's objects | about 13% |
| Transport, copies and the bridge | about 5% |

The collector's share was found by switching it off: 10,108,382 instructions a
request with it, 8,382,252 without. The kernel's side is small: about 9
`recvfrom` and 1 `writev` a request, and 46 microseconds of system time
against about 1,200 of user time.

**The collector.** Parsing that body allocates 4,004 container objects (an
instance, its dictionary, its field set and its tag list for each item, and
the same four for the order), which is twice Python's young threshold of
2,000. Since Python 3.12 a collection runs when the interpreter next checks
for pending work, so each request ran exactly one, straight after its parse,
over objects that all belonged to the request and could not be freed.

While a request holds objects its body's parse allocated, the young threshold
is now higher by their number, and it comes back down when the request
finishes (`src/gc_allowance.rs`). The number is the collector's
own count across the parse, which runs no Python code: 3,849 for this body,
fewer than the 4,004 allocated because lists and dictionaries taken from the
interpreter's free lists were counted when they were first made. Inside a
handler `gc.get_threshold()` read `(5849, 10, 10)`, and `(2000, 10, 10)`
again once the response had gone. Bodies under 4 KiB are not measured, and a
parse that allocated fewer than 512 containers gets no allowance, so a small
request makes no call into `gc` at all.

This is done only where the interpreter has its global lock. Without it other
threads allocate, free and collect while a body is parsed, so the count across
the parse is not the parse's own; on free-threaded Python no body is measured
and the threshold is never touched.

The threshold remains the application's. Each adjustment reads it first; a
value other than the one last set here is taken as the application's new base.
A zero threshold stays zero, and nothing is measured while collection is
disabled. `gc_allowance` is a new, additive server setting (`App.run`,
`bessemer run --gc-allowance`, `BESSEMER_GC_ALLOWANCE`, `[tool.bessemer]`):
`body` by default, `none` to leave the threshold alone.

**The parser.** Four changes to how `bessemer-codec` builds models from bytes:

- The three Pydantic attributes of a new instance are written through their
  slot members, found once when the plan is compiled, with `PyMember_SetOne`.
  The generic attribute set looked each name up on the type for every
  instance. A class without the three slots, a class that shadows one, and an
  instance its own `__new__` returned as another type keep the generic set.
- A list's items wait on one stack shared by every list being read, and the
  list is created at its final length. A model's field slots are in the
  parser's frame up to eight fields. Putting the slots on the shared stack
  too was tried and cost more than the allocation it saved.
- A one-character string is the interpreter's own, as `json.loads` gives.
- A decimal of at most fifteen digits with no exponent is converted in the
  pass that reads it: its digits as an integer and the power of ten are both
  exact doubles, so one division rounds correctly. The standard library's
  parser read the text a second time, and still does for anything longer.

**Dependencies looked at and left.** The request was also to replace slow
dependencies where that would pay. Most of this path is already this
project's own code (the JSON parser, the model builder and encoder, the
HTTP/1 transport and the event loop). Float parsing was the one replacement
that paid. Not changed:

- Building each instance's dictionary and field set is now the largest cost
  (`PyDict_SetItem` alone is about 13% of the parse). CPython has no faster
  supported way to build a dictionary from known keys; the private ones
  change between minor versions.
- Writing the three slots straight into the object, without
  `PyMember_SetOne`, would save about 1% of the request for unsafe writes
  into object memory.
- The float formatter (`zmij`) and the encoder's float cache were measured
  and are not where the time goes.
- Reading a string's bytes without `PyUnicode_AsUTF8AndSize` would save
  about 1% and needs separate code for CPython 3.14.

**Results.** Instructions, from one host:

| | 1.0.0rc4 | Now | Change |
| --- | ---: | ---: | ---: |
| Native parse of the body | 5,141,661 | 4,273,293 | -16.9% |
| Request, Rust loop | 10,105,493 | 7,435,155 | -26.4% |
| Request, Rust loop, `gc_allowance=none` | 10,105,493 | 9,152,129 | -9.4% |
| Request, asyncio loop | 10,096,376 | 7,580,498 | -24.9% |
| 20-item echo (1,313 bytes), Rust loop | 185,822 | 165,418 | -11.0% |

Timed, on the same host, builds alternated:

| | 1.0.0rc4 | Now |
| --- | --- | --- |
| 1,000 items, Rust loop, requests a second (6 runs each) | 662 to 777 | 987 to 1,126 |
| the same, worker CPU a request, microseconds | 1,082 to 1,245 | 712 to 802 |
| 1,000 items, asyncio loop, requests a second (3 runs each) | 590 to 647 | 766 to 874 |
| the same, worker CPU a request, microseconds | 1,360 to 1,452 | 949 to 1,072 |
| 20 items, Rust loop, requests a second (3 runs each) | 10,755 to 10,783 | 11,103 to 11,281 |
| the same, worker CPU a request, microseconds | 53 to 54 | 49 to 51 |

An earlier set on another host, before the decimal change, gave 810 to 853
and 1,159 to 1,229 requests a second for the first row. The timed runs and
the `gc_allowance=none` row were taken before the two faults below were
fixed; the other instruction counts are from the final build, and moved by
less than 1% with the fixes.

**Two faults found by repeating the tests.** The first version passed the
suite on all four interpreters and then failed when its tests were repeated
with every core occupied, on free-threaded 3.14 only: 3 of 40 rounds hung
and 1 failed, and with four more processes spinning nearly every round did.

- **An allowance built and thrown away.** A parse that had allocated too few
  objects to earn an allowance still constructed the allowance value and
  dropped it at once (`bool::then_some` evaluates its argument whether or not
  it is used), and dropping one gives its amount back. With the GIL that took
  two or three objects off the allowance of any request in flight at the
  time. Without it, a collection in another thread could make the measured
  count negative, and giving back a negative amount added a grant of 18,793
  that nothing ever returned: every later test saw the threshold raised by
  it. The value is now built only once it has been granted. A test holds one
  request's allowance while long bodies of few objects are parsed and checks
  it is unchanged; on the earlier build it failed with `3844 != 3846`.
- **Release tied to deallocation.** The allowance was given back when the
  request's invocation object was freed. That object can outlive its request:
  it can wait in a reference cycle for the very collection the allowance puts
  off. It is now given back where the request is finished, and freeing the
  object is only the backstop.

The same runs showed that the measurement itself cannot be trusted without the
GIL, which is why the allowance is made only with it.

**Validation.** Wheels built from a clean tree for each interpreter, on Linux
x86_64, after those fixes:

- `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` on CPython 3.13.18: 306 Rust
  tests (2 ignored), 1,162 Python tests, 66 harness tests.
- The Rust workspace and the Python suite on CPython 3.12 (306 and 1,162),
  3.14 (306 and 1,162) and free-threaded 3.14 (305 and 1,162).
- The sanitizer workflow's steps: AddressSanitizer with leak detection on the
  three crates with `unsafe` code (48 tests) and on the server (258 tests),
  and ThreadSanitizer on the three crates (48 tests), with no report; Miri,
  the four `bessemer-ffi` tests and the `bessemer-codec` scanner and parser
  test.
- `tests/python/test_gc_allowance.py`, on both event loops. With the GIL, 15
  tests: the threshold rises for a large body's request and returns after it;
  a small body changes nothing; five large requests start no collection with
  the allowance and at least five without it; a failing handler, an invalid
  body, a request that times out, an awaiting handler whose client leaves and
  a blocked sync handler whose client leaves all give the allowance back; two
  requests in flight each have their own; a long body of few objects leaves
  another request's allowance alone; a threshold set by the application
  becomes the base; a zero threshold and a disabled collector are left
  alone; the setting switches it off and is validated. Without the GIL, 3:
  no body gets an allowance and the threshold does not move.
- Those tests repeated 40 times with four other processes spinning: 40 of 40
  on CPython 3.13 and 40 of 40 on free-threaded 3.14. Repeated again with
  the model parsing tests while the sanitizer builds ran: 40 of 40 on each of
  CPython 3.12, 3.13 and free-threaded 3.14.
- New codec tests: slot members for a slotted class, a subclass, a shadowed
  slot, a read-only property, a plain class and a class whose `__new__`
  returns another type; lists of 0 to 300 items nested and side by side; one-
  character strings; and the decimal conversion bit for bit against the
  general parser over 4,000 generated values of 2 to 18 digits.

**Limits and gaps.**

- Only a body Bessemer parses natively for a route's Pydantic model is
  covered. A body the handler reads with `await request.json()`, a model a
  handler builds for its response, and anything Pydantic validates in Python
  allocate while Python runs and are counted as before.
- An application that saves `gc.get_threshold()` inside a handler and
  restores it later would make an allowance part of its base. The API guide
  says so. Thresholds set at start-up are unaffected.
- A long request that frees its body's objects early keeps its allowance
  until it ends, so that many more containers can be allocated before the
  next collection.
- A request that never reached the point where it is finished, and whose
  invocation object was never freed either, would leave the threshold raised.
  The tests above cover the ways a request ends, not every one there could
  be.
- The setting is process-wide: two servers in one process share it.
- Free-threaded Python gets no allowance, so a large body there costs what
  it did. Nothing was measured there.
- One shared host, one worker, one connection. Instruction counts leave out
  the kernel. Nothing was measured on macOS or Windows.
- Building and freeing the request's Python objects is now about three
  quarters of what is left, and is CPython's cost more than this project's.
- The formal M0 performance gate was not run and remains open.

## 10 November 2026: the 1.0.0rc4 release runs

Two release runs for 1.0.0rc4 ended without publishing; neither uploaded
anything, and no `v1.0.0rc4` tag exists. Each turned up a race that the
pull-request checks had passed over, and repeating the suite afterwards
turned up five more tests that could fail without a fault in the server.

- **A background-task ordering test.** After the merge that bumped the
  version, `test_background_on_handler_and_middleware_responses` failed once
  in the job that forces the stock asyncio loop. It asserted the order of
  two different requests' background tasks, which run on pool threads after
  each response is delivered and are not ordered against each other. The
  same assertion failed on a build of `c941741`, before the release
  candidate's changes (3 of 4 loops within 150 runs each, four loops in
  parallel). The test now waits for the first task before the second
  request: 0 failures in 600 runs under the same load.
- **`Supervisor.bound_address` read during shutdown.** The second run's
  macOS arm64 CPython 3.13 wheel job failed in
  `test_new_connections_are_refused_once_shutdown_starts` with `OSError:
  [Errno 9] Bad file descriptor`. Shutdown closed the listener and then
  cleared the attribute; a reader on another thread between the two called
  `getsockname()` on a closed socket. Reproduced on Linux against the
  installed 1.0.0rc4 wheel by reading the property without a pause while the
  supervisor stopped: 5 of 60 rounds raised the same error. Shutdown now
  clears the attribute before closing, and the property takes the listener
  once and reads `None` when it is closed. The property is read only by the
  test suite; nothing in the serving path used it. The listener close, and
  with it the race, was added after 1.0.0rc3, so no published release has
  it.

Both races were in tests and code written for this release candidate, and
the pull-request checks passed over each of them: every check is one run, and
a race that loses once in a few hundred runs passes most of them.

Validation of the supervisor fix, on Linux x86_64 against wheels built from
this tree:

- The probe above on CPython 3.13.18: 300 of 300 rounds read the address
  cleanly. The new test fails on the 1.0.0rc4 wheel that failed in the
  release run, with the same `OSError`.
- `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` on CPython 3.13.18: 302
  Rust tests (2 ignored), 1,143 Python tests (7 skipped), 66 harness tests
  (1 skipped).
- The supervisor tests with the harness polling every 100 microseconds
  instead of every 10 ms, so a read that is wrong for a few microseconds is
  about a hundred times easier to hit: 60 rounds each on CPython 3.13 and
  free-threaded 3.14. One round failed, for the reason below; none on a
  supervisor state read.
- The 94 tests added since 1.0.0rc3, 30 rounds each on CPython 3.13 and
  free-threaded 3.14 with the four loops above running at once: no failure.

The one failing round was `test_worker_group_descendants_are_killed_after_leader_exit`
and is specific to unbuffered output. With `PYTHONUNBUFFERED=1`, which this
container and the project's image set and the CI workflows do not, `print()`
writes the text and the newline separately; the C subreaper harness shares
the pipe and its line landed between the two. The two probe lines are now
single writes.

The whole Python suite was then repeated on CPython 3.12, 3.13, 3.14 and
free-threaded 3.14 at once, five rounds each. Eighteen of the twenty rounds
passed; the other two failed in the same test:

- **A pool thread counted as waiting too early.**
  `test_threads_start_as_needed_and_take_the_name_prefix` made two calls one
  after the other and asserted that one thread had been started. A result
  reaches the caller before its thread is back at the queue, and a call
  submitted in between starts another thread, which is what the pool should
  do. The test predates 1.0.0rc3. Measured apart from the suite, with nothing
  between the two calls (the test's path on macOS and Windows, where it reads
  no `/proc` entry in between): a second thread started in 349 of 20,000
  rounds on CPython 3.13, 12 on 3.12 and 10 on free-threaded 3.14. The native
  pool now reports how many of its threads are waiting (`threads_idle`, for
  tests, like `observer_checks`), and the test waits for that before each
  step. With the wait: 0 of 20,000 rounds on each of the three, and the test
  itself 0 failures in 2,000 runs on each of the four interpreters.

`BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` on CPython 3.13.18 with that
change: 302 Rust tests (2 ignored), 1,143 Python tests (7 skipped), 66
harness tests (1 skipped).

Those rounds were mostly waiting, not competing: four suites at once took no
longer than one. The suite was repeated again on the same four interpreters
with four more processes spinning, so that every core was occupied. Its
rounds failed three tests, none a fault in the server:

- **A startup budget too small for a busy host.**
  `test_replacement_confirmation_is_not_charged_to_startup_budget` gave a
  worker 0.3 s to start a Python interpreter and report ready. The
  replacement missed it once with every core occupied (CPython 3.14). The
  budget is now 1.0 s and the worker's heartbeat 1.3 s, which keeps what the
  test is about: a confirmation later than the budget. Under the same load
  the changed test passed 40 of 40 runs; so did the old one, so that
  failure was rare even here.
- **A batch-deadline test that no longer set up its batch.**
  `test_work_whose_deadline_passed_while_the_batch_ran_does_not_start`
  failed on free-threaded 3.14 with the asyncio layout: all three marked
  requests ran. Since 6 November it blocked the loop for 0.5 s with a
  request timeout of 0.3 s. On the asyncio layout requests are read on
  another thread, so in ordinary timing every request, `/hold` included,
  had expired before the loop collected them, and the test passed without
  `/hold` running (measured: no handler ran, five `504`s). Under load the
  marked requests arrived late enough to be collected unexpired while
  `/hold` was not, and ran, correctly. A first repair made the timeout 1.0 s,
  longer than the block, gave `/hold` 0.1 s of head start and asserted that
  it ran. That passed 30 of 30 runs under the same load, and then failed
  once in the final pass below: a client thread was starved for longer than
  the block and its request was read after `/hold`. It also still could not
  see the fault on the asyncio layout, where the timeouts are answered
  while `/hold` blocks the loop and the assertion ran before the marked
  requests could have started.

  The test now sends every request from the test thread, so the order they
  are sent in is the order they reach the server; blocks the loop on an event
  it sets once they are sent, not for a fixed time; and asserts only after
  `/hold` has returned and a later request has been served, when the loop is
  past the rest of the batch. Checked against a build with the invoker's
  three deadline checks removed: this version fails on both event loops with
  all three marked requests run; the previous one failed on the Rust loop
  only. With two of the three removed both pass, so the check after argument
  parsing alone stops expired work. Under the same load: 40 of 40 runs on
  CPython 3.13 and on free-threaded 3.14.

- **A shutdown budget too small for three lanes.**
  `test_shutdown_finishes_sessions_on_every_lane` set a graceful timeout of
  0.1 s, which is first how long the drain waits for the open WebSocket
  sessions and then how long the three lane threads have to finish them and
  stop. Unloaded that takes about 16 ms on free-threaded 3.14; with every
  core occupied it was missed once there. The timeout is now 0.5 s. 40 of 40
  runs on CPython 3.13 and free-threaded 3.14.

In all, that pass was 16 rounds, four on each interpreter, the suite taking
about 245 s on the GIL builds and 365 to 400 s on free-threaded 3.14 against
about 210 and 227 s unloaded. Twelve rounds passed. The four that failed
were the three tests above: the startup budget once, the lane shutdown once,
and the batch-deadline test in both free-threaded rounds that still ran its
old version. No other test failed in those 16 rounds or in the 20 before.

A final pass on the tree with those fixes: the full check on CPython 3.13.18
(302 Rust tests with 2 ignored, 1,143 Python tests with 7 skipped, 66 harness
tests with 1 skipped), then two more rounds on each interpreter with every
core occupied. All six rounds on CPython 3.12, 3.13 and 3.14 passed. One of
the two free-threaded rounds failed two tests: the batch-deadline test, as
described above, and

- **A pool asked whether it had let go before its thread had.**
  `test_idle_pool_does_not_retain_the_first_request_context` checked, right
  after a call's result arrived, that the pool no longer referred to the
  request's context. The thread that ran the call lets go a moment after the
  result is delivered, and without the GIL an object last released by
  another thread is freed later still. The test now collects and looks again
  for up to five seconds. With every core occupied the old test failed 17 of
  2,000 runs on free-threaded 3.14 and 1 of 2,000 on CPython 3.13; the new
  one failed none of 2,000 on either.

The last pass, on the tree with every fix above: the full check on CPython
3.13.18 again, with the same counts, and two more rounds on each interpreter
with every core occupied. All eight rounds passed, the two free-threaded ones
included.

Limits of this evidence: the repeat runs are on one shared 4-core Linux
host. They do not reproduce a macOS or Windows runner, and 60 clean runs of a
test rule out a failure rate of a few per cent, not one in a thousand.
Several tests still depend on a deadline of about a second being met by a
process that is scheduled in time. Every failure after the first two came
from making the host busier than any CI run has been, and most were on the
free-threaded build. Each pass but the last found something, and eight clean
rounds do not show that nothing is left.

## 10 November 2026: review before 1.0.0rc4

A review of everything merged since the last one (`794ea7a..c941741`: the
finite-backlog and model-response changes, the slow-client limits and their
resource-lifetime follow-up), before cutting the fourth release candidate.

Found and fixed:

- **Upload capacity waited on Python's garbage collector.** Since the
  follow-up below, a spool slot and its disk bytes are held until the file's
  last reader closes. A reader that Python has let go of but not yet freed
  kept them, and nothing started a collection: a refused upload runs no
  Python. Reproduced on `c941741` with `--max-in-flight 2`: two requests
  whose handler kept a caught exception in a local variable (a frame and
  traceback cycle) made every later upload answer `503 Upload capacity is
  full`; four more attempts were refused and it recovered only after
  another route called `gc.collect()`. A refusal for upload capacity now
  asks Python for a collection on the blocking pool, at most once a second,
  doubling the wait up to 64 s while collections free nothing. Readers the
  application still holds are untouched.
- **A failing sync call left a reference cycle.** Two sync upload handlers
  that raised were enough for the same refusals: the awaiting frame kept
  the future, which kept the error, whose traceback kept the frame. The
  frame now forgets the future (`Worker._call_sync`), the thread-side
  wrapper forgets the error, and the executor's `submit` wrapper no longer
  closes over its future (`_threads._run_submitted`). On GIL builds the
  upload is then freed with its last reference.
- **The pool's growth observer was woken for every job.** The observer
  added with the finite-backlog change needs only its backlog and CPU
  windows and a wake at shutdown. It now keeps its own clock.
- The changelog had no entry for the finite-backlog and model-response
  changes, and the send-floor text said a WebSocket follows the per-response
  rule, which an upgraded connection never resets.

Reviewed and left alone: the response-model dictionary scan keeps borrowed
values across the encoding of earlier fields, which is sound only because
the encoder runs no Python code with the GIL held (it makes no calls into
the interpreter beyond one decrement, and the free-threaded build keeps its
snapshot path). A blocked write that is abandoned leaves `SendDeadline`'s
stall for the next operation to inherit; no caller does that today. The
macOS failure on `main` after #116 was a supervisor test that polled a
transient state (`test_reload_requested_during_a_rolling_cycle_runs_another`);
the follow-up had already fixed it.

Validation actually run, on one shared four-core Linux x86_64 host:

- The new upload tests fail on a wheel built from `c941741` (three
  failures) and pass on this tree on both event loops.
- Saturated adaptive pool, 300,000 trivial jobs submitted faster than eight
  threads take them, `c941741` and this tree alternated eight times on a
  quiet machine: CPU time 6.84 to 8.90 s against 5.50 to 6.60 s (medians
  about 7.6 and 6.1), voluntary context switches 588k to 753k against 452k
  to 552k, wall time 3.67 to 4.62 s against 3.39 to 4.04 s. The observer
  looked at the queue 170 to 202 times a run instead of about twice a job.
  An earlier comparison that showed a tenfold difference was made on a
  loaded machine and was wrong: the build from before the observer existed
  measures the same as this tree when the machine is quiet.
- `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` on a CPython 3.13.18 wheel
  built from this tree and installed: formatting, Ruff, Clippy with warnings
  denied, **302 Rust tests (2 ignored), 1,142 Python tests (7 skipped) and
  66 harness tests (1 skipped) passed**.
- The Rust workspace and the Python suite on each other CI interpreter,
  each with its own wheel: CPython 3.12.3 with Pydantic 2.10.6 (302 Rust,
  1,142 Python), 3.14.6 (302, 1,142) and free-threaded 3.14.6t (301,
  1,142). The first 3.14t run failed the new failing-handler test, which
  assumed reference counts free the upload at once; that is where the
  free-threaded limit below was found. The test now states what each build
  guarantees and the whole 3.14t suite passed when run again.
- The sanitizer workflow's steps: AddressSanitizer with leak detection, 302
  tests with no report; ThreadSanitizer on the three crates with `unsafe`
  code, 44 tests with no report; Miri, the four `bessemer-ffi` tests and
  the `bessemer-codec` scanner and parser test.

Remaining gaps and limits:

- The collection request is a valve, not a guarantee of prompt release. A
  full collection holds the GIL for as long as it takes, once per interval,
  while uploads are being refused. Capacity held by readers the application
  keeps, or by clients that have paused, is not affected by it.
- On free-threaded Python an upload that a failing sync handler leaves
  unclosed is not freed with its last reference: the object was last
  released by another thread. There the valve is what frees it, measured at
  about 0.3 s after the first refusal with two slots. Closing the upload in
  the handler avoids the wait on every build.
- The pool measurement is a microbenchmark of the pool alone on a shared
  host. It says nothing about request throughput.
- Not run on macOS or Windows here; CI runs both.
- The formal M0 performance gate was not run and remains open, for the
  reasons recorded below.

## 10 November 2026: resource-lifetime and qualification follow-up

Disk-spooled bodies now have a separate per-worker lifetime limit equal to
resolved `max_in_flight`. Waiting for a client still releases execution
admission, but the spool limit remains held until the last native file or
duplicated Python reader closes. The successful spool's disk-byte reservation
travels with that owner too. Blocking operations retain their guards during
cancellation, and an abandoned result closes before those guards are dropped.
A full spool limit returns `503` while unrelated routes remain available.

HTTP/1 send-floor accounting now spans the whole response: immediate writes
add byte credit without erasing prior blocked time, and producer waits do not
add blocked time or reset it. Completed responses reset their accounting.
HTTP/2 keeps its existing socket write-burst floor and independent stream
floor. A declined HTTP/1 upgrade closes after its ordinary response so the
fallback cannot carry accounting across unrelated keep-alive responses;
successful protocol upgrades remain supported.

The soak gate requires every sample to contain the complete original
PID/start-time population, with consistent counts and no duplicate identities.
Incomplete middle samples now fail. The rolling-reload regression blocks its
replacement's readiness explicitly before issuing the second reload, instead
of polling a transient internal state. Production supervisor code is unchanged.

The final installed macOS arm64 CPython 3.13.18 wheel passed
`BESSEMER_REQUIRE_NATIVE=1 BESSEMER_REQUIRE_AG_UI=1 ./scripts/check.sh`:
291 Rust tests passed (two ignored), 1,124 Python tests passed (15 skipped),
and 62 harness tests passed (four skipped), with formatting, Ruff and Clippy.
The native SHA-256 is
`3a2dbe066e0f5512e9f73c9806228ddab8585be22054d899492254f968663c1e`.
The separately built CPython 3.14.7 free-threaded wheel passed 17 focused
upload, admission and reload tests with no skips; the GIL was disabled before
native import and after the suite. Its native SHA-256 is
`1c0a0508b207957a785f3c31fe0852e0af672c1bdd59a26c24db57ffabbbee9a`.
The CPython 3.12 supervisor fixture group also passed 29 tests (two platform
skips). Tests cover HTTP/1 and HTTP/2 spool saturation/recovery, retained
Python readers, cancelled blocking output, ready-frame send floors, producer
waits, response boundaries, declined upgrades and incomplete soak samples.
Build identities and logs are retained under
`~/Library/Caches/bessemer-bench/review-fixes-2026-11-10/`.
Large-payload speed, Mac worker scaling and formal M0 acceptance remain open;
this repair adds no performance measurement or dependency.

## 10 November 2026: the two 10 November branches together

The finite-backlog and model-response changes (`cbc3787`, recorded under
9 November below) were merged into the branch that carries the three
sections that follow. The two touch different code; this record was the
only file both changed, and the merge needed no manual resolution.

Validation of the merged tree, on the same shared four-core Linux x86_64
host:

- `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` on an installed CPython
  3.13.18 wheel built from it: **291 Rust tests (2 ignored), 1,135 Python
  tests (6 skipped) and 59 harness tests (1 skipped) passed**.
- The Rust workspace and the Python suite on each other CI interpreter,
  each with its own wheel: CPython 3.12.3 with Pydantic 2.10.6 (291 Rust,
  1,135 Python), 3.14.6 (291, 1,135) and free-threaded 3.14.6t (290,
  1,135). The first 3.12 run had one failure,
  `test_worker_group_descendants_are_killed_after_leader_exit`: this host
  sets `PYTHONUNBUFFERED=1`, which makes the probe's `print` two writes,
  and the subreaper's line landed between them while three other builds
  were running. The test then passed ten times out of ten on its own and
  the whole 3.12 suite passed when run again. CI does not set that
  variable.
- The sanitizer workflow's steps: AddressSanitizer with leak detection, 291
  tests with no report; ThreadSanitizer on the three crates with `unsafe`
  code, 44 tests with no report; Miri, the four `bessemer-ffi` tests and
  the `bessemer-codec` scanner and parser test (609 s).
- Instructions per request against `main` (`794ea7a`), Callgrind, one
  connection, 2,000 requests, CPython 3.13.18: every row within 0.4%
  (Rust loop `/json` 29,768 to 29,796, `/items/7?q=abc` 32,806 to 32,926,
  POST `/echo` 185,503 to 185,678; asyncio 45,454 to 45,331, 48,558 to
  48,687 and 202,371 to 201,972).

Not re-measured here: the burst and model-response timings in the
9 November section, which that section says come from builds made before
this integration, and anything on macOS or Windows.

## 10 November 2026: clients the server waits on

Three limits that a slow client could hold, left open by the review pass
below, and a correction to that pass's record.

Implemented:

- **Admission is for work, not for waiting.** A request took its
  `max_in_flight` slot at its head and kept it while its body was read. It
  is still refused at once, before any body is read, when no slot is free.
  An admitted request now gives the slot up the first time its body read
  has to wait for the client (`budget::buffer_body`) and takes one again
  when the body is complete, or is answered `503` if none is free then. A
  body that arrived with its head never waits, so that path takes and
  releases a slot exactly as before. A spooled upload (`uploads::spool`)
  gives its slot up when it has written what it received and the body has
  nothing more, and when more arrives it waits its turn for a slot
  (Tokio's semaphore serves waiters before `try_acquire` callers) instead
  of being refused part way. Blocking spool operations still run with the
  slot moved into them, so cancellation cleanup stays inside the capacity
  accounting.
- **Files compressed whole are in the response byte budget.** Static and
  `FileResponse` bodies mark their response as holding no reservation
  (`budget::Unreserved`). Compression reserves such a file, up to its 1 MiB
  whole-body limit, before reading it into memory, and the reservation
  travels with the bytes sent. When the budget cannot take the file it is
  compressed as a stream, a 64 KiB chunk at a time, as larger files are.
- **The send deadline has a floor.** `http1::SendDeadline` keeps its idle
  rule and adds `min_send_rate` bytes a second (a new setting: CLI flag,
  `BESSEMER_MIN_SEND_RATE`, `[tool.bessemer]`, `App.run`; default 240, `0`
  for none). From the first write that blocks until one is taken whole
  without waiting, the time writes have spent blocked may not exceed the
  send timeout plus the time the bytes taken would need at the floor.
  HTTP/2 holds each stream to the same rule from when it first has data
  its peer has not taken, and keeps the stream on the clock between chunks
  while the body has more ready (it came off the clock whenever hyper held
  no chunk of it). The setting is an addition to the frozen 1.x surface
  and is pinned in `test_release_version.py`.
- The record below said the Windows virtual-environment change had only a
  mocked test. It is corrected there with the CI evidence.

Validation actually run, on one shared four-core Linux x86_64 host:

- Each new integration test was first run against the unchanged `main`
  wheel. The three admission tests and the compressed-file test failed
  there: four body-less requests against two slots made `GET /pid` answer
  `503 Server is at capacity`, as did four uploads stopped part way, and a
  400 KiB file was sent with a `Content-Length` against a 300,000-byte
  response budget. All pass on this tree
  (`tests/python/test_resource_bounds.py`: `WaitingForTheClientTests`,
  `CompressedFileBudgetTests`, `SendFloorTests`; six consecutive runs of the
  first two classes passed).
- Send floor against a live server, 32 MiB response, 1 s request timeout,
  a reader taking 64 KiB every 20 ms for 2.5 s and then everything: with a
  floor of 12,000,000 bytes a second it received 6,756,622 bytes and the
  connection closed; with the default 240 and with 0 it received all
  33,554,432 body bytes. The idle rule was measured too, because it bears
  on what the floor adds: a reader taking 4 KiB every 20 ms (about 200 KB a
  second) was disconnected with 3.9 MB delivered, by this build with the
  floor at 0 or 240 and by `main` alike, while one taking 16 KiB every
  20 ms received everything (this build, no floor). On loopback the kernel
  accepted 2.8 MB at once
  and reported room again only in large steps, so there the idle timeout
  already cuts off a reader that slow. A client only sees the close after
  it has read what the kernel had accepted, which is why the tests count
  bytes delivered rather than waiting for the close.
- HTTP/2: a stream window that ends exactly on a chunk boundary was
  suspected of leaving no chunk held and so no clock. It does not: the new
  test for it passes on the previous transport code as well, so hyper
  appears to take one chunk more than the window allows.
- `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` on a CPython 3.13.18 wheel
  built from the complete tree, workflows included, and installed:
  formatting, Ruff, Clippy with warnings denied, **288 Rust tests, 1,132
  Python tests (6 skipped) and 55 harness tests (1 skipped) passed**.
- The Rust workspace and the Python suite on each other CI interpreter,
  each with its own wheel: CPython 3.12.3 with Pydantic 2.10.6 (288 Rust,
  1,132 Python), 3.14.6 (288, 1,132) and free-threaded 3.14.6t (287,
  1,132). The first 3.12 run stopped at an import error in `test_ag_ui`:
  the runner required the optional AG-UI SDK and that environment lacked
  it. With the SDK installed all 1,132 passed.
- Instructions per request against `main` (`794ea7a`), Callgrind, one
  connection, 2,000 requests, CPython 3.13.18, measured twice:

| Loop | Route | `main` | This tree | Change |
| --- | --- | ---: | ---: | ---: |
| Rust loop | `/json` | 29,767 | 29,852 | +0.29% |
| Rust loop | `/items/7?q=abc` | 32,808 | 32,905 | +0.30% |
| Rust loop | POST `/echo` | 185,561 | 185,719 | +0.09% |
| asyncio | `/json` | 44,826 | 45,535 | +1.58% |
| asyncio | `/items/7?q=abc` | 48,647 | 48,597 | -0.10% |
| asyncio | POST `/echo` | 202,304 | 202,045 | -0.13% |

  The Rust loop rows repeated within 0.05% (the other run gave +0.27%,
  +0.28% and +0.04%). The asyncio rows did not repeat: the other run gave
  -0.66%, +1.14% and -0.11%, and `main` measured against itself moved
  `/json` between 44,826 and 45,516 across the three runs, so those rows are
  inside the spread of the base and show no change either way. The cost on
  the Rust loop, about 90 instructions a request, is under CI's 2% gate.
  Throughput was not measured.

Remaining gaps and limits:

- The default floor is low on purpose (240 bytes a second is also the
  default minimum data rate in Kestrel and IIS), so it bounds a held response only
  loosely: a 4 MiB response for the timeout plus about 4.9 hours of
  waiting. A deployment that serves large responses to untrusted clients
  has to raise it. The bound is on the average over a slow spell, not on
  any instant.
- The floor counts bytes the kernel, the TLS layer or the io_uring stream
  (256 KiB) has accepted, not bytes delivered, and a flush or shutdown is
  held to the idle rule only. A floor above what honest clients manage
  disconnects them; nothing adapts it.
- A request refused after its body arrived has had that body read, up to
  `max_body_size`. Requests waiting for bodies still hold a connection and
  what they have sent of the request byte budget until the request
  timeout; there is no separate idle timeout on a body.
- Uploads resuming at once wait ahead of new requests for slots, so many
  of them can delay admission of other requests for as long as their
  writes take.
- A file that is streamed, compressed or not, is still outside the
  response byte budget: one 64 KiB chunk (and its compressed form) per
  response at a time, bounded by the mount's and the connection limits.
- On timeout HTTP/2 closes the whole connection, not the one stream, as
  before.
- Not run on macOS or Windows here. The floor's integration test is
  Linux-only because it depends on how much the kernel buffers; the Rust
  tests for the rule run everywhere.
- **The formal M0 performance gate was not run and remains open.** It needs
  what this host cannot give: a server machine with a dedicated, pinned
  core and a separate load-generator machine, `oha`, five 60-second samples
  after 30-second warm-ups within 3% spread, and a completed server
  manifest (`benchmarks/qualify_m0.py --rust-url ... --python-url ...
  --server-manifest ...`). The two-machine comparison in
  `benchmarks/compare/remote/gcp.sh` creates the machines itself but needs
  an authenticated `gcloud` and a project to bill; this session had no
  credentials. Nothing measured here is performance acceptance.

## 10 November 2026: sanitizer, Miri and soak workflows

The review pass below recorded that the project had no sanitizer, Miri or
long-run job. These are the first; none has run on GitHub yet.

Implemented scope:

- `.github/workflows/sanitizers.yml`, outside the required checks: pull
  requests that touch Rust sources or Cargo files, pushes to `main`, and
  manual runs. Pinned to `nightly-2026-11-01` with `-Zbuild-std`.
  - **AddressSanitizer** over the workspace's Rust tests with leak detection
    and `PYTHONMALLOC=malloc`, so that each Python object is its own tracked
    block. The server crate normally allocates through mimalloc, which a
    sanitizer cannot see into; these jobs build with
    `--cfg bessemer_system_allocator`, which leaves it on the system
    allocator (`src/lib.rs`, declared in `build.rs`). Ordinary builds are
    unchanged. Two deliberate leaks are suppressed by name
    (`.github/sanitizers/lsan-suppressions.txt`): the io_uring buffers that
    `Ring::drop` leaves allocated, and a WebSocket test helper that forgets
    a channel receiver.
  - **ThreadSanitizer** over `bessemer-codec`, `bessemer-ffi` and
    `bessemer-loop`, the crates with `unsafe` code.
  - **Miri** over four `bessemer-ffi` descriptor-ownership tests and the
    `bessemer-codec` JSON scanner and parser test, each named, with a check
    on the number that ran so a rename cannot leave the job testing nothing.
- `.github/workflows/soak.yml`: weekly (Saturday 03:17 UTC) and on request
  for 10 to 300 minutes, 90 by default. It builds and installs the wheel,
  runs `scripts/qualify_service.py` (two workers, extended profile, 100
  requests a second, default event loop) and uploads what the harness
  wrote.
- `benchmarks/soak_gate.py` gives the verdict the harness leaves
  descriptive: it fails a run that delivered under 97% of its scheduled
  load, replaced a worker, or whose summed resident memory grew by more
  than 8 MiB between the first and last tenth of the samples after
  warm-up.

Validation actually run, Linux x86_64, CPython 3.13.18, rustc
1.101.0-nightly (`nightly-2026-11-01`), each workflow step run locally from
its YAML with the expressions filled in by hand:

- AddressSanitizer with leak detection on this tree, including the changes
  in the section above: 288 tests passed (codec 19, ffi 6, loop 18, server
  242 with 2 ignored, the M0 binary 3) with no report. The suppressions
  matched 11 allocations of 92,274,688 bytes (ring buffers) and 14 of
  12,768 bytes (the test helper).
- What the configuration detects was checked with deliberate errors added
  temporarily to the codec crate, on `794ea7a`: a Rust heap overflow and use
  after free, an overflow and use after free of a 32-byte `bytes` object,
  and two missing `Py_DECREF`s were reported. Without `PYTHONMALLOC=malloc`
  the errors on the small `bytes` object were not. A use after free of a
  `float` or an empty `list` was reported in neither mode: CPython recycles
  those types without freeing them. With mimalloc in place a deliberate
  heap error in a standalone program produced no report, which is why the
  cfg exists.
- ThreadSanitizer: 43 tests, no report in 16 runs; a deliberate race was
  reported. On the server crate with the system allocator it gave two
  reports, both inside Tokio's I/O driver, whose ordering through epoll it
  cannot see; that crate is left out.
- Miri: the 4 `bessemer-ffi` tests and the 1 `bessemer-codec` test passed;
  the codec test took 491 s.
- Soak: the workflow's steps for 10 minutes: 60,003 requests, none
  unexpected, three processes throughout, 131.26 MiB to 131.28 MiB of
  summed resident memory after a 150 s warm-up. The same report with 256
  bytes per request added failed the gate (9.555 MiB). Two two-hour reports
  already in the repository pass it at 0.37 and 0.44 MiB of growth.

Limits:

- Nothing here has run on GitHub. The runner's CPython build, kernel and
  symbolizer are unproven against these settings, as is the 90-minute
  default (the 10-minute minimum was run). The schedule only starts once
  the workflow is on the default branch.
- CPython itself is not instrumented. The Python test suite and the
  release wheel are not run under a sanitizer, and sanitizer runs do not
  exercise mimalloc. ThreadSanitizer ran against the GIL build, not a
  free-threaded one, and not on the server crate.
- Miri reaches the descriptor duplicate and close blocks in `bessemer-ffi`
  and the unchecked UTF-8 conversions in the JSON parser, for bounds,
  aliasing and initialisation. It reaches none of the raw CPython object
  code and nothing in `bessemer-loop`: every other test needs CPython,
  epoll readiness, timerfd, io_uring or a clock Miri does not model.
- The soak is a functional run on a shared runner at 100 requests a second
  on the default loop. Its 8 MiB limit is about 17 bytes per request over
  90 minutes; a shorter run sees only larger leaks. It does not exercise
  the asyncio loop, io_uring, TLS, HTTP/2, WebSockets, uploads or worker
  faults, and it is not the specified 24-hour soak. A pass bounds growth
  over one run; it does not show there is no leak.
- `Ring::drop` leaving 8 MiB allocated per ring is deliberate and stated in
  the code, but it is real memory for each loop thread that exits under
  `io_backend="io_uring"`.

## 9-10 November 2026: whole-project review fixes and request-path savings

A review of 1.0.0rc3 (six subsystem passes, with each reported defect
reproduced against an installed wheel before it was accepted) found six
defects that should block a final release and a longer list of smaller ones.
This pass fixes them. Every fix has a regression test; the end-to-end ones
are in `tests/python/test_resource_bounds.py`.

Implemented scope:

- **Memory.** Object keys parsed by `Request.json()` and
  `WebSocket.receive_json()` are no longer interned. Interned strings are
  immortal on CPython 3.12 and on free-threaded builds, so client-chosen
  keys grew a worker without bound. Received WebSocket messages waiting for
  a handler are bounded in bytes (about `max_body_size` plus one message per
  session) as well as in number.
- **Staying up.** An `accept` failure that says nothing about the listener
  (no descriptors, no buffers) is retried with a 10 ms to 640 ms pause
  instead of ending the worker. Exit status 78 is a permanent failure only
  for a worker that never became ready, so a lifespan teardown error no
  longer stops every worker at the first recycle. A replacement that cannot
  be spawned and a killed worker that is slow to reap are that slot's
  failure rather than the supervisor's. A reload requested during a rolling
  cycle runs after it.
- **Shutdown.** The supervisor closes its listener before the drain and a
  supervised worker closes its inherited copy once the server holds its
  own, so new connections are refused during the drain instead of waiting
  in the backlog.
- **Requests.** No directory or slash redirect is sent for a path a browser
  reads as protocol-relative, and an undecodable static path is `404` (an
  open redirect on a root static mount). A JSON body without a
  `Content-Type` is refused unless `App(strict_content_type=False)`. A
  declared `Content-Length` over the limit is refused before `100
  Continue`. Cookies never refuse a request: malformed pairs are left out
  and the first cookie with a name wins. A static mount serves at most
  `max_connections` responses at once per worker.
- **Errors in applications.** An `HTTPException` or request-validation
  error is answered by a handler for its own class or status code or by its
  built-in response, never by a handler for `Exception` or `ValueError`. An
  exception nothing handles is raised through HTTP and ASGI middleware
  (after dependency teardown) and answered at the outermost boundary. A
  handled exception logs nothing; an unhandled one logs its frames and
  class names, still without exception messages. `HTTPStatus` codes,
  `render()` overrides on `JSONResponse` subclasses, streaming responses
  from exception handlers and repeated header fields copied between
  responses work. A dependency is identified by its callable rather than
  by `id()`, and `include_router()` refuses an `App` whose handlers,
  middleware or settings it would drop.
- **Controls.** IPv6 rate-limit clients are counted by /64. Generated
  request ids no longer carry the worker's start time and process id. The
  access-log writer survives a failed write. A fetched JWKS is used key by
  key.
- **HTTP/1 and the Rust loop.** A head refused after scanning always gets
  its `400`; an HTTP/1.0 close-delimited response is not announced as
  keep-alive; a failed streamed body is reported as undelivered.
  `sock_recv` caps what it asks the kernel for and neither it nor
  `sock_sendall` blocks the loop on a blocking socket.
- **Packaging and configuration.** Linux wheels for the regular CPython
  3.14 build; one maturin version (1.16.0) for source installs, CI and the
  image; `py.typed`; a startup warning for a mistyped `BESSEMER_*`
  variable; the frozen-API test now pins every exported name, setting and
  `bessemer run` flag. On Windows the supervisor starts the real
  interpreter rather than a virtual environment's launcher.

Actual validation, Linux x86_64, wheels built from this branch:

- CPython 3.13.18, Pydantic 2.14.3, the final tree:
  `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` passed: **278 Rust tests
  (2 ignored), 1,126 Python tests (6 skipped: four Windows-only, the
  explicit `PYTHON_GIL=0` check and the forced-loop check), 47
  benchmark-harness tests**, with formatting, warnings-denied Clippy, Ruff
  and shell syntax.
- CPython 3.12.3 with Pydantic 2.10.6: the Python suite passed, 1,078 tests
  (28 skipped; the AG-UI extra was not installed). CPython 3.14.6 with
  current Pydantic: 1,078 tests (6 skipped). Both were run on the native and
  supervisor fixes, before the application-layer and request-path commits
  were added; CI runs every interpreter on the final tree.
- Remote CI on the native and supervisor fixes (`c326174`): all ten "Check
  and build" jobs passed, including the new CPython 3.14 job, free-threaded
  3.14t (which runs the interning tests where interned strings are
  immortal), 3.12 with Pydantic 2.10.6, the macOS event-loop jobs and
  h2spec.
- The interning experiment on CPython 3.12.3 (sixty 659 KiB bodies of fresh
  keys to a route calling `request.json()`): the worker grew from 59 to
  284 MiB before the fix and stayed at 63 to 64 MiB after it.
- Before the fixes, against the rc3 wheel: three WebSocket connections to a
  handler that was not reading took a worker from 38 to 232 MiB; a
  descriptor limit of 96 and a burst of idle connections ended the worker
  with "Too many open files"; two workers with `--max-requests 5` and a
  failing teardown exited with "worker restart limit exceeded";
  `GET //evil.example/%ff` on a root static mount returned
  `307 Location: //evil.example/%ff/`; a new connection during a drain was
  accepted by the kernel and never answered. Each is now a test.
- Instructions per request for the fixes alone, against `main` under
  Callgrind (`benchmarks/profile/instructions_compare.py`, one connection):
  `/json` +0.33% (asyncio) and +0.57% (Rust loop), `/items/7?q=abc` -0.24%
  and +0.56%, POST `/echo` -0.36% and +0.17%, against a 2% gate. Most of
  the rise was a `Content-Length` lookup added to every request for the
  early `413`; it is now made only for a request that frames a body.

Request-path savings. Ten internal changes, each kept only because it
measured, with no change on the wire or in the Python API, no new
dependency and no new `unsafe`:

- the sixteen commonest header names resolve in any letter case by a
  word-wise compare (clients, proxies and this gate send them Title-Case;
  only lowercase took the fast path before), with an equivalence test
  against `HeaderName::from_bytes`;
- a connection remembers the last `Host` value that passed validation, and
  an identical one is accepted by comparison (a refused value is never
  remembered; a test checks every pair of values against a fresh check);
- the dispatcher and handler borrow the request instead of moving it: the
  handler's futures were over the allocator's 1,024-byte small class, so
  each request took its slow path and a full copy;
- one wait for the stop signal per connection instead of one registered
  and dropped per head;
- the Rust loop empties its woken list in place instead of reallocating it
  on each wake;
- a queued job boxes its request metadata, which only routes that take the
  `Request` carry (584 to 232 bytes per job);
- the request id is put into the request's header map only for routes that
  can read headers;
- the application call is pinned where it is made, and a head's first
  sixteen header offsets stay on the stack;
- the typed model parser matches the next expected key where it stands.

Measured on the final tree, which includes the fixes, against `main`
(`2557c73`), CPython 3.13.18, instructions per request:

| Loop | Route | `main` | This branch | Change |
| --- | --- | ---: | ---: | ---: |
| asyncio | `/json` | 48,121 | 45,517 | -5.41% |
| asyncio | `/items/7?q=abc` | 51,244 | 48,710 | -4.94% |
| asyncio | POST `/echo` | 212,149 | 201,968 | -4.80% |
| Rust loop | `/json` | 32,505 | 29,751 | -8.47% |
| Rust loop | `/items/7?q=abc` | 35,566 | 32,830 | -7.69% |
| Rust loop | POST `/echo` | 195,879 | 185,514 | -5.29% |

The same wheel against itself moves by at most 0.15%. These are user-space
instruction counts at one connection: they exclude kernel time (about 40% of
a request) and are not throughput, which was not measured (a shared host
moves it by several percent between runs). A plaintext HTTP/1 connection
task shrinks from 7,208 to 6,512 bytes; a TLS one grows from 13,096 to
13,328. What is left on `/json` with the Rust loop is mostly CPython: task
creation and eager start is about 5.7k of 29.8k instructions, head parsing
2.9k and dispatch 4.8k. Splitting the handler so its boxed future fits the
allocator's small class (about 230 instructions on every route) and a float
fast path in the body parser (about 2k on `/echo`) are the next candidates.

Remaining gaps and limits, as corrected on 10 November (the first section
above records what closed three of them):

- macOS and Windows were not run locally; CI ran both. When this list was
  first written the Windows virtual-environment change had only a mocked
  unit test behind it. On the merge commit `794ea7a` the portability
  workflow (run 42730904732) passed the Python suite on macOS arm64, macOS
  Intel and Windows, each on CPython 3.12 and 3.13, and its step
  "Supervised workers inside a virtual environment (Windows)", which runs
  `test_supervisor_windows.py` with real worker processes from inside a
  virtual environment, passed on both Windows jobs. The change is therefore
  covered by real processes on Windows, not only by the mock.
- Free-threaded 3.14t was not run when this list was first written. Before
  the merge the Rust workspace (277 tests) and the Python suite were run on
  3.14t locally, and CI's 3.14t job passed on the pull request.
- Closed on 10 November: a request took its admission slot before its body
  was read; a compressed static response was buffered up to 1 MiB outside
  the byte budgets; the send deadline was an idle timeout, not a minimum
  rate.
- The request-id counter is still sequential per worker.
- Recycling by `max_lifetime` has no jitter, so workers started together
  are replaced together.
- The io_uring backend's descriptor ownership is still split between its
  ring and its streams (a latent double close on an abnormal teardown).
- Coverage-guided fuzzing and a 24-hour soak are still absent; `py.typed`
  is shipped without a type-checking job. The formal M0 gate remains open,
  and Python routes remain Tier 2. Sanitizer, Miri and weekly soak
  workflows now exist (see the two sections above) but have not yet run on
  GitHub and cover only what is listed there.

## 9 November 2026: finite backlogs and model responses

Adaptive native sync pools now recheck a live backlog after the final submission.
A temporary Rust observer waits for the existing backlog/CPU windows and exits
when the backlog drains, the ceiling is reached, the CPU clock fails or the pool
closes. Worker and observer handles are joined with Python detached. The
eight-thread base, sixteen-thread ceiling, four-job backlog threshold and CPU
gate remain unchanged; a blocked twelve-job burst can start a ninth job without
another submission, rather than remaining at eight. Explicit and GIL-disabled
pool sizing remains fixed.

A larger request-read-buffer trial was removed after three qualified
69,403-byte echo pairs showed no material throughput improvement. The compact
body-buffer path is unchanged; reduced internal frame counts alone did not
establish a workload benefit.

GIL-enabled response model dictionaries with up to sixteen fields can reuse
values from the key-validation scan when interned validation keys match the
plan's insertion order. Reordered/non-interned keys, aliases, defaults, extra
fields and unsupported values retain the checked fallback. GIL-disabled
dictionary snapshots retain their original lookup path. Wide-model and
thousand-item request tests cover the parser without adding a dependency.

The worker-balance diagnostic now optionally measures native health with
`--workload native`; JSON remains the default. It records the selected response
contract and application source hash. Native health is a Bessemer Tier 0
control, not a FastAPI-equivalent application route. The continuous shared
listener is unchanged: an accept-yield experiment did not establish a
repeatable goodput improvement and was not retained. Local worker scaling
and the formal M0 acceptance gate remain separate measurements.

The retained installed macOS arm64 CPython 3.13.18 wheel passed
`BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`: **247 Rust tests passed
(two ignored), 1,054 Python tests ran (1,040 passed, fourteen skipped), and
51 benchmark tests ran (48 passed, three skipped)**. This includes a repair
to macOS benchmark affinity mocks; production affinity handling is unchanged.
The separate CPython 3.14.7 free-threaded wheel passed **88 focused tests**
with the GIL disabled before/after native imports and after the suite.
The Linux arm64 wheel passed **50 thread/model tests and two init-aware
supervisor descendant/parent-death tests**.

The final same-toolchain Mac comparison completed **69 HTTP and nine
protocol/memory samples**, with 10,104,177 successful measured responses,
zero measured transport/status/length errors and clean process shutdowns.
Two FastAPI scaling warmups remain comparison-ineligible. Two paired
256-model response rounds gained 12.0–13.3% throughput; large-upload and
ordinary JSON results include adverse rounds and establish no broad gain.
Four balanced synthetic blocking burst pairs completed 8.4–11.6% sooner and
joined every worker. The retained Linux wheel completed **six worker
samples and 8,162,615 successful responses without errors** under four
server vCPUs and a separate four-vCPU Linux client. Simple Python JSON
throughput rose from 318,731 to 873,735 requests/s at one/four workers;
the macOS two-to-four-worker plateau remains open. These short runs do
not establish production capacity or a general 10× result. Full results,
build identities and excluded trials are in the
[runtime-fixes report](../benchmarks/results/2026-11-09/rc3-runtime-fixes/report.md).

## 9 November 2026: Callgrind startup repair

PR #112's standard-Python Performance jobs crashed before readiness while the
new process CPU probe initialized rustix's Linux vDSO/auxiliary-vector path
under Callgrind. The probe now uses checked libc access through the existing
`bessemer-ffi` OS boundary. No new dependency or unsafe code in the server crate
is needed; rustix retains its filesystem backend without the `time` feature.
Clock failure/range checks and the adaptive pool policy remain unchanged.

The instruction profiler tolerates a process group disappearing before TERM
or KILL and still reaps the server, preserving the original startup error.
CI now probes the installed wheel's CPU clock under Callgrind before measuring
instructions, including on free-threaded interpreters.

Local validation on a rebuilt/installed macOS arm64 CPython 3.13.18 wheel:
**33 focused Python tests, four Rust clock/policy tests and three profiler
harness tests passed**. The installed CPU probe returned available. Formatting,
warnings-denied workspace Clippy, Ruff, complexity and workflow shell syntax
checks passed. Linux Callgrind is unavailable locally; confirmation uses the
new CI probe and existing instruction gate. No full test sweep or new load
benchmark was run. The benchmark report below remains evidence for its
recorded pre-repair wheel; it is not relabelled as a measurement of this build.

## 9 November 2026: compact connections and CPU-gated sync growth

The HTTP/1 read buffer starts at 2 KiB instead of 8 KiB. Empty consumed
buffers reclaim their prefix before the next head; larger heads and bodies
keep the existing 8 KiB growth increment. Read-ahead allocation is lazy and
uses remaining space while a handler is pending. Shared header slices,
pipelining, framing limits and disconnect cancellation retain their ownership.

Implicit native GIL sync pools retain an eight-thread base and can grow to
sixteen on Linux/macOS. Growth requires at least four queued jobs for 10 ms
and a checked process CPU sample below 0.75 cores across a 20 ms window;
further samples and growth are spaced by at least 20 ms. Clock failure or
regression disables growth. Windows/source-only GIL defaults remain eight;
explicit sync limits and GIL-disabled CPU-share sizing remain fixed. This
utilisation policy does not classify handlers or make GIL-bound Python work
parallel. Extra threads park and remain available until shutdown.

The worker-balance diagnostic records per-worker socket ownership and active
CPU with checked HTTP responses and identity-checked process cleanup. Missing
socket inspection remains unavailable and invalidates the diagnostic. One
published-RC2 four-worker probe observed a 25/47/120/64 connection split. The
retained-wheel diagnostic passed with a 28/69/51/108 split and clean shutdown.
Listener scheduling is unchanged and the four-worker plateau remains open.

Validation on an installed release wheel with macOS arm64/CPython 3.13.18:
**67 focused Python tests passed**, including pool growth, fixed limits,
clock fallback, ContextVars, cancellation, streaming, native HTTP, byte budgets
and public API compatibility. **39 HTTP/1 Rust tests, three synthetic pool
policy tests and eleven benchmark-harness tests passed**, with Rust formatting,
warnings-denied Clippy, Ruff and new-function complexity checks. The HTTP/1
regressions include 128 repeated heads, medium/large headers, shared-byte
ownership, pipelining and EOF. This slice did not run the full check script,
Linux qualification or a GIL-disabled build. Local comparison results and
build identities are recorded in the
[workload efficiency report](../benchmarks/results/2026-11-09/workload-efficiency/report.md).
Two short paired repeats passed 10,000 blocking requests/s on the candidate
(corrected p99 5.8–7.5 ms), while published RC2 delivered about 6,300/s and
failed the delivery/latency gate. Median incremental idle-socket RSS fell from
18.27 to 12.53 KiB per connection. Measured moderate-load CPU cost increased;
CPU-heavy and four-worker measurements established no speed gain. Extra post-burst
threads remain alive. All 34 comparison loads and the accepted diagnostic
closed their tracked server process trees without forced kills or survivors.
The formal M0 gate remains open.

## 8 November 2026: GIL-disabled CPython 3.14 qualification

Merged local main `75a64bf` and built/installed a release `cp314t` wheel in a
private CPython 3.14.7 free-threaded venv. With `PYTHON_GIL=0`, the interpreter
reported `Py_GIL_DISABLED=1` and the GIL stayed disabled after importing Bessemer
and pydantic-core and after each repeated stress batch.

Fixed two free-threaded model-list gaps: an absent exact-list guard could
segfault on non-list inputs, and model dictionaries previously declined native
encoding. Dictionaries and nested lists now retain safe snapshots under their
container critical sections; existing ordering/default/fallback tests and new
concurrent mutation stress pass. No race was reproduced in the native sync
pool, invocation completion, deferred background delivery, adaptive admission
or disconnect watch. New HTTP stress covers both event loops, one/two loop lanes,
ContextVars and per-request State, ordered background work and repeated receive
disconnects. Existing cancellation/admission/delivery checks were repeated.
The process-wide request-cycle GC measurement now runs in a subprocess with
its original workload and threshold, avoiding unrelated delayed garbage from
earlier suites.

Actual validation on the installed wheel: full native check passed with **242
Rust tests passed (2 ignored), 1,024 Python tests run (1,013 passed, 11 skipped),
and 23 benchmark-harness tests passed**, plus formatting, warnings-denied Clippy,
Ruff and shell syntax. The focused model/threading/GC set passed 43 tests; ten
repeated stress batches passed 250 test executions with the GIL disabled
throughout. The focused set also passed with `PYTHON_GIL=1` (one expected skip).
Skips cover unavailable Redis, Windows-only supervision and an unset forced-loop
configuration. This qualifies this Linux/interpreter combination, not all
free-threaded platforms or versions; no throughput/M0 performance acceptance is
claimed. Existing lean `current_request` metadata remains incomplete (template
path/empty path parameters without a Request argument), independent of threading.
See the [qualification report](../benchmarks/results/2026-11-08/free-threaded/report.md)
for commands, environment, findings and limits.

## 8 November 2026: reproducible feature and concurrency matrices

Merged main `73a1032`. The former local-only FastAPI comparison tooling now
lives under `benchmarks/compare`: the shared feature app, one-core feature
runner, Bessemer/FastAPI/Axum concurrency runner, Markdown summariser and
explicit same-user CPU-isolation helper. Paths, interpreters, executables,
ports and CPU lists are configurable; no local checkout paths are embedded.
The feature app preserves the dependency, validation, middleware, Request,
forms, exception and background workloads. The concurrency defaults cover
1/2/4 workers, 64/256/1024 connections and JSON/1 ms I/O routes. JSON lines
include HTTP-200 throughput, total throughput, latency, status/error counts
and CPU placement. Successful throughput is calculated from oha's elapsed
seconds, excluding non-200 and aborted/failed requests. Duration aborts remain
visible in the error distribution. Missing latency stays null, not zero.

Ten new harness tests cover configuration, payloads, metrics (including empty
samples), startup cleanup, caller-relative paths and affinity restoration with
thread-ID reuse/failure checks. Isolation was not applied to this shared host;
restoration is snapshot-based and explicitly does not restore threads created
after the snapshot. See [comparison instructions](../benchmarks/compare/README.md).

Installed CPython 3.13 wheel validation: full native check passed with **243
Rust tests passed (2 ignored), 1,024 Python tests run (990 passed, 34 skipped),
and 33 benchmark-harness tests passed**, plus formatting, warnings-denied
Clippy, Ruff and shell syntax checks. Functional smoke runs completed **68
feature samples** across both frameworks and MW=0/1, with the expected 200s
and intentional `/raise` 404s. The **54-cell concurrency grid** completed
without non-200s or transport failures apart from duration aborts; one short
0.2 s FastAPI I/O cell had no completed responses and correctly reported zero
OK throughput/null latency. Its 1 s recheck returned 200s and measured latency.
The summariser consumed these JSON lines successfully. These shared-host smoke
rates are not performance evidence; instruction counts were not remeasured
because this round changes tooling/tests, not the production request path.
The formal M0 gate remains open.

## 8 November 2026: shared-listener test under CPU contention

Hardened `workers_sharing_a_listener_split_the_connections` without changing
production listener behavior. Every worker announces readiness only after
polling accept and registering its waker. A 1 ms simulated request pause after
each accept gives an idle worker a scheduling opportunity on a contended CPU;
a persistent multishot accept would still reserve the backlog for its original
worker. Up to three fresh connection bursts tolerate an unlucky scheduling
split, while every successful attempt must accept all 300 connections and give
every worker a nonzero share. Workers have a bounded wait and are joined on
unsupported-io_uring exits. No minimum percentage or even split is asserted.

The barrier/retries alone reproduced deterministic starvation `[171, 0, 129]`
when pinned to one loaded CPU; the final test passed **30 consecutive runs**
with all workers and a separate short-lived busy loop pinned to one CPU. It
also passed in the full native check recorded above. This is regression-test
stability qualification, not a throughput improvement or a change to scheduling
semantics.

## Verified checkpoints

At 10:45 UTC on CPython 3.12, the rebuilt installed wheel passed **248 tests**:
23 Rust workspace tests, 216 Python tests and 9 original benchmark-harness tests.
The Python set includes actual HTTP framing/limits, dependency and ContextVar
cleanup, public API/example behavior, native controls, real worker crashes,
stalls, recycling, reload and hard shutdown. Rust formatting, warnings-denied
Clippy, Ruff formatting/lint and shell syntax checks passed.

The qualified Pydantic minimum is 2.10.6: 97 source compatibility tests passed
with that version and its pydantic-core 2.27.2. The same source suite passed with
current Pydantic; without Pydantic, 87 passed and 10 optional-feature tests
appropriately skipped. CI explicitly installs the minimum on Python 3.12 and
current supported v2 on Python 3.13 so those tests cannot silently disappear.

Pinned dependency scanners found no known advisories in the then-current
Cargo.lock, qualified minimum/current optional Python runtime closures, and
maturin 1.9.6. Scanner versions, database revision and exact dependency snapshots
are retained with the security reports. This does not replace an application
security review or guarantee absence of unknown vulnerabilities.

Independent generated-input testing and long-running qualification continue.
See [qualification evidence](qualification-results.md) for exact artifacts,
failures, workload provenance, older-wheel versus candidate distinctions and
completed runs. Property testing found a floating-point response-budget boundary issue; its
shrunk input is retained and the correction passed both boundary regressions
and the repeated generated-input campaign.

At 11:25 UTC, the refreshed 0.2.0a1 installed wheel passed **262 tests**:
25 Rust workspace tests, 228 Python tests and 9 original harness tests, with
formatting, Clippy, Ruff and shell checks passing. This includes the subsequent
JSON duplicate-value, MIME/transfer-coding, Latin-1 header, admission-publication
and multiprocess log atomicity corrections. The separate seeded campaign
passed 21,000 generated cases on its recorded immutable wheel; artifact hashes
and regression inputs distinguish that campaign from later revisions.

At 11:55 UTC, the rebuilt 0.2.0a2 installed wheel passed **270 tests**:
25 Rust workspace tests, 236 Python tests and 9 original harness tests. Remote
CI passed for commit `ac8b397` on Python 3.12 with Pydantic 2.10.6 and Python
3.13 with Pydantic 2.14.2. This checkpoint separates startup and shutdown
budgets and preserves the heartbeat reader during normal application cleanup.
Its immutable container images passed the restricted runtime scenarios at
512 MiB and 256 MiB and the authenticated production example checks. See
[container evidence](deployment.md#qualification) for the exact
image identities and limitations; this does not qualify subsequent source.

The initial OS scan reported installed Debian package advisories, including
SQLite with FTS5. Component-level review found several other flagged components
absent, but that does not make the image advisory-free. Python distribution and
Cargo advisory results have separate scopes from OS packages and the CPython
interpreter. The runtime now uses pinned Debian Trixie after isolated base-change
tests. Exact final-image scans report zero critical matches and 45 high package
findings representing nine unique CVEs, including an unresolved SQLite FTS5
denial-of-service advisory. Component triage and remaining exposure are retained
with the image records; these results do not establish an advisory-free image.

Exploratory same-host framework measurements show a material performance cost:
the a2 one-worker JSON median was 27,508 requests/second against the foundation's
55,392, while the two-worker median was 51,291 with a 28.75% sample spread.
Fixed-rate latency also deteriorated near saturation. These measurements do not
establish accepted scaling, a deployment SLO or formal M0 performance acceptance.

At 12:32 UTC, the rebuilt 0.2.0a3 installed wheel passed **302 tests**:
37 Rust workspace tests, 256 Python tests and 9 original harness tests, plus
formatting, warnings-denied Clippy, Ruff and shell checks. Every installed Python
package file matched the source byte for byte. Its wheel SHA-256 is
`5737cc939d90152e5316a387a21a9b84d8af650d7d1370361ff3cb6fc6cd5790`.
This candidate adds aggregate payload budgets, strict absolute processing
deadlines, cancellation of queued sync calls before user code starts, and
parent-enforced self-drain deadlines even with heartbeat monitoring disabled.
It avoids scheduling a cleanup task for an empty internal exit stack; nonempty
resource cleanup retains its existing cancellation shielding and context.

The same immutable a3 wheel passed 21,000 generated cases across seven seeded
HTTP properties (19,341 distinct inputs) in an isolated dependency-free core
environment. Optional Pydantic behavior is covered separately by the installed
HTTP/API suite and CI. Its exact 66-dependency Cargo lock, optional Python runtime
closures and separate build-tool closure had no known advisories in the recorded
scanner databases. The same wheel completed its two-hour, two-worker extended soak at 14:34 UTC:
720,003 expected responses, zero unexpected HTTP/log errors, verified timeout
cleanup and both normal lifespan finalizers. Server and qualifier exited zero;
shutdown took 0.766 seconds without forced termination. Exact results are
retained in the qualification record; this does not replace the 24-hour gate.

Remote CI for commit `342e0ac` passed **309 tests per Python version**:
37 Rust, 263 Python and 9 original harness tests. The seven additional Python
tests validate full-stream log redaction/error guards and delivered-work checks
in the production-image soak harness. Tested combinations were CPython 3.12.15
with Pydantic 2.10.6 and CPython 3.13.17 with Pydantic 2.14.2. The separate
container workflow passed both builds, all 512/256 MiB runtime scenarios and
the authenticated production example checks. It retained the tested image
binaries and qualification records as downloadable CI artifacts.

The recorded no-init a3 local and remote image build inputs match source digest
`6e1c4f077e4f75238484c1fb0ec2192cb3ca67c0b5904819ec8108029a4f4742`.
Exact IDs, inventories, audit scopes and CI artifacts are linked from
[deployment](deployment.md) and [CI evidence](../deploy/qualification/ci/342e0ac.json).
Those images are historical: a later process test reproduced adopted
grandchildren remaining as zombies when Bessemer itself was container PID 1.
The replacement image uses pinned, archive-verified Tini above Bessemer; its
source digest is `8fa1e5d46b617d851220c61bb4cc001e49cc55f159694f0d972284115dfee80d`.
Its native extension bytes match the preceding a3 image, with Tini the only
installed package addition. Init-aware lifecycle/orphan tests and fresh
exact-image audits are recorded separately; the no-init image's two-hour
demonstration does not qualify its replacement's timed run.
The init-enabled checkpoint [`f4f7eae`](../deploy/qualification/ci/f4f7eae.json)
is green in both remote CI workflows:
**315 tests per Python version** (37 Rust, 269 Python and 9 original harness
tests), plus both image builds and all five runtime scenarios at each of
512/256 MiB. The new orphan test requires complete child absence after a worker
crash while init and the supervisor remain alive; zombie state cannot pass.
The replacement image's planned 90-minute run was stopped early at the user's
request to limit usage. Partial observations are retained separately; the full
90-minute image soak is incomplete and is not an acceptance result.
The final wheel's one-core JSON median was 35,583 requests/second with 2.86%
spread; its single corrected-latency point at 13,847 requests/second had p99
2.605 ms. These short diagnostics leave formal performance acceptance open.

A first framework-overhead pass removed three per-request costs. Native Tokio
threads now keep one CPython thread state instead of recreating it for each
request. Results made only of exact built-in JSON values are encoded natively
once. Anything else still goes through `jsonable`, with its existing behaviour
and errors. Routes skip resolver, validation and request-view setup they do not
need. A same-host interleaved A/B on a different, slower machine put one-core
`/json` at 18.3k/s for main, 26.4k/s for the foundation and 29.2k/s for this
change. Awaited I/O rose 20% but stayed about 7% below the foundation.
This is diagnostic evidence only; see
`benchmarks/results/2026-11-04/framework-overhead-pass1/`.

The JSON codec was then rewritten as the `bessemer-codec` crate, the audited
unsafe boundary for direct CPython object access. Responses made of exact
built-in JSON values are written straight from Python objects to bytes, and
request bodies are parsed in a single pass straight to Python objects (or to a
`Value` without the GIL for bound body parameters). The previous path built a
`serde_json::Value` in both directions and re-parsed nested request values once
per level. Output and errors are unchanged: sorted keys, `serde_json`'s number
formatting, 64-level nesting, 4096-digit integers, finite floats and
last-key-wins duplicates are checked by differential fuzzing against the old
implementation. Single-core codec timings fell 2-5x (100-item list encode
57.9 to 11.2 microseconds, decode 86.8 to 24.0). A same-host A/B with the server
and `oha` on separate pinned cores, five alternating 10-second runs, gave
`/items` (100 objects) 7.6k to 14.1k/s, a 20-object JSON echo 10.1k to 13.0k/s
and small `/json` 17.0k to 17.4k/s (within noise). Spreads reached 5.9%, above
the formal 3% ceiling, so this is diagnostic evidence only; see
`benchmarks/results/2026-11-04/codec-rewrite/`.

The HTTP layer pass replaced hyper's connection loop for ordinary requests with
`src/http1.rs`, a purpose-built HTTP/1.1 loop: `httparse` heads parsed from one
reused buffer into zero-copy header values, request bodies framed on demand,
and the response head and an in-memory body written together (large single
bodies with one vectored write). It keeps hyper's limits, error statuses,
header deadline, keep-alive, `Expect: 100-continue`, HEAD/204/304 rules and
disconnect cancellation; requests that upgrade are replayed byte for byte to
hyper. One deliberate tightening: `Transfer-Encoding` with `Content-Length` is
now refused with 400 instead of being read as chunked. The controls middleware
became a hand-written Tower layer, generated request IDs no longer read the
clock or call `getpid` per request, and the release profile uses fat LTO with
one codegen unit. In memory the controls cost fell from about 2.7 to 1.4
microseconds per request. On the same host, with three alternating 10-second
runs, the native `/healthz` route rose from 51.6k to 79.7k/s; Python-handled
routes were within noise (`/json` 8.0k to 8.5k/s), because handler dispatch
dominates them. The host was busy and spreads reached 16%, so this is
diagnostic evidence only; see `benchmarks/results/2026-11-04/http-layer/`.

Requests now reach the asyncio worker through a native batched queue
(`src/bridge.rs`), so Tokio threads no longer take the GIL on the request path.
The first request into an empty queue writes one wake-up byte to a socket pair.
The loop watches that socket, then drains the whole batch on its own thread and
builds the Python arguments there. Completion publishes through a native
ticket, without `concurrent.futures`. Deadlines that expire and cancellations
that arrive while a job is still queued are answered without starting Python
work. Cancellation of a running task travels through the same queue. Admission
is still held until the handler and its cleanup have actually finished. Each
request starts in a fresh, empty `contextvars` context. On the same host and
harness, one-core `/json` reached 39.0k/s, against 30.3k/s for the previous
pass and 18.4k/s for main; awaited I/O reached 17.1k/s. This is diagnostic
evidence only; see `benchmarks/results/2026-11-04/native-handoff/`.
`Worker.submit` remains available for direct, thread-safe use.

The native extension now uses mimalloc as its Rust global allocator. Python's
own allocator is unchanged. On the same host and harness, one-core `/json`
rose 12% to 45.6k/s and `/items/7?q=abc` rose 22% to 37.0k/s against the
batched handoff; awaited I/O rose 3%. This is diagnostic evidence only; see
`benchmarks/results/2026-11-04/allocator/`.

Handlers taken from the native queue now start eagerly
(`asyncio.Task(..., eager_start=True)`). Each still runs in its own Task and
fresh context, but a handler that returns without suspending is answered
inside the drain, without a loop iteration or a done callback. Handlers that
suspend continue as ordinary Tasks with the same cancellation and shutdown
tracking. A task factory installed by the application still creates every
task. On the same host and harness, one-core `/json` rose 24% to 55.9k/s and
`/items/7?q=abc` 26% to 45.8k/s; awaited I/O rose 2%. This is diagnostic
evidence only; see `benchmarks/results/2026-11-04/eager-start/`.

Async handlers that take only native inputs now run on a lean worker path. When
a route has no dependencies, before-hooks, background tasks or principal, the
worker calls the handler directly, without an `AsyncExitStack`,
`BackgroundTasks` or resolver. A request with no metadata is built without
parsing. Streaming results still get an exit stack and background tasks. The
Python cost per `/json` request fell from 4.3 to 2.5 microseconds. On the same
host and harness, one-core `/json` rose 25% to 73.6k/s and `/items/7?q=abc`
26% to 58.1k/s; awaited I/O rose 7%. This is diagnostic evidence only; see
`benchmarks/results/2026-11-04/lean-path/`.

Requests are now routed natively (`src/router.rs`) instead of through the axum
`Router` and tower layers. One `matchit` lookup selects the route, and the
native controls run around the handler directly. The native handler also
borrows the request head instead of cloning headers and request strings. The
404 and 405 fallbacks, `Allow`, `HEAD` handling, percent-decoding and telemetry
templates are unchanged. On the same host and harness, one-core `/json` rose
18% to 85.6k/s and `/items/7?q=abc` 19% to 67.8k/s against the lean worker
path. This is diagnostic evidence only; see
`benchmarks/results/2026-11-04/native-router/`.

### Native Pydantic model fast path

Implemented scope: request bodies bound to a plain Pydantic model are built
into instances natively from the parsed JSON when every value already has its
field's exact JSON type, and a returned instance of exactly the declared
response model is encoded natively. Eligibility is read from pydantic-core's
schema with an allow-list of keys: fields of `int`, `float`, `str`, `bool`,
lists, optionals and nested plain models, immutable defaults, single-string
aliases, `extra` of `ignore` or `forbid`. Validators, constraints, custom
serializers, computed fields, private attributes, recursion, plans nested past
64 levels, `Body()` length constraints, `response_model_*` options and
validation-changing config keep the Pydantic path. Bodies that need coercion
or fail validation, and values Pydantic must serialize, always fall back, so
coercions, 422 details and response bytes are unchanged.

The unsafe code lives in `crates/bessemer-codec/src/model.rs`: instances are
created through `tp_new` and `PyObject_GenericSetAttr` as pydantic-core does,
and the encoder reuses the codec's container rules, holding strong references
to field values on free-threaded builds.

Validation: `tests/python/test_model_fast_path.py` compares 3,000 random
bodies field by field against Pydantic, checks encoder bytes against
`dump_python` plus the plain encoder, encodes while another thread mutates the
instance, and checks 422 details through the real server. It passed with
Pydantic 2.14.2 on CPython 3.13, Pydantic 2.10.6 on CPython 3.13, and on
CPython 3.14t with `PYTHON_GIL=0`, alongside the full `scripts/check.sh` run.
On the #41 same-host comparison, the 20-item `/echo` route rose from about
10.9k to 15.6k requests/s on one core. This is exploratory evidence, not a
formal performance gate; Python routes remain Tier 2.

When the route has a single body parameter with a plan and does not take the
`Request`, the body is no longer parsed into a JSON value on the Tokio thread.
There it is only checked with the same parser and limits, so invalid JSON
still gets the same `json_invalid` 422 before any other parameter is checked.
The bytes travel with the job, and the loop thread parses them straight into
the model (`parse_model` in `model.rs`). A value without its field's exact
type, a repeated field key, an extra key under `extra="forbid"` or a missing
required field makes it give up, and the body is then parsed and handled
exactly as before. `ParseTests` in the same test file checks, on 3,000 randomly
formatted bodies and 3,000 randomly corrupted ones, that it builds the same
instance as the value path whenever it builds one, never refuses a body the
value path builds except for repeated keys, and refuses exactly the input the
value path refuses; HTTP tests cover the order of checks, depth limits and
repeated keys. On the same comparison the `/echo` route rose from a median of
about 16.1k to 18.3k requests/s on one core, and from about 52-57k to 66-69k
on three.

### Per-request overhead

Implemented scope: two internal changes with no behaviour change. The native
handler future is boxed inside the dispatcher, because at several kilobytes it
was copied into every enclosing connection future; the profile's `memmove`
share halved. An async handler that takes no inputs, runs no middleware and
receives no native arguments (no principal or trace) now runs on a shorter
branch of the lean path that skips the checks which cannot apply. It builds the
same bare request, keeps it current for the handler and for exception
handlers, and answers every exception through the same handling as the other
paths, now shared in `Worker._invocation_failed`.

Validation: `WorkerFastPathTests` covers results, the current request and
`HTTPException`, handled and unhandled errors on such routes, and the full
Python suite, `cargo clippy` and the native tests passed. A `perf` profile of
the #41 `/json` route on one core put Bessemer at about 14µs of CPU per
request against Axum's 6.6µs: about 4.3µs Rust, 4.2µs Python and 5.6µs kernel,
against 2.1µs user and 4.5µs kernel for Axum. On the same-host comparison,
alternating with a build of main over five runs, `/json` rose from a median of
about 71.6k to 77.9k requests/s and `/items/{id}` by about 5%; `/echo` is
unchanged. Skipping the wake-up socket write while the loop is busy cut
syscalls but gave no reliable throughput gain on one core, so it was not
kept. This is exploratory evidence; Python routes remain Tier 2.

### Native invoker (performance design phase 2)

The per-request orchestration on the event loop thread moved from Python into
Rust (`src/invoker.rs`). `Invoker.drain`, the loop's reader callback, creates
each request's `contextvars.Context`, its `Invocation` (the native
`_InvocationControl`: cancellation completes only after the work does and is
declined while a sync call runs) and its eagerly started `asyncio.Task`; the
responses settled during one drain are published together afterwards. A
route qualifies for the lean native path when `_invoke` would call its async
handler with the native inputs unchanged: scalar path, query, header and
cookie inputs only, no dependencies, middleware, request metadata (routes of
an app with exception handlers always get metadata), principal or body. Its
handler runs inside `Call`, a Rust coroutine (and a subclass of
`Invocation`, so it is the request's invocation too) that calls the handler on
the task's first step with a bare request copied from a per-route template set as
`current_request` in the task's own context, then encodes an exact built-in
JSON value or exact declared model natively. Any other result, stream,
response with background tasks or exception goes to the worker's
`_plain_response`, `_lean_response` or `_lean_failed`, which keep the Python
path's handling (exception handlers run while the exception is being
handled). Bounds (`ge`, `gt`, `le`, `lt`, `min_length`, `max_length`) without a
pattern or converter are checked natively; a value outside them, or one that
cannot be compared exactly, takes `_invoke` and gets the same 422. Everything
else takes `_invoke` exactly as before. `Call` exposes the `cr_*` attributes,
so `inspect.getcoroutinestate` (used by anyio) works on `Task.get_coro()`.

Validation: `tests/python/test_native_invoker.py` covers route selection,
inputs and bounds, the task and request seen by handlers, exceptions
(including `BaseException` and errors raised when the handler is called),
streams, background tasks, response models, HEAD and 204, cancellation of a
suspended handler on disconnect, coroutine introspection and that a stopped
client leaves nothing alive. The full Python suite, `cargo test`, `cargo
clippy` and ruff pass. CPU per request on one core (server and `oha` pinned to
separate cores, 64 connections, three alternating runs against a build of
`04bbc82`, measured per thread from `/proc`): `/json` 12.8 to 11.5µs (76.8k to
86.4k requests/s) and `/items/{id}` 16.0 to 13.4µs (62.0k to 74.3k); the
Python thread's share fell from 3.5 to 2.4µs and from 5.5 to 2.7µs. At 64
connections a drain takes about 20 requests. This is exploratory evidence;
Python routes remain Tier 2.
### Rust request path copies and allocations

Implemented scope: internal changes with no behaviour change, the first part of
phase 1 in [performance-design.md](performance-design.md). Each HTTP/1
connection boxes the application's future once per request instead of holding
it inline: the connection future was about 40 KB and was copied on every
request. The rarely used asynchronous steps (shared rate limiting, metrics
scrapes, compression, uploads, static files, WebSockets) are boxed so they no
longer enlarge every request's future. Host and request-target checks validate
in place without allocating (the Host rules are unchanged and now have a table
test), request ids reuse the client's bytes or move a new id into the header
without a copy, the peer address is passed as an argument instead of a request
extension, header maps are sized for the headers added later, and response
heads are formatted into a buffer reused per connection.

Validation: the full Python suite, the native tests and `cargo clippy` passed.
Under callgrind (`benchmarks/profile/instructions.sh`, 5,000 requests),
user-space instructions per request fell from 57,959 to 55,615 on `/json`,
79,154 to 76,375 on `/items/{id}` and 21,392 to 19,177 on the native-only
`/healthz`. Wall-clock throughput differences are inside this host's ±7%
run-to-run noise. This is exploratory evidence; Python routes remain Tier 2.

### Query parsing without maps

Implemented scope: an internal change with no behaviour change, the second part
of phase 1 in [performance-design.md](performance-design.md). The request query
is decoded once with `form_urlencoded` into pairs that borrow the request
target unless they needed decoding, and scalar query parameters search those
pairs from the end, so a repeated key still binds its last value. Decoding is
lossy, as it was through `serde_urlencoded`, which never failed for string
pairs, so the unreachable "Invalid query string" rejection was removed. The
request timeout's future is boxed so the handler's state is not copied into
it.

Validation: the full Python suite, the native tests and `cargo clippy` passed,
with a new HTTP test that a repeated, percent-encoded query key binds its last
decoded value. Under callgrind, user-space instructions per request fell from
76,111 to 74,165 on `/items/{id}` and from 55,615 to 54,323 on `/json`. This is
exploratory evidence; Python routes remain Tier 2.

### Content-length from the size hint

Implemented scope: an internal change with no change on the wire, the third
part of phase 1 in [performance-design.md](performance-design.md). The router
sets `content-length` only on `HEAD` responses, whose body it drops; other
responses keep their exact size hint, from which the HTTP/1 writer and hyper
write the same header in the same place. This saves formatting the length into
a shared header value (two allocations) and a header map insert per request.
Integer parameters without a `+` sign or leading zeros are parsed in place
rather than through a normalised copy.

Validation: the full Python suite, the native tests and `cargo clippy` passed,
with unit tests for the `HEAD` and `GET` cases and for integer normalisation.
One run hit an existing race in
`test_worker_group_descendants_are_killed_after_leader_exit`, where two writes
to the captured output interleave; it passed on three reruns and is unrelated
to this change. Under callgrind, user-space instructions per request fell from
54,346 to 53,573 on `/json` and from 73,956 to 73,175 on `/items/{id}`. This
is exploratory evidence; Python routes remain Tier 2.

### Request arguments as a list

Implemented scope: an internal change with no behaviour change, the typed
route plan step of phase 1 in [performance-design.md](performance-design.md).
`bridge::Arguments` replaces the `serde_json::Map` that carried a request's
bound inputs to the loop thread. It is a list in parameter order whose keys
share the route's parameter names (`Arc<str>`), so binding an input no longer
copies its name or builds a B-tree. A name bound twice keeps one entry with
the last value, as the map did, so the native invoker's input count check is
unchanged. `benchmarks/profile/instructions.sh` gained `CONNECTIONS`, since
batching on the loop makes counts at several connections move by about 1%.

Validation: the full Python suite, the native tests (with a unit test for
repeated names) and `cargo clippy` passed. Under callgrind at one connection,
user-space instructions per request fell from 63,444 to 62,952 on
`/items/{id}`; `/json`, which has no inputs, is unchanged within 0.3%. This is
exploratory evidence; Python routes remain Tier 2.

### Rust event loop in the wheel

Implemented scope: the phase 4 spike's event loop moved from a standalone
crate and wheel into the server's build. `crates/bessemer-loop` is now a
workspace library whose classes register into `bessemer._native`; its Python
side is `bessemer._loop` and its behaviour tests are
`tests/python/test_event_loop.py`. `App._run` and `Worker` accept
`event_loop="bessemer"` (default `"asyncio"`), which builds every lane's loop
from `bessemer._loop.Loop`. No public setting, CLI flag or `App.run` argument
was added, so the 1.x API is unchanged. The loop is Linux only and is not
compiled elsewhere.

Validation: `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` passed (681 Python
tests, the native tests, clippy and ruff, now including the loop's harness).
The whole Python suite also passed with the default loop switched to the Rust
loop in the installed package, and the loop tests passed on free-threaded
3.14t. CPython's asyncio suite passed 2011 of 2011 against the built wheel. CPU
per request on `/json` at one connection fell from 37.3 to 31.1µs (three
alternating pairs; the server and `oha` pinned to separate cores); at 64
connections it was unchanged at about 10.7µs. This is exploratory evidence;
the loop is not used unless that internal option is passed.

### Single-thread worker on the Rust loop

Implemented scope: with `event_loop="bessemer"` and one loop per worker, the
HTTP server no longer has its own runtime. `serve` takes the loop
(`event_loop=`, internal) and spawns the server on a Tokio current-thread
runtime embedded in the loop (`crates/bessemer-loop/src/driver.rs`), so
connections and Python callbacks share the loop's thread. The loop runs its
callbacks inside that runtime and waits in it, with the GIL released. The
bridge wakes the loop directly (`Bridge.set_local_wake`) instead of through its
socket pair. `serve` returns an error if the loop closes before the server
stops, rather than waiting for ever. Several loops per worker, and the default
asyncio loop, are unchanged. No public setting was added.

Validation: `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` passed (682 Python
tests). The whole Python suite also passed with the default loop switched to
the Rust loop, which serves connections this way. The loop and fast-path tests
passed on free-threaded 3.14t. A new test checks that no server runtime
threads exist while a one-loop worker serves. CPU per request (three
alternating runs; server and `oha` pinned to separate cores): `/json` at one
connection 36.3 to 25.7µs, at 64 connections 10.7 to 9.4µs (92k to 105k req/s);
`/items` 37.9 to 27.2µs and 11.6 to 10.4µs. This is exploratory evidence; the
path is used only with the internal option.

### Event loop setting

Implemented scope: `event_loop` is a public server setting (`App.run`,
`bessemer run --event-loop`, `BESSEMER_EVENT_LOOP`, `[tool.bessemer]`), with
`"asyncio"` (the default) and `"bessemer"`. `"bessemer"` runs the Rust loop
described above, and with one loop per worker the single-thread worker. On
platforms other than Linux the worker logs a warning and uses asyncio
(`worker._resolve_event_loop`). Other values are rejected at settings time.
This is an addition only; no existing setting changed.

Validation actually run: `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` passed
against the built wheel (687 Python tests), with new tests for the default, the environment variable, the
CLI flag reaching the supervisor, rejection of unknown values, the non-Linux
fallback (platform mocked) and `App.run` passing the value on. `bessemer run` with
`BESSEMER_EVENT_LOOP=bessemer` served a handler on `bessemer._loop`, and on
asyncio without it. The earlier
whole-suite run with the Rust loop as the default still stands as the
stability evidence. Remaining gaps: the fallback has been exercised only with a
mocked platform, not on macOS or Windows; making the Rust loop the Linux
default waits for more soak time.

### Default event loop `auto` (6 November 2026)

Implemented scope: `event_loop` accepts `"auto"`, now the default for
`App.run`, `App._run`, `Worker`, the CLI and the settings. `"auto"` resolves to
the Rust loop on Linux and macOS when `bessemer._loop` imports and `loops` is 1,
and to asyncio otherwise, without a warning (`config.resolve_event_loop`).
`"bessemer"` is unchanged (warning and asyncio fallback off Linux and macOS,
and an `ImportError` if the loop is broken); `"asyncio"` is unchanged and is the
documented escape hatch. Free-threaded builds with `loops` above 1 keep the
asyncio layout under `"auto"`. `io_backend="io_uring"` applies to an
auto-resolved Rust loop; with auto resolving to asyncio it gives today's warning
and epoll fallback. The supervisor's `listening` line names the resolved loop.
Also in this change: the Rust loop times handles in debug mode and logs slow
ones on asyncio's logger in asyncio's format (one relaxed atomic load per
handle with debug off), and debug handle `repr` ends with `created at`.
Benchmark scripts that meant asyncio under the name `bessemer`
(`benchmarks/compare/servers.py`, `benchmarks/profile/instructions.sh` and
`profile_route.sh`) now say `asyncio` explicitly. The M0 qualification scripts
(`benchmarks/qualify_http.py` and others that start `bessemer run` without a
loop) were not changed and now run the default loop.

Evidence: the compatibility sweep of 6 November 2026 (Linux, CPython 3.13, one
worker; anyio, httpx, aiohttp, SQLAlchemy, redis, asyncpg, OpenTelemetry, TLS,
subprocesses, signals, cancellation) found the Rust loop identical to asyncio
except slow-callback warnings (closed here). CPython's asyncio tests: 2011 of
2011 on a rerun. Validation run for this change, Linux x86_64, CPython 3.13,
installed wheel: Python suite OK with the new default and with `BESSEMER_EVENT_LOOP=asyncio` (counts below); benchmark tests 21 OK; `cargo fmt --check`, `cargo
clippy --workspace --all-targets --locked -D warnings` and `cargo test
--workspace` clean (the loop crate's `workers_sharing_a_listener_split_the_connections`
failed once under load, `[2, 298, 0]`, and passed on three reruns). `ruff
check` and `ruff format --check` pass after rebasing onto the lint-fix commit. A CI job now forces `BESSEMER_EVENT_LOOP=asyncio`.

Review follow-up: `bessemer._loop` no longer touches
`asyncio.DefaultEventLoopPolicy` at import (deprecated in 3.14, removed in
3.16); `EventLoopPolicy` is built on first use with the warning silenced, and
`config.native_loop_available` treats any exception from the import as
unavailable, so `auto` falls back instead of failing under `-W error`. Checked
on a free-threaded CPython 3.14.6 build: `-W error` import, `auto` resolution
and a default `TestClient` request work. `tests/python/event_loop_env.py` makes
`BESSEMER_EVENT_LOOP` set the default for `App.run`, `App._run`, `Worker` and
`DEFAULTS` for the whole suite (loaded by `test_00_event_loop_env.py`; no library
change): a forced-asyncio run logged 60 supervisor `listening` lines with
`event_loop=asyncio` and a `bessemer` run 60 with `event_loop=bessemer`. The
supervisor logs the resolved loop without importing the loop module. Final
counts: 862 Python tests, OK, 28 skipped, in the default run and with
`BESSEMER_EVENT_LOOP=asyncio`; full `scripts/check.sh` passes.

Remaining gaps: macOS, Python 3.12 and 3.14, free-threaded builds, `loops` above
1 with `"bessemer"`, soak and descriptor growth, HTTP/2 clients and the
`test_runners` SIGINT tests under load (three timeouts in one loaded sweep run,
not reproduced) are not covered by this validation. Overload behaviour differs:
at 1,024 connections the asyncio worker answered 503 where the Rust loop did not.

### Loop buffer and compiled route plans

Implemented scope: the Rust loop no longer zeroes its 3 KB epoll buffer on
every iteration (made once per run in the driven loop, left uninitialised
where `epoll_wait` fills it). Routes are compiled once into typed parameter
sources and kinds, parsed header names and per-route flags, replacing string
comparisons over the parameter list on each request. Behaviour, error bodies
and the public API are unchanged.

Validation actually run: `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`
passed (684 Python tests, 137 Rust unit tests including new ones for route
plans and source/kind parsing, clippy and ruff), and the loop and fast-path
tests passed against the built wheel. CPython's asyncio suite against the
wheel runs in CI's event-loop job, not locally. Measurements are exploratory
callgrind instruction counts at one connection on the Rust loop (`/items`
51,091 to 47,737, −6.6%; `/json` 42,957 after), not a formal performance
acceptance run. Remaining gaps: the per-request timer, header maps and the
response path are unchanged (phase 1's lean request objects).

### Batch buffers and per-request maps

Implemented scope: the invoker reuses its job and cancellation buffers
across batches (swapped with the bridge's under its lock), keeps one eager
task options dict, matches cancellations in a sorted list, and the processing
deadline is stored in a response's extensions only when the response may be
compressed, the one reader of it. Behaviour and the public API are unchanged.

Validation actually run: `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`
passed (687 Python tests, 137 Rust unit tests, clippy and ruff). Measurement
is an exploratory callgrind count at one connection on the Rust loop
(`/json` 43,039 to 41,488 instructions per request), not a formal performance
run.

### Request deadline queue

Implemented scope: request deadlines no longer use a Tokio timer per
request. Each server has a deadline queue (`src/deadline.rs`) with one FIFO
per distinct timeout (the server's `request_timeout` and each per-route
`timeout`) and one sweeper task, started on the first request that waits, on
whichever runtime serves it (the loop's embedded single-thread runtime or the
default multi-thread one). A request registers when it first returns pending,
reusing the finished slot at the front of its FIFO; the sweeper sleeps until
the earliest deadline (and never longer than the shortest timeout while
requests arrive), marks expired requests and wakes them. A registration whose
deadline is earlier than the sweeper's armed time wakes it; after an idle
period the sweeper parks without a timer. Everything around the deadline is
unchanged: the request is polled before its deadline, a late ready response is
still a 504 "Request timed out", dropping a request still cancels its Python
work, a timed-out incomplete body still answers `Connection: close`, the
existing deadline checks before and after dispatch remain, and the streaming
per-chunk timeout and WebSocket timeout still use Tokio timers.

Validation actually run: `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`
passed (687 Python tests, 142 Rust unit tests, clippy and ruff). New Rust tests cover a deadline firing on the
current-thread and multi-thread runtimes, a shorter timeout registered behind a
longer one, slot reuse for sequential requests, and compaction and silence of
dropped requests. An ad hoc end-to-end run against the installed wheel on both
`event_loop="bessemer"` and `"asyncio"` saw 504 at the per-route (0.3 s) and
server (0.5 s) timeouts within 3 ms, the handler's cancellation, `Connection:
close` on a timed-out incomplete body, and normal responses afterwards.
Measurement is an exploratory callgrind count at one connection on the Rust
loop (`/json` about 41,380 to 40,740, −1.55%; `/items/42` 45,977 to 45,208),
not a formal performance run. Remaining gaps: the sweeper wakes at least once
per shortest timeout while requests keep arriving (every 10 ms for a 10 ms
route timeout); a FIFO keeps finished entries behind a long-running request
until compaction (bounded at twice the live count, at least 64); timer
starvation behaves as before (a late wake still fires, only later).
### Response headers written directly on HTTP/1

Implemented scope: when the native HTTP/1 server writes a response, the
`x-request-id` and security headers (`x-content-type-options`,
`x-frame-options`, `referrer-policy`) are passed from `Controls::finish` to
the writer as `DirectHeaders` instead of being inserted into the response's
`HeaderMap`. The writer drops any value the application gave for those names
and writes ours, so the wire output matches `insert` semantics. HTTP/2,
upgraded connections served by hyper, and Rust callers that read the
`Response` keep the headers in the map. A 1xx final response still becomes a
bare 500. CORS headers still use the map. The public API is unchanged.

Validation actually run: `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`
passed (689 Python tests, 138 Rust unit tests, clippy and ruff). Two earlier
runs each failed once in `test_abandoned_handshake_holds_its_slot_through_cleanup`,
a WebSocket test (served by hyper, not this writer) with a 5-second deadline
on a loaded shared machine; it then passed in 5 of 5 runs of its class, 7 of 8
runs of its module and a full-suite run on each of the new and baseline wheels,
so it is recorded as a timing flake, not a regression. New tests cover the HTTP/1 writer with an application
overriding `x-frame-options` (twice) and `x-request-id`, the 1xx case, and an
end-to-end check that HTTP/1.1 and HTTP/2 (curl, prior knowledge) both carry
exactly one value of each control header with the application's override
replaced. Measurement is an exploratory callgrind count at one connection on
the Rust loop (`/json` 41,716 to 40,405, `/items/42?q=y` 46,334 to 45,108
instructions per request), not a formal performance run. Remaining gaps: the
header order on HTTP/1 differs (control headers now follow the application's
headers instead of taking an overridden header's place); CORS and other
controls still go through the map.
### Leaner request head

Implemented scope: the HTTP/1 parser maps the sixteen most common header
names, sent in lowercase, straight to their standard `HeaderName` by one
fixed-length comparison; any other spelling (including Title-Case) still goes
through `HeaderName::from_bytes`, so names, values, framing and the smuggling
checks are unchanged. The header map is filled in place inside the request,
the request is built with an empty body (replaced when the head frames one),
and the parsed head stays boxed until the exchange. `Controls::begin`'s
result boxes its rare rejection response and the request's tracing span, so
it shrinks from 456 to 232 bytes. The `Request` handlers and Python see and
the public API are unchanged.

Validation actually run: `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` passed
(687 Python tests, 143 Rust unit tests, clippy and ruff). New Rust tests check
that every standard name, in lower, upper and Title-Case, and every one-byte
change of each common name, resolves to what `HeaderName::from_bytes` returns
or defers to it, and that lowercase and Title-Case heads parse to identical
header maps and framing. Measurement is an exploratory callgrind count at one
connection on the Rust loop with a private vgdb prefix (`/json` 41,482 to
about 40,530; `/items/42?q=y` 46,009 to 45,221), not a formal performance run.
Remaining gaps: Title-Case names (as curl and browsers send over HTTP/1.1)
take the old path; header value validation, the header map inserts and the
moves of the request and handler futures in `Dispatcher::call` and `handle`
are unchanged; a traced request makes one more small allocation for its span.

### Python-side request overhead on the Rust loop

Implemented scope: internal changes that cut Python work per request, mostly
on `event_loop="bessemer"`; behaviour and the public API are unchanged.

- Native invoker: the bare `Request` is allocated with its type's `tp_alloc`
  (checked per call to be `object.__new__`'s; otherwise the Python route) and
  given a copy of the route's template dict. A lean `Call` reports whether
  its eager start finished, so `task.done()` is asked only on the `_invoke`
  path and for task factories. `Worker._accepting` is a property backed by a
  native `Switch` that the invoker reads per job, so a handler that stops
  accepting still stops the next job of its batch. The loop's task factory is
  read directly when `get_task_factory` is asyncio's own. The Rust loop
  answers `is_running` natively, which every eager `Task` asks.
- Body routes: a lean async route whose only non-scalar input is one Pydantic
  body model with a native body plan (no `Body()` validator, embed, body
  containers or `model_validate` override) now runs on the native invoker.
  The model is built from the raw body with the same plan
  `bridge::python_arguments` uses; anything the plan cannot build exactly
  (values Pydantic would coerce or reject, `null`, a missing body) takes
  `_invoke`. 415, 413 and invalid-JSON 422 responses are produced by the
  server before either path, so they are unchanged.
- Streaming on the Rust loop: when the stream pump runs on the loop's thread,
  a read returns buffered bytes or a bare future the producer fills, instead
  of a task and a concurrent future per chunk; a stream without background
  tasks or cleanup carries its end in the last batch. Callbacks queued from a
  Tokio task on the loop's own thread wake the loop through its driver instead
  of the self-pipe. Building a `Response` with a media type no longer raises
  and catches `KeyError` in `Headers.__contains__`, validates header values
  with one regex and remembers up to 512 short validated pairs, and
  `background_tasks` imports only when a response carries tasks. The asyncio
  worker and several loops per worker keep the old stream path; ASGI
  middleware still sees a plain end of stream.

Validation actually run: `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`
passed against the installed wheel (714 Python tests, 146 Rust unit tests,
clippy and ruff). `NativeInvokerTests` and the HTTP streaming tests now also
run on the Rust loop. New tests cover request independence, a handler that
stops accepting mid-batch, an installed task factory, `is_running`, a
backpressure test for async and sync generators with a disconnect, and
`tests/python/test_native_body.py`, which compares 31 body cases (content
types, coerced, invalid, empty, `null`, too large, Optional, embedded,
validators) byte for byte against the Python path on both loops, and checks
`current_request`, `current_task` and exception handlers. Exploratory
callgrind counts at one connection on the Rust loop against a build of
`f37faf5`: `/json` 39,689 to 37,833, `/items/7` 43,620 to 41,688, `/echo`
with a one-item order 86,287 to 60,436 and with a twenty-item order 311,347
to 286,555 (most of the remainder is native body parsing and encoding). A
four-chunk stream fell from about 363k to 194k, and a sixteen-chunk stream
that awaits between chunks from about 890k to 585k (whole-run totals against
a build of #62's branch, since the counter reset is unreliable
for streams). Remaining gaps: `task.cancelled()` is still asked as a lean
task finishes; `asyncio.Task` construction itself (about 7k per request) is
unchanged; a generator that awaits between chunks still costs about 27k per
chunk, and a sync iterator one executor hop per chunk. This is exploratory
evidence; Python routes remain Tier 2.

Follow-up around the eager `Task`: a lean route's `Call` extends
`Invocation`, so each lean request allocates one object for both (the
worker's `_lean_response`/`_lean_failed` and the lane's dicts receive it; the
`_invoke` path keeps a plain `Invocation`); the reused eager task options
replace their `context` entry in place (None between calls) instead of
adding and deleting it, which had made the dict resize every few requests;
and the outbox keeps its buffer between drains. Callgrind at one connection
on the Rust loop against `149ad8a`: `/json` 37,723 to 36,906, `/items/7`
41,767 to 40,798. `NativeInvokerTests`, the event loop and streaming tests
pass on CPython 3.12, 3.13, 3.14 and 3.14t.

### io_uring socket I/O (phase 5)

Implemented scope: `io_backend` is a new, additive server setting (`App.run`,
`bessemer run --io-backend`, `BESSEMER_IO_BACKEND`, `[tool.bessemer]`) with
`"epoll"` (the default) and `"io_uring"`. With `"io_uring"`, a worker that
serves connections on the Rust loop (`event_loop="bessemer"`, one loop) accepts,
reads and writes its sockets through one io_uring per loop thread
(`crates/bessemer-loop/src/uring.rs`): multishot recv into a 4096 x 2 KiB provided-buffer ring (each buffer is copied
out and returned at once), and the sends queued during a pass of the runtime's
tasks submitted together with completion processing in one `io_uring_enter`.
The ring uses `SINGLE_ISSUER | DEFER_TASKRUN | TASKRUN_FLAG`; a pump task on
the loop's embedded runtime runs the submit/complete cycle and sleeps on an
eventfd registered with the ring (the ring descriptor itself was not reported
readable to epoll under `DEFER_TASKRUN` on Linux 6.18). With connections open,
the pump also checks for completions after 10 ms without a wake. This keeps
pending I/O moving on kernels that miss deferred eventfd notifications.
The transport takes
either listener (`transport::Listener`) and the HTTP/1, HTTP/2, TLS and
WebSocket paths run unchanged over the io_uring stream. Recv pauses above
64 KiB of unread input, a write takes at most the room left under 256 KiB
unsent, and a dropped stream keeps sending what it wrote for up to 30 s, as
the kernel would for a closed epoll socket, while still holding its
connection slot, so `max_connections` and the graceful drain count it. If the ring cannot
be set up (seccomp `EPERM`, `kernel.io_uring_disabled`, a kernel before 6.1 or
without multishot recv or buffer rings), the worker logs the reason and
serves on epoll. With asyncio or several loops it logs a warning and serves on
epoll. `deploy/seccomp-io-uring.json` is Docker's default seccomp profile plus
the three io_uring system calls, documented in `docs/deployment.md`. The
default, the FastAPI-compatible API and existing settings are unchanged.

Validation actually run: `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`
passed against the built wheel on top of #64 (697 Python tests, the Rust suites with 11 new io_uring tests, clippy and ruff). New Rust tests run the
io_uring listener and stream directly: 64 concurrent echo connections, 4 MiB
each way (pausing recv and partial sends), dropping streams with flushed and
unflushed writes, replacing the listener on one thread, and a seccomp filter
returning `EPERM` for `io_uring_setup` handing the listener back for epoll. New
Python tests serve requests, a 900 KB request body, a 3 MB response, a stream,
a WebSocket, 32 concurrent keep-alive clients and abandoned half-requests on
`io_backend="io_uring"`, and check that a ring exists. The whole Python suite
(695 tests) also passed with the defaults switched to the Rust loop on
io_uring, except the one test that asserts the default has server runtime
threads. Measured with the spike's method
(`benchmarks/results/2026-11-05/io-uring-backend`): `/json` CPU per request
with the server core saturated fell from 13.8 to 11.1µs at 64 connections and
from 15.1 to 11.5µs at 1024 (72k to 89k and 65k to 85k req/s on one core).
This is exploratory, single-host evidence. Remaining gaps: registered (fixed)
file descriptors, zero-copy sends and `sendfile` through the ring are not used;
the fallback was tested with a seccomp filter in-process, not in a Docker
container; the provided-buffer memory (8 MiB) is left allocated when a loop
thread exits; no soak run yet.

Several workers. The first version accepted with a multishot `accept`. The
workers share the supervisor's listening socket, and the kernel gives each new
connection to the first waiting accept request, so with two workers one took
every connection (found by the current-main comparison, #67: 606 CPU ticks
against 15). The io_uring listener now accepts when the runtime's reactor
reports the socket readable, as the epoll path does, and keeps io_uring for
reads and writes; pending connections wait in the kernel backlog, and the
256-connection accept queue limit went with the multishot accept. A new Rust
test with three workers on one listener failed before the change (0, 0 and 300
of 300 connections) and passes after it. Measured with
`benchmarks/profile/io_backend.sh` (now with `WORKERS`), see
`benchmarks/results/2026-11-05/io-uring-workers`: two workers on two cores
split the load evenly (0.92 to 0.98 of a core each) and io_uring served 172k
against epoll's 162k req/s at 64 connections (11.1 against 11.9µs per request)
and 169k against 156k at 1024 (11.2 against 12.4µs). Three workers could not
be saturated with the client on the one remaining vCPU; there the two backends
were level and every worker got connections.

### Pre-release security assessment

Recorded in full in [security-assessment.md](security-assessment.md), with a
severity for every finding. Implemented: every accepted connection (HTTP/1.1,
the hyper upgrade hand-off and so WebSockets, and HTTP/2) is wrapped in
`http1::SendDeadline`, so a write, flush or shutdown that makes no progress
for the longest request timeout closes the connection; before, a client
that stopped reading held its slot and response bytes indefinitely (M-1).
Progress is any wake from the underlying stream, so buffered transports
(io_uring, TLS) draining to a slow reader are not cut off. Chunked bodies
with control characters in an extension or trailer are refused (L-3), and the
dev/CI `opentelemetry-api` pin is 1.45.1 (L-4). Validation: Rust tests for a
peer that stops reading, a slow reader that keeps draining, and a buffered
flush that stays pending for longer than the deadline while making progress;
the full Python suite (723 tests) on the built wheel; a randomised parser
and chunked-decoder fuzzer (`src/http1_fuzz.rs`, over 100 million iterations
clean); seventeen smuggling and framing probes against a running server; and
`cargo audit` and `pip-audit`. A probe with 40 pipelined 2 MB responses and a
client asleep for 8 s kept the connection open on the old build and closed it
3 s into the stall on the new one. Remaining gaps: HTTP/2 streams stalled by
flow control while the socket stays readable are not timed out (L-1);
dependency audits do not run in CI (L-5); key sets without `kid`s try every
key for an unknown token (L-6). No external audit or coverage-guided fuzzing
has been done.

At `e70b096`, a follow-up assessment built and installed a macOS arm64
CPython 3.13 wheel, passed 26 focused JWT/static/HTTP/2 tests and ran two
native probes. An ID-token-shaped, locally signed JWT passed a `Principal`-only
route under `JWTAuth.entra` when browser and API audiences shared one app ID;
an explicit scope check rejected it. One HTTP/2 peer held eight 4 MiB responses
without window updates, exhausted the default response budget and made later
requests return `503` until it disconnected. Code review also found writable
Python buffers aliased as immutable Rust slices in the opt-in Linux event loop,
and a conditional symlink replacement race when untrusted actors can write the
static directory. At that revision these were open, as were WebSocket Origin
responsibility, kidless-JWKS CPU amplification and missing scheduled audits. Fresh
RustSec and pinned Python lockfile audits found no known advisories. The current
image was not rebuilt or OS-scanned. Details and severity are in
[security-assessment.md](security-assessment.md).

On 6 November the candidate was changed to enforce an Entra access-token
profile, bound kidless key searches, expire stalled HTTP/2 connections, copy
mutable event-loop send buffers, pin and safely open static files, require an
explicit browser WebSocket origin allowlist, reject duplicate credential
headers and run dependency audits in CI. The rebuilt macOS wheel passed 30
focused tests and the ID-token and stalled HTTP/2 probes; 12 Rust JWT tests and
focused HTTP/2 and static-file tests passed. The mutable-buffer event-loop
regression passed on macOS. The Linux event-loop crate passed a cross-target
check and Clippy, but its new runtime regression was not run on Linux locally.
HTTP/2 closes the whole connection when any stream stalls; the
16 KiB progress granularity can also close very slow but moving downloads.

### Workers from app.run

Implemented scope: `App.run(workers=...)` is a new, additive argument. The
default, 1, serves from the calling process as before. 0 (one worker per usable
CPU, `cpu_quota_count`) and 2 to 256 run the existing `Supervisor` from
`app.run()`. The application is found as a module-level variable and handed to
the supervisor as `module:variable`; a script run as `python script.py` is
named by its file stem and its directory goes first on the workers'
`sys.path`, ahead of the working directory, and `python -m package.module` uses its module name. Server
settings are validated, TLS files and `upload_dir` checked and the app built in
the parent before any worker starts; `metrics_path` with more than one worker
is refused as with the CLI. A call to `app.run()` while a supervised worker
imports the application (a missing `if __name__ == "__main__":` guard) fails
with a configuration error (exit 78, not retried) naming the guard. Supervisor
recovery settings keep their defaults on this path, and `BESSEMER_*` and
`[tool.bessemer]` are not read.

Validation actually run: `tests/python/test_run_workers.py` covers the target
lookup (module, script, `-m`, a launcher's `__main__` alias, a script shadowed
by a sibling package, refused non-module app), argument checks, settings
handed to the supervisor, metrics refusal, a failed supervisor raising, and a
script started from another directory holding a same-named decoy module
serving requests from two worker
processes and exiting 0 on `SIGTERM`. Checked by hand: an unguarded script
fails at once with the guard message, and `workers=0` starts one worker per CPU
and stops cleanly on `SIGINT`.

## 8 November 2026 final pass: float cache placement and wrapped response models

The float format cache moved out of the shared encoder scratch space into its
own thread-local (fixed 128-slot table, 48-byte slots, about 6 KiB, built
once at a thread's first float encode and never grown; per-thread on
free-threaded Python with a borrowed-table fallback that formats plainly).
Main's later lazy fallback for the per-call scratch build (2376f1e) removed
the other half of that hazard from the encoder side; with the table outside
`Scratch`, a rebuilt fallback space is three empty vectors. Measured effect
of the move (one quiet session, one connection, self cost, this tree before
and after the move against the same main wheel): `/items/7?q=abc`
33,676 to 33,428, `/json` 30,621 to 30,473 (a later pair 30,224 to 30,436),
and on `/big` the cache nets about -8.7k instructions per request over main's
wheel in a same-session pair (main 436,675, this branch 427,940): zmij's
self cost fell 44.2M to 15.5M per 3,000 requests while the thread-local's own
cost is 19.3M and about 0.3M of TLS addressing. The remaining losses on
routes that encode no floats (up to about 0.7% on /json and /items, repeat
pairs in the same window under the 2% CI gate) are the difference between
invoker and encoder functions that the two builds inline differently.

Wrapped response models: a `response_model` annotation can now be a wrapper
around plain models - `Item | None` (either union order), `list[list[Item]]`,
`dict[str, Item]`, and compositions (defaults of the model still fill from
their pre-encoded bytes inside any wrapper; a None writes null only for an
optional root or inside a list/None wrapper). The plan is split into the
model body and its response shape, and the encoder walks the Python value
against that root in one pass with the list encoder's reading style and
main's free-threaded snapshotting (42fec78): a string-keyed dict is copied
under its critical section before its entries are read, exact str keys only,
values encoded by their own nodes, keys written in the dict's order (matching
Pydantic's dict[str, T] serialization), model fields in declaration order.
Anything inexact refuses and keeps Pydantic's pipeline, so outputs and errors
are byte-for-byte unchanged; byte parity is pinned against
`TypeAdapter.dump_json` for every wrapper at the unit level and for routes
through both the native invoker and the Python response path (behind
middleware).

Measured per request at one connection, CPython 3.13, main's wheel
(75a64bf) to this branch's, one quiet session (self cost):

A plain body plan keeps the pre-wrapped `list` encode through
`_encode_model_list_json` (the free-threaded stress test's shape), through a
body-level shim with the same critical-section reading rules; a list-rooted
response plan encodes through its own root. The free-threaded qualification
(tests/python/test_free_threaded.py on CPython 3.14t with PYTHON_GIL=0) and
an extra 3-thread, 15,000-encode stress run under continuous mutation of the
encoded dicts (0 refusals, 0 malformed outputs) pass on this branch's wheel.

| Route | main | this branch | |
| --- | ---: | ---: | --- |
| GET /json (matrix) | 30,312 | 30,508 | +0.6% |
| GET /json (compare app) | 30,241 | 30,388 | +0.5% |
| GET /items/7?q=abc (compare app) | 33,225 | 33,392 | +0.5% |
| GET /models, `response_model=list[Item]` | 192,726 | 70,232 | -64% |
| GET /big | 433,456 | 427,955 | -1.3% |
| POST /item (one `Item`, returned) | 95,304 | 38,983 | -59% |
| POST /echo (20-item `Order`, compare app) | 187,168 | 184,882 | -1.2% |
| GET /optional_model (`Order | None`, compare bench app) | 129,169 | 51,922 | -60% (main takes the Pydantic pipeline) |
| GET /nested_lists (`list[list[Item]]`) | 124,626 | 50,228 | -60% |
| GET /model_dict (`dict[str, Item]`) | 98,995 | 38,721 | -61% |

The final wheel (body-list shim included) was re-measured in one quiet
session for every row above. The full check on this tree passes: 243 Rust
tests, 1004 Python tests (34 platform skips), 23 harness tests, formatting,
Clippy at zero warnings, Ruff; the free-threaded qualification suite passes
on 3.14t with PYTHON_GIL=0, exercising the response encoder's
critical-section snapshotting under concurrent mutation.

## Operational contracts

The CLI process supervisor runs on Linux, macOS and Windows. Linux has the
qualified parent-death and zombie-safe process-group cleanup path. Each worker
owns one event loop (more with `loops`) and a bounded sync pool. Limits apply per worker unless explicitly documented. A
worker replacement overlaps at most one old draining worker in its slot.
Deliberately detached descendants remain the container/cgroup's responsibility.
The supplied container runs Tini as PID 1 to forward signals and reap adopted
descendants. Bessemer supervises its tracked worker leaders. A custom image that
runs the CLI as PID 1 needs an init/subreaper for application grandchildren.

A request capacity slot remains held through actual sync work and cancellation
cleanup. The supervisor can terminate a non-cooperative process after its drain
deadline. BackgroundTasks run after the response has been delivered, with the
request keeping its admission slot until they finish. Generator dependency
cleanup completes before the response is sent, unless background tasks are
queued or the response streams: then it runs after delivery, and a failure in
it is logged rather than changing the response. Native pre-handler errors do not
currently invoke Python custom exception handlers.
Yielding cleanup can keep all request slots occupied while the heartbeat stays
healthy. The default recycling limits are disabled, so native health alone does
not guarantee automatic recovery. See [stuck work](supervision.md#request-deadlines-and-stuck-work)
for cooperative cleanup, lifetime recycling and functional-probe policies.

JSON integers preserve precision up to 4096 digits; floats must be finite. JSON
nesting is capped at 64 levels. Route literals must be ASCII URI text, with
explicit percent encoding for non-ASCII literals; parameter values support
Unicode. Cookie parsing uses strict RFC 6265 octets per pair: a pair that is
not well formed is left out, the first cookie with a name wins, and a request
is never refused for its cookies. Validation errors omit raw input values and arbitrary validator
messages; reported locations can retain submitted dictionary keys.
Explicit HTTPException details remain application output.

Default application request/response bounds are 1 MiB/4 MiB. Normalization and
native encoding are bounded; application code and external model serialization
can allocate before the framework sees a result. Application response headers
are capped at 64 fields and 16 KiB. The default request transport uses at most
1024 connections, 64 headers, 32 KiB header buffer, a 10-second header deadline
and an 8192-byte normalized request target. The target limit applies to
`http::Uri`, which may strip fragments; the full raw request line/header block
is still bounded by the header-buffer limit. See configuration docs for ranges.

Aggregate retained request and response payload budgets each default to 32 MiB
per worker, are capped at 1 GiB and cannot be smaller than the corresponding
individual size limit. Incoming actual body chunks stay charged through Python
completion/cancellation cleanup; response bytes remain charged through transport
ownership, including native static schema/docs responses. Small native health
and error replies are exempt; metrics retains its separate 4 MiB single-scrape
guard. This is logical payload accounting, not a physical heap guarantee:
application/model allocations, temporary serialization, headers, startup storage
and kernel buffers remain outside the budget. Independent worker/replacement
budgets can overlap. See [application API](application-api.md) for configuration.
Processing deadlines cover body reading, validation, submission, handler/cleanup
and encoding to response readiness, excluding final socket drain. Synchronous
GIL-held work cannot be preempted, and timed-out cleanup can continue while
holding request resources. Admission `503` and incomplete-body `504` close the
connection; a handler `504` after a consumed body preserves keepalive.

API keys and metrics tokens are read from named environment variables; no key
values are exported in route/schema configuration. Host allowlists, proxy trust
and health exemptions are explicit. Rate limits are process-local unless a
Redis store shares them across workers and replicas. Metrics
require one worker until cross-process aggregation exists, use fixed/bounded
labels and a 4 MiB scrape cap, report omitted series, and admit only one scrape
body at a time. Access logs are best-effort through a bounded queue and never
include raw URLs, query strings, request bodies or authorization headers.
Metrics duration/in-flight accounting ends when the response is ready and
excludes socket drain; response byte reservations can persist through that drain.

Native TLS termination uses rustls with PEM files read once at startup
(`--tls-cert`, `--tls-key`), TLS 1.3 minimum by default and 1.2 by
`--tls-min 1.2`. Mutual TLS verifies client certificates against
`--tls-client-ca` (required by default, or `--tls-client-auth optional`) and
exposes the verified leaf as `request.client_certificate`. `--tls-client-crl`
adds PEM certificate revocation lists: a revoked client certificate is
refused, and so is one whose issuer has no CRL in the file or whose CRL is
past its next update (as OpenSSL does). Only the client's own certificate is
checked against them; intermediates are trusted by being in the CA bundle,
and client OCSP checks are not supported. `--tls-ocsp-response` staples a DER
OCSP response for the server certificate to every handshake; Bessemer does not
fetch or validate it, so a job (for example `openssl ocsp` or the CA's
tooling) must refresh the file before it expires, and the reload then picks
it up. The certificate, key, client CA, CRL and OCSP files are re-read every
`--tls-reload-interval` seconds (60 by default, 0 disables); new connections
use changed files once they form a valid configuration, while open
connections keep the one they started with. A change that fails to load is
logged and the working certificate stays in use. The TLS handshake
shares the header deadline and connection limit, and a connection over capacity is closed
rather than answered in plaintext. Use ingress for deployment access controls
and infrastructure policy.

HTTP/2 is served by default (`--http auto`) through hyper: negotiated by ALPN
over TLS, and by prior knowledge (the client preface) on plaintext, so an
ingress can speak h2c to workers on the same port as HTTP/1.1. Each connection
allows 100 concurrent streams, applies the header-size and header-count
limits, caps client resets before the server reads a stream (rapid-reset
protection) and is closed with GOAWAY after a header-timeout period with no
open streams. Application admission stays bounded by the in-flight limits.
WebSockets also open over HTTP/2 by extended CONNECT (RFC 8441, advertised in
SETTINGS): each session is one stream, counts toward the 100-stream limit,
keeps the connection from being closed as idle, and receives the same close
on shutdown as an HTTP/1.1 session. A connection admits at most 100 WebSocket
handlers at once, each counted from the handshake until the handler finishes,
so refused handshakes whose handlers are still cleaning up cannot accumulate;
beyond that a handshake gets 503. `--http 1.1` turns HTTP/2 off. h2spec
runs in CI over TLS and plaintext (`scripts/h2spec.sh`).
Health reports process reachability; application readiness must check its own
resources. The included production example demonstrates that separation.

## 1.0 release scope

`1.0.0rc1` freezes the public API described in the
[changelog](../CHANGELOG.md#100rc1---2026-11-05): `bessemer.__all__`, the
public FastAPI/Starlette-style submodules, CLI flags, `BESSEMER_*` settings
and `[tool.bessemer]` keys. The Rust event loop and the io_uring backend are
experimental: their setting names are stable, but their behaviour is not
covered. After the `auto` change the Rust loop is the default on Linux and
macOS with one loop per worker (`event_loop="asyncio"` opts out); io_uring
remains opt-in. The 1.0 line is defined as that API freeze on the qualified
Linux x86_64 runtime (CPython 3.12, 3.13, 3.14 and free-threaded 3.14t), released
by merging a version bump ([release process](releasing.md)). `1.0.0` is the
first stable release of that line, built from the RC14 runtime source
([release record](#9-december-2026-the-100-release)). It does not claim that
the gates below are closed.

The release workflow covers gate 2's clean remote CI on the exact tagged
revision itself: it re-runs the full suite against each built wheel before
publishing, and can be run by hand as a dry run. Gate 1 cannot be completed on
a single machine because it needs a separate load-generator host. Gates 3 to
5 are post-1.0 feature and platform work.

## Remaining release and specification gates

1. **Formal performance acceptance.** Dedicated server/load machines, pinned
   server cores, five 60-second samples after 30-second warmups, <=3% spread,
   fixed-rate latency and representative workload comparisons. The local M0
   run exceeded the spread ceiling and was load-generator constrained. It
   establishes neither the 60% target nor the 40% stop threshold result.
2. **Candidate qualification.** Finish immutable candidate soak/failure/fuzz
   runs, compare resource use and shutdown under load, validate the final Docker
   image and complete clean remote CI for the exact source revision.
3. **Fast path and scaling.** Complete the Rust-driven/batched Tier 1 execution
   path and multicore performance evidence. Free-threaded CPython 3.14t is
   built and fully tested in CI, the native encoder is safe against concurrent
   mutation there, and sync handlers scale across cores in one worker
   ([API](application-api.md#free-threaded-python)). Async handlers can run on
   several event loops per worker (`loops`), which nearly doubled a Pydantic
   route on three cores in one process.
4. **Broader framework surface.** Native JWT verification with static and
   remote, auto-refreshing JWKS is implemented
   ([controls](production-controls.md#jwt-bearer-authentication)), with a
   Entra ID preset for single tenants and explicit multi-tenant lists (up to
   1024 tenants); accepting any tenant without a list is deliberately out of
   scope. Streaming responses and
   server-sent events are implemented ([API](application-api.md#streaming-responses-and-server-sent-events)).
   WebSockets are implemented natively ([API](application-api.md#websockets)),
   with opt-in `permessage-deflate`.
   Native gzip and Brotli response compression, including streamed responses,
   is implemented ([controls](production-controls.md#response-compression)).
   Native static files with conditional, range and precompressed responses are
   implemented ([API](application-api.md#static-files)). FastAPI-style
   `@app.middleware("http")` wraps Python routes without re-encoding their
   bodies ([API](application-api.md#http-middleware)). Route names with
   `url_path_for`/`url_for` and the `response_model_*` serialization options
   are implemented ([API](application-api.md#route-names-and-urls)), as is
   mounting a Bessemer sub-application
   ([API](application-api.md#mounting-applications)), as are mounted ASGI
   apps, standard ASGI middleware and lifespan state, which run off the
   native fast path ([parity](fastapi-parity.md#asgi-middleware)). FastAPI's security dependencies (HTTP
   Bearer/Basic/Digest, OAuth2 and OAuth2 bearers, OpenID Connect, API keys, `SecurityBase` and the password form) are
   implemented with OpenAPI entries ([API](application-api.md#security-schemes)),
   as are `Security()` scopes and `SecurityScopes`.
   OpenTelemetry tracing (W3C Trace Context propagation and native OTLP/HTTP
   JSON span export, [controls](production-controls.md#opentelemetry-tracing))
   is implemented; OTLP metrics and logs, gRPC/protobuf export and WebSocket
   spans are not. Shared rate limits through Redis are implemented
   ([controls](production-controls.md#shared-limits-through-redis)); Redis
   Cluster/Sentinel and a distributed cache are not. Native I/O clients, extension
   ABI and FastAPI migration/parity remain incomplete. Toward
   FastAPI parity, an in-process `TestClient` over the real native server and
   `dependency_overrides` are implemented ([API](application-api.md#testing)),
   as are natively decoded forms and file uploads
   ([API](application-api.md#forms-and-file-uploads)), as are WebSocket test
   sessions ([API](application-api.md#testing)), as are disk-spooled uploads
   larger than `max_body_size` (`max_upload_size`,
   [API](application-api.md#forms-and-file-uploads)); spooling covers
   `multipart/form-data` file routes only. A
   [parity assessment](fastapi-parity.md) compares every public FastAPI
   name with Bessemer's; FastAPI's names and options for routers, routes
   (including `redirect_slashes`, `root_path` and `root_path_in_servers`),
   parameters (including `pydantic.Field(...)`, `default_factory`,
   `multiple_of`, `strict`, `discriminator`, `validation_alias`,
   `serialization_alias` and `Annotated[Model, Query()]` query models),
   responses (including `FileResponse` on the native static-file path with
   byte ranges and conditional requests), request data, exception handlers
   (including `ResponseValidationError`), middleware
   classes, `status`, `jsonable_encoder` and `StaticFiles` are implemented,
   as are `FastAPI` (an alias of `App`), Starlette path converters
   (`{name:path|int|float|uuid|str}`), `Body(embed=True)` with several
   body parameters per route, ASGI middleware, ASGI mounts and lifespan
   state. What remains is listed there, and fails at startup.
5. **Broader release assurance.** Protocol suites, FFI sanitizer/concurrency work
   and sustained deployment/failure evidence remain open, as do Linux arm64
   and musl wheels. macOS and Windows wheels are built and re-tested by the
   release workflow (CPython 3.12 and 3.13), but those platforms have no
   qualification evidence. Linux wheels for CPython 3.12, 3.13, 3.14 and
   free-threaded 3.14t are built and re-tested by the release workflow. No
   stateful production service is deployed.

## Continue from repository evidence

Start with this record, [the application API](application-api.md),
[supervision](supervision.md), [native controls](production-controls.md), Git
history and [the original specification](technical-specification.md). The
specification's embedded architecture/lifecycle/roadmap diagrams were not
recoverable from its plain-text export. Work recalled from 3 November was not
recovered; this is a reconstructed implementation with new evidence.

## 6 November 2026 concurrency and efficiency pass

Implemented locally, with the frozen public names/settings unchanged:

- The embedded Rust loop preserves sub-millisecond waits. One-shot kqueue
  timers on macOS and timerfd on Linux handle the final 10 ms before a timer
  deadline. More distant deadlines first wait through Tokio and return to the
  core for recomputation, avoiding native arm/disarm syscalls on every busy I/O
  iteration. Native timer cancellation, stale readiness and unavailable-native
  fallback are covered by focused Rust regressions. Standalone loops retain
  the existing poller's millisecond rounding.
- Response-model JSON key prefixes are escaped at plan compilation, with
  original key sorting preserved and byte limits checked before prefix copies.
  Validation-only JSON scans visit every value without allocating container
  vectors or sorting/deduplicating results that will be discarded.
- Native-invoker fallback carries an already parsed body into Python argument
  preparation, preserving Pydantic coercion/error handling while avoiding the
  repeated parse/model probe.
- Buffered Python byte responses retain immutable Python storage through
  budget-owned transport bytes. The payload and its byte reservation survive
  the Python response envelope and every transport clone. HEAD validates its
  response while avoiding retention of unsent payload bytes.
- WebSocket callbacks delivered on their owning loop avoid an extra thread-safe
  scheduling hop; cross-thread callbacks retain loop scheduling.
- An optional `ag-ui` extra and [example adapter](ag-ui.md) use the official
  SDK for typed input/events and standard HTTP SSE. The example's duplex
  WebSocket framing supports bounded live input, cancellation and repeated
  runs, with cleanup completed before terminal events. Its input/cancel control
  frames are explicitly application extensions. Browser origin allowlists are
  exact; native origin protections are unchanged.

Actual validation: the installed CPython 3.13 macOS wheel passed 748 Python
tests (14 platform/optional skips); 179 Rust tests passed (one ignored), including
the four new timer regressions and original M0 binary tests. Formatting,
warnings-denied workspace Clippy, Ruff and complexipy passed. The first
`BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` run reached three Linux-only
benchmark-harness failures on macOS (`/proc` and `taskset`). Those tests now have
platform guards, while their portable assertions still run; the focused harness
rerun passed 18 tests with three platform skips. Installed Python package files
match the source byte for byte. AG-UI SDK-covered CI jobs require the SDK/native
wheel rather than silently skipping, preserving the separate Pydantic 2.10.6
minimum job. The timer crate also passed a Linux x86_64 all-target cross-check;
Linux runtime execution was not performed here.

Recorded measurements are in `benchmarks/results/2026-11-06/concurrency-pass/`.
A 1 ms Rust-loop sleep fell from median 2.288 ms to 1.048 ms, and 20 ms from
22.066 ms to 20.097 ms. The broad matrix completed 195 samples and 6,992,391
responses/messages with no reported errors or unexpected HTTP statuses. Its
throughput results were mixed; closely paired JSON/dependency follow-ups changed
some conclusions. Ramped 1,024-connection I/O/fan-out checks passed on both
candidate modes and FastAPI; simultaneous connection-burst attempts produced
resets on all three. The initial timer tuning run, failed burst attempts,
controls, CPU costs, ranges and native hashes are retained separately. This
pass does not close formal M0, Linux timer runtime, sustained-load or
free-threaded scaling qualification.

Further candidates identified from current code, not implemented in this pass:
WebSocket sessions remain on the lifespan loop when HTTP uses several lanes;
upload spooling still crosses into the blocking pool for each incoming frame;
sync streaming still offloads each iterator step; ordinary asyncio Task
construction and native completion bookkeeping remain per request. These need
separate workload measurements and lifecycle/affinity checks before changing
their scheduling or buffering. Large native JSON results still copy the codec
scratch output into an owned Vec; investigate transfer above the retained-buffer
limit without sacrificing small-response scratch reuse.

## 6 November 2026 CPU and multicore pass

The local follow-on adds `App(executor=...)`, `App.run_cpu(...)` and
`bessemer.executors` with bounded thread/process pools and a custom executor
protocol. Actual GIL state selects the automatic backend. Spawned processes
handle pure-Python CPU work on GIL builds; threads share memory on GIL-disabled
builds. Lazy pools divide automatic CPU sizing across supervised workers;
mounted applications share the automatic pool. Saturation returns 503 with
`Retry-After`, and deadlines/cancellation retain capacity until work actually
finishes or a queued function is skipped. Worker shutdown waits for lane
finalizers before closing CPU executors. Python 3.14 inherited thread contexts
are cleared at pool-thread creation, with per-job contexts copied separately.

CPU entitlement now combines affinity, process CPU counts, cgroup v1/v2 quota
ancestors, delegated controller mount paths and cpuset intersections. The
additive `sync_workers` setting bounds synchronous handler threads through the
CLI, environment, TOML and `App.run`; zero preserves eight on GIL builds and
uses the available CPU share on a GIL-disabled build.

Stateless WebSocket sessions use the least-loaded existing worker lane when
`loops > 1`. Lifespan/state/app-scoped resources preserve first-loop affinity.
Submission and shutdown transitions reserve pending work together. Upload
spooling coalesces immediately available file frames into budgeted 64 KiB
writes, flushing before waiting for more network input. Staging buffers, files
and byte reservations stay owned by blocking writes through cancellation.
The deterministic 1 MiB fragmented-body regression reduces 149,797 writes to
16 for 7-byte frames and 257 to 16 for 4,093-byte frames; large-frame writes
remain at nine. This is a write-count result, not HTTP throughput acceptance.

The [multicore harness](../benchmarks/multicore/README.md) compares installed
GIL process topologies, a true 3.14t loop topology and FastAPI using CPU, sync,
I/O, fan-out, mixed and offload workloads. The separate
[GPU workspace](../benchmarks/gpu/README.md) adds a transfer-inclusive wgpu
numerical probe plus an isolated cuTile reference example. GPU dependencies do
not enter the runtime wheel. There is no bundled GPU executor, Ray/Dask backend
or Tokio-native CPU future; Python routes remain Tier 2.

Validation and measurement artifacts for this follow-on are recorded in
`benchmarks/results/2026-11-06/multicore-pass/`. Linux cgroup behavior is covered
with filesystem fixtures here; actual restricted-container and NVIDIA GPU
execution remain separate qualification work.

The optional Metal probe ran on the Apple M5 Max. With cached device/pipeline
and buffers, transfer-inclusive 1024×1024 FP32 multiplication took median
6.798 ms versus 19.351 ms for the single-thread SIMD Rust CPU reference (2.85×).
The 32×32 and 257×257 cases were slower on GPU. Cold device/pipeline setup was
121.306 ms; all warmup and measured outputs passed element-wise tolerance.
These numerical results do not measure HTTP or Python-handler acceleration.

The main multicore matrix completed 144 measured and 144 warmup samples, with
3,296,806 measured responses, zero errors/unexpected statuses and no remaining
tracked processes after 24 server sessions. On CPython 3.14t, one to four loops
raised inline CPU throughput from 716 to 2,255 requests/s (3.15×), synchronous
CPU from 718 to 2,496 (3.47×), and CPU offload from 724 to 2,509 (3.46×).
The GIL candidate's CPU throughput was broadly similar to the earlier local
baseline. Twenty-four of 72 two-round groups had at least 10% throughput spread.
These are unpinned process/loop configurations on an 18-CPU Mac, not enforced
vCPU quotas. The [report](../benchmarks/results/2026-11-06/multicore-pass/report.md)
retains workload/configuration medians, CPU costs, variability and build hashes.

Independent review then corrected custom executors returning normally after
timeout cancellation and inherited first-request contexts in idle synchronous
handler/default-executor threads on Python 3.14t. The final wheels use an empty
base thread context, preserving explicit per-call copies for sync handlers and
`asyncio.to_thread`. Original measured wheels/environments remain unchanged;
final-wheel provenance is in `manifest-final.json` alongside the main matrix.

Final installed-wheel validation passed `BESSEMER_REQUIRE_NATIVE=1
./scripts/check.sh` on CPython 3.13: 188 Rust tests passed (one ignored),
814 Python tests passed (11 skipped), and 18 benchmark tests passed (three
skipped), with formatting, Clippy and Ruff passing. The final GIL-disabled
3.14t wheel passed 213 focused tests (one skipped), including CPU pools,
request-context collection, cancellation/admission, uploads, WebSocket lanes,
native invocation and event-loop coverage. Actual GIL state stayed disabled
through imports and execution; both final installed Python packages matched
source byte for byte. New CPU/executor modules and focused tests passed
complexipy at 15. The first free-threaded check driver could not spawn from
stdin; its failed log is retained separately from the passing guarded-file run.

The final Python-only fixes were measured separately in 16 samples and 16
warmups: 47,679 measured responses, zero errors/unexpected statuses and eight
clean server-process trees. Final free-threaded offload scaled from 748 to
2,455 requests/s with one to four thread/loop slots (3.28×), and sync CPU from
768 to 2,411 (3.14×). The raw `final-scaling.json`, command, separate logs and
final build hashes are retained beside the original matrix.

## 6 November 2026 matched-resource cost pass

The follow-on [cost/capacity work](performance-cost.md) batches synchronous
stream iterator steps within 64 items, a 1 ms between-step quantum and the
remaining buffer allowance. The first batch stays one item; coalesced wakeups
publish ready bytes before a later step blocks. Pending thread bytes and loop
bytes share the reservation count. Empty/infinite iterators yield executor
capacity, and close waits for running iteration before finalizers. A
4,096-chunk fixture changed from 4,097 executor submissions to 65; a 16-chunk
fixture changed from 17 to two, with identical output. Native streaming creates
completion channels only for pending steps. All six immediate-step fixtures
changed from one channel per step to zero; the pending callback keeps one.

The new [efficiency harness](../benchmarks/efficiency/README.md) reuses existing
application/response contracts under identical local Linux CPU/memory limits,
with the load generator outside the server scope. Kernel readback confirmed two
CPU cores, cpuset 0–1, 512 MiB `memory.max`, 256 process slots and init at PID 1.
Docker also recorded a 1 GiB combined RAM/swap allowance. The diagnostic p99
target is 50 ms with explicit delivery/error conditions; these are short,
two-second samples on local OrbStack aarch64, not a production soak or the
user's deployment SLO.

The [report](../benchmarks/results/2026-11-06/efficiency-pass/report.md) records
80 samples and 1,261,517 completed responses with zero transport/status/body
length errors. Forty-five tested rates met the diagnostic objective; overload
and missed offered load correctly failed other points. All 12 server sessions
cleaned up normally with no remaining tracked descendants. The candidate Rust
loop used 1.16–3.41× less CPU per within-objective response than FastAPI at six
matched passing low-load points. PSS differences were modest. Repeated
sync-stream runs passed at 4,000 requests/s on the Rust loop with p99 10.0/5.5 ms;
FastAPI failed at 2,000 with p99 110.6/148.3 ms. Neither candidate loop passed
8,000 reliably, and the default loop had p99 outliers at 2,000/4,000. Their cause
remains to be profiled; sparse grids do not establish exact replica savings.

Final installed validation: 195 Rust tests passed (two ignored), 822 Python
tests passed (11 skipped) and 18 harness tests passed (three skipped) through
`BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` on macOS 3.13. The installed Linux
candidate passed 71 focused HTTP/lifecycle/streaming tests; GIL-disabled macOS
3.14t passed all 33 streaming tests. Final scoped Ruff/format and complexipy
checks passed. The initial format-only interrupted check is retained beside the
passing full check. Baseline/candidate Linux wheels, both macOS ABIs, installed
native/Python hashes, source snapshots, corrected latency records and resource
traces distinguish each measured build. Runtime names/dependencies and Tier 2
classification are unchanged. Native task/future execution and production
cost/performance acceptance remain open.

Final PR review also preserved cancellation of an AG-UI WebSocket session while
its explicitly cancelled run finishes cleanup, and restored conservative main
lane affinity for custom/dict/slots application-state containers. Rebuilt final
macOS 3.13 and GIL-disabled 3.14t wheels each passed 24 installed WebSocket/AG-UI
regressions with no skips. The whole-tree Ruff lint/format check passed.
The [review addendum](../benchmarks/results/2026-11-06/efficiency-pass/pr-final-validation.md)
separates those final checks from earlier full-suite and measured-build evidence.

## 6 November 2026 PR 102 CI repairs

The Linux worker failures came from multiprocessing registering the running
script as `__mp_main__`. Worker target lookup now excludes aliases of the live
`__main__` module before resolving the script file or `python -m` module name.
Focused regressions exercise the multiprocessing import in a fresh interpreter
and in the two-worker HTTP fixture. Lookup helpers also bring the modified
function's cognitive complexity from 31 to 13.

The Windows quota failure was a test fixture comparing `str(Path)` against a
POSIX path. Native `Path` equality now supplies the intended membership on
Windows. A separate temporary-proc fixture checks that the nested quota is
applied only when the process belongs to that group; CPU sizing is unchanged.

AG-UI send failure and receive disconnect could race to cancel the same agent
finalizer. The example now retains and awaits iterator cleanup in its original
context before propagating cancellation, and always closes the active agent
after receiver cleanup. Exhaustion after a terminal event is also protected;
extra events still become a generic agent error after cleanup. Regressions hold
cleanup open to check disconnects, repeated cancellation and ContextVar token
reset. Pre-terminal agent work remains cancellable.

Final focused validation against rebuilt installed wheels: Linux aarch64
CPython 3.13 passed all 51 tests; macOS arm64 CPython 3.13 and GIL-disabled
3.14t each ran 51 tests with one Linux-only skip. The installed application
source matched the checkout on all three environments. Seven release/API tests,
whole-tree Ruff lint/format and changed-function complexipy at 15 also passed.
The full check script and Windows runtime were not rerun locally for these
repairs. Remote CI at `7443014` still records the original failures until the
repairs are committed, pushed and checked on the new revision.

## 6 November 2026 post-merge review corrections

The model-plan compiler now excludes classes with custom construction or
finalization hooks, including nested and inherited hooks. Their request bodies
go through full JSON syntax validation before Pydantic constructs a model, so
malformed trailing bytes and malformed nested values cannot invoke application
constructors before a 422 response. Plain models keep the original one-pass
native parser. The lazy event-loop policy also restores its top-level qualified
name so the class can be pickled for multiprocessing spawn.

The final-pass profiling scripts now divide completed and successful response
counts by the measured `oha` duration. Derived tables were replayed from the
archived raw runs; the raw observations were not rewritten. In the checked
1,024-connection sample, 4,828 attempts had no response, so the HTTP 200
response rate is 45,124.53/s instead of the previously reported 45,451.64/s.
CPU cost per completed response uses the same corrected denominator. This is an
analysis correction, not a new performance run; the formal M0 gate remains open.

The benchmark correction passed two focused tests and replayed all 155
archived result/oha pairs with matching counts. No raw benchmark files changed.

Installed-wheel validation passed `BESSEMER_REQUIRE_NATIVE=1
./scripts/check.sh` on Homebrew CPython 3.13.18 after restoring the original
Rust parser: 221 Rust tests passed
(two ignored), 922 Python tests ran (12 skipped), and 21 benchmark-harness
tests ran (three skipped). Rust formatting, warnings-denied Clippy, Ruff
lint/format and shell syntax checks passed. The first full-check attempt in
a temporary uv-managed CPython 3.13.0 environment could not initialize the
embedded Python standard library (`encodings`) during Rust tests; the
Homebrew-interpreter rerun completed successfully. No Linux, Windows or
free-threaded wheel was rebuilt locally for these corrections.

The first PR head (`46183f5`) added a deferred Rust parse tree and failed the
instruction-count gate on the Pydantic echo route in Python 3.13, 3.14t and
3.15t (about 4% more instructions against a 2% limit). The follow-up restores
the prior Rust parser byte for byte for plain models and excludes custom model
constructors/finalizers from the fast-path plan instead. The performance
workflow's information-only throughput summary now reads the `samples` array
from its benchmark JSON, fixing a separate traceback in that step.
The final wheel moves the same custom-hook guard from the model compiler to its
node dispatcher without changing the parser. It passed 25 model fast-path
tests with current Pydantic and 25 with Pydantic 2.10.6, plus 31 event-loop
tests. Both asyncio and Bessemer loop HTTP repros returned 422 with zero
constructor calls for malformed JSON and 200 with one constructor call for
valid JSON. Current-head Linux, Windows, macOS and performance CI is pending.

## 7 November 2026 Pydantic and async performance pass

Model plans with immutable defaults now prepare a field dictionary once and
copy it for each instance, overwriting supplied fields. Models without defaults
retain their existing dictionary construction. Regressions cover declaration
order, separate instance dictionaries and field sets, omitted defaults and
missing required fields. Custom hooks and unsupported schemas retain their
existing fallback paths; the public API and dependencies are unchanged.

The Rust event loop now reuses a detached ready queue, taking the state mutex
twice per batch instead of once plus once per callback. Callbacks scheduled
during dispatch remain on the next tick, and unrun callbacks retain their order
after an interrupt. Suspended-request completion also removes one redundant
invocation-dictionary lookup. Cancellation and task-release regressions pass.

Rebuilt and installed macOS arm64 CPython 3.13.18 and 3.14t wheels. The final
3.13 wheel passed `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`: 221 Rust tests
passed (two ignored), 926 Python tests ran (12 skipped), and 21 harness tests ran
(three skipped). Formatting, warnings-denied Clippy, Ruff and shell checks
passed. Pydantic 2.10.6 passed 28 model tests; 55 model/invoker tests passed on
3.14t with the GIL disabled throughout. Changed Python test functions also pass
complexipy at 15. This is local macOS validation; no new remote CI run was made.

The installed-wheel comparison used the previous `c2c33aa` build, the candidate
and FastAPI 0.162.0/Uvicorn 0.54.0 with uvloop 0.23.0 and httptools 0.9.0. All
used CPython 3.13.18 and Pydantic 2.14.3 on the active Apple M5 Max. One worker,
64 connections, three four-second samples per cell and one-second warmups gave
these median successful responses per second:

| Workload | Previous Bessemer | Candidate | FastAPI | Candidate / FastAPI |
|---|---:|---:|---:|---:|
| JSON | 101,532 | 114,185 | 18,114 | 6.30x |
| Path/query | 92,553 | 96,908 | 13,478 | 7.19x |
| 20-item Pydantic echo | 47,092 | 48,362 | 10,697 | 4.52x |
| 20-item Pydantic with defaults | 50,051 | 57,477 | 10,870 | 5.29x |
| 1 ms async wait | 45,925 | 46,326 | 16,549 | 2.80x |
| Cooperative async yield | 93,720 | 96,663 | 17,259 | 5.60x |
| Eight-task async fan-out | 26,348 | 27,029 | 10,446 | 2.59x |

The default-heavy payload improved 14.8% in HTTP throughput. At a matched 5,000
requests/s its estimated server CPU cost fell from 38.01 to 36.01 microseconds
per response (5.3%); FastAPI used 108.01. An alternating isolated codec probe
measured 28.9% less parse CPU and 17.8% less parse-plus-encode CPU for that
payload. Fully supplied controls remained broadly unchanged. Async HTTP gains
were small and within the local variation: the 256-connection wait test measured
91,543 previous / 90,756 candidate / 14,310 FastAPI responses/s with one client
thread, a 0.9% candidate decrease and 6.34x FastAPI.

Across all 99 samples, 15,264,961 responses completed with zero transport errors
or non-200 responses; warmups were also clean. All 27 server process groups
stopped, and no sample triggered the client-bound flag. Both Bessemer builds
used the default Rust loop and the harness admission/connection caps of 16,384.
These short, unpinned same-host measurements have substantial variation on some
routes and do not establish a general 10x claim. Python routes remain Tier 2
and the formal M0 performance gate remains open.

Report, raw observations, commands, source patch, wheel/native hashes and
environment records are retained locally under
`~/Library/Caches/bessemer-bench/speed-improvement-2026-11-07/`. The final tables
use only the `wheels-defaults-*` builds and final three-phase run; earlier
experimental builds and runs are separate from those results.

## 7 November 2026 async execution follow-up

Callback and timer-owner state now reuse the existing `Guarded` helper. GIL
builds avoid uncontended mutex operations; free-threaded builds retain mutexes.
Callback references are copied before entering Python, and callback/owner
objects are dropped after guarded access. Timer expiry, cancellation and close
retain their ownership and ordering. One internal loop-to-codec crate link
shares the helper without adding or updating an external dependency.

Handlers still run as real asyncio Tasks. Task factories, foreign awaitables,
task inspection, ContextVars and cancellation keep their existing execution
paths. The specification's separate native Task/Future driver is not implemented.
An Arc callback prototype and duplicate invocation-reference changes were
excluded after their probes failed to establish a consistent overall gain.

The retained installed macOS arm64 CPython 3.13.18 wheel passed the full check:
221 Rust tests passed (two ignored), 932 Python tests ran (12 skipped), and
21 harness tests ran (three skipped). Formatting, warnings-denied Clippy,
Ruff, shell checks and changed-test complexipy at 15 passed. The rebuilt
CPython 3.14t wheel ran 118 focused loop/invoker tests with one platform skip
and the GIL disabled before and after. New HTTP regressions cover stable task
identity/registration, an expired timeout followed by another await, and
concurrent sibling/child context isolation on both event loops.

An alternating probe on the exact retained wheel measured zero-delay timer CPU
at 283.14 versus 213.12 ns/operation (24.7% lower), callback batches at 188.29
versus 162.72 ns/operation (13.6% lower), and cooperative yields at 593.73 versus
539.09 ns/operation (9.2% lower). Standard CPython 3.13 handle object size fell
from 128 to 112 bytes (12.5%); that excludes referenced callback payloads.

The final three-way throughput comparison used the PR 105 wheel (`8acbac6`),
the retained patch and FastAPI 0.162.0/Uvicorn 0.54.0 with uvloop 0.23.0 and
httptools 0.9.0. All used CPython 3.13.18 and Pydantic 2.14.3 on the active,
unpinned Apple M5 Max. One worker, three four-second samples per cell and
one-second warmups gave these median successful responses per second:

| Workload | PR 105 baseline | Retained patch | FastAPI | Patch / FastAPI |
|---|---:|---:|---:|---:|
| 1 ms async wait, 64 connections | 40,794 | 48,034 | 17,046 | 2.82x |
| Cooperative async yield, 64 connections | 80,621 | 84,953 | 16,678 | 5.09x |
| Eight-task async fan-out, 64 connections | 27,492 | 27,913 | 9,575 | 2.92x |
| 1 ms async wait, 256 connections | 79,426 | 84,267 | 14,844 | 5.68x |

The 256-connection case uses one client thread; the 64-connection cases use
four. Both Bessemer builds use their default Rust loop with harness
admission/connection caps of 16,384. Responses are validated before load.
The complete table, sample ranges and latency results are in the retained report.
Variation was substantial on some routes; these local medians do not establish
sustained production capacity or a general 10x speedup.

A separate equal-load confirmation alternated baseline/candidate and
candidate/baseline over four six-second samples per cell at 5,000 requests/s.
Median CPU per response changed by -0.8% for JSON, about 0% for default-heavy
Pydantic, +0.6% for the async wait and +0.7% for fan-out. This did not establish
an overall HTTP CPU saving. The earlier combined prototype's fixed-rate CPU
regressions did not repeat in this isolated confirmation; its measurements are
kept separately and are not attributed to the retained patch.

The retained 104 samples completed 15,240,320 responses with zero transport
errors or non-200 responses; warmups were also clean. All 26 server process
groups stopped and no sample triggered the client-bound flag. Report, raw data,
commands, source patch, package/native hashes and build records are retained at
`~/Library/Caches/bessemer-bench/async-execution-2026-11-07/retained/`.
Before publication, the branch was fast-forwarded to main `adbb8bf` and both
macOS wheels were rebuilt. The full 3.13 check repeated the counts above, and
the 3.14t wheel repeated 118 focused tests with one platform skip and the GIL
disabled throughout. Runtime and regression-test source hashes still match
the retained benchmark patch; those performance measurements were not rerun
for this main update. Remote validation is tracked by the publication PR.
Python routes remain Tier 2 and the formal M0 gate remains open.

## 7 November 2026 async execution investigation

The retained changes improve benchmark reliability and compatibility coverage.
The native Task/Future prototype, the Task+Future constructor-option cache and
its narrower Future-only variant were rejected; runtime source is restored to
main `d34b102`. Task factories, cancellation and request execution remain on
the existing CPython Task path. The specified native Task/Future driver is open.

The prototype's eager Task cost was about twice CPython's, with 19–39% higher
CPU in suspended-task probes. Two factory cases also failed because
`_log_destroy_pending` was missing. The wider constructor cache then showed a
20.6% CPU regression in an alternating four-vCPU fan-out repeat.

The narrower Future-only cache reduced Future creation from 208.17 to 160.90
CPU ns/operation (22.7%) in an exact installed-wheel macOS CPython 3.13.18
baseline/candidate/candidate/baseline probe. Callback batches improved 8.5%
and callback/bookkeeping batches 10.6%. Its four-vCPU fan-out follow-up did not
reproduce the earlier regression, but the final balanced workload matrix found
an I/O SLO failure at 20,000 offered requests/s: main passed both rounds while
the Future-only candidate missed both (p99 208/137 ms, delivery 91.1%/93.2%).
The component improvement therefore was not retained as a runtime change.

The original three-way matrix and targeted repeats are separate from the final
balanced Future-only/main/FastAPI matrix. Each matrix covers JSON, Pydantic
validation, dependencies, async waits, 16-task fan-out, SSE and mixed CPU/I/O
under enforced 1/2/4-vCPU, 512 MiB and 256-PID limits, with the client outside
the cap. Two-second samples have substantial latency and CPU variation. Failed
SLO cells remain visible; CPU ratios require matched passing rounds. One-worker
Bessemer PSS was higher than FastAPI's, so CPU ratios alone do not establish
lower hosting cost.

The efficiency harness now includes its existing fan-out workload and an
explicit `baseline-rust` variant. Paired rounds reverse their order and rotate
between pairs; two no-server tests cover reversal and equal execution positions.
Four loop regressions cover loop binding, explicit task options/factories, close
and unclosed-loop GC. They pass on the immutable main CPython 3.13 and
GIL-disabled 3.14t wheels; the retained harness passes 23 tests (three skips).
Changed Python passes Ruff, formatting and complexipy at 15.

Experimental installed wheels also passed the full check: 221 Rust tests
(two ignored), 936 Python tests (12 skipped), 23 harness tests (three skipped),
formatting, warnings-denied Clippy, Ruff and shell checks. The experimental
GIL-disabled 3.14t wheel passed 122 focused loop/invoker tests (one platform
skip). Passing correctness checks did not override the performance rejection.

Profiles, rejected source/wheels, exact commands, source/native hashes and all
raw results remain under
`~/Library/Caches/bessemer-bench/async-next-2026-11-07/`. These diagnostics do not
establish production capacity, lower production cost or a general 10x claim.
The [investigation report](../benchmarks/results/2026-11-07/async-execution-investigation/report.md)
and its versioned summaries preserve the accepted and rejected scopes.

## 8 November 2026 compressed HEAD lengths

HEAD omits `Content-Length` when the corresponding GET could use native
compression, without compressing or iterating its body. Known lengths remain
for identity responses, bodies below the compression threshold and compression
opt-outs. The router preserves the omission through HTTP/1.1 and HTTP/2 writing.

The rebuilt, installed macOS arm64 release wheel passed 14 focused Python tests
on CPython 3.13.18 with Pydantic 2.10.6, including gzip/Brotli JSON, text and byte
responses, streaming HEAD, HTTP/1.1 connection reuse and HTTP/2 wire headers.
The new HTTP/1.1 and HTTP/2 regressions failed against the preceding wheel.
Eight compression and ten router Rust tests passed, along with warnings-denied
library Clippy, Rust formatting, Ruff and complexipy at 15 for the changed Python.
The full suite and cross-platform qualification were not rerun for this fix.

## 8 November 2026 response-model and list fast path

`response_model` routes now have the same native handling the body models had.
A plain `list[Model]` response annotation compiles into a model plan, and a new
native encoder validates every dict item straight against the model's fields
and writes the response in one pass, or writes an item that is already an
instance of the model from its `__dict__`; nothing is built into Pydantic
instances and dumped back to dicts. Anything the plan cannot accept (a
coercion, a missing required key, an extra key under `extra="forbid"`, a
subclass, a non-list, an invalid item anywhere in the list) refuses the whole
list and keeps Pydantic's validate-then-dump pipeline, so outputs and errors
are unchanged. On the Python side this also serves routes that run through
`_plain_response` (for example behind middleware) through the same one-pass
encoder.

For a list item's dict the encoder makes one walk checking every key is an
exact `str` (Pydantic's own dict reads compare text; a lookup on such a dict
runs no Python code), then looks each declared field up by its interned key
(`PyDict_GetItemWithError`) and writes it through its node, with absent fields
written from the field's default and undeclared keys ignored, as Pydantic
ignores extras. Nested models recurse the same way, so `list[Order]` accepts
plain dict trees. The per-field lookup replaced an earlier per-item slot walk
that a nested model's recursion would have clobbered.

Two model-plan extensions make the routes of the comparison matrix qualify.
First, a field default may be a JSON-exact mutable value: an exact list or
dict of exact JSON values (to depth 8). Pydantic deep-copies such a default
for every instance; the native builder rebuilds it structurally (new lists and
dicts, the same immutable leaves a deep copy shares), so per-instance
freshness, `model_fields_set`, mutation isolation and `model_dump()` are the
same; the encoder keeps the default's pre-encoded bytes so an absent field
writes without building anything. Defaults that do not fit their field keep
the model on Pydantic's path, and a default factory or tuple/object default
still rules a model out. Second, a `None` default now writes `null` under any
field type: Pydantic serialises a None-valued field as null with no warning
and validates none of its defaults, and this restores the fast path for
models that declare one (it had been lost when defaults became typed).
Encoding a float field also accepts an exact int, as Pydantic serialises it:
as a float (`2` written `2.0`), with no warning. Encoding a float value and
default now goes through a direct-mapped cache of the float's bit pattern in
the thread's scratch buffers, reusing the zmij-formatted bytes of a previous
encode of the same value; zmij's share of a /big response fell from about
14.7k to 5.2k instructions per request while the cache's own cost is about
5.5k, so the whole change is about -0.7% on /big and smaller elsewhere.

Building instances got cheaper: the values dict is built fresh in field order
instead of copied from a per-model template and re-set, and `__dict__` goes in
through `PyObject_GenericSetDict` instead of a `__dict__` attribute lookup
(the same path the `__dict__` slot descriptor's setter takes). Instances are
still indistinguishable: same `__dict__` key order, `__pydantic_fields_set__`,
`__pydantic_extra__` and `__pydantic_private__` as pydantic-core writes them.

Measurement caution for concurrent agents on this machine: callgrind's
`summary:` includes the inclusive records it writes for the call context open
at zero and dump time, which can add thousands of instructions per request
that vary with where those land (one run of this branch reported 40,635 for
/json where the honest number is 30,453). The per-request numbers below are
therefore the dumps' self costs, excluding those records, read back with a
parser; they repeat to well under 1%. The companion script
`benchmarks/profile/instructions-private.sh` zeroes and dumps one worker by
PID through a private vgdb prefix, so concurrent agents do not interfere, and
pauses before zero and dump so the call context is open in epoll.

Measured per request at one connection, CPython 3.13, one run with both sides
sequenced in the same quiet window (self cost, base main wheel -> this wheel):

After merging main (insertion-order dict keys and declaration-order model
fields), the list-of-model encoder writes fields in declaration order through
the merged per-field prefixes, and the key-order regression tests below
compare the response bytes byte for byte with `TypeAdapter.dump_json`, which
is what FastAPI emits (a model whose declaration order is not alphabetical
and whose last field carries a serialization alias pins the order in tests
for both a list of dicts and a returned body model). Key-order checks: one
walk in the list dict encoder requires every key to be an exact `str`
(Pydantic's own dict reads compare text; a lookup on such a dict runs no
Python code and the GIL keeps the dict unchanged), then each declared field
is looked up by its interned key and written through its node, with absent
fields written from the field's default bytes and undeclared keys ignored
like extras unless `extra="forbid"`; nested models recurse.

The float format cache is bounded and thread-local: a fixed direct-mapped
table of 128 slots (a `FloatSlot` is 48 bytes: 32-byte buffer, bit-pattern
tag, length), built once when a thread's scratch buffers are made and never
grown, so it costs about 6 KiB per worker thread on the GIL build. On
free-threaded Python the scratch buffers, and with them the cache, are
per-thread state (`thread_local!` with a same-buffer re-entrancy fallback),
so no table is shared across threads, and the cached bytes depend only on the
float's bits, so any table is correct for its thread. A Rust unit test pins
the table size and the byte-identity of repeated encodes.

Measured per request at one connection, CPython 3.13, main's wheel
(`/home/cmux/wheels/main`, insertion-order encoder) against this branch's,
both sides sequenced in one quiet window (self cost):

| Route | main | this branch | |
| --- | ---: | ---: | --- |
| GET /json (matrix) | 30,450 | 30,621 | +0.6% |
| GET /json (compare app) | 30,281 | 30,504 | +0.7% |
| GET /items/7?q=abc (compare app) | 33,224, 33,364 | 33,676, 33,572, 33,579 | +1.1% on average |
| GET /models, `response_model=list[Item]` | 192,752 | 69,616 | -64% |
| GET /big | 431,156 | 421,642 | -2.2% |
| POST /item (one `Item`, returned) | 96,250 | 38,962 | -60% |
| POST /echo (20-item `Order`, compare app) | 188,343 | 184,889 | -1.8% |

The small losses on modelless routes (up to about 450 instructions on /items,
under the 2% CI gate) come from code-layout shifts around the new encoder
state; they are the price of the /models and /item gains and of the float
cache. Against the pre-merge main (byte-sorted keys) the same branches were
measured in `/json` 30,310 to 30,453 / 30,191 to 30,413,
`/models` 197,249 to 70,337, `/big` 472,162 to 462,917, POST `/item`
98,370 to 38,679, POST `/echo` 190,767 to 188,266; an earlier quiet-machine
pass with the stock script gave /models 210,180 -> 79,432 and /item
105,855 -> 41,688 on the `summary:` basis.

The /models and /item figures were consistent in an earlier pass with the
stock script on a quiet machine: /models 210,180 -> 79,432 and /item
105,855 -> 41,688. /echo gains only the cheaper construction (it builds 21
instances; its parse, encode and base request path are unchanged this pass).
The full Python suite, the codec, loop and worker Rust tests, warnings-denied
Clippy and Ruff were rerun on this branch (counts below).
## 8 November 2026 synchronous completion handoff

Synchronous calls now post completion directly from the existing bounded pool to
a loop-owned future. That future declines cancellation until the pool call has
finished, replacing the concurrent-future chain and extra shield future while
retaining request capacity, resource-acquisition callbacks, copied ContextVars
and thread isolation. No Tokio thread waits for a Python future. The public API,
executor sizing and lifecycle are unchanged. New regressions cover sync
SystemExit delivery and repeated cancellation during resource acquisition.

Installed CPython 3.13.15 release wheels with the auto loop and one connection
measured `/sync` at 211,426 -> 157,784 instructions/request (-25.37%), `/bg` at
275,278 -> 220,809 (-19.79%), and `/json` at 33,101 -> 33,154 (+0.16%). The
[report](../benchmarks/results/2026-11-08/sync-completion/report.md) records
isolated Callgrind controls and scheduler-dependent strace results.

BackgroundTasks benefits from the sync optimization but its buffered tasks still
finish before the response is sent; the requested FastAPI post-send semantics
remain incomplete. A transport completion hook must retain admission through
background work and dependency cleanup across HTTP/1, HTTP/2, HEAD, disconnect,
shutdown and middleware response replacement. No detached workaround is added.
Native pool handoff, response encoding from pool threads, batching and spinning
workers were not implemented. Free-threaded correctness uses the existing pool
and loop synchronization; this host only validates GIL-enabled CPython 3.13.
Python routes stay Tier 2; the formal M0 performance gate remains open.

Validation: the built and installed release wheel passed the required full check:
235 Rust tests passed (2 ignored), 943 Python tests ran (34 skipped), and all 23
harness tests passed, with Rust formatting, warnings-denied Clippy, Ruff lint and
formatting, and shell syntax checks green. The final cancellation/exception
regressions passed a focused run; the repeated complete check passed those final
tests with the counts above. Logs and measurements are retained with the report.

### Closed-loop sync completion (8 November 2026)

Pool completion now checks whether its destination loop is closed and tolerates
closure racing with `call_soon_threadsafe`, matching asyncio executor chaining.
A closed loop cannot resume its request Task; completion is discarded rather
than failing inside an unobserved executor future. Returned, unstarted coroutine
objects are closed on that abandoned path. Normal Worker shutdown still drains
requests and the executor before closing the loop. An installed release wheel
passed six worker-thread tests, including already-closed and racing-close cases.

### Native synchronous invocation (8 November 2026)

Plain sync handlers can use native argument binding and result encoding while
running user code only in the existing bounded pool. A native work item owns a
copied Context, the invocation's cancellation controls and a loop-owned future.
Queued work observes cancellation before entering user code; running work holds
admission through completion. Cancellation closes an unstarted returned coroutine.
Non-native inputs and unusual return values preserve their Python fallbacks.
The executor's internal work-item protocol avoids an unused concurrent Future,
retains its shutdown locks and checks, and handles queued cancel_futures shutdown.

Isolated installed-wheel Callgrind measurements (CPython 3.13.15, auto loop,
one connection, 3,000 measured requests) changed `/sync` 158,515 -> 99,426,
`/bg` 221,948 -> 222,010, `/json` 33,144 -> 33,135, `/items/7?q=abc`
36,164 -> 36,053 and POST `/echo` 203,862 -> 201,893 instructions/request.
The latter two use the original compare app and 20-item order. Ninety-three
focused tests pass, including both native loops, binding/encoding bypass probes,
request contexts, deadlines and cancellation; a separate executor shutdown
protocol regression passes. Warnings-denied workspace Clippy passes. Full final
checks and post-send BackgroundTasks follow in the next step. Free-threaded and
other supported Python versions require CI qualification; Python remains Tier 2.

### Post-response background tasks (8 November 2026)

BackgroundTasks now starts after the transport sends a response, retaining
request admission and input/spool budgets through ordered background work and
dependency cleanup. HTTP/1 uses completion of response writing; HTTP/2 keeps the
completion guard through body/data-frame ownership. Discarded/failed responses
skip new tasks and unwind resources. Sync tasks remain on the bounded pool;
async tasks run on the request loop. Errors after sending are logged and do not
replace the delivered response. Streaming responses, HEAD, middleware replacement
and shutdown use the same guard. Source-only Worker.submit has no transport and
retains its prior synchronous completion semantics.

Final instruction counts before/after this follow-up: `/sync` 158,515 -> 99,619,
`/bg` 221,948 -> 240,515, `/json` 33,144 -> 33,189, `/items/7?q=abc`
36,164 -> 36,124 and POST `/echo` 203,862 -> 203,828. Post-send accounting
raises `/bg` CPU instructions by 8.37%; the timing bug fix is retained for
semantics, not claimed as a CPU win. Full measurements and intermediate results
are in the [follow-up report](../benchmarks/results/2026-11-08/sync-completion/followup.md).

Focused installed-wheel validation passed 132 background/interop tests (one skip),
then 19 delivery/API tests including middleware replacement and abandoned stream
cleanup. One old HTTP test in the first full run assumed background output was
already written at response receipt; it now waits for completion. The required
full check was repeated on the final installed wheel. Free-threaded and other
supported CPython versions still need CI qualification; native health stays
Tier 0, Python routes Tier 2, and the formal M0 gate remains open.

Final required installed-wheel check passed: 235 Rust tests (2 ignored),
954 Python tests run (34 skipped), all 23 harness tests, Rust formatting,
warnings-denied workspace Clippy, Ruff lint/format and shell syntax checks.
The final wheel/source match and exact wheel hash are retained in the report.

## 8 November 2026 JSON insertion and field order

Native JSON encoding now preserves Python `dict` insertion order and Pydantic
model field declaration order across `bessemer-codec` (`Encoder::dict` and
`ModelPlan` / `Encoder::model_fields`) and the normalized fallback encoder in
`src/conversion.rs`, matching `json.dumps(..., separators=(",", ":"))` and
FastAPI byte for byte across all routes in `/home/cmux/matrix/common.py`.
`Encoder::dict` on GIL builds and `Encoder::model_fields` when `fields_in_order`
succeeds write entries directly in one pass without pushing or sorting in the
scratch entry buffer, and `Parser::object` keeps document member order without
sorting.

Measured with Callgrind (`CONNECTIONS=1`, `BESSEMER_EVENT_LOOP=auto`, 3,000
requests, private `vgdb` prefix) against the baseline wheel (`9b1f1c1`) on
CPython 3.13.15 Linux x86_64:
- `GET /json`: 33,036 to 32,913 instructions/request (−123, −0.4%)
- `GET /items/7?q=abc`: 36,111 to 36,011 instructions/request (−100, −0.3%)
- `POST /echo` (20-item `order.json`): 202,149 to 200,212 instructions/request (−1,937, −1.0%)

235 Rust workspace tests (2 ignored) and 106 focused Python fast-path, parity,
response and native-body tests passed on the rebuilt installed wheel, along
with `cargo fmt --check`, warnings-denied Clippy and Ruff.

## 8 November 2026 dependency, Request, exception and HTTP middleware costs

FastAPI-style routes that leave the native lean path cost less per request,
with unchanged semantics (`use_cache`, teardown order, overrides, exception
handlers, middleware order and `call_next` streams):

- Yield-dependency cleanup runs in the request's own task when the request did
  not come through HTTP or ASGI middleware. Every cancellation of such a
  request goes through its invocation, which now defers an accepted
  cancellation while the cleanup runs (`_begin_cleanup`/`_end_cleanup` on the
  native `Invocation` and `_InvocationControl`) and raises it once the cleanup
  ends, as the shielded cleanup Task did. Middleware routes, streams and
  WebSockets keep the shielded Task, because middleware may cancel the task
  itself (for example `wait_for` around `call_next`).
- Dependencies are resolved without a coroutine per argument or a per-request
  lambda, plain async dependencies are awaited directly, and a yield
  dependency is entered without building an `asynccontextmanager` wrapper per
  request.
- `HTTPException` bodies use the native JSON encoder, the exception-handler
  lookup returns at once when no handlers exist, and a raised error no longer
  leaves an exception/traceback/frame cycle.
- The `call_next` chain no longer refers to itself (about 40 objects of cyclic
  garbage per middleware request before); call_next's JSON response gets its
  Content-Type without header revalidation.
- `Request` construction, `RequestHeaders`, `QueryParams` and `URL` skip ABC
  checks and KeyError/AttributeError round trips, and the native bridge interns
  request-metadata keys.
- `benchmarks/profile/instructions.sh` takes `APP`/`APP_DIR` and uses a private
  vgdb prefix, so concurrent callgrind runs no longer zero each other's counts.

Instructions per request (callgrind, auto loop, `CONNECTIONS=1`, private vgdb
prefix, installed CPython 3.13 release wheels; main is `362f71a`). Matrix app
`/home/cmux/matrix/common.py`; `MW=1` adds one `@app.middleware("http")`:

| Route | main | this branch | change |
| --- | ---: | ---: | ---: |
| `/json` | 33,189 | 33,162 | −0.1% |
| `/dep` | 109,047 | 97,157 | −10.9% |
| `/yield_dep` | 166,017 | 102,126 | −38.5% |
| `/request?q=1` | 147,643 | 127,717 | −13.5% |
| `/raise` | 93,853 | 55,167 | −41.2% |
| `/json`, `MW=1` | 150,489 | 114,852 | −23.7% |
| `/dep`, `MW=1` | 212,965 | 163,651 | −23.2% |
| `/yield_dep`, `MW=1` | 268,545 | 216,873 | −19.2% |
| compare app `/json` | 33,219 | 33,103 | −0.3% |
| compare app `/items/7?q=abc` | 36,061 | 36,062 | 0.0% |
| compare app `POST /echo` | 201,838 | 202,284 | +0.2% |

Not done: dependency routes still run through the Python `_invoke` task rather
than a native call; middleware routes still build full request metadata in Rust
and convert headers again in Python (a lazy native `Request` would avoid both);
middleware routes keep the shielded cleanup Task; general envelopes do not use
the HTTP/1 settled-JSON writer. An eager cleanup Task was tried first and
rejected: it must enter the request's Context, which is already entered.
Python routes stay Tier 2; the formal M0 performance gate remains open.

Validation: the installed release wheel of this branch (merged with main at
`035e0b3`) passed `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`: 235 Rust tests
passed (2 ignored), 955 Python tests ran (34 skipped) and 23 harness tests
passed, with Rust formatting, warnings-denied Clippy, Ruff lint and formatting
and shell syntax green. New regressions: `tests/python/test_request_path_costs.py`
(header, query, URL and response-header behaviour; no cyclic garbage from
middleware, yield dependencies or raised errors; a deadline during inline
cleanup; a middleware `wait_for` that must still wait for cleanup) and a
cleanup-deadline route in `test_adversarial.py`. Request rates were not
measured (shared machine).

### Main integration (8 November 2026)

Merged local main at `5926da6` in `d9b3773`, retaining native synchronous
invocation and post-send background work alongside dependency/Request/middleware
optimizations, insertion-ordered JSON and FastAPI-ordered 422 members. Only the
two documentation files conflicted; both histories were retained.

Installed release wheel, isolated private-prefix Callgrind, auto loop, one
connection, 2,000 warmups and 3,000 measured requests: matrix `/sync` 99,619 ->
99,502, `/bg` 240,515 -> 240,967, `/json` 33,189 -> 33,006 instructions/request.
The required full check passed: 235 Rust tests (2 ignored), 966 Python tests
run (34 skipped), 23 harness tests, formatting, Clippy, Ruff and shell syntax.
Python routes remain Tier 2; the formal M0 gate remains open.

## 8 November 2026 second pass: lazy native request, flat dependency plans

Follow-up to the section above, same measurement method (the "this pass"
column is the installed wheel at `98d90d8`; merging main's error-order commits
afterwards does not touch these paths).

- Inline yield-dependency cleanup audit: deadlines, disconnects and worker or
  lane shutdown all cancel through the invocation and are deferred until the
  cleanup ends. `_cancel_background_tasks` only runs after `_shutdown` has
  gathered every request task (and cancelled the shielded cleanup Task as well
  before). The ASGI bridge and HTTP middleware may cancel the task themselves,
  so those requests keep the shielded Task. New tests cover a graceful
  `Worker` shutdown, a server shutdown and a client disconnect while cleanup
  awaits.
- `needs_request` routes get a native `RequestHead` instead of a metadata dict:
  it owns a clone of the request's `HeaderMap` and the other parts, `Request`
  reads method, path, scheme, query string and request id at once and converts
  headers (already lowercase), path parameters, cookies, body, client and
  client certificate on first use (`Request.__getattr__`). A `Request` built
  from a mapping (WebSockets, direct `Worker` use) is unchanged.
- Request-scoped dependency graphs are flattened when the worker starts into
  the resolver's call order (depth first, route and app dependencies first, a
  cached dependency once, an uncached one per use) and run as a loop; app-scoped
  dependencies, principals, Security scopes and WebSockets keep the resolver.
  Handlers that take only inputs, the Request and BackgroundTasks bind without
  a resolver.
- A worker result `(status, bytes, (), "json_bytes")` of at most 8 KiB, not
  HEAD, settles as a `JsonReply` through the HTTP/1 settled-JSON writer, as a
  natively encoded lean result does (byte-for-byte test against the lean path).
- Replacing the general path's `getattr(route, ..., None)` lookups was measured
  (59 instructions on `/dep`) and not kept.

| Route | main `362f71a` | first pass | this pass | change from main |
| --- | ---: | ---: | ---: | ---: |
| `/json` | 33,189 | 33,162 | 32,918 | −0.8% |
| `/dep` | 109,047 | 97,157 | 79,494 | −27.1% |
| `/yield_dep` | 166,017 | 102,126 | 89,086 | −46.3% |
| `/request?q=1` | 147,643 | 127,717 | 103,829 | −29.7% |
| `/raise` | 93,853 | 55,167 | 52,670 | −43.9% |
| `/json`, `MW=1` | 150,489 | 114,852 | 92,282 | −38.7% |
| `/dep`, `MW=1` | 212,965 | 163,651 | 126,725 | −40.5% |
| `/yield_dep`, `MW=1` | 268,545 | 216,873 | 185,939 | −30.8% |
| compare app `/json` | 33,219 | 33,103 | 32,886 | −1.0% |
| compare app `/items/7?q=abc` | 36,061 | 36,062 | 35,945 | −0.3% |
| compare app `POST /echo` | 201,838 | 202,284 | 199,300 | −1.3% |

Not done: dependency routes still run their Python orchestration (`_invoke`,
`_execute_route`, `AsyncExitStack`, `BackgroundTasks`) in the worker; a native
resolver in the invoker was not attempted. Under HTTP middleware the inner
`_invoke` still re-checks the route and filters native arguments, and
middleware responses with headers take `decode_response`. Python routes stay
Tier 2; the formal M0 performance gate remains open.

Validation: after merging main at `5926da6`, the installed release wheel passed
`BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`: 235 Rust tests passed
(2 ignored), 962 Python tests ran (34 skipped), 23 harness tests passed, with
formatting, warnings-denied Clippy, Ruff and shell syntax green. Before that
merge, the codec parity Rust test failed on main's `e787ada` (fixed on main by
`c395122`).

## 8 November 2026 HTTP middleware replies and streaming responses

Same measurement method as the two sections above (installed wheel at
`5a6c852`, auto loop, one connection, private vgdb prefix). Streaming routes
come from a private copy of the matrix app: `StreamingResponse` over an async
generator and over a sync generator, each yielding 10 small chunks, and an
`EventSourceResponse` over an async generator of 10 dict events.

- A JSON reply that an HTTP middleware changed only by headers now reaches the
  HTTP/1 settled-JSON writer as a `JsonReply` carrying its validated header map
  (written in map order, request-id and security headers replacing the
  application's). Envelopes with a `Date` header, an empty body, 204/205/304,
  HEAD, bodies over 8 KiB, closing or HTTP/1.0 connections and HTTP/2 keep
  `decode_response`. Filtering the native arguments once for the inner
  `_invoke` was measured (about 100 instructions) and dropped.
- Streaming bodies: exact `bytes` chunks need one type check; async generators
  are stepped with `async for` (other async iterators through their type's
  `__anext__`), and the buffer-space event is awaited only when clear. The
  runtime's first `next()` starts the producer task eagerly (it runs outside
  the stream's context), so chunks that are ready need no extra wake-ups. A
  sync iterator's first thread-pool batch takes up to 64 steps like later
  ones (still bounded by the 1 ms quantum and the 64 KiB allowance; a read
  can now carry several first chunks, and `test_sync_streams` was updated to
  state that bound as the read the runtime holds plus the buffer).
  `streaming::start` makes the first chunk request itself and the HTTP/1
  writer sends the head of a chunked body with whatever frames and end are
  already there, so a short stream goes out in one `send` instead of three.
- Server-sent events: one module-level JSON encoder instead of one per event,
  `jsonable` skipped for exact JSON data (the json encoder still writes it, so
  output is unchanged; tested against `json.dumps(jsonable(...))`), and the
  `_AsyncEvents` wrapper's coroutine skipped for async-generator sources.

| Route | before | after | change |
| --- | ---: | ---: | ---: |
| `/json` with one HTTP middleware | 92,282 | 91,095 | −1.3% |
| `/dep` with one HTTP middleware | 126,725 | 125,361 | −1.1% |
| `StreamingResponse`, async generator, 10 chunks | 241,021 | 175,880 | −27.0% |
| `StreamingResponse`, sync generator, 10 chunks | 486,714 | 328,985 | −32.4% |
| `EventSourceResponse`, 10 events | 725,102 | 428,820 | −40.9% |
| `/json` | 32,918 | 33,072 | +0.5% |
| `/dep` | 79,494 | 79,740 | +0.3% |
| compare app `/json` | 32,886 | 32,982 | +0.3% |
| compare app `/items/7?q=abc` | 35,945 | 36,359 | +1.2% |
| compare app `POST /echo` | 199,300 | 199,253 | 0.0% |

The `/json`, `/dep` and compare-app rows changed by under 1.2% with no code on
their paths changed; the main merge (`a191932`) came after these runs. Request
rates against FastAPI were not measured: the host load average stayed above 2.
Not done: per-request stream setup (two eager tasks, four `asyncio.Event`s and
the `_ResponseStream` object) and the user generator's own steps are most of
what remains; Python routes stay Tier 2 and the M0 gate remains open.

Validation: after merging main at `a191932`, the installed release wheel passed
`BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`: 235 Rust tests passed
(2 ignored), 969 Python tests ran (34 skipped), 23 harness tests passed, with
formatting, warnings-denied Clippy, Ruff and shell syntax green.

### 8 November 2026: adaptive admission candidate

Merged latest local main (`a191932`) in `b6ee362`; the guarded worker JSON
settlement path still retains post-delivery background work and admission.
Default `max_in_flight` now accepts `"auto"` with a 4,096-request worker
ceiling. Explicit integers retain fixed-cap semantics. Delay above the
timeout-scaled 0.1–5 ms target must persist for twenty target periods before
shedding new admissions for four target periods. Multi-loop dispatch avoids
congested lanes. Existing semaphore ownership and upload/response byte budgets
remain in place through cancellation, streaming and post-send work.

Installed release wheel full check passed: 238 Rust tests (2 ignored),
983 Python tests (34 skipped), 23 harness tests, formatting, Clippy with
warnings denied, Ruff and shell syntax. Focused admission tests also passed
on repeat. Private-prefix Callgrind c1: `/json` 33,022 → 33,130 (+0.33%),
`/sync` 99,160 → 99,575, `/bg` 225,617 → 230,215; these include the latest
main parity merge. The same candidate with fixed admission measured `/bg`
at 229,678. Container example defaults now select auto; no new image build
or container qualification was run. Isolated concurrency qualification and
the timer-path optimization remain open. Native health is
Tier 0, Python bridge routes Tier 2, and the formal M0 gate remains open.

Shared-machine concurrency smoke (one/four workers, c64/256/1024, compare
`/json` and `/io`) completed with zero candidate non-200 responses in all
twelve samples; the fixed128 baseline shed `/io` at high concurrency.
Transport errors were separately reported by oha. Builds and profiles
overlap these samples, so throughput is not qualified. Full table and
limitations: `benchmarks/results/2026-11-08/adaptive/report.md`.

### 8 November 2026: suspended-request lifecycle follow-up

Reverted the timer-turn batching change (`26f2c66`): its small instruction
saving did not establish throughput improvement and doubled standalone sleep
epoll calls. Merged current local main in `ca07722`, including the newer
response-path changes. Keep the original ready-turn/Tokio scheduling and
native 1 ms timerfd resolution while optimizing lifecycle work instead.

A lean request now registers its existing native Call as the asyncio Task's
done callback. This avoids a bound-method allocation and task-table lookup;
the real Task, both tracking tables, cancellation, completion ordering and
native response encoding remain. Focused installed invoker tests pass (53),
including a new user completion-callback ContextVars/current_request check on
both loop backends. Private-prefix Callgrind c1, 2,000 warmups / 3,000 measured:
`/io` 61,192 → 60,421; `/json` 33,257 → 33,292. The full installed check is in
progress with the separate Handle allocation candidate.

## 8 November 2026 FastAPI parity pass

Implemented scope (see [fastapi-parity.md](fastapi-parity.md) for the updated
matrix):

- `ResponseValidationError`: raised when `response_model` or return-annotation
  validation fails on the lean or general path, carrying `.errors()` (`loc`
  starting at `["response", ...]`) and `.body`. Routes without a registered
  `ResponseValidationError` exception handler still return `500`, and apps with
  `@app.exception_handler(ResponseValidationError)` intercept it cleanly.
- `bessemer.security`: added `SecurityBase`, `HTTPDigest`, `HTTPDigestCredentials`,
  `OAuth2`, `OAuth2Model`, `OAuthFlowsModel` and `OpenIdConnect`, exported from
  `bessemer.security` and wired into OpenAPI `securitySchemes`.
- `Parameter` and `pydantic.Field(...)` options: `Annotated[T, Field(...)]` on
  path, query and body parameters converts to the matching marker at startup;
  `default_factory`, `multiple_of`, `strict`, `discriminator`,
  `validation_alias` (`str` on non-body parameters; `str`, `AliasPath` or
  `AliasChoices` on body parameters) and `serialization_alias` are compiled at
  startup. Unsupported `Field` arguments (`max_digits`, `decimal_places`,
  `allow_inf_nan`, `alias_priority`, `union_mode`, `fail_fast`,
  `validate_default`) fail at route registration.
- `Annotated[Model, Query()]`: Pydantic `BaseModel` query parameters extract
  scalar and sequence fields from `request.query_params` (defaulting to empty
  lists for `list`/`tuple`/`set`/`frozenset` fields when absent), validate with
  `model_validate` (errors at `["query", ...]`), and document each field as an
  OpenAPI query parameter.
- `FileResponse` on the native static-file path: `_ResponseFile` (`PendingFile`
  in `src/static_files.rs`) carries the opened file and metadata to
  `serve_response_file`, which adds `Accept-Ranges: bytes` and serves `304 Not
  Modified` (`If-None-Match`, `If-Modified-Since`), `206 Partial Content` for
  single byte ranges (`Range`, `If-Range`), `416 Range Not Satisfiable`
  (`Content-Range: bytes */<size>`) and `HEAD` with `Content-Length` and empty
  body, streaming 64 KiB chunks natively in Rust (with ASGI fallback in
  `_asgi.py`).
- `redirect_slashes`: supported on `App` / `FastAPI`, `Router` / `APIRouter` and
  route decorators (`include_router` combines app, router and route settings),
  controlling the native router's `307 Temporary Redirect` between `/path` and
  `/path/` (preserving query strings).
- `root_path` and `root_path_in_servers`: supported on `App` / `FastAPI`,
  populating `request.scope["root_path"]`, prepending `root_path` in
  `request.base_url`, `request.url_for` and the `/docs` OpenAPI URL, and
  prepending `{"url": root_path}` to OpenAPI `servers` when
  `root_path_in_servers=True`.
- `Request.receive` and `Request.is_disconnected()`: `receive()` returns
  `{"type": "http.request", "body": ..., "more_body": False}` on the first call
  (or delegates to the ASGI middleware `receive`) and then waits on the native
  invocation's disconnect waiter (`_wait_disconnect`) to return
  `{"type": "http.disconnect"}`; `is_disconnected()` yields once and reads the
  native invocation's `_disconnected` flag (set via `DISCONNECT_BIT` on the
  bridge cancel queue when the client connection drops, without calling
  `task.uncancel()` or swallowing route-deadline, worker-shutdown or lane-close
  `CancelledError` cancellations, and still enforcing the route deadline if a
  disconnect-watching handler lingers after peer disconnect).
- `WebSocket` parity: `accept(subprotocol=..., headers=...)` validates and sends
  custom handshake response headers natively in Rust (`src/websocket.rs`);
  `send(message)` handles ASGI `websocket.accept`, `websocket.send` and
  `websocket.close` dicts; `receive_json(mode=...)` accepts `"text"` or
  `"binary"`; `scope`, `client_state`, `application_state` and
  `bessemer.websockets.WebSocketState` match Starlette/FastAPI.
- `app.router` and `APIRouter(lifespan=...)`: `app.router` returns `self`
  (`App` subclasses `Router`), and `Router` / `APIRouter` accepts `lifespan=`
  (and `.lifespan` / `.lifespan_context`), merging outer and included router
  lifespans in `include_router(...)` with FastAPI's entry/exit order and
  state dictionary precedence.

| Route | main `dd479d0` | after batch 2 | after batch 3 (`main` `d88b23e`) |
| --- | ---: | ---: | ---: |
| compare app `/json` | 32,982 | 33,179 | 33,616 |
| compare app `/items/7?q=abc` | 36,359 | 36,314 | 36,752 |
| compare app `POST /echo` | 199,253 | 199,189 | 200,219 |

(Note: `main` at `d88b23e` includes the adaptive admission and background
delivery merges from `01e7d52`.)

Validation: after merging `main` at `d88b23e`, the installed release wheel
passed `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`: 241 Rust tests passed
(`bessemer-codec`: 15, `bessemer-ffi`: 3, `bessemer-loop`: 16, `_native` lib:
198 passed + 2 ignored, `bessemer-m0` bin: 3; 0 tests removed), 971 Python
tests ran (34 skipped) and 23 harness tests passed, with Rust formatting,
warnings-denied Clippy, Ruff lint and formatting and shell syntax green.

## 8 November 2026 stream setup, WebSockets and multipart uploads

Same measurement method (installed wheel at `1d93afc`, auto loop, one
connection, private vgdb prefix); WebSocket counts come from a raw-socket client
sending 32-byte messages on one connection (per message) or opening and closing
200 connections (per connection), with the server under callgrind.

- Streams: when the runtime pulls a stream whose iterator has ended and that
  has nothing to run afterwards, `next()` answers the last batch (or the end)
  itself instead of starting a read task; the native pump accepts the batch as
  a 1-tuple or `None`. The three per-stream `asyncio.Event`s are a slotted
  `_Signal` with the same semantics.
- WebSockets: receivers await an arrival future directly (a waiter list, woken
  on arrival, removed when a receive is cancelled), receive/send run in one
  coroutine frame, an async session handler is awaited without
  `_execute_plan`'s frame, and native delivery attaches to Python once. Each
  accepted connection's future is boxed before it is spawned (Tokio moved the
  multi-kilobyte future several times), and a session's read buffer is 16 KiB
  instead of a zero-filled 64 KiB (larger frames bypass it).
- Request bodies of several frames are copied once into an exact-size buffer
  (frames of 8 KiB or more kept as they arrive, smaller ones gathered) instead
  of into one growing buffer.

| Route | before | after | change |
| --- | ---: | ---: | ---: |
| `StreamingResponse`, async generator, 10 chunks | 175,880 | 156,069 | −11.3% |
| `StreamingResponse`, sync generator, 10 chunks | 328,985 | 311,154 | −5.4% |
| `EventSourceResponse`, 10 events | 428,820 | 406,913 | −5.1% |
| WebSocket echo, text, per message | 32,106 | 27,683 | −13.8% |
| WebSocket echo, bytes, per message | 32,490 | 28,148 | −13.4% |
| WebSocket connection (handshake, accept, close) | 426,869 | 261,628 | −38.7% |
| multipart upload, 10 KiB file and two fields | 128,068 | 127,883 | −0.1% |
| multipart upload, 5 MiB file and two fields | 8,004,905 | 6,281,816 | −21.5% |
| `/json` | 33,072 | 33,030 | −0.1% |
| `/dep` | 79,740 | 79,528 | −0.3% |

FastAPI (uvicorn 0.x with `websockets`) on the same WebSocket client: 85,148
(text) and 85,017 (bytes) instructions per message and 875,279 per connection.
FastAPI multipart was not measured (`python-multipart` is not installed here),
and request rates were not measured (the host load stayed above 2). In the
5 MiB upload the boundary search (`memchr` packed-pair, about 0.5 instructions
per byte on random data) and two copies (the contiguous body, then Python
`bytes`) are what remains; giving Python the body without its own copy is not
done. The 10 KiB upload's cost is spread across part-header parsing and
argument building. Python routes stay Tier 2; the M0 gate remains open.

Validation: after merging main at `52d6905`, the installed release wheel passed
`BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`: 239 Rust tests passed
(2 ignored), 988 Python tests ran (34 skipped), 23 harness tests passed, with
formatting, warnings-denied Clippy, Ruff and shell syntax green.

### 8 November 2026: high-concurrency connection-state cost

Merged local main through `52d6905`, retaining the Handle free-list revert.
Callgrind compare-app `/io` profiles at c256 and c1024 found connection-future
copies as the growing cost; timer heap, deadline FIFO and socket readiness
work per request stayed nearly flat. `a839721` allocates TLS state only on the
TLS branch, reducing plaintext connection task state from approximately
13.1 KB to 7.1 KB. `151066a` separately pins the connection future so task
completion need not copy that state. TLS adds one allocation per connection;
explicit connection pinning adds one per connection, none per request.
Existing tasks, cancellation, connection slots and shutdown watches retain
ownership. Added a stalled TLS handshake deadline/slot-release regression.
No timer batching, epoll change or GC free-list workaround was introduced.

Installed release-wheel private-prefix Callgrind, compare `/io`, 12,000
requests, fixed 4,096 admission to avoid instrumentation-induced shedding:
c1 60,289 → 60,374 (+0.1%), c64 47,259 → 46,604 (-1.4%),
c256 49,387 → 46,793 (-5.3%), c1024 57,500 → 48,232 (-16.1%).
All measured responses were 200. Longer 60,000-request samples amortizing
connection setup: c256 47,243 → 46,799 (-0.9%); c1024 49,778 → 47,659
(-4.3%). Adaptive Callgrind profiles include 503s and connection churn and
are not comparable successful-request counts. Initial Hyper/HTTP2 boxing
experiment did not help and was discarded. Details and limitations:
`benchmarks/results/2026-11-08/concurrency/report.md`.

TLS-only installed full check passed 238 Rust tests (2 ignored), 987 Python
tests (34 skipped), 23 harness tests and all static checks; the added focused
TLS suite passed 8 tests. Merged newer main `78a8aef` in `dd7fb52`, resolving
its independently landed connection pinning once. Final merged installed-wheel
check passed 240 Rust tests (2 ignored), 991 Python tests (34 skipped),
23 harness tests, formatting, warnings-denied Clippy, Ruff and shell syntax.
Against current main (already pinned), `/io` instructions c1/c64/c256/c1024:
60,243/46,939/47,350/50,024 → 60,273/46,903/47,150/49,222. Incremental saving
is 0.42% at c256 and 1.60% at c1024; 1,024 open plaintext connections save
6 MiB RSS. The earlier larger table includes pinning already in main.
These changes reduce connection setup/teardown and retained state; isolated throughput/p99
qualification and the larger suspended-request gap remain open. Python routes
stay Tier 2, native health Tier 0, and the formal M0 gate stays open.

### 8 November 2026: HTTP/1 closing JSON responses

HTTP/1.1 native JSON replies now use the direct writer when the connection
closes, avoiding general Response/Body/header construction. HTTP/1.0 and
responses with deferred background work retain their existing paths. A Rust
wire-parity regression covers closing responses, status, security/request-ID
headers and repeated cookies. Focused regression passed. Private-prefix
Callgrind `/json`, native loop, c1, 6,000 successful responses: closing
48,059 → 45,612 instructions/request (-5.1%); keep-alive 33,329 → 33,325.
Installed-wheel full validation will follow the transport profiling round.

### 8 November 2026: HTTP/2 stream task copies

Hyper stream tasks now pin their futures before Tokio submission, avoiding
copies of the larger inline task state at completion. The existing Tokio
scheduler, stream cancellation, send deadlines, rapid-reset limits and
post-send cleanup ownership remain intact. Private-prefix Callgrind `/json`,
6,000 responses, one connection, 64 concurrent streams: h2c 56,483 → 54,453
instructions/stream (-3.6%); verified TLS h2 59,291 → 57,269 (-3.4%). At one
stream, h2c 69,025 → 66,853 (-3.1%). Installed transport tests pass (12 Rust,
11 Python), including flow-control stall, extended CONNECT and shutdown;
full installed-wheel validation follows below.

### 8 November 2026: TLS connection profiling and transport validation

Added a private-prefix transport profiler for HTTP/1 keep-alive/close, h2c,
verified TLS h2, and full/resumed TLS 1.3 connections. It rejects oha samples
unless every request returns 200; TLS profiles explicitly verify ticket use
and response completeness. Rustls retains its defaults: stateful cache 256,
two TLS 1.3 tickets, no stateless ticket encryption or early data. A new
installed regression verifies repeated TLS 1.3 ticket resumption and ALPN.
No TLS security settings changed. Same RSA-2048 key, 300 connections:
full TLS + HTTP/1 close 11,164,534 → 11,161,627 instructions/request;
resumed 1,306,369 → 1,303,584. Signing accounts for about 89.5% of the full
handshake profile; cache consumption is only 0.39% of the resumed profile.
No speculative crypto/session-cache optimization was retained.

At 128 h2c streams, 56,523 → 54,390 instructions/stream (-3.8%). Final
rebuilt installed-wheel full check passes **241 Rust tests** (2 ignored),
**992 Python tests** (34 skipped) and **23 benchmark-harness tests**, plus
formatting, warnings-denied Clippy, Ruff and shell checks. The profiler's
subsequent response-completeness assertion passed full/resumed client smoke
checks and focused lint/format. Full report, paired counts, invalid-profile
exclusions and reproduction:
`benchmarks/results/2026-11-08/transport/report.md`. Isolated throughput/p99
against Axum/uvicorn is pending with the orchestrator. Python routes remain
Tier 2, native health Tier 0; the formal M0 performance gate remains open.

### 8 November 2026: native synchronous handler queue

A Rust-owned bounded-count thread pool now serves the shared handler executor,
including sync handlers, dependencies/background work and loop executor calls.
Threads retain their Python thread state, release the interpreter while parked,
and execute outside the queue lock. Generic executor callers retain concurrent
Future semantics; internal calls enqueue without one. Lean sync results encode
natively on the pool thread and return in batches through the native bridge,
replacing per-result call_soon_threadsafe. The bridge reader remains registered
through in-flight shutdown cleanup. One configured sync_workers budget remains
shared by all lanes and internal synchronous work. No spin is enabled.

Installed CPython 3.13/native-loop c1 Callgrind, 6,000 matrix requests:
/sync 98,602 → 68,437; /bg 229,877 → 187,110. Focused worker-thread suite
passes 7 tests. Further lean-sync completion work and full validation follow.

### 8 November 2026: direct lean synchronous completions

Ordinary lean sync routes now enqueue their bound call and copied Context
without an asyncio Future or request Task. The native pool encodes eligible
results and the loop settles the response directly from the bridge completion
batch. Exceptions, returned awaitables, streaming/background responses start
a Task in the original request context and use the existing worker boundary.
Custom task factories retain their Task-based path. Native invocations remain
registered for cancellation; queued work checks cancellation before starting,
and running/queued work retains admission through actual completion. Shutdown
allocates waiters only for outstanding native calls and keeps the reader alive
until they finish. Executor join handles also survive executor GC and are
joined before Python interpreter teardown.

Installed matrix c1 /sync: 98,602 baseline → 42,922 instructions/request
(-56.5%; native queue intermediate 68,437). Focused suites pass 31 invoker,
7 pool/thread, 8 sync-stream, 26 execution, 8 post-send background and 5 native
integration tests. Concurrent profiles, spin experiment and full check follow.

### 8 November 2026: native sync pool qualification

Final installed-wheel matrix c1 instructions/request (6,000 requests, 2,000
warmup, private vgdb prefixes): /sync 98,602 → 43,000 (-56.4%), /bg
229,877 → 187,724 (-18.3%), /json 33,336 → 33,649 (+0.94%). At c64
(12,000 requests), /sync 73,094 → 32,169 (-56.0%), /bg 207,527 →
165,037 (-20.5%), /json 27,916 → 28,017 (+0.36%). All measured responses
were 200. A detached 64-check spin before parking increased /sync instructions
4.7% at c1 and 1.0% at c64; removed without a demonstrated throughput gain.

Shutdown waiters now resist repeated cancellation until native calls finish;
explicit CancelledError bypasses application handlers, and fallback Task
scheduling failures settle and release the invocation. Regression tests cover
queued cancellation/admission, context restoration and native worker lifetime.
The file-response test now waits boundedly for post-send background deletion.
CPython 3.14t runtime qualification remains outstanding; no unsafe GC/GIL
workaround is used. Isolated one-core throughput was requested from the
orchestrator; shared-host rates do not establish acceptance. Full details:
`benchmarks/results/2026-11-08/native-sync/report.md`.

Final rebuilt/installed-wheel `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`
passes: 241 Rust tests (2 ignored), 999 Python tests (34 skipped), 23 benchmark
harness tests, formatting/lint/source checks. This includes the post-send
cleanup assertion correction; the final full rerun exits 0.

### 8 November 2026: HTTP middleware call path

Merged local main `3c253e7` before this round. No-input async middleware routes
now call the handler inside the existing request boundary, retaining context
restoration, error/response handlers and cancellation. The outermost middleware
avoids a wrapper/adoption coroutine; only streams/files enter discarded-response
cleanup tracking. Parameterized/sync/dependency routes retain full dispatch.

Installed-wheel CPython 3.13.15/native-loop matrix c1, 6,000 requests following
2,000 warmup, private vgdb prefixes: `MW=1 /json` 91,798 → 80,761 instructions
(-12.0%). No-MW controls /sync 42,946, /bg 188,005, /json 33,571 remain within
0.23% of prior qualified counts. The supplied 68k /sync count was not reproduced
with this workload. Request creation/response wrappers and /bg's Python
post-send path remain. No shared-host throughput qualification is claimed;
Tier 0 health/Tier 2 Python labels and the open M0 gate remain unchanged.
Details: `benchmarks/results/2026-11-08/middleware/report.md`.

Final rebuilt and installed wheel passes `BESSEMER_REQUIRE_NATIVE=1
./scripts/check.sh`: 241 Rust tests (2 ignored), 1,001 Python tests (34 skipped),
23 benchmark harness tests and all static checks. Isolated one-core `MW=1 /json`
throughput comparison was requested and acknowledged; results are pending.

### 8 November 2026: compact JSON with delivery-owned background work

Compact JSON replies now carry the AfterResponse guard and admission through
successful delivery or abandonment. HTTP/1 starts work only after write_all;
write failures/drop skip tasks but retain admission through cleanup. General
HTTP/2 responses retain the same extension guard. Installed-wheel matrix c1
/bg 188,267 → 184,363 instructions/request (-2.1%), 6,000 requests after 2,000
warmup with private vgdb prefixes. Eight delivery tests pass on both loops;
a new native writer regression covers successful and failed writes. Further
pool handoff optimization and final full qualification follow.

### 8 November 2026: native generic sync completion batches

Internal synchronous work now uses a native pool item with its copied Context,
arguments, cancellation boundary and loop waiter. Results join the existing
bridge completion batch rather than allocating Python invoke/settle closures
and call_soon_threadsafe handles. The Python fallback remains for workers
without an attached native bridge. Cancellation still waits for actual thread
completion, including acquired-resource registration. Installed-wheel c1 /bg
184,363 → 175,655 instructions/request (-4.7%; baseline 188,267). Focused
suites pass 10 delivery, 26 execution, 10 worker/thread and 8 sync-stream tests.
Final full validation and other controls follow this checkpoint.

### 8 November 2026: native BackgroundTasks-only handler binding

Async handlers whose sole binding is BackgroundTasks now take native argument
binding and request setup, then the existing worker response/deferred-task
boundary. Dependency, middleware, Request, validation and other binding shapes
retain fallback. Route and response task collections merge in order, including
streams. Final c1 /bg after compact delivery and native generic completions:
188,267 baseline → 162,441 instructions (-13.7%; prior sample 161,625).
Controls /sync 43,062 and /json 33,420 stay close to prior 42,946/33,571.

Fixed integration issues found by qualification: clear native sync submitters
at lane detach to allow App/loop collection, and exclude no-body statuses from
compact replies even without headers. A 204 background response now joins the
lean/dependency wire-equality regression (GET and HEAD). Installed-wheel full
check passes 242 Rust tests (2 ignored), 1,004 Python (34 skipped), 23 harness
and static checks. Task callable classification is the next measured candidate.

### 8 November 2026: BackgroundTask callable classification and final qualification

Repeated inspect calls were the largest measured background-only cost. Exact
Python functions with an empty exact attribute dictionary now classify from
current code flags. No cache hides __code__ replacement; attributed/marked
functions, partials, methods, callable objects and dict subclasses retain the
existing inspect path. Three new tests cover these mutation/wrapper semantics.

Final installed-wheel matrix c1 /bg: 188,267 → 120,412 instructions/request
(-36.0%). Classification alone cuts 162,441 → 120,412 (-25.9%). Final controls
/sync 43,062 and /json 33,420 remain close to 42,946 and 33,571 baseline; they
do not call the changed classifier. Matched-response probes isolate the final
remaining path: /json 33,554; injected empty collection 43,771; one async task
87,644; one sync task 119,968. Post-send Task/waiter removal remains undone.

Final built/installed CPython 3.13.15 wheel passes the full required native
check: 242 Rust tests (2 ignored), 1,007 Python tests (34 skipped), 23 harness
tests and all static checks. Fourteen private-prefix profile status distributions
were inspected: all measured requests return 200. Actual 3.14t runtime and
isolated throughput remain unqualified here. Native health stays Tier 0, Python
routes Tier 2; the M0 gate stays open. Full stage counts, probe reproduction,
qualification corrections and gaps:
`benchmarks/results/2026-11-08/background/report.md`.

204 passed + 2 ignored, `bessemer-m0` bin: 3; 0 tests removed), 992 Python
tests ran (958 executed, 34 skipped) and 23 harness tests passed, with Rust
formatting, warnings-denied Clippy, Ruff lint and formatting and shell syntax
green.

### 8 November 2026: FastAPI tutorial real-app parity

Ran FastAPI 0.162.2 `docs_src` tutorial modules and representative
`tests/test_tutorial` suites against Bessemer by replacing only `fastapi`
imports with `bessemer`. Added the remaining real-app parity features without
affecting the native request fast path:

- `Query()` and `Header()` sequence parameters (`list[str]`, `list[int]`,
  `list`, `set[str]`, `tuple[int, ...]`) reading repeated values via
  `getlist()`, with `min_length`/`max_length` validation and OpenAPI `array`
  schemas, plus `TestClient` support for `headers` as `(name, value)` pairs and
  `client.cookies.set(...)`.
- Generalized Pydantic parameter models to `Query()`, `Header()`, `Cookie()`
  and `Form()`, including optional `Query(default=None)` models,
  `Header(convert_underscores=...)`, sequence fields and `extra="forbid"`.
- `list[Model]` and `dict[str, Model]` JSON body containers (while keeping
  non-model typed containers such as `dict[str, int]` failing loudly with
  `ValueError`), `Annotated` with Pydantic `AfterValidator` /
  `BeforeValidator` / `PlainValidator` / `WrapValidator`, and `datetime.time`,
  `datetime.timedelta` and `decimal.Decimal` scalar inputs and `jsonable()`
  encoding.
- `response: Response` parameter injection into route handlers and dependencies
  (merging headers, cookies and explicit status codes into the final response
  only on routes that declare `response: Response`), `Enum` values in `tags`,
  `bessemer.middleware.{cors,gzip,trustedhost,httpsredirect}` submodules,
  `HTTPSRedirectMiddleware`, `bessemer.exception_handlers`
  (`http_exception_handler`, `request_validation_exception_handler`,
  `websocket_request_validation_exception_handler`), `RequestValidationError.body`,
  `WebSocketRequestValidationError`, `FastAPIError`, and `StarletteHTTPException`
  registration in `@app.exception_handler(...)`.

Validation: Callgrind instruction counts on the stock compare app (`CONNECTIONS=1`,
3,000 requests after 2,000 warmup, private `--vgdb-prefix`) are unchanged within
0.1% noise: `GET /json` 41,155 Ir/req (vs ~41,160 baseline), `GET /items/7?q=abc`
44,277 Ir/req (vs ~44,280 baseline), and `POST /echo` (`order.json`) 205,374 Ir/req
(vs 205,375 prior). Full `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` passed
with the rebuilt wheel installed: 243 Rust tests passed (`bessemer-codec`: 16,
`bessemer-ffi`: 3, `bessemer-loop`: 16, `_native` lib: 205 passed + 2 ignored,
`bessemer-m0` bin: 3; 0 tests removed), 1,024 Python tests ran (990 executed,
34 skipped) and 23 benchmark harness tests passed, with all static checks green.

### 8 November 2026: review A — file delivery owns admission

Merged main through `1558cdd`. FileResponse now transfers admission to the
native delivery guard even without background tasks; successful delivery and
abandonment both release it. Slow files remain in the in-flight gauge after
handler telemetry completes. Installed-wheel regression fails on the merged
base (overlapping request incorrectly returns 200) and passes with this fix,
including abandonment, HEAD and completed file delivery. Full validation and
compare-app counts are recorded after the remaining review fixes below.

### 8 November 2026: review B — ASGI file delivery

ASGI middleware now selects FileResponse validators and single byte ranges with
the same Rust selector as native delivery before sending response.start.
Selection/seek and chunk reads run through the worker's cancellation-safe sync
pool; native reads also detach the interpreter. A cancelled read finishes
before its handle closes. Installed-wheel regressions pass on both loops for
304/206/416, HEAD, If-Range, empty responses, loop responsiveness during a
blocked read and read-before-close ordering on cancellation (2 tests).

### 8 November 2026: review C — HTTP/2 empty response delivery

HEAD/204 delivery guards now survive Hyper's early empty-body drop. They are
acknowledged only after the connection drains queued headers and successfully
flushes, with guards queued during a connection poll deferred to a subsequent
poll. Failed or abandoned writes drop the guard with sent=false. A deterministic
native HTTP/2 regression blocks header writes and verifies no task starts,
then checks successful and failed writes for both HEAD and 204 (1 Rust test,
4 scenarios). Full installed-wheel validation follows below.

### 8 November 2026: review D — ordinary-route regression budget

Adaptive admission now compares precomputed target deadlines on healthy samples;
late-sample arithmetic stays on the cold path. Sync waiters, disconnect watches
and deferred background references share one optional allocation, visited and
cleared under the same invocation guard. Invocation/Call inline sizes are now
232/320 bytes (baseline `362f71a`: 224/304; first candidate: 256/344). Optional
compact-reply header maps are boxed so plain JSON does not carry that map inline
through the HTTP/1 response future. Request startup helpers permit inlining to
avoid moving invocation state between them.

The CI comparison harness now uses a private vgdb prefix for the server and
both counter controls; its regression test prevents cross-profile resets.
New coverage checks the adaptive target boundary and concurrent requests using
receive/disconnect watches plus ordered sync background cleanup together.
Final both-loop instruction counts and installed-wheel validation are recorded
in `benchmarks/results/2026-11-08/review-delivery/report.md`.

Final installed-wheel check passed: 245 Rust tests (2 ignored), 1,035 Python
tests (1,001 passed, 34 skipped), 34 harness tests and all static checks. The
CI comparison against `362f71a`, including main `1558cdd`, passes a stricter
1% threshold on both loops: Rust-loop JSON 32,027 → 32,141 (+0.36%), items
35,032 → 35,225 (+0.55%), echo 202,588 → 197,655 (-2.43%). Asyncio changes
are +0.20%, +0.40%, -2.71% respectively. This round qualifies CPython 3.13.15
only; no isolated throughput or additional interpreter qualification is claimed.
The formal M0 gate remains open.

### 8 November 2026: PR #110 parity review fixes

Addressed PR #110 review findings on the parity branch: (1) Pydantic functional
validators on model-valued `Query()` / `Header()` / `Cookie()` / `Form()`
parameters are applied via `TypeAdapter(Annotated[model, *validators])` in
`_param_model()`; (2) scalar parameters with `BeforeValidator`, `PlainValidator`
or `WrapValidator` bypass native scalar conversion (bound as `"str"` natively
and validated from the raw input before constraint checks); (3) `Table::redirect_slash`
prepends `route.root_path` to the `Location` header while preserving query
parameters and the `//` protocol-relative guard; (4) newly added `Parameter`
fields (`default_factory`, `validation_alias`, `serialization_alias`,
`multiple_of`, `strict`, `discriminator`) are `kw_only=True` so positional 1.x
calls retain their meaning; (5) base `OAuth2` validates required flow URLs
(`authorizationUrl` and/or `tokenUrl`) and string types at construction; (6)
`HTTPSRedirectMiddleware` preserves IPv6 brackets when stripping port 80; (8)
`Request.receive()` delegates every call to `request._receive` when ASGI
middleware is installed so multi-chunk bodies do not hang; (9) `time`,
`timedelta` and `Decimal` parameters with `strict=True` route through raw-input
strict validation; (10) raw JSON body containers (`dict`, `list`) and `File()` /
`UploadFile` parameters apply extracted Pydantic functional validators via
`TypeAdapter`, while `Depends` and injected framework parameters reject
functional validators at startup; and (11) `_param_model()` includes
`convert_underscores` in its dependency identity and excludes mapped underscore
field names from extra-header fallback so `Header()` and
`Header(convert_underscores=False)` on the same model do not collide.

## 9 November 2026: 1.0.0rc2 candidate

The candidate is `main` after #111: the PR #110 follow-up fixes below and the
version bump to `1.0.0rc2`. Evidence on the installed CPython 3.13 wheel:

- `BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh`: fmt, Clippy `-D warnings`,
  ruff and `bash -n` clean; every Rust test passes (2 ignored); 1,045 Python
  tests pass (6 skipped); 34 harness tests pass.
- A same-host performance sweep against `main` at `b4e4783`, FastAPI 0.162.2
  and Axum ([report](../benchmarks/results/2026-11-09/rc2-sweep/report.md)):
  no change between `main` and the candidate beyond the host's noise (an
  interleaved A/B spread of about ±7%), Bessemer 8x to 23x FastAPI on one
  core across the feature matrix, and level with or ahead of Axum at two
  workers on `/io`. Single-worker `/json` remains about 13% behind Axum on
  this host. As before, these are same-host figures, not the two-machine M0
  gate, which stays open.

## 9 November 2026: 1.0.0rc3 candidate

The candidate is `main` after PR #112 (compact HTTP/1 read buffers and the
adaptive GIL sync pool, both described below) plus the review fixes from
that PR's follow-up and the version bump to `1.0.0rc3`.

- **Adaptive sync pool on Linux.** PR #112's evidence came from a shared macOS
  host. A paired Linux run on the merged wheel
  ([report](../benchmarks/results/2026-11-09/rc3-linux-sync-pool/report.md))
  found the blocking-handler gain holds (an offered 10,000 requests/s served
  in full against about 7,100/s with the fixed pool, at about 8 to 10% more
  CPU per request), and CPU-bound handlers did not grow the pool on an idle
  host and stayed within noise under host contention. The default and its
  growth rule are kept; `sync_workers=8` restores the fixed pool.
- **Release automation.** A push to `main` whose version has no tag runs the
  full release: build, test, PyPI after the `pypi` environment approval,
  then the tag and GitHub release on that commit. The `pypi` environment must
  allow the `main` branch as well as `v*` tags
  ([releasing](releasing.md)).
- **Performance workflow.** The Callgrind CPU-clock probe writes its profile
  to `/dev/null` rather than into the uploaded results.

## Review findings on PR #110 (8 November 2026)

These automated-review findings on PR #110 were not fixed in that PR. Both,
and the follow-up review of main after it, were fixed on 9 November 2026:

- **Validators skipped for an explicit JSON `null` on optional bodies.** An
  optional JSON body with functional validators (scalar, model or container)
  now keeps a validator for its declared `Optional` annotation, and is marked
  `omit_absent` so the native binder leaves an absent body out of the
  arguments. An explicit `null` runs the validators once, with the usual error
  location; an absent body keeps its default without running them, as in
  FastAPI.
- **`HTTPSRedirectMiddleware` drops `root_path`.** The `Location` now starts
  with the outermost application's `root_path`, as the slash redirects do,
  including for a mounted application's routes. `base_url` and `url_for`
  already used the mount prefix.
- **Raw callgrind output committed.** `benchmarks/compare/instructions-out/`
  (about 1.7 MB) was removed and `instructions-out/` is ignored.
- **Native sync pool.** Threads start as queued work needs them, take the
  executor's `thread_name_prefix`, and a collected executor's pool leaves the
  interpreter-exit join set once its threads have exited.
- **Buffered body pieces.** A small frame following a large one reserves at
  most twice its bytes rather than 8 KiB, so a body of alternating frame sizes
  holds close to what the request byte budget charged.

Every other finding on the PR (fifteen) was fixed in the PR and answered on
its review thread with the fixing commit. Known remaining performance gaps
and rejected approaches are listed in the PR description and the dated
sections above.
