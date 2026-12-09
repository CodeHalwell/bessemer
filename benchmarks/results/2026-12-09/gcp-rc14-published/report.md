# Bessemer RC14, RC13 and FastAPI on GCP Linux

The published RC14 and RC13 wheels and FastAPI 0.165.0 served 11 HTTP/1.1 workloads on standard CPython 3.14.7 and free-threaded CPython 3.14.7t. The scored runs qualified 396 of 396 samples, with 71,663,385 timed HTTP 200 responses, 0 other HTTP responses and 0 transport errors.

RC14’s median within-round throughput ratio was within 3% of parity with RC13 in 42 of 44 fully paired cases. The scored matrix covers 44 combinations of Python build, worker count and workload. Scored throughput and p99 comparisons use the median of three within-round ratios. Absolute rates are the median successful replies per second across rounds.

## Typed path and query

| Python | Workers | RC14 replies/s | RC13 replies/s | FastAPI replies/s | RC14 vs RC13 throughput | RC14 vs RC13 p99 | RC14 / FastAPI throughput |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Standard | 1 | 121,472 | 123,250 | 8,911 | -1.4% | +1.6% | 13.59× |
| Free-threaded | 1 | 112,083 | 115,378 | 8,574 | -2.4% | +2.3% | 13.14× |
| Standard | 4 | 254,899 | 254,137 | 33,807 | +0.1% | +0.3% | 7.54× |
| Free-threaded | 4 | 252,024 | 249,638 | 32,635 | +1.5% | -4.2% | 7.72× |

## Release changes across the paired rounds

For standard Python, **Sync CPU checksum** had the largest four-worker throughput change. RC14 differed from RC13 by -7.7% at the paired median, with individual rounds from -8.1% to +1.5%. The paired median p99 latency changed by +16.5%.

For free-threaded Python, **256-model response** had the largest four-worker throughput change. RC14 differed from RC13 by +2.2% at the paired median, with individual rounds from +1.9% to +2.5%. The paired median p99 latency changed by -2.2%.

With one free-threaded worker and 16 clients, the 256-model response’s throughput changed by +3.6% against RC13 (round range +0.8% to +4.2%).

The 1,000-item echo’s p99 latency changed by -15.1% with four standard workers and by +13.3% with one free-threaded worker. For the one-worker free-threaded 256 KiB download, p99 changed by +12.9% (round range +9.4% to +28.5%).

## Four pinned workers

Negative p99 changes mean lower tail latency. The lines in the figure span the three observed round-by-round changes.

![RC14 versus RC13 four-worker throughput and p99 with observed round ranges](rc14-vs-rc13-four-workers.png)

### Standard Python

| Workload | Clients | RC14 replies/s | RC13 replies/s | FastAPI replies/s | RC14 vs RC13 throughput | RC14 vs RC13 p99 | RC14 / FastAPI throughput |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Small JSON | 64 | 254,616 | 256,255 | 43,248 | -1.0% | +1.4% | 5.89× |
| Typed path and query | 64 | 254,899 | 254,137 | 33,807 | +0.1% | +0.3% | 7.54× |
| 20-item typed echo | 64 | 150,889 | 151,433 | 25,664 | -0.6% | +0.4% | 5.86× |
| 20-item typed echo, 16 clients | 16 | 75,105 | 74,969 | 24,760 | -1.2% | +0.8% | 3.04× |
| Inline CPU checksum | 16 | 1,777 | 1,773 | 1,720 | +0.3% | -0.1% | 1.03× |
| Sync CPU checksum | 16 | 1,551 | 1,671 | 1,458 | -7.7% | +16.5% | 1.07× |
| 1,000-item typed echo | 16 | 6,796 | 6,780 | 1,965 | +0.2% | -15.1% | 3.46× |
| 256 KiB download | 16 | 10,084 | 10,180 | 10,028 | -0.7% | +4.2% | 1.00× |
| 256-model response | 64 | 85,019 | 86,558 | 13,657 | -1.8% | +3.0% | 6.23× |
| 256-model response, 16 clients | 16 | 56,565 | 56,668 | 13,445 | 0.0% | +0.1% | 4.21× |
| Yielding I/O | 64 | 49,438 | 49,287 | 42,321 | +0.1% | -0.6% | 1.17× |

### Free-threaded Python

