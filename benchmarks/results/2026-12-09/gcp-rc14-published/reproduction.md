# Reproduce the published RC14 comparison

Use two Ubuntu 24.04 x86-64 hosts on the same private network. Use
a GCP `c3-standard-8` server with one thread per core and four guest CPUs
visible, and a separate `e2-highcpu-16` client for all six phases.
The launcher installs exact PyPI wheels for RC14 and RC13 into separate environments and verifies their
SHA-256 hashes and installed native libraries. It uses the RC13 matrix’s
FastAPI 0.165.0, Uvicorn 0.55.0, uvloop 0.23.0, httptools 0.9.0 and
Pydantic 2.14.4 versions, and installs oha 1.16.0 on the load generator.

## Recreate the fixture

Set `report_dir` to the absolute path of this report directory,
`bessemer_repo` to the checkout, and `study` to a fresh absolute output
directory outside any Git worktree. The controller needs Bash, Git, tar,
Python 3.11 or newer as `python3`, and SSH/SCP or the Google Cloud CLI.
Run the shell blocks in one Bash session so the variables and functions persist.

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
  "$report_dir/pypi-rc13.json" "$report_dir/pypi-rc14.json" "$study/analysis/"
cp "$report_dir/published-wheel-inventory.json" \
  "$study/harness/offline-wheel-validation/verified.json"
```

The harness uses the same base commit and workloads as the RC13 comparison.
The fixture patch has SHA-256
`7253aa87e13e5e8dc34046558d0bc4cb4717649fe611b0e441bfb5a7c399a840`.
The analyzer checks all 11 fixture files against each run’s receipt and
verifies the wheels against the published inventory.

## Smoke and measure

Run all six phases sequentially on one server and one load generator.
Set `server` and `client` to their SSH destinations and `server_private_ip`
to the server's private IPv4 address. Both hosts need noninteractive SSH/SCP,
passwordless sudo for the initial apt setup, and outbound access for package
downloads. The client must reach the server's controller (TCP 9100 by
default) and benchmark listeners on its private address. The study allowed
TCP 32768–60999 from the client for those listeners.

For GCP over IAP, set the active `gcloud` project (or export
`CLOUDSDK_CORE_PROJECT`). Export `TRANSPORT=gcloud`, `ZONE` and `IAP=1`.
The launcher passes the zone and tunnel option to `gcloud compute ssh` and
`gcloud compute scp`.
Set `server` and `client` to the instance names for this transport. Both
instances need SSH access through IAP. For the published run all six phases
used one pair. A [separate capacity allocation](#use-a-separate-gcp-pair-for-capacity)
is also supported.

```bash
runner="$study/harness/benchmarks/compare/remote/run_two_machines.sh"
routes=json,items,echo,echo-c16,cpu-inline,cpu-sync,large-echo,bytes,models256,models256-c16,io
overrides=echo-c16=16,cpu-inline=16,cpu-sync=16,large-echo=16,bytes=16,models256-c16=16
frameworks=bessemer-rc14,bessemer-rc13,fastapi-standard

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
      --frameworks bessemer-rc14,bessemer-rc13 --wait-all-workers --worker-census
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

The two-host launcher writes the per-phase measurements. To include
verified GCP teardown in the single-pair results, collect the allocation
receipts separately. The renderer reads `run.json` for the zone, prefix,
server and client names, and private server address. It matches the
phase identities to that allocation. The live `cleanup-positive-control.json`
and post-teardown `cleanup-verified.json` must record the exact allocation
prefix and the resource queries for instances, disks, firewall rules,
subnets and networks. Store those three receipts in `$study`. The
post-teardown queries must find zero remaining resources.

```bash
allocation_args=()
if [[ -f "$study/run.json" ]]; then
  allocation_args=(--allocation "$study")
fi
PYTHONDONTWRITEBYTECODE=1 python3 "$study/analysis/render_results.py" \
  "$study/scored-standard" "$study/scored-ft" \
  --smoke "$study/smoke-standard" "$study/smoke-ft" \
  --capacity "$study/capacity-standard" "$study/capacity-ft" \
  "${allocation_args[@]}" --output "$study/results"
```

With no allocation receipts, this command renders the matrix and CSVs from
the phase data. The overview uses the teardown record in `provenance.json`
for the verified zone and resource counts.

### Rebuild the published overview

To regenerate the overview from the published measurements, copy its
inputs and the files it links to into a fresh directory. These commands
use the shipped figure and need only Python’s standard library.

```bash
overview="$study/published-overview"
mkdir -p "$overview"
cp "$report_dir"/{matrix.md,comparison.csv,abi-comparison.csv,capacity.csv,samples.csv,provenance.json} "$overview/"
cp "$report_dir"/{rc14-vs-rc13-four-workers.png,published-wheel-inventory.json,reproduction.md} "$overview/"
cp "$report_dir"/{benchmark-source.patch,pypi-rc13.json,pypi-rc14.json,render_results.py,render_diagnostics.py,plot_four_workers.py,write_overview.py} "$overview/"
python3 "$overview/write_overview.py" "$overview"
cmp "$report_dir/report.md" "$overview/report.md"
```

### Build the overview for a new run

After rendering with the allocation receipts, use the generated matrix,
CSVs and provenance from the new run. The plotting command requires
Matplotlib. Keep the matrix and overview in separate files.

```bash
overview="$study/overview"
mkdir -p "$overview"
cp "$study/results/report.md" "$overview/matrix.md"
cp "$study/results"/{comparison.csv,abi-comparison.csv,capacity.csv,samples.csv,provenance.json} "$overview/"
cp "$report_dir"/{published-wheel-inventory.json,reproduction.md,benchmark-source.patch,pypi-rc13.json,pypi-rc14.json} "$overview/"
cp "$report_dir"/{render_results.py,render_diagnostics.py,plot_four_workers.py,write_overview.py} "$overview/"
python3 "$overview/plot_four_workers.py" "$overview" "$overview/rc14-vs-rc13-four-workers.png"
python3 "$overview/write_overview.py" "$overview"
```

The report publishes aggregate results and hashes. Raw receipts containing
hostnames, private addresses and worker identifiers stay with the operator.

## Use a separate GCP pair for capacity

To use a second GCP allocation for both capacity phases, collect `run.json`, `machines.json`,
`cleanup-positive-control.json` and `cleanup-verified.json` independently
for each GCP allocation. Store the first pair's receipts in `$study` and the
second pair's in a fresh `$capacity_study` directory. The positive control
records live resources and the final receipt records their absence after teardown.

Skip the single-pair `run_capacity` call when using this layout. After
running smoke and scored on the first pair, set `capacity_server`,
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
