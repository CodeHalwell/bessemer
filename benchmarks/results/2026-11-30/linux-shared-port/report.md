# Linux shared-port placement and four-worker CPU

Linux workers now briefly defer a subsequent accept when other
workers sharing the same listener have fewer connections. The
change counts admitted connections through their existing transport
lifetimes, including upgrades and streaming. Each worker generation
has its own counter through a rolling reload.

## Large typed echo

These are medians of three rotated rounds of a 1,000-item typed JSON
echo at 16 persistent HTTP/1.1 connections across four workers.

| CPython 3.14.7 | Candidate replies/s / p99 | Main replies/s / p99 | FastAPI replies/s / p99 |
| --- | ---: | ---: | ---: |
| Standard | 6,758 / 3.034 ms | 6,692 / 3.882 ms | 1,961 / 25.934 ms |
| Free-threaded | 5,938 / 4.008 ms | 6,125 / 3.838 ms | 1,781 / 17.880 ms |

Paired medians use ratios within each round. The medians in the
table are computed independently for each arm. For free-threaded
Python, the candidate had lower p99 in two rounds and higher p99
in one.

- Standard Python. Throughput +1.0% and p99 -15.7% versus main. Throughput was 3.44× FastAPI.
- Free-threaded Python. Throughput -3.3% and p99 -10.8% versus main. Throughput was 3.33× FastAPI.

## Other four-worker workloads

Throughput and p99 deltas below compare the candidate with main.
Ratios against FastAPI show throughput.

| Workload | Standard RPS / p99 | Standard vs FastAPI | Free-threaded RPS / p99 | Free-threaded vs FastAPI |
| --- | ---: | ---: | ---: | ---: |
| `json` | -1.3% / +3.2% | 5.52× | -0.1% / -0.1% | 5.82× |
| `items` | +1.4% / -0.4% | 7.13× | +1.2% / -1.5% | 7.52× |
| `echo` | +0.6% / -4.5% | 5.68× | -0.4% / -6.0% | 5.91× |
| `echo-c16` | -1.4% / +0.9% | 2.69× | +0.7% / -0.7% | 3.07× |
| `cpu-inline` | +2.7% / -55.0% | 1.03× | +3.5% / -49.8% | 1.04× |
| `cpu-sync` | +2.7% / -28.5% | 1.02× | +31.7% / -47.3% | 1.09× |
| `bytes` | -0.7% / -1.4% | 1.00× | -1.7% / -6.7% | 0.99× |
| `models256` | -2.6% / -2.9% | 6.01× | -0.3% / -6.2% | 7.39× |
| `models256-c16` | -1.1% / +2.5% | 3.76× | +6.8% / -4.1% | 5.36× |
| `io` | -0.8% / +1.2% | 1.18× | +0.0% / -0.2% | 1.19× |

One scored free-threaded large-bytes round fell 20.6% below main
in throughput. The scored median was 1.7% lower. Three additional
matched rounds returned +0.0% throughput and -15.0% p99 at
the paired median. [Large-bytes repeat](large-bytes-repeat.csv)

## Why the first accept policy changed

The first implementation allowed four waits per worker in a connection
burst. Its full 396-sample GCP comparison qualified on both Python
builds. It improved four-worker large-echo p99 by 28.2% on standard
Python and 30.5% on free-threaded Python. At 64 clients, however, paired
small JSON throughput fell by 16.0% and 13.6%, respectively. Path/query
throughput fell by 9.6% and 9.7%.

A separate 64-connection comparison ran the same candidate wheel with
its supervisor coordination enabled and disabled, alongside main. Each
arm used the same runtime options with two rotated rounds.

| CPython | Initial policy | Coordination disabled | Main |
| --- | ---: | ---: | ---: |
| Standard 3.14.7 | 245,165 replies/s | 263,221 replies/s | 264,943 replies/s |
| Free-threaded 3.14.7t | 244,676 replies/s | 266,233 replies/s | 269,224 replies/s |

In each ABI, the first policy assigned 39 of 64 sockets to one worker
in a slow JSON round. Other rounds received a more even split. The
bounded waits could finish while peers still had capacity to accept,
letting one worker take much of the backlog.

