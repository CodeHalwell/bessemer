# Published Bessemer RC13 on GCP Linux

Bessemer 1.0.0rc13, Bessemer 1.0.0rc12 and FastAPI 0.165.0 served the same 11 HTTP/1.1 workloads on standard and free-threaded CPython 3.14.7. The server was a four-core C3 VM and the load generator a separate 16-vCPU E2 VM in Iowa. All three frameworks shared this pair for the scored comparison.

396 of 396 scored samples qualified. The timed runs served 74,438,034 successful responses, with 0 non-200 responses and 0 transport failures. Warmups served 18,262,901 successful responses, with 0 non-200 responses and 0 transport failures.

RC13 throughput was within 3% of RC12 in 43 of 44 workload, worker-count and Python-build combinations. The exception was free-threaded typed path/query with four workers. Its paired median throughput rose 5.2% and p99 fell 9.8%. The three throughput changes ranged from −1.5% to +5.3%.

Four-worker small JSON lost 2.2% in paired median throughput on both builds. Its p99 rose 11.4% on standard and 4.4% on free-threaded Python. For the 1,000-item echo, paired p99 fell 6.3% on standard Python and rose 5.3% on free-threaded Python. On standard Python, 256-model throughput improved in each of the three rounds, by 1.9% to 2.4%.

Against FastAPI, RC13 delivered 8.22× the four-worker typed path/query throughput on both Python builds. The 256-model response reached 6.33× on standard Python and 7.47× on free-threaded Python. CPU-checksum throughput was 1.03–1.10× FastAPI and the 256 KiB download was 1.02× on both builds.

Comparing the two RC13 Python builds directly, free-threaded four-worker throughput reached 90.1% of standard Python for the 1,000-item echo and 83.9% for 256 models. The synchronous CPU checksum was 3.1% faster on the free-threaded build.

![Four-worker throughput and p99 changes for RC13 versus RC12, with the observed range across three rounds](rc13-vs-rc12-four-workers.png)

## Four pinned workers

Throughput is successful replies per second. Each release change and FastAPI multiple is the median of three within-round comparisons. A negative p99 change means lower tail latency. The two Python builds ran sequentially.

### Standard Python

| Workload | Clients | RC13 req/s | RC12 req/s | FastAPI req/s | RC13 vs RC12 throughput | RC13 vs RC12 p99 | RC13 / FastAPI throughput |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Small JSON | 64 | 274,120 | 280,295 | 43,127 | -2.2% | +11.4% | 6.36× |
| Typed path and query | 64 | 275,923 | 273,138 | 33,770 | +0.4% | -3.5% | 8.22× |
| 20-item echo | 64 | 151,739 | 152,620 | 25,716 | -0.4% | -1.6% | 5.90× |
| 20-item echo, 16 clients | 16 | 90,180 | 91,257 | 25,013 | -1.2% | -0.5% | 3.59× |
| Inline CPU checksum | 16 | 1,777 | 1,774 | 1,721 | +0.1% | -0.2% | 1.03× |
| Sync CPU checksum | 16 | 1,559 | 1,586 | 1,472 | -1.7% | +5.9% | 1.07× |
| 1,000-item echo | 16 | 6,748 | 6,838 | 1,958 | -1.3% | -6.3% | 3.45× |
| 256 KiB download | 16 | 10,234 | 10,131 | 10,058 | +0.6% | -2.0% | 1.02× |
| 256-model response | 64 | 86,408 | 84,641 | 13,709 | +2.1% | +0.9% | 6.33× |
| 256-model response, 16 clients | 16 | 64,932 | 64,240 | 13,461 | +1.2% | -1.9% | 4.84× |
| Yielding I/O | 64 | 50,914 | 50,957 | 42,694 | +0.0% | -0.1% | 1.19× |

### Free-threaded Python

