# Bessemer

![Bessemer: Rust HTTP runtime with a Python API](https://raw.githubusercontent.com/CodeHalwell/bessemer/main/docs/assets/bessemer-readme-banner.png)

**Build a typed Python API and serve it with a Rust HTTP runtime.** Write
handlers with decorators, type hints, and ordinary Python functions.
Bessemer runs the HTTP server and worker supervisor, with native routing,
input parsing, and JSON encoding on supported request paths.

With one Linux worker, the Bessemer development build served **13.83× as
many requests per second as FastAPI** on standard Python and **13.59×** on
free-threaded Python for a typed path and query route.
[Full GCP benchmark report](https://github.com/CodeHalwell/bessemer/blob/7850e70bf78354cea3bbee5f0a5de39c535d099a/benchmarks/results/2026-12-12/gcp-parity/report.md)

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

Start the server from the same directory with `uvx`. This pins
Bessemer 1.1.0 and uses standard CPython 3.13.
[Install uv](https://docs.astral.sh/uv/getting-started/installation/)

```sh
uvx --python 3.13 --from 'bessemer==1.1.0' bessemer run app:app \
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

On 12 December 2026 we compared the Bessemer development build with the
published **Bessemer 1.0.0** wheels, FastAPI 0.165.0 on Uvicorn and native
Rust Axum 0.8.9. The server and load generator ran on separate Google Cloud
VMs. Each Python server used one process per assigned CPU. Axum used one
process with one Tokio worker thread per assigned CPU.

The tables show median **HTTP 200 replies per second**. Each comparison
uses the median of three within-round ratios, which can differ from dividing
the displayed rates. The last column compares this build with PyPI 1.0.0.

### Standard CPython 3.14.7

| Workload | CPUs | Bessemer | FastAPI | Axum | vs FastAPI | vs Axum | vs 1.0.0 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Typed path and query | 1 | 121,745 | 8,805 | 148,612 | 13.83× | 0.819× | +2.6% |
| Typed path and query | 4 | 227,106 | 33,596 | 228,143 | 6.76× | 0.998× | +1.2% |
| Small JSON | 4 | 233,863 | 42,959 | 233,082 | 5.46× | 1.005× | +0.5% |
| 20-item JSON echo | 4 | 149,607 | 25,660 | 88,796 | 5.82× | 1.654× | +0.5% |
| 1,000-item JSON echo | 4 | 6,822 | 1,960 | 4,708 | 3.47× | 1.449× | +1.0% |
| 256-model response | 4 | 86,832 | 13,646 | 61,131 | 6.37× | 1.414× | +2.8% |
| Inline CPU checksum | 4 | 1,779 | 1,720 | 17,831 | 1.03× | 0.100× | +0.1% |

### Free-threaded CPython 3.14.7t

| Workload | CPUs | Bessemer | FastAPI | Axum | vs FastAPI | vs Axum | vs 1.0.0 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Typed path and query | 1 | 115,814 | 8,522 | 148,762 | 13.59× | 0.795× | −1.2% |
| Typed path and query | 4 | 232,174 | 32,482 | 234,991 | 7.15× | 0.972× | +1.9% |
| Small JSON | 4 | 229,347 | 41,928 | 237,842 | 5.47× | 0.982× | −0.0% |
| 20-item JSON echo | 4 | 140,403 | 23,224 | 90,373 | 6.03× | 1.554× | +0.8% |
| 1,000-item JSON echo | 4 | 6,024 | 1,787 | 4,748 | 3.38× | 1.269× | +3.2% |
| 256-model response | 4 | 72,767 | 9,650 | 61,337 | 7.54× | 1.181× | −0.8% |
| Inline CPU checksum | 4 | 1,623 | 1,559 | 17,835 | 1.04× | 0.091× | −0.3% |

With four workers, Bessemer reached **99.8% of Axum throughput** on the
typed route with standard Python and **97.2%** with free-threaded Python.
On the CPU checksum, the Python handlers reached about a tenth of the
throughput of the compiled Rust handler.

Across 11 workloads, all 528 scored observations qualified. They recorded
98,556,806 successful responses with no HTTP or transport errors. Compared
with Bessemer 1.0.0, median throughput changes ranged from −2.6% to +4.9%.
The largest drop was the 256-model response with one free-threaded worker
and 16 connections.

[Full report](https://github.com/CodeHalwell/bessemer/blob/7850e70bf78354cea3bbee5f0a5de39c535d099a/benchmarks/results/2026-12-12/gcp-parity/report.md) ·
[Throughput and p99 latency](https://github.com/CodeHalwell/bessemer/blob/7850e70bf78354cea3bbee5f0a5de39c535d099a/benchmarks/results/2026-12-12/gcp-parity/matrix.md) ·
[Per-sample data](https://github.com/CodeHalwell/bessemer/blob/7850e70bf78354cea3bbee5f0a5de39c535d099a/benchmarks/results/2026-12-12/gcp-parity/samples.csv) ·
[Reproduce the benchmark](https://github.com/CodeHalwell/bessemer/blob/7850e70bf78354cea3bbee5f0a5de39c535d099a/benchmarks/results/2026-12-12/gcp-parity/reproduction.md)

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
app to keep existing routes available while you port others. With
`bessemer[asgi]` installed, you can also serve Bessemer through an
[external asyncio ASGI server](https://github.com/CodeHalwell/bessemer/blob/main/docs/application-api.md#external-asgi-hosting).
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
macOS arm64 and x86-64 and Windows x86-64. Bessemer 1.0 freezes the public
API for 1.x, and later 1.x releases only add to it. Source builds require Rust
1.92 or newer. [PyPI release files](https://pypi.org/project/bessemer/1.1.0/) ·
[Production readiness](https://github.com/CodeHalwell/bessemer/blob/main/docs/production-readiness.md)

## Documentation

- [Application API and production example](https://github.com/CodeHalwell/bessemer/blob/main/docs/application-api.md)
- [Container deployment and qualification](https://github.com/CodeHalwell/bessemer/blob/main/docs/deployment.md)
- [Published RC14 against RC13 and FastAPI](https://github.com/CodeHalwell/bessemer/blob/main/benchmarks/results/2026-12-09/gcp-rc14-published/report.md)
- [RC14 against native Axum and FastAPI on GCP](https://github.com/CodeHalwell/bessemer/blob/main/benchmarks/results/2026-12-09/gcp-rc14-axum/report.md)
- [Previous RC13 benchmark report](https://github.com/CodeHalwell/bessemer/blob/main/benchmarks/results/2026-12-01/gcp-rc13-published/report.md)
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
uv pip install '.[dev,pydantic,asgi]'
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