The revised policy starts with four waits and earns more as the
least-loaded peer gains connections, capped at 32 per worker per burst.
Larger pools get a small allowance for unequal counts. The burst budget
limits repeated delays when a peer stops accepting, and resets after
25 ms without admission. TLS, HTTP/2, static-file, and upgraded
WebSocket connections retain the same connection permit and count.

On local Linux ARM64, 14 fresh pools per configuration measured the
trade-off between placement and first responses. The 64-connection
pool's median max-minus-min worker spread fell from 22 to 2 and time to
receive the pool's first replies rose from 11.35 to 22.02 ms.
At 256 connections, the spread fell from 27 to 2 and pool completion
rose from 19.93 to 45.66 ms. The 16-connection median spread stayed at
zero. The local test also served 1,680 fresh connections per policy
with one worker paused, with zero failures.

## Worker placement and steady CPU

The supplemental census took a midpoint snapshot of each worker's
established sockets. Worker spread is the maximum minus the minimum
sockets across the four workers. Each entry contains two rounds.

| CPython | Clients | Workload | Candidate spread | Main spread | Paired replies/s | Paired p99 |
| --- | ---: | --- | ---: | ---: | ---: | ---: |
| Standard | 16 | `large-echo` | 0, 2 | 2, 6 | +6.8% | -27.3% |
| Standard | 64 | `json` | 2, 0 | 8, 3 | -4.1% | +6.6% |
| Standard | 64 | `items` | 2, 0 | 9, 5 | -2.3% | +12.0% |
| Standard | 64 | `models256` | 2, 2 | 2, 10 | -3.6% | +7.6% |
| Standard | 256 | `json` | 0, 3 | 30, 38 | +0.8% | +7.6% |
| Standard | 256 | `items` | 2, 2 | 16, 34 | +0.0% | +0.0% |
| Free-threaded | 16 | `large-echo` | 2, 0 | 5, 5 | +1.2% | -25.4% |
| Free-threaded | 64 | `json` | 2, 2 | 5, 11 | +12.2% | -22.7% |
| Free-threaded | 64 | `items` | 0, 2 | 4, 5 | +18.3% | -25.4% |
| Free-threaded | 64 | `models256` | 2, 3 | 7, 9 | +3.6% | -13.4% |
| Free-threaded | 256 | `json` | 3, 4 | 19, 18 | +0.6% | -12.5% |
| Free-threaded | 256 | `items` | 4, 0 | 13, 24 | +0.1% | -5.1% |

CPU time here sums the four Bessemer worker processes. Values are
medians of two rounds of persistent connections.

| CPython | 256-client workload | Candidate CPU per reply | Main CPU per reply |
| --- | --- | ---: | ---: |
| Standard | `json` | 11.34 µs | 11.39 µs |
| Standard | `items` | 11.78 µs | 11.74 µs |
| Free-threaded | `json` | 11.72 µs | 11.75 µs |
| Free-threaded | `items` | 12.14 µs | 12.15 µs |

The HTTP/1.1 reply path skips the request-count atomic when request
recycling is disabled. The connection coordination runs on admission
and close. The Linux system CPU cost measured below remains open.

Placement is best-effort during sustained churn. The lifecycle smoke
started its 16 keep-alive probes immediately after readiness traffic.
The counts were 1/3/5/7 on standard Python and 0/2/6/8 on free-threaded
Python. The test verified ownership and recovery during reload and
crash. The census above measures the timed pools separately.

## Four-worker CPU cost

The CPU investigation used the exact `main` revision. It compared
64 connections on one worker with 256 connections on four workers,
keeping the average at 64 per worker. Each cell below is the median
of two rounds. The figures are summed worker user and system CPU time
per successful reply from Linux process counters.

| CPython | Route | One worker user + system | Four workers user + system |
| --- | --- | ---: | ---: |
| Standard 3.14.7 | JSON | 4.25 + 4.01 µs | 4.83 + 6.51 µs |
| Standard 3.14.7 | Native health | 2.49 + 3.76 µs | 2.78 + 6.53 µs |
| Free-threaded 3.14.7t | JSON | 4.72 + 3.83 µs | 5.06 + 6.59 µs |
| Free-threaded 3.14.7t | Native health | 2.53 + 4.03 µs | 2.79 + 6.55 µs |

