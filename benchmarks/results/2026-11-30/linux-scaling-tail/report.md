# Linux worker scaling and large typed echo

The candidate fixes an encoder allocation cliff for responses just below
64 KiB. On four workers, the 1,000-item echo was 3.16× FastAPI's throughput
on standard CPython and 3.30× on free-threaded CPython at the paired
median. Its p99 against RC11 was effectively flat on standard Python and
improved in all three free-threaded rounds.

| CPython 3.14.7 build | Candidate replies/s | Candidate p99 | RC11 replies/s | RC11 p99 | FastAPI replies/s | FastAPI p99 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Standard | 6,160 | 4.345 ms | 6,378 | 4.330 ms | 1,955 | 26.104 ms |
| Free-threaded | 5,904 | 4.072 ms | 5,618 | 5.281 ms | 1,783 | 13.811 ms |

The table shows the per-framework medians of three rounds at 16 clients.
The median within-round p99 change versus RC11 was +0.3% on standard
Python (−15.5% to +15.3%) and −5.3% on free-threaded Python (−23.2% to
−2.8%). The corresponding throughput changes were +1.2% and +1.1%
with mixed results across individual rounds.

At 64 clients on four workers, the candidate's 256-model response
delivered 6.26× FastAPI's throughput on standard Python and 7.49× on
free-threaded Python. Standard Python gained 2.4% throughput and its
p99 fell 6.4% versus RC11 in the paired median. On free-threaded Python
the same workload lost 1.5% throughput and p99 rose 2.7%. Small JSON
throughput stayed within 1.1% of RC11 on both builds. Standard Python
path/query throughput was 3.8% below RC11 at the paired median. The
synchronous CPU route had wider round-to-round variation. Inline
Python CPU throughput and the 256 KiB download were close to FastAPI
with four workers.

## Worker distribution and load

The timed comparison waited for all configured workers to answer runtime
probes before warmup. The same host pair also ran separate diagnostics
with RC11. Per-process TCP socket and CPU counters were sampled outside
the scored comparison to inspect the distribution of work.

At 64 clients, the standard CPython JSON control rose from 130,170 replies/s
on one worker to 238,620 on four. Free-threaded CPython rose from 117,750
to 234,974. The four-worker socket counts were 18/15/14/17 and 12/19/16/17.
Raising the load to 128 clients brought four-worker JSON to 315,892 and
315,789 replies/s respectively, the median of two observations. Guest CPU
use rose from 73–74% to 83–85%. At 256 clients, 64 per worker on average,
standard Python reached 351,989 replies/s (2.70× the one-worker control)
and free-threaded Python reached 346,182 (2.94×), at 87–88% guest CPU use.
Path/query scaled 2.92× and 2.99× at the same offered load. The JSON p99
rose from 0.52 to 2.55 ms on standard Python and from 0.51 to 1.95 ms on
free-threaded Python between the 64- and 256-client four-worker runs.

The 64-client result reflects client concurrency and server capacity.
At 256 clients, worker process CPU time was still higher per JSON
reply on four workers than on one. It was 11.06 vs 7.64 μs on standard Python
and 11.37 vs 8.44 μs on free-threaded Python. The remaining source of
that overhead remains open. The higher-client controls used two observations per build. Their
one-worker reference is the one-round 64-client RC11 census.

An additional three-round free-threaded test compared one shared listener,
four reuseport listeners, individually pinned workers, and both changes.
Median JSON throughput across the four arms was 233,388–235,904 replies/s.
Large echo varied with the assignment of its 16 keep-alive connections.
For example, the shared-listener census saw 3/3/9/1 sockets, with the
one-socket worker using 210 CPU ticks while the other workers used
397–399 ticks. That sample had 6.414 ms p99. Three observed stock-GC runs
had zero timed collection callbacks and 4.018–5.160 ms p99.

A separate control used four pinned load generator processes with four
connections each. In one mode they targeted the stock shared port. In
another, they targeted four independently supervised, pinned one-worker
ports. This assigned four persistent connections to each worker.
Each round uses the pooled successful response durations from the four
clients for p99. The table shows medians of those round p99s.

| Python | Shared port p99 | Shared port with CPU affinity p99 | Four balanced ports p99 |
| --- | ---: | ---: | ---: |
| 3.14.7 | 5.221 ms | 4.447 ms | 3.044 ms |
| 3.14.7t | 4.424 ms | 4.887 ms | 3.338 ms |

Balanced ownership improved p99 in all six rounds against the shared
port with affinity. One stock free-threaded round happened to balance
4/4/4/4 and reached 3.318 ms p99, close to its paired balanced-port result
of 3.338 ms. The dedicated-port control also changed the endpoint
topology and the number of supervisors. Together the observations
support connection skew as a contributor to the 16-client tail.
Reuseport still produced unequal ownership. A shared-port policy that
provides the same balance while preserving reload and failure semantics
remains open.

The 1,000-item echo sends 69,403 request bytes and returns 60,403 bytes.
RC11 allocated 67,969 bytes for the encoder's next scratch buffer and
discarded it immediately because the retention limit is 65,536 bytes.
The candidate caps replacement capacity at the retention limit for
responses that fit and skips the replacement allocation for larger
responses. The regression test checks exact response bytes and both
retention paths.

## Benchmark evidence

The same dedicated Ubuntu 24.04 x86_64 GCP pair hosted both runtime modes
in Iowa. The C3 server exposes four CPUs with one hardware thread per core.
The E2 load generator has 16 vCPUs. Each framework used one worker process
per pinned server CPU. oha used persistent HTTP/1.1 connections over the
private network. Each scored cell used three rotated rounds, one second of
warmup per sample, and four seconds of timed load with request drain.

The candidate is commit `b2513c3edaa3a074806c7dba95b21930e5f73a4a` built
on the benchmark host with Rust 1.92.0 and Maturin 1.16.0. RC11 used
published manylinux wheels.
The distinct packaging environments and one host pair limit the precision
of small differences. FastAPI 0.165.0 used Uvicorn 0.55.0, uvloop 0.23.0,
and httptools 0.9.0. All arms used Pydantic 2.14.4 and pydantic-core
2.50.5. The runner verified Python 3.14.7 on both builds with the JIT off,
the GIL disabled on the free-threaded build, and expected native hashes.
Response bodies were checked before and after load and again by aggregate
timed byte count. [RC11 release files](https://pypi.org/project/bessemer/1.0.0rc11/#files)

All 132 smoke samples and 396 timed samples qualified. The scored runs
returned 67,823,339 timed HTTP 200 replies and 16,699,576 warmup replies,
with zero HTTP or transport failures. The diagnostics and balanced-port
results used separate sessions from the scored matrix.

Both installed candidate wheels passed
`BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh` with Redis and AG-UI
required. Each passed 433 Rust tests and 82 benchmark tests. The
standard build passed 1,277 Python tests with 16 skips. The free-threaded
build passed 1,258 with 35 skips. Each run included the active io_uring
integration check. The initial standard check hit the test shell's
1,024-file-descriptor limit during the 1,000-connection test. Both final checks ran that test with the soft limit set to 65,535.

The teardown receipt verified zero remaining VMs, boot disks, firewall
rules, subnets, or VPCs for the allocation.

- [Full workload matrix](matrix.md) and [paired CSV](comparison.csv)
- [Scored samples](samples.csv), [worker diagnostics](diagnostics.csv), and
  [balanced echo controls](balanced-echo.csv)
- [Build and run provenance](provenance.json) and [reproduction commands](reproduction.md)
