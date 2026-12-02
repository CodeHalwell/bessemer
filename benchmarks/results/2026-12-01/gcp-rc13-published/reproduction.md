# Reproduce the published RC13 comparison

Use two Ubuntu 24.04 x86-64 hosts on the same private network. The study used
a GCP `c3-standard-8` server with one thread per core and four guest CPUs
visible, and a separate `e2-highcpu-16` client. Smoke and scored phases
shared the first pair. After that allocation expired during an IAP DNS
outage, an allocation attempt hit the project CPU quota. When quota became available, both capacity phases ran on a new pair of the same machine types.
The launcher installs exact PyPI wheels for RC13 and RC12 into separate environments and verifies their
SHA-256 hashes and installed native libraries. It uses the RC12 matrix’s
FastAPI 0.165.0, Uvicorn 0.55.0, uvloop 0.23.0, httptools 0.9.0 and
Pydantic 2.14.4 versions, and installs oha 1.16.0 on the load generator.

## Recreate the fixture

Set `report_dir` to the absolute path of this report directory,
`bessemer_repo` to the checkout, and `study` to a fresh absolute output
directory outside any Git worktree. On the controller, use Bash and
Python 3.11 or newer as `python3`.

```bash
base=678e3184f6280eae287a5e19616f7747e9ef20f1
mkdir -p "$study/harness/offline-wheel-validation" "$study/analysis"
git -C "$bessemer_repo" archive "$base" \
  benchmarks/compare/bessemer_app.py \
  benchmarks/compare/fastapi_app.py \
  benchmarks/compare/measurement.py \
  benchmarks/compare/remote/bootstrap.sh \
  benchmarks/compare/remote/run_two_machines.sh \
  benchmarks/compare/run_compare.py \
  benchmarks/compare/server_agent.py \
  benchmarks/compare/servers.py \
  benchmarks/compare/summarise.py | tar -x -C "$study/harness"
(cd "$study/harness" && git apply "$report_dir/benchmark-source.patch")
cp "$report_dir/render_results.py" "$report_dir/render_diagnostics.py" \
  "$report_dir/pypi-rc12.json" "$report_dir/pypi-rc13.json" "$study/analysis/"
cp "$report_dir/published-wheel-inventory.json" \
  "$study/harness/offline-wheel-validation/verified.json"
```

The harness uses the same base commit and workloads as the RC12 comparison.
The published RC13 fixture patch has SHA-256
`a8566881dfa22c098ddc6d1ea59591af301c51037438a5b2101edfca8f255ec5`.
The analyzer checks all 11 fixture files against each run’s receipt and
verifies the wheels against the published inventory.

## Smoke and measure

Run all six phases sequentially on one server and one load generator.
Set `server` and `client` to their SSH destinations and `server_private_ip`
to the server's private IPv4 address. For GCP SSH via IAP, export
`TRANSPORT=gcloud`, `ZONE` and `IAP=1`. The single-pair commands use the
receipts produced by the benchmark launcher. Operators collecting GCP
allocation receipts can [use a separate pair for capacity](#use-a-separate-gcp-pair-for-capacity).

```bash
runner="$study/harness/benchmarks/compare/remote/run_two_machines.sh"
routes=json,items,echo,echo-c16,cpu-inline,cpu-sync,large-echo,bytes,models256,models256-c16,io
overrides=echo-c16=16,cpu-inline=16,cpu-sync=16,large-echo=16,bytes=16,models256-c16=16
frameworks=bessemer-rc13,bessemer-rc12,fastapi-standard

run_phase() {
  local phase=$1 mode=$2 abi=3.14.7
  shift 2
  if [[ $mode == ft ]]; then
    abi=3.14.7t
  fi
  PYTHON_VERSION=$abi "$runner" "$server" "$client" \
    "$server_private_ip" "$study/$phase-$mode" "$@"
}

for mode in standard ft; do
  run_phase smoke "$mode" --configs 4-core --connections 4 --rounds 1 \
    --duration 1 --warmup 1 --routes "$routes" --frameworks "$frameworks" \
    --wait-all-workers
  PYTHONDONTWRITEBYTECODE=1 python3 "$study/analysis/render_results.py" \
    --check-phase "$study/smoke-$mode"
done

for mode in standard ft; do
  run_phase scored "$mode" --configs 1-core,4-core --connections 64 --rounds 3 \
    --duration 4 --warmup 1 --routes "$routes" --route-connections "$overrides" \
    --frameworks "$frameworks" --wait-all-workers
done

run_capacity() {
  local mode
  for mode in standard ft; do
    run_phase capacity "$mode" --configs 4-core --connections 256 --rounds 2 \
      --duration 4 --warmup 1 --routes json,items \
      --frameworks bessemer-rc13,bessemer-rc12 --wait-all-workers --worker-census
  done
}
```

Run the capacity census on the same pair.

```bash
run_capacity
```

Each ABI has 33 smoke samples, 198 scored samples and eight separate
capacity samples. The launcher records the fixture and installed-wheel
receipts for each phase. Every worker must serve a runtime probe before
warmup. Probes before and after load check the response bodies, installed
artifact and interpreter state. The capacity runs also record worker
socket counts and CPU time.

## Render the results

```bash
PYTHONDONTWRITEBYTECODE=1 python3 "$study/analysis/render_results.py" \
  "$study/scored-standard" "$study/scored-ft" \
  --smoke "$study/smoke-standard" "$study/smoke-ft" \
  --capacity "$study/capacity-standard" "$study/capacity-ft" \
  --output "$study/results"
```

The generated `report.md` is published as [matrix.md](matrix.md). To redraw
the four-worker figure, use a Python environment with Matplotlib installed.

```bash
python3 "$report_dir/plot_four_workers.py" "$study/results" "$study/results/rc13-vs-rc12-four-workers.png"
```

The report publishes aggregate results and hashes. Raw receipts containing
hostnames, private addresses and worker identifiers stay with the operator.

## Use a separate GCP pair for capacity

The published study used a second measured pair for both capacity phases.
To reproduce that layout, collect `run.json`, `machines.json`,
`cleanup-positive-control.json` and `cleanup-verified.json` independently
for each GCP allocation. Store the first pair's receipts in `$study` and the
second pair's in a fresh `$capacity_study` directory. The positive control
records live resources and the final receipt records their absence after teardown.

After running smoke and scored on the first pair, set `capacity_server`,
`capacity_client` and `capacity_server_private_ip` for the second pair.
Use this invocation for the capacity census.

```bash
server="$capacity_server" client="$capacity_client" \
  server_private_ip="$capacity_server_private_ip" study="$capacity_study" run_capacity
```

After teardown, render the split-pair results with both allocation directories.

```bash
PYTHONDONTWRITEBYTECODE=1 python3 "$study/analysis/render_results.py" \
  "$study/scored-standard" "$study/scored-ft" \
  --smoke "$study/smoke-standard" "$study/smoke-ft" \
  --capacity "$capacity_study/capacity-standard" "$capacity_study/capacity-ft" \
  --allocation "$study" --capacity-allocation "$capacity_study" \
  --output "$study/results"
```

The renderer matches phase hosts to their allocation, compares the two
pairs' VM types and exposed CPU counts, and checks the live and teardown
receipts. It also compares fixture digests, Python ABIs and GIL states,
wheel and native hashes, and package versions across allocations.
