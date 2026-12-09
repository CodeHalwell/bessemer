# Published Bessemer RC14, FastAPI and native Axum on GCP

Bessemer 1.0.0rc14, FastAPI 0.165.0 and native Rust Axum 0.8.9 served the same 11 HTTP/1.1 workloads. 396 of 396 scored observations qualified. The timed runs recorded 65,838,025 HTTP 200 replies, 0 other HTTP replies and 0 transport errors, counting every recorded round.

On typed path/query with one server CPU, Bessemer delivered 13.45× FastAPI throughput and 0.819× (observed 0.813×–0.839×) Axum throughput on standard Python. The free-threaded pass measured 13.36× FastAPI and 0.785× (observed 0.780×–0.801×) Axum throughput.

With four server CPUs, the 20-item typed JSON echo delivered 1.572× (observed 1.488×–1.615×) Axum throughput on standard Python and 1.455× (observed 1.396×–1.649×) on free-threaded Python. The inline integer checksum, which runs in Python for Bessemer and in compiled Rust for Axum, delivered 0.0998× (observed 0.0997×–0.1001×) and 0.0912× (observed 0.0909×–0.0913×), respectively.

## Typed path and query

Ratios are medians of within-round comparisons. Throughput counts HTTP 200 replies per second. The p99 ratio divides Bessemer latency by Axum latency. The brackets in the last column show the lowest and highest observed within-round throughput ratios.

| Python pass | Server CPUs | RC14 replies/s | FastAPI replies/s | Axum replies/s | RC14 / FastAPI throughput | RC14 / Axum p99 | RC14 / Axum throughput [range] |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 3.14.7 | 1 | 117,958 | 8,825 | 144,114 | 13.45× | 1.16× | 0.82× [0.81×–0.84×] |
| 3.14.7t | 1 | 112,618 | 8,427 | 143,187 | 13.36× | 1.11× | 0.79× [0.78×–0.80×] |
| 3.14.7 | 4 | 223,928 | 33,345 | 233,359 | 6.74× | 1.09× | 0.96× [0.96×–0.97×] |
| 3.14.7t | 4 | 213,456 | 32,054 | 225,127 | 6.66× | 1.09× | 0.95× [0.95×–0.98×] |

![Bessemer RC14 versus native Axum throughput and p99 ratios on one and four CPUs in the standard and free-threaded Python passes](rc14-vs-axum.png)

## Four server CPUs

The absolute rates are medians across each framework’s qualified observations. A ratio based on fewer than three paired rounds shows its pair count. Lower p99 ratios mean lower tail latency.

### Standard CPython 3.14.7

| Workload | Clients | RC14 replies/s | FastAPI replies/s | Axum replies/s | RC14 / FastAPI throughput | RC14 / Axum throughput | RC14 / Axum p99 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Small JSON | 64 | 225,503 | 42,448 | 229,315 | 5.31× | 0.98× | 1.02× |
| Typed path and query | 64 | 223,928 | 33,345 | 233,359 | 6.74× | 0.96× | 1.09× |
| 20-item typed echo | 64 | 144,329 | 25,386 | 91,818 | 5.68× | 1.57× | 0.64× |
| 20-item typed echo (16 clients) | 16 | 62,963 | 24,327 | 59,638 | 2.57× | 1.06× | 0.91× |
| Inline CPU checksum | 16 | 1,773 | 1,714 | 17,789 | 1.04× | 0.10× | 6.87× |
| Sync CPU checksum | 16 | 1,527 | 1,470 | 15,333 | 1.04× | 0.10× | 8.04× |
| 1,000-item typed echo | 16 | 6,721 | 1,946 | 4,735 | 3.45× | 1.42× | 0.67× |
| 256 KiB download | 16 | 10,034 | 9,994 | 10,045 | 1.00× | 1.01× | 0.93× |
| 256-model response | 64 | 82,353 | 13,511 | 60,756 | 6.09× | 1.36× | 0.64× |
| 256-model response (16 clients) | 16 | 47,295 | 13,257 | 44,754 | 3.57× | 1.06× | 1.01× |
| Yielding I/O | 64 | 47,819 | 40,568 | 22,476 | 1.18× | 2.13× | 0.44× |

### Free-threaded CPython 3.14.7t

