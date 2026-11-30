# Published Bessemer RC12 on GCP Linux

The exact published RC12 and RC11 manylinux wheels ran against FastAPI
0.165.0 on standard and free-threaded CPython 3.14.7. One Ubuntu 24.04
x86-64 C3 server had four exposed cores. A separate 16-vCPU E2 VM
generated load on the same private GCP network in Iowa.

All 396 scored samples and 66 smoke samples qualified. The scored
runs served 75,010,997 timed HTTP 200 replies and 18,385,026 warmup
replies with zero HTTP or transport failures. The test checked the
package, native extension, GIL and JIT state in the running server.

## Four pinned workers

Throughput and p99 changes compare RC12 with RC11. The FastAPI columns
compare throughput. All ratios are medians of three within-round pairs.

| Workload | Standard throughput / p99 | Standard vs FastAPI | Free-threaded throughput / p99 | Free-threaded vs FastAPI |
| --- | ---: | ---: | ---: | ---: |
| Small JSON | +0.5% / -3.7% | 7.28× | -0.1% / +2.2% | 7.31× |
| Path and query | +0.5% / -1.4% | 9.08× | -0.4% / +4.8% | 9.20× |
| 20-item typed echo | 0.0% / +5.6% | 5.76× | +0.3% / -6.4% | 5.93× |
| 20-item typed echo, 16 clients | +3.8% / -1.8% | 3.73× | -1.5% / +1.8% | 4.14× |
| Inline CPU checksum | +2.1% / -42.2% | 1.04× | +2.7% / -59.5% | 1.05× |
| Synchronous CPU checksum | +27.9% / -50.5% | 1.07× | +3.0% / -25.9% | 1.12× |
| 1,000-item typed echo | +2.4% / -18.1% | 3.75× | +0.2% / -15.2% | 3.40× |
| 256 KiB download | -0.7% / -22.7% | 1.00× | -0.5% / +1.5% | 1.00× |
| 256-model response | +0.3% / -6.2% | 6.06× | -1.0% / -18.3% | 7.45× |
| 256-model response, 16 clients | +3.3% / -4.1% | 4.69× | +3.2% / -5.5% | 6.18× |
| Yielding I/O | -0.2% / +1.4% | 1.20× | +0.0% / -0.5% | 1.23× |

On one worker, RC12 served small JSON and path/query at 10.48–13.15×
FastAPI's throughput across both Python builds. At four workers, the
CPU-checksum routes ran at 1.04–1.12× FastAPI. The 256 KiB download ran
at similar rates across the three frameworks.

Comparing RC12 across Python builds at four workers, free-threaded
throughput was 93.3% of standard for 20-item echo, 89.1% for 1,000-item
echo, and 86.7% for 256 models. The synchronous CPU route handled 5.0%
more replies per second on free-threaded Python.

## 256-client capacity and connection placement

Two separate rounds on each Python build ran the two Bessemer releases
with four workers and 256 connections for small JSON and path/query.
The table lists paired throughput and p99 changes versus RC11, median
worker CPU per reply, and the spread in established socket counts across
workers at the measurement midpoint. Spread is max minus min.

| Python | Workload | Throughput / p99 | CPU per reply RC12 / RC11 | Socket spread RC12 / RC11 |
| --- | --- | ---: | ---: | ---: |
| Standard | Small JSON | +1.7% / -11.1% | 11.47 / 11.62 µs | 3, 4 / 13, 27 |
| Standard | Path and query | +0.8% / -10.5% | 11.85 / 11.95 µs | 2, 5 / 42, 30 |
| Free-threaded | Small JSON | -0.9% / -4.3% | 12.03 / 11.93 µs | 4, 2 / 35, 15 |
| Free-threaded | Path and query | +0.5% / -2.2% | 12.38 / 12.44 µs | 0, 2 / 9, 29 |

## Method and results

FastAPI used Uvicorn with uvloop and httptools. Each timed sample ran
for four seconds after a one-second warmup. The matrix used one worker
per pinned core and either 16 or 64 persistent clients, depending on the
workload. The direct Python-build comparisons use medians from sequential
passes on the same hosts. They measure these synthetic HTTP/1.1 workloads.

The independent teardown found zero instances, disks, firewall rules,
subnets or VPCs remaining from the allocation.

- [Full matrix and worker scaling](matrix.md)
- [Per-case comparisons](comparison.csv), [per-round samples](samples.csv), and [ABI comparisons](abi-comparison.csv)
- [Worker placement and CPU census](capacity.csv)
- [Build and teardown receipts](provenance.json) and [reproduction instructions](reproduction.md)
