# Reproduce the RC14, FastAPI and Axum comparison

The study uses two Linux x86-64 machines in GCP `us-central1-a`. The server is a `c3-standard-8` with one thread per core and four available CPUs. The client is a separate `e2-highcpu-16` with sixteen available CPUs. The server reported an Intel Xeon Platinum 8481C and the client an AMD EPYC 7B12. Both ran kernel 7.0.0-1021-gcp, matching the previous RC14 study. Traffic uses the private network. Bessemer and FastAPI use one or four Python worker processes. Axum uses one process with one or four Tokio scheduler threads. Each server process group runs on CPU 0 or CPUs 0–3, depending on the case.

The Python workload and measurement settings come from the [published RC14 comparison](../gcp-rc14-published/report.md). The pure Rust application, Cargo manifest and lockfile match the [November Axum fixture](../../2026-11-24/gcp-main-678e318/report.md). The launcher downloads the exact published CPython 3.14 and 3.14t RC14 wheels, checks their identities and builds Axum 0.8.9 from the lockfile with Rust 1.92.0. Both Python passes use the same Axum executable. The binary's live SHA-256, Tokio worker count and CPU mask are checked during measurement.

## Restore the measured fixture

From a Bessemer checkout, use Bash and Python 3.11 or newer on the controller. Run the following blocks in the same shell. Create a fresh study directory outside the checkout. The restore script reads the recorded base commit from Git, applies the benchmark patch and checks the SHA-256 and executable mode of all fixture inputs.

```bash
repo=$(git rev-parse --show-toplevel)
report_dir="$repo/benchmarks/results/2026-12-09/gcp-rc14-axum"
study=$(mktemp -d)
python3 -B "$report_dir/restore_fixture.py" "$repo" "$study/harness"
mkdir "$study/analysis"
cp "$report_dir"/{render_results.py,render_report.py,pypi-rc14.json} "$study/analysis/"
```

## Run the four phases

Use Ubuntu 24.04 LTS on both VMs. The controller needs non-interactive SSH/SCP access to both, and the remote benchmark account needs passwordless sudo for provisioning packages. The machines need outbound access to retrieve the language runtimes and locked dependencies. The server must accept private traffic from the client on TCP 9100 and its ephemeral listener range (32768–60999 in this study). For IAP, allow SSH to each VM from Google's IAP range and configure the active GCP project. Set `server`, `client` and `server_private_ip` to your two SSH destinations and the private IPv4 address of the server. With `TRANSPORT=gcloud`, use the Compute Engine instance names as the two destinations, and export `ZONE` and `IAP=1`. The published run used SSH through IAP.

```bash
set -euo pipefail
runner="$study/harness/benchmarks/compare/remote/run_two_machines.sh"
arms=bessemer-rc14,fastapi-standard,axum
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
```

An operator using the verified-allocation option supplies `run.json`, `machines.json`, `cleanup-positive-control.json` and `cleanup-verified.json` from the same allocation. The analyzer matches the phase identities to the hosts, checks the live inventory and verifies the independent post-teardown queries. Together the public files include the workload matrix, individual scored and smoke observations, round-by-round comparisons, published wheel and native executable identities, and teardown evidence.

## Check the published numbers without GCP

The data verifier recomputes the paired comparisons from the published per-sample CSVs. The plotting script reads the same public data. The verifier uses only Python’s standard library. The figure uses Matplotlib 3.10.8.

```bash
python3 -B "$report_dir/verify_public_data.py" "$report_dir"
python3 -B "$report_dir/plot_comparison.py" "$report_dir" "$study/rc14-vs-axum.png"
```

When the four raw phases are available, add `--raw-directory "$study"` to the verifier command to check the published observations against the raw inputs.