| Workload | Clients | RC14 replies/s | FastAPI replies/s | Axum replies/s | RC14 / FastAPI throughput | RC14 / Axum throughput | RC14 / Axum p99 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Small JSON | 64 | 221,887 | 41,424 | 228,529 | 5.33× | 0.99× | 1.00× |
| Typed path and query | 64 | 213,456 | 32,054 | 225,127 | 6.66× | 0.95× | 1.09× |
| 20-item typed echo | 64 | 133,771 | 22,898 | 93,845 | 5.84× | 1.45× | 0.62× |
| 20-item typed echo (16 clients) | 16 | 59,959 | 21,001 | 58,346 | 2.87× | 1.03× | 1.01× |
| Inline CPU checksum | 16 | 1,624 | 1,558 | 17,791 | 1.04× | 0.09× | 7.50× |
| Sync CPU checksum | 16 | 1,605 | 1,464 | 15,292 | 1.10× | 0.10× | 4.40× |
| 1,000-item typed echo | 16 | 5,898 | 1,768 | 4,714 | 3.33× | 1.25× | 0.65× |
| 256 KiB download | 16 | 10,056 | 10,055 | 10,059 | 1.00× | 1.00× | 0.97× |
| 256-model response | 64 | 71,289 | 9,599 | 60,622 | 7.43× | 1.14× | 0.77× |
| 256-model response (16 clients) | 16 | 45,433 | 9,454 | 43,058 | 4.80× | 1.06× | 0.96× |
| Yielding I/O | 64 | 47,579 | 39,972 | 22,550 | 1.19× | 2.11× | 0.44× |

The 20-item typed echo returns 1,133 bytes. The 1,000-item echo sends 69,403 request bytes and returns 60,403 bytes, and all three 256-model responses contain 14,885 bytes. The binary fixture sends 262,144 bytes per reply. The inline CPU case executes on the request thread, while the sync case uses the framework’s blocking-worker path. The yielding I/O route requests a one-millisecond sleep. Python’s event-loop timer and Tokio’s timer contribute to that comparison.

## Qualification and environment

| Phase | Qualified / planned | Timed HTTP 200s | Warmup HTTP 200s | Other HTTP replies (timed / warmup) | Transport errors (timed / warmup) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Smoke | 66 / 66 | 543,680 | 532,526 | 0 / 0 | 0 / 0 |
| Scored | 396 / 396 | 65,838,025 | 16,208,549 | 0 / 0 | 0 / 0 |

The dedicated server exposed 4 CPUs (Intel(R) Xeon(R) Platinum 8481C CPU @ 2.70GHz). The separate load generator exposed 16 (AMD EPYC 7B12) and ran oha 1.16.0. Each smoke pass used one round, four server CPUs and four connections, with one second each of warmup and timed traffic. Each scored case rotated the three arms across three rounds, with one second of warmup and four seconds of timed traffic. Scored requests used 16 or 64 persistent connections depending on workload.

Bessemer used the published x86-64 Linux wheel for each CPython 3.14.7 build. FastAPI ran with Uvicorn 0.55.0, uvloop 0.23.0 and httptools 0.9.0. Both Python arms used Pydantic 2.14.4 with the GIL enabled on standard Python and disabled on the free-threaded build. Axum used one release-mode, Cargo-locked Rust binary across both passes, built with rustc 1.92.0 (ded5c06cf 2025-12-08) and Tokio 1.54.1.

The Python servers ran one worker process per assigned CPU. Axum used one process with one Tokio worker thread per assigned CPU. The analyzer checked affinity, readiness, live identities, Python GIL state, and the Axum executable and worker-thread set. Before and after each sample, the harness checked the response body. Axum’s small JSON response has the same keys and values in a different key order, with a separately verified digest. Timed and warmup response byte counts must match the successful reply count times the expected body size.

A sample qualifies only with usable counters and timing, the expected body and runtime observations, and load-generator CPU utilization below 85%. Each comparison pairs the same round number in its two arms. An excluded third-arm observation leaves the comparison between the other two eligible arms usable. Source and build digests, environment details and all-round totals are in [provenance.json](provenance.json).

The GCP allocation used a c3-standard-8 server and e2-highcpu-16 client in us-central1-a. Independent verification at 2026-12-09T12:03:33+00:00 found zero remaining study VMs, disks, firewall rules, subnets or networks.

[Full throughput and p99 matrix](matrix.md) · [Aggregate comparisons and observed ranges](comparison.csv) · [Per-round pairs](pairs.csv) · [Scored observations](samples.csv) · [Smoke observations](smoke.csv) · [Reproduction guide](reproduction.md)
