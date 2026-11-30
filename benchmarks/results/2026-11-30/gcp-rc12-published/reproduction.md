# Reproduce the published RC12 comparison

Use two Ubuntu 24.04 x86-64 hosts on the same private network. The study used
a GCP `c3-standard-8` server with one thread per core and four guest CPUs
visible, and a separate `e2-highcpu-16` client. The launcher installs exact
PyPI wheels for RC12 and RC11 into separate environments and verifies their
SHA-256 hashes and installed native libraries. It uses the prior matrix's
FastAPI 0.165.0, Uvicorn 0.55.0, uvloop 0.23.0, httptools 0.9.0 and
Pydantic 2.14.4 versions, and installs oha 1.16.0 on the load generator.

## Recreate the fixture

Set `report_dir` to the absolute path of this report directory,
`bessemer_repo` to the checkout, and `study` to a fresh absolute output
directory. Use Bash for the commands below.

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
  "$report_dir/pypi-rc11.json" "$report_dir/pypi-rc12.json" "$study/analysis/"
cp "$report_dir/published-wheel-inventory.json" \
  "$study/harness/offline-wheel-validation/verified.json"
```

Both smoke receipts record the same SHA-256 for each of the 11
fixture files. The analyzer checks the reconstructed files against
the run receipts and verifies the wheels against the published inventory.

## Smoke and measure

Set `server` and `client` to their SSH destinations, and
`server_private_ip` to the private server address. SSH is the default
transport. For GCP SSH via IAP, set `TRANSPORT=gcloud`, `ZONE` to the
instance zone, and `IAP=1`. Run the phases sequentially on the same pair.

```bash
runner="$study/harness/benchmarks/compare/remote/run_two_machines.sh"
routes=json,items,echo,echo-c16,cpu-inline,cpu-sync,large-echo,bytes,models256,models256-c16,io
overrides=echo-c16=16,cpu-inline=16,cpu-sync=16,large-echo=16,bytes=16,models256-c16=16
frameworks=bessemer-rc12,bessemer-rc11,fastapi-standard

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

for mode in standard ft; do
  run_phase capacity "$mode" --configs 4-core --connections 256 --rounds 2 \
    --duration 4 --warmup 1 --routes json,items \
    --frameworks bessemer-rc12,bessemer-rc11 --wait-all-workers --worker-census
done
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

If the study directory contains its own `run.json`,
`cleanup-positive-control.json` and `cleanup-verified.json`, add
`--allocation "$study"` to include verified teardown in the provenance.
The generated `report.md` is published as [matrix.md](matrix.md).
The report publishes aggregate results and hashes. Raw receipts containing
hostnames, private addresses and worker identifiers stay with the operator.
