# Bessemer

![Bessemer: Rust HTTP runtime with a Python API](https://raw.githubusercontent.com/CodeHalwell/bessemer/main/docs/assets/bessemer-readme-banner.png)

**Build a typed Python API and serve it with a Rust HTTP runtime.** Write
handlers with decorators, type hints, and ordinary Python functions.
Bessemer runs the HTTP server and worker supervisor, with native routing,
input parsing, and JSON encoding on supported request paths.

On a typed path/query route with one pinned Linux worker, **Bessemer RC13
served 13.96× as many requests per second as FastAPI** on standard Python
and **13.53×** on free-threaded Python. [GCP benchmark report](https://github.com/CodeHalwell/bessemer/blob/main/benchmarks/results/2026-12-01/gcp-rc13-published/report.md)

## Quick start

Save this as `app.py`.

```python
from bessemer import App, Query

app = App(title="Inventory API", docs_url="/docs")
app.health("/healthz")


@app.get("/items/{item_id}")
async def get_item(item_id: int, quantity: int = Query(1, ge=1, le=100)):
    return {"item_id": item_id, "quantity": quantity}
```

Start the server from the same directory with `uvx`. This pins the
RC13 release candidate and uses standard CPython 3.13.
[Install uv](https://docs.astral.sh/uv/getting-started/installation/)

```sh
uvx --python 3.13 --from 'bessemer==1.0.0rc13' bessemer run app:app \
  --host 127.0.0.1 --port 8000 --workers 1
```

In another terminal:

```sh
curl -fsS 'http://127.0.0.1:8000/items/42?quantity=3'
```

```json
{"item_id":42,"quantity":3}
```

The type hints give the handler integers. The `Query` constraint limits
quantity to 1–100, and the same route declaration generates an OpenAPI
schema. Open the bundled reference at `http://127.0.0.1:8000/docs`. The
runtime serves `/healthz` directly in Rust. [Application API](https://github.com/CodeHalwell/bessemer/blob/main/docs/application-api.md)

## Performance

The published RC13 and RC12 Linux x86-64 wheels ran alongside FastAPI 0.165.0
with Uvicorn, uvloop and httptools. All three used the same GCP C3 server and a
separate load generator. Across 11 workloads on standard and free-threaded
CPython 3.14.7, all 396 scored samples qualified, serving 74,438,034 timed
HTTP 200 responses with zero HTTP or transport failures.

The tables show median successful replies per second with four pinned workers.
Each comparison is the median of three within-round throughput ratios.

### Standard CPython 3.14.7

| Workload | RC13 replies/s | FastAPI replies/s | RC13 / FastAPI | RC13 vs RC12 |
| --- | ---: | ---: | ---: | ---: |
| Small JSON | 274,120 | 43,127 | 6.36× | −2.2% |
| Typed path and query | 275,923 | 33,770 | 8.22× | +0.4% |
| 20-item typed JSON echo | 151,739 | 25,716 | 5.90× | −0.4% |
| 1,000-item typed JSON echo | 6,748 | 1,958 | 3.45× | −1.3% |
| 256-model response | 86,408 | 13,709 | 6.33× | +2.1% |

### Free-threaded CPython 3.14.7t

| Workload | RC13 replies/s | FastAPI replies/s | RC13 / FastAPI | RC13 vs RC12 |
| --- | ---: | ---: | ---: | ---: |
| Small JSON | 264,902 | 42,022 | 6.30× | −2.2% |
| Typed path and query | 266,187 | 32,437 | 8.22× | +5.2% |
| 20-item typed JSON echo | 142,713 | 23,267 | 6.13× | +0.8% |
| 1,000-item typed JSON echo | 6,083 | 1,784 | 3.41× | +0.3% |
| 256-model response | 72,467 | 9,665 | 7.47× | −0.5% |

Across both builds and worker counts, RC13 throughput was within 3% of RC12
in 43 of 44 configurations. Four-worker free-threaded path/query gained 5.2%
in throughput and its p99 latency fell 9.8%. Small JSON slowed by 2.2% on
both builds with four workers, and p99 rose 11.4% on standard Python and
4.4% on free-threaded Python.

For the four-worker CPU checksums, RC13 delivered 1.03–1.10× FastAPI
throughput. The 256 KiB download reached 1.02× on both builds.
[Full report and chart](https://github.com/CodeHalwell/bessemer/blob/main/benchmarks/results/2026-12-01/gcp-rc13-published/report.md) ·
[Throughput, latency and sample data](https://github.com/CodeHalwell/bessemer/blob/main/benchmarks/results/2026-12-01/gcp-rc13-published/matrix.md) ·
[Reproduce the benchmark](https://github.com/CodeHalwell/bessemer/blob/main/benchmarks/results/2026-12-01/gcp-rc13-published/reproduction.md)

## Coming from FastAPI

Start with familiar route decorators, `APIRouter`, `Depends`, and
Pydantic models. `bessemer.FastAPI` is an alias for `bessemer.App`, so
you can keep those names as you port routes.

```python
from bessemer import APIRouter, Depends, FastAPI

app = FastAPI(title="Inventory API", docs_url="/docs")
router = APIRouter(prefix="/inventory")


def warehouse() -> str:
    return "north"


@router.get("/items/{item_id}")
async def get_item(item_id: int, location: str = Depends(warehouse)):
    return {"item_id": item_id, "warehouse": location}


app.include_router(router)
```

Bessemer builds the route table and handler signatures at startup. Rust
matches the route and handles supported scalar and JSON work. Your handler
and dependency functions execute in Python, and Pydantic handles model
validation when the route needs its full semantics. You can mount an ASGI
app to keep existing routes available while you port others.
[FastAPI compatibility and porting guide](https://github.com/CodeHalwell/bessemer/blob/main/docs/fastapi-parity.md)

## Run it under load

- **Supervise workers with the server.** `bessemer run` starts worker
  processes, tracks readiness and heartbeats, restarts failed workers,
  and drains connections at shutdown. Linux workers can share a listener
  and balance bursts of new connections. [Worker supervision](https://github.com/CodeHalwell/bessemer/blob/main/docs/supervision.md)
- **Set limits on in-flight work.** Bound connections, request time, and
  the memory held by request and response payloads. The runtime also
  supports native API-key checks, rate limits, and protected metrics.
  [Production controls](https://github.com/CodeHalwell/bessemer/blob/main/docs/production-controls.md)
- **Keep long-lived connections in the same app.** Serve HTTP/1.1 and
  HTTP/2, stream responses or server-sent events, and handle bidirectional
  WebSockets. The AG-UI adapter supports SSE and a WebSocket transport
  with live input and cancellation. [AG-UI guide](https://github.com/CodeHalwell/bessemer/blob/main/docs/ag-ui.md)

Linux x86-64 is the qualified production platform. Published wheels cover
CPython 3.12–3.14 and 3.14t on Linux x86-64, and CPython 3.12–3.13 on
macOS arm64 and x86-64 and Windows x86-64. Bessemer is a 1.0 release
candidate with a frozen public API for 1.x. Source builds require Rust
1.92 or newer. [PyPI release files](https://pypi.org/project/bessemer/1.0.0rc13/) ·
[Production readiness](https://github.com/CodeHalwell/bessemer/blob/main/docs/production-readiness.md)

## Documentation

- [Application API and production example](https://github.com/CodeHalwell/bessemer/blob/main/docs/application-api.md)
- [Container deployment and qualification](https://github.com/CodeHalwell/bessemer/blob/main/docs/deployment.md)
- [Earlier GCP benchmark with native Axum](https://github.com/CodeHalwell/bessemer/blob/main/benchmarks/results/2026-11-24/gcp-main-678e318/report.md)
- [Workload cost and capacity analysis](https://github.com/CodeHalwell/bessemer/blob/main/docs/performance-cost.md)
- [Changelog](https://github.com/CodeHalwell/bessemer/blob/main/CHANGELOG.md) ·
  [Releases](https://github.com/CodeHalwell/bessemer/releases) ·
  [Security policy](https://github.com/CodeHalwell/bessemer/blob/main/SECURITY.md)

## Development

From the checkout, install the native package and run the project checks.

```sh
uv venv --python 3.13
source .venv/bin/activate
uv pip install '.[dev,pydantic]'
BESSEMER_REQUIRE_NATIVE=1 ./scripts/check.sh
```

The repository also includes the original M0 experiment comparing a Rust
handler with a Python handler driven through PyO3. Try its local paired
runner with `DURATION=1s CONNECTIONS=25 ./benchmarks/run_m0.sh`. This is an
exploratory smoke run. The formal performance gate remains open.
[Technical specification](https://github.com/CodeHalwell/bessemer/blob/main/docs/technical-specification.md) ·
[M0 measurement harness](https://github.com/CodeHalwell/bessemer/blob/main/benchmarks/measure_m0.py)

## Licence

Bessemer is licensed under either of [Apache License, Version 2.0](https://github.com/CodeHalwell/bessemer/blob/main/LICENSE-APACHE)
or [MIT license](https://github.com/CodeHalwell/bessemer/blob/main/LICENSE-MIT), at your option. Unless you explicitly state
otherwise, any contribution intentionally submitted for inclusion in Bessemer,
as defined in the Apache-2.0 licence, is dual licensed as above, without any
additional terms or conditions.