The extra system CPU time also appears in native health, which runs
without invoking Python. The JSON route scaled 2.84× and 2.90×.
Across the whole guest, softirq time per JSON reply rose from 1.23 to
3.53 µs on standard Python and from 1.11 to 3.49 µs on free-threaded
Python. Receive and transmit packet counts stayed near one per reply.
These are separate host counters, so the softirq figures are shown
alongside the process CPU figures.

At four workers, raising concurrency from 64 to 256 reduced voluntary
worker context switches from roughly 0.10–0.12 per reply to
0.0045–0.0097 on the JSON route. System CPU time remained near
6.3–6.6 µs per reply as voluntary switches fell by an order of magnitude.

A separate rate-limited test delivered 79,925–79,960 successful
replies/s at both worker counts. At that matched rate, JSON system CPU
rose from 3.81 to 5.28 µs per reply on standard Python and from 3.91 to
5.08 µs on free-threaded Python. Voluntary worker context switches were
about 0.01 per reply with one worker and 0.34–0.35 with four. The
c256 runs retain much of the system CPU cost at substantially fewer
switches per reply.

The separate syscall profiles recorded about one receive and one send
per successful reply at both worker counts on both builds. On JSON,
`epoll_wait` rose from 0.036 to 0.084 calls per reply on standard
Python and from 0.036 to 0.131 on free-threaded Python. These profiled
samples sit outside the scored throughput matrix.

The opt-in io_uring control verified one live ring in every worker.
At four workers and 256 connections, standard JSON throughput was
341,435 replies/s on epoll and 85,790 on io_uring. Free-threaded JSON
was 322,317 and 72,287 replies/s, respectively. Active io_uring p99
clustered near 12 ms on native health and JSON in both builds, in
the same range as the backend's 10 ms completion recheck interval.
An [upstream eventfd fix](https://github.com/torvalds/linux/commit/04fe9aeb4f3c)
addresses missed wakes after deferred signaling. The timing is consistent
with the recheck doing work after a missed wake. The experiment did not
trace notifications or verify the installed kernel's patch set.
The scored matrix uses the default epoll backend.

A matched-rate off/on/off control observed receive-flow steering
in the active phase. Worker system CPU remained within the range
of the two untreated phases for both native health and JSON.
[Receive-flow steering control](rfs-control.md)

## Validation and reproduction

Each allocation used an Intel C3 server with four exposed cores
and a separate 16-vCPU E2 load generator on a private GCP network
in Iowa. Both ran Ubuntu 24.04 x86-64. The scored rerun used main
`9a0df34` and candidate `cefc806`, built with Rust 1.92.0 and Maturin
1.16.0 on the same host. FastAPI 0.165.0 used Uvicorn 0.55.0 with
uvloop 0.23.0 and httptools 0.9.0. Pydantic was 2.14.4 in all arms.
Both passes checked live GIL state, JIT disabled, native wheel identity
and readiness of every worker. Response probes and timed response
byte counts checked the fixtures.

All 396 timed and 66 smoke samples qualified.
The scored matrix returned 68,494,146 timed HTTP 200 replies and
16,806,714 warmup HTTP 200 replies with zero HTTP or transport failures.
The installed wheels passed the full Linux check with Redis and AG-UI
required, including the active io_uring integration tests.

- Standard. 438 Rust tests passed, 1,278 Python tests passed with 16 skipped, and 82 harness tests passed. In the four-worker check, all 64 fresh connections succeeded with one worker paused. A rolling reload preserved an admitted request, and the pool recovered after SIGKILL of a worker.
- Free-threaded. 438 Rust tests passed, 1,259 Python tests passed with 35 skipped, and 82 harness tests passed. In the four-worker check, all 64 fresh connections succeeded with one worker paused. A rolling reload preserved an admitted request, and the pool recovered after SIGKILL of a worker.

The native wheel hashes matched before and after testing. Independent
cloud teardown checks found zero remaining benchmark VMs, disks,
firewall rules, subnets, or VPCs from either allocation.

- [Full 44-cell matrix](matrix.md) and [paired comparisons](comparison.csv)
- [Scored samples](samples.csv), [placement samples](placements.csv), and [CPU diagnostics](cpu-diagnostics.tsv)
- [Initial policy matrix](initial-comparison.csv) and [same-wheel controls](ablation.csv)
- [Build, run, and teardown receipts](provenance.json) and [reproduction commands](reproduction.md)
