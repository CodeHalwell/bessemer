# Bessemer on Google Cloud

12 December 2026 · Bessemer development build compared with [published Bessemer 1.0.0](https://pypi.org/project/bessemer/1.0.0/), FastAPI 0.165.0 and Rust Axum 0.8.9.

528/528 scored observations qualified across 11 HTTP/1.1 workloads. Timed traffic recorded 98,556,806 HTTP 200 replies, 0 other HTTP responses and 0 transport errors across all rounds.

## Typed path and query

Rates are median HTTP 200 replies per second. Each comparison takes the median of the ratios within paired rounds. A ratio can favour a different build from the two standalone medians. Brackets show the observed range against the release. Negative percentages mean the candidate served fewer requests.

| Python | CPUs | Candidate | 1.0.0 | FastAPI | Axum | vs 1.0.0 | / FastAPI | / Axum |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Standard | 1 | 121,745 | 117,942 | 8,805 | 148,612 | +2.6% [+0.3% to +4.8%] | 13.83× | 0.819× |
| Free-threaded | 1 | 115,814 | 115,146 | 8,522 | 148,762 | -1.2% [-1.2% to +3.7%] | 13.59× | 0.795× |
| Standard | 4 | 227,106 | 227,561 | 33,596 | 228,143 | +1.2% [-3.7% to +4.1%] | 6.76× | 0.998× |
| Free-threaded | 4 | 232,174 | 233,598 | 32,482 | 234,991 | +1.9% [-5.9% to +3.1%] | 7.15× | 0.972× |

## Changes from Bessemer 1.0.0

**Standard CPython 3.14.7** had 22/22 cases with three qualified pairs. The candidate was faster in all three rounds in 9 cases and slower in all three in 1. The remaining 12 overlapped or tied.

Two lowest and two highest median throughput changes. For p99 latency, lower is better.

| Workload | CPUs | Clients | Throughput change | p99 change |
| --- | ---: | ---: | ---: | ---: |
| 20-item typed echo | 4 | 16 | -1.8% [-4.6% to -1.1%] | +6.3% [+1.3% to +14.5%] |
| Small JSON | 1 | 64 | -0.7% [-1.0% to +3.4%] | +3.9% [-4.9% to +10.0%] |
| 20-item typed echo | 1 | 16 | +4.6% [+1.1% to +4.9%] | +1.1% [-7.9% to +3.4%] |
| 256-model response | 1 | 16 | +4.9% [+0.2% to +5.1%] | -4.6% [-5.9% to +6.1%] |

**Free-threaded CPython 3.14.7t** had 22/22 cases with three qualified pairs. The candidate was faster in all three rounds in 3 cases and slower in all three in 6. The remaining 13 overlapped or tied.

Two lowest and two highest median throughput changes. For p99 latency, lower is better.

| Workload | CPUs | Clients | Throughput change | p99 change |
| --- | ---: | ---: | ---: | ---: |
| 256-model response | 1 | 16 | -2.6% [-2.7% to -1.3%] | +2.0% [+1.0% to +4.4%] |
| 20-item typed echo | 4 | 16 | -2.4% [-7.3% to -0.4%] | +4.9% [+3.7% to +21.4%] |
| 1,000-item typed echo | 4 | 16 | +3.2% [+2.6% to +3.6%] | -2.4% [-2.5% to +1.5%] |
| 1,000-item typed echo | 1 | 16 | +3.3% [+1.1% to +3.4%] | +0.8% [-22.6% to +20.5%] |

Three rotating rounds cover three of four possible starting positions. These ranges describe this run. A small difference or a single outlying round is weak evidence of a repeatable change.

## Qualification

| Phase | Qualified | Timed 200 | Warmup 200 | Other HTTP, timed / warmup | Transport errors, timed / warmup |
| --- | ---: | ---: | ---: | ---: | ---: |
| smoke-standard | 44/44 | 396,185 | 385,760 | 0 / 0 | 0 / 0 |
| smoke-ft | 44/44 | 414,885 | 402,076 | 0 / 0 | 0 / 0 |
| scored-standard | 264/264 | 49,842,734 | 12,303,921 | 0 / 0 | 0 / 0 |
| scored-ft | 264/264 | 48,714,072 | 11,895,477 | 0 / 0 | 0 / 0 |

The analyser checked every planned combination, process and CPU affinity, worker readiness, native library digests, Python build and live GIL state. Each warmup and timed run had to satisfy status, byte count and transport checks. The runner compared body hashes before and after load. Axum serialises the same small JSON object with a different key order and a separate expected digest. Client CPU at or above 85% excludes a sample. Excluding a sample removes only pairs that use it.

The SSH progress feed stopped after 240 of 264 free-threaded samples. The client completed all 264. The controller reported exit 255 when the stalled connection was closed. A separate download matched the remote SHA-256 and the runner’s results file byte for byte. All 240 streamed samples matched the completed file exactly. The complete files passed the four phase checks, export checks and an independent recomputation of all 792 round pairs. [Recovery details](recovery.json)

## What ran

Google Cloud in us-central1-a hosted a c3-standard-8 server (Intel(R) Xeon(R) Platinum 8481C CPU @ 2.70GHz, four exposed cores, SMT off) and an e2-highcpu-16 load generator (AMD EPYC 7B12, 16 CPUs) on a private network. The client used oha 1.16.0. Each scored round used 1 second of warmup and 4 seconds of timing per cell with 16 or 64 persistent connections. Smoke checks used four connections on four cores for one second each of warmup and timing.

Both Bessemer wheels report 1.0.0. The baseline came from PyPI. The candidate was built with maturin in release mode from the sources recorded in [6df9eeb](https://github.com/CodeHalwell/bessemer/commit/6df9eeb5680ab25b9a3e8a0b6ca4f381b3c952f9). The [109 build inputs](candidate-inputs.sha256) and [restoration script](restore_fixture.py) reproduce the measured archive. The harness derives from the earlier Axum study based on `678e318`. This comparison includes build and packaging differences.

Standard CPython 3.14.7 ran with the GIL enabled and 3.14.7t with it disabled. Each Python server used one worker process per assigned core and Pydantic 2.14.4. FastAPI used Starlette 1.10.0, Uvicorn 0.55.0, uvloop 0.23.0 and httptools 0.9.0. Axum ran the same locked Rust 1.92.0 binary with Tokio 1.54.1 in both passes. It used a single process with one scheduler thread per assigned core. The CPU checksum runs in Python for both Python frameworks and in Rust for Axum. The I/O cases include event-loop timer behaviour.

After teardown, independent inventory checks at 2026-12-12T15:28:20+00:00 found no remaining study instances, disks, firewall rules, subnets or networks.

[Interactive comparison (download and open locally)](index.html) · [Full throughput and p99 matrix](matrix.md) · [Comparisons](comparison.csv) · [Round pairs](pairs.csv) · [Scored observations](samples.csv) · [Smoke observations](smoke.csv) · [Build and teardown evidence](provenance.json) · [Independent audit](audit.json) · [Reproduction](reproduction.md)
