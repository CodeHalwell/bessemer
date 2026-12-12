# Reproduce the four-way HTTP comparison

The [measured Bessemer sources](https://github.com/CodeHalwell/bessemer/commit/6df9eeb5680ab25b9a3e8a0b6ca4f381b3c952f9) and published 1.0.0 wheel have the same version string. The [manifest](candidate-inputs.sha256) pins the 109 files in the candidate build, including the README as it existed at measurement time. The load test derives from the [earlier Axum study](../../2026-12-09/gcp-rc14-axum/report.md). The harness records its original base `678e318`. To restore it, apply the [fixture patch](benchmark-source.patch) to the files pinned in [fixture-manifest.json](fixture-manifest.json) using the script below.

## Verify the results without GCP

Run these commands from the repository root with Python 3.13. The first script recomputes all aggregate comparisons from the public observations. The second regenerates the recorded [report](report.md), [matrix](matrix.md) and [interactive chart](index.html) in place. Open the HTML file locally to select a workload, Python build, CPU count and metric.

```bash
repo=$(git rev-parse --show-toplevel)
report_dir="$repo/benchmarks/results/2026-12-12/gcp-parity"
python3 -B "$report_dir/verify_public_data.py" "$report_dir"
python3 -B "$report_dir/report.py"
```

## Prepare a fresh study

Continue in the same Bash shell with a full Git checkout containing the commits in the manifest. Use separate server and load generator VMs in the same zone. This study used a c3-standard-8 server with one thread per core and four usable cores, plus an e2-highcpu-16 client in us-central1-a. The commands assume the hosts already exist. Provisioning and teardown are separate operations.

```bash
set -euo pipefail
study=$(mktemp -d)
python3 -B "$report_dir/restore_fixture.py" "$repo" "$study/harness"
mkdir "$study/analysis"
cp "$report_dir"/{render_results.py,pypi-release.json} "$study/analysis/"
touch "$study/candidate-ready"
```

## Run the four phases

Use Ubuntu 24.04 LTS on both VMs. The controller needs non-interactive SSH/SCP access to both, and the remote benchmark account needs passwordless sudo for provisioning packages. The machines need outbound access to retrieve the language runtimes and locked dependencies. The server must accept private traffic from the client on TCP 9100 and its ephemeral listener range (32768–60999 in this study). For IAP, allow SSH to each VM from Google's IAP range and configure the active GCP project. Set `server`, `client` and `server_private_ip` to your two SSH destinations and the private IPv4 address of the server. With `TRANSPORT=gcloud`, use the Compute Engine instance names as the two destinations, and export `ZONE` and `IAP=1`. This run used SSH through IAP.

```bash
set -euo pipefail
runner="$study/harness/benchmarks/compare/remote/run_two_machines.sh"
arms=bessemer-candidate,bessemer-release,fastapi-standard,axum
routes=json,items,echo,echo-c16,cpu-inline,cpu-sync,large-echo,bytes,models256,models256-c16,io
overrides=echo-c16=16,cpu-inline=16,cpu-sync=16,large-echo=16,bytes=16,models256-c16=16
export RUST_VERSION=1.92.0

run_phase() {
  local phase=$1 mode=$2 python=3.14.7
  shift 2
  if [[ "$mode" == ft ]]; then python=3.14.7t; fi
  PYTHON_VERSION="$python" "$runner" "$server" "$client" "$server_private_ip" \
    "$study/$phase-$mode" "$@" --routes "$routes" --frameworks "$arms" --wait-all-workers
}

for mode in standard ft; do
  run_phase smoke "$mode" --configs 4-core --connections 4 --rounds 1 --duration 1 --warmup 1
  python3 -B "$study/analysis/render_results.py" --check-phase "$study/smoke-$mode"
done

for mode in standard ft; do
  run_phase scored "$mode" --configs 1-core,4-core --connections 64 --rounds 3 \
    --duration 4 --warmup 1 --route-connections "$overrides"
done
```

The framework order rotates by round. Each timed sample uses HTTP/1.1 keep-alive with the client on its own VM. The Python workers serve readiness probes, including their Python ABI and live GIL state. The runner probes the response before and after load, including the expected route data. The byte count of successful replies must agree with the probed response size. The [report](report.md) and [matrix](matrix.md) record the qualification results. A paired ratio uses measurements from the same workload, round, CPU count and Python pass.

## Render the measured data

The raw receipts retain infrastructure names and private addresses and stay with the operator. This command regenerates the public outputs from a completed run.

```bash
allocation=()
if [[ -f "$study/cleanup-verified.json" ]]; then
  allocation=(--allocation "$study")
fi
python3 -B "$study/analysis/render_results.py" "$study/scored-standard" "$study/scored-ft" \
  --smoke "$study/smoke-standard" "$study/smoke-ft" "${allocation[@]}" \
  --output "$study/results"
python3 -I -B "$report_dir/crosscheck.py" "$study" "$study/results" > "$study/results/audit.json"
python3 -B "$report_dir/verify_public_data.py" "$study/results" --raw-directory "$study"
```

An operator using the verified-allocation option supplies `run.json`, `machines.json`, `cleanup-positive-control.json` and `cleanup-verified.json` from the same allocation. The analyzer matches the phase identities to the hosts, checks the live inventory and verifies the independent post-teardown queries. Together the exported files include the workload matrix, individual scored and smoke observations, round-by-round comparisons, published wheel and native executable identities, and teardown evidence.

The [transfer receipt](recovery.json) records how the final free-threaded download was checked after the SSH stream stalled. The original raw files contain infrastructure identifiers. Only the sanitised observations, comparisons and verification records are included here.