| Workload | Clients | RC13 req/s | RC12 req/s | FastAPI req/s | RC13 vs RC12 throughput | RC13 vs RC12 p99 | RC13 / FastAPI throughput |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Small JSON | 64 | 264,902 | 264,788 | 42,022 | -2.2% | +4.4% | 6.30× |
| Typed path and query | 64 | 266,187 | 255,957 | 32,437 | +5.2% | -9.8% | 8.22× |
| 20-item echo | 64 | 142,713 | 141,437 | 23,267 | +0.8% | -6.6% | 6.13× |
| 20-item echo, 16 clients | 16 | 87,632 | 87,887 | 22,434 | -0.3% | -0.6% | 3.90× |
| Inline CPU checksum | 16 | 1,626 | 1,625 | 1,566 | +0.0% | -0.2% | 1.04× |
| Sync CPU checksum | 16 | 1,607 | 1,610 | 1,465 | -0.2% | +0.3% | 1.10× |
| 1,000-item echo | 16 | 6,083 | 6,076 | 1,784 | +0.3% | +5.3% | 3.41× |
| 256 KiB download | 16 | 10,141 | 10,198 | 9,993 | -1.0% | -11.7% | 1.02× |
| 256-model response | 64 | 72,467 | 72,711 | 9,665 | -0.5% | +2.0% | 7.47× |
| 256-model response, 16 clients | 16 | 58,754 | 58,504 | 9,514 | +0.4% | +0.6% | 6.18× |
| Yielding I/O | 64 | 50,291 | 50,180 | 41,816 | +0.2% | -1.4% | 1.20× |

## Four workers at 256 connections

An IAP DNS outage interrupted the first capacity attempt before it recorded a sample. The project CPU quota blocked the next allocation. Once quota became available, a fresh pair with matching machine types in the same zone completed two rounds on both Bessemer releases at 256 persistent connections. All 16 samples qualified, serving 21,458,838 timed HTTP 200s with zero HTTP or transport failures. RC13 throughput was within 1% of RC12 in all four comparisons. The largest tail-latency change was on free-threaded path/query, where p99 fell 14.2%. CPU is median worker CPU time per successful response. Socket spread is the busiest worker’s established connection count minus the least busy worker’s count at the midpoint of each round.

| Python | Workload | RC13 vs RC12 throughput | RC13 vs RC12 p99 | CPU µs/reply RC13 / RC12 | Socket spread by round RC13 / RC12 |
| --- | --- | ---: | ---: | ---: | ---: |
| Standard | Small JSON | -0.8% | +1.7% | 11.36 / 11.29 | 0, 2 / 3, 2 |
| Standard | Typed path and query | -0.9% | +6.7% | 11.73 / 11.65 | 0, 2 / 4, 4 |
| Free-threaded | Small JSON | -0.5% | +2.3% | 11.80 / 11.79 | 4, 0 / 0, 5 |
| Free-threaded | Typed path and query | +0.1% | -14.2% | 12.21 / 12.18 | 5, 3 / 0, 4 |

## Method and evidence

The scored matrix used one and four pinned workers, one second of warmup and four seconds of timed traffic per sample. The load generator used 16 or 64 clients depending on the workload. Probes checked bodies, installed package and native-library identities, worker readiness and live GIL state. FastAPI used Uvicorn 0.55.0, uvloop 0.23.0 and httptools 0.9.0. Both Bessemer wheels and FastAPI used Pydantic 2.14.4.

Linux reported Intel(R) Xeon(R) Platinum 8481C CPU @ 2.70GHz on the server and AMD EPYC 7B12 on the load generator. The previous RC12 study used the same GCP machine types but received an Intel E2 load generator. All release comparisons here use RC12 measured alongside RC13 in this run.

Independent GCP queries found zero benchmark VMs, disks, firewall rules, subnets or VPCs after each of the two measured allocations and the intervening failed provisioning attempt.

- [Complete throughput and latency matrix, including one worker](matrix.md)
- [Per-case comparisons](comparison.csv), [all scored observations](samples.csv) and [free-threaded versus standard Python](abi-comparison.csv)
- [Worker CPU and connection census](capacity.csv), [wheel and teardown receipts](provenance.json), [failed allocation cleanup](capacity-attempt-cleanup.json) and [reproduction instructions](reproduction.md)