| Workload | Clients | RC14 replies/s | RC13 replies/s | FastAPI replies/s | RC14 vs RC13 throughput | RC14 vs RC13 p99 | RC14 / FastAPI throughput |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Small JSON | 64 | 254,491 | 253,877 | 42,323 | +0.5% | -3.1% | 6.04× |
| Typed path and query | 64 | 252,024 | 249,638 | 32,635 | +1.5% | -4.2% | 7.72× |
| 20-item typed echo | 64 | 141,465 | 142,637 | 23,389 | -0.8% | +0.7% | 6.05× |
| 20-item typed echo, 16 clients | 16 | 72,200 | 73,429 | 22,396 | -1.5% | +1.9% | 3.22× |
| Inline CPU checksum | 16 | 1,627 | 1,629 | 1,567 | -0.1% | 0.0% | 1.04× |
| Sync CPU checksum | 16 | 1,607 | 1,608 | 1,474 | 0.0% | +21.7% | 1.09× |
| 1,000-item typed echo | 16 | 5,959 | 6,078 | 1,792 | -2.1% | +0.8% | 3.32× |
| 256 KiB download | 16 | 10,031 | 10,054 | 9,999 | -0.2% | +1.3% | 1.01× |
| 256-model response | 64 | 74,004 | 72,275 | 9,664 | +2.2% | -2.2% | 7.64× |
| 256-model response, 16 clients | 16 | 54,415 | 54,149 | 9,534 | +0.3% | +0.4% | 5.70× |
| Yielding I/O | 64 | 49,258 | 49,386 | 41,939 | -0.3% | +0.3% | 1.17× |

## Free-threaded versus standard RC14

Each Python build ran in its own pass on the same hosts. These comparisons use the ratio of the two pass medians.

| Four-worker workload | Free-threaded vs standard throughput | Free-threaded vs standard p99 |
| --- | ---: | ---: |
| Small JSON | 0.0% | -0.6% |
| Typed path and query | -1.1% | +1.6% |
| 1,000-item typed echo | -12.3% | +13.7% |
| 256-model response | -13.0% | +8.5% |
| Sync CPU checksum | +3.7% | -32.6% |

## Four workers at 256 connections

Each capacity workload ran for two rounds per Python build with 256 persistent connections. Throughput and p99 changes use the median of the two within-round ratios. CPU time is the median across rounds of total worker CPU time per successful reply.

| Python | Workload | RC14 vs RC13 throughput | RC14 vs RC13 p99 | Worker CPU µs/reply, RC14 / RC13 |
| --- | --- | ---: | ---: | ---: |
| Standard | Small JSON | -0.9% | +7.3% | 11.18 / 11.07 |
| Standard | Typed path and query | 0.0% | -16.7% | 11.51 / 11.48 |
| Free-threaded | Small JSON | -0.4% | -12.6% | 11.33 / 11.27 |
| Free-threaded | Typed path and query | +0.3% | -3.6% | 11.70 / 11.74 |

The midpoint worker census accounted for all 256 connections in 16 of 16 observations. The per-worker counts and CPU measurements are in [capacity.csv](capacity.csv).

## Qualification and method

| Phase | Qualified / planned | Timed HTTP 200s | Warmup HTTP 200s | Other HTTP replies, timed / warmup | Transport errors, timed / warmup |
| --- | ---: | ---: | ---: | ---: | ---: |
| Smoke | 66 / 66 | 637,450 | 624,232 | 0 / 0 | 0 / 0 |
| Scored | 396 / 396 | 71,663,385 | 17,620,293 | 0 / 0 | 0 / 0 |
| Capacity | 16 / 16 | 22,203,917 | 5,431,662 | 0 / 0 | 0 / 0 |

The scored runs used a c3-standard-8 server with 4 exposed CPUs and one thread per core (Intel(R) Xeon(R) Platinum 8481C CPU @ 2.70GHz). A separate e2-highcpu-16 client (AMD EPYC 7B12) generated traffic in us-central1-a. Each scored round used a one-second warmup and four seconds of timed traffic, with 16 or 64 connections depending on the workload.

FastAPI ran with Uvicorn 0.55.0, uvloop 0.23.0 and httptools 0.9.0. The study used Pydantic 2.14.4 and oha 1.16.0. The harness checked worker readiness, live GIL state, response bodies and the installed native library. All four Linux wheels matched their published PyPI hashes. RC13 was remeasured alongside RC14 in this study.

The live GCP inventory identified the benchmark VMs, disks, firewall rules, subnet and network. Independent post-run queries verified their removal.

- [Complete throughput and p99 matrix, including one worker](matrix.md)
- [Paired comparisons and observed round ranges](comparison.csv), [all scored observations](samples.csv) and [direct Python-build comparisons](abi-comparison.csv)
- [Worker CPU and socket census](capacity.csv), [provenance and teardown receipts](provenance.json), [wheel inventory](published-wheel-inventory.json) and [reproduction guide](reproduction.md)
