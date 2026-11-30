# Compare Bessemer shared-port scaling on Linux

Use separate Ubuntu 24.04 x86-64 hosts on one private network. The launcher
archives both revisions, checks their commit IDs and archive digests, and
builds both on the server with Rust 1.92.0 and Maturin 1.16.0. The FastAPI
stack and workload fixtures match PR #149.

Set `candidate_repo` to a checkout that contains both revisions and
`candidate_commit` to the measured runtime revision
`cefc8066b50d8bbcbbf0afb6c33977c72a65b252`. The default baseline is
`9a0df34ed8a193dc77c5e9f90a3496e98f4387b8`. Set `BASELINE_REF` for another
baseline and `BASELINE_REPO` if it is in a separate checkout.

Set `server` and `client` to the SSH destinations, `server_private_ip` to
the private server address, and `results` to a fresh absolute output
directory. For GCP SSH via IAP, export `TRANSPORT=gcloud`, `ZONE`, and
`IAP=1`. Run timed jobs sequentially on each pair.

## Prepare wheels and runtimes

Set `runner` to the absolute path of
`benchmarks/compare/remote/run_two_machines.sh` in the prepared fixture tree.
The build cache reuses the wheel by ABI, exact archive digest, and build
configuration. If no candidate commit is ready, set `CANDIDATE_REF` to the
baseline commit to warm a single build per ABI.

```bash
for abi in 3.14.7 3.14.7t; do
  PREPARE_ONLY=1 PYTHON_VERSION=$abi CANDIDATE_REPO="$candidate_repo" \
    CANDIDATE_REF="$candidate_commit" "$runner" "$server" "$client" \
    "$server_private_ip" "$results/prepare-$abi"
done
```

Each `source.json` records a run ID, both commits, both archive digests,
and hashes for the exact fixture files. On the server the run directory is
`$HOME/bessemer-benchmarks/<run_id>`. It contains the candidate source in
`bench/candidate-source`, the wheel in `bench/candidate-wheels` and the
installed interpreter in `bench/venv-candidate/bin/python`. The baseline
has corresponding `main` paths. The exact wheel basenames appear in
`build-receipt.json`.

For development dependencies, create a separate uv environment with the
prepared interpreter and install the same wheel there. Run installed
checks from the prepared source directory. The Rust tools are under
`$HOME/bessemer-benchmarks/shared-candidate-wheels`. Set the shell's soft
open-file limit to 65,535 for the Linux 1,000-connection integration test.

## Run the paired comparison

```bash
for abi in 3.14.7 3.14.7t; do
  PYTHON_VERSION=$abi CANDIDATE_REPO="$candidate_repo" \
    CANDIDATE_REF="$candidate_commit" "$runner" "$server" "$client" \
    "$server_private_ip" "$results/full-$abi" \
    --configs 1-core,4-core --rounds 3 --duration 4 --warmup 1 --connections 64 \
    --routes json,items,echo,echo-c16,cpu-inline,cpu-sync,large-echo,bytes,models256,models256-c16,io \
    --route-connections echo-c16=16,cpu-inline=16,cpu-sync=16,large-echo=16,bytes=16,models256-c16=16 \
    --wait-all-workers
done

PYTHONDONTWRITEBYTECODE=1 python3 /absolute/path/to/harness/render_results.py \
  "$results/full-3.14.7" "$results/full-3.14.7t" --output "$results/report"
```

The default framework arms are `bessemer-candidate,bessemer-main,fastapi-standard`.
Before warmup each configured worker must complete a runtime probe. The
audit verifies complete matrices, installed package versions, matching
wheel and runtime receipts, response bodies, and the client error and
CPU budget. It writes `report.md`, `comparison.csv`, and `samples.csv`.

## Run separate worker diagnostics

On each ABI, run separate four-worker samples for a burst of 64 clients,
the 16-client large echo, and a steady pool of 256 clients.

```bash
for abi in 3.14.7 3.14.7t; do
  PYTHON_VERSION=$abi CANDIDATE_REPO="$candidate_repo" \
    CANDIDATE_REF="$candidate_commit" "$runner" "$server" "$client" \
    "$server_private_ip" "$results/census-focus-$abi" \
    --configs 4-core --rounds 2 --duration 4 --warmup 1 --connections 64 \
    --routes json,items,models256,large-echo --route-connections large-echo=16 \
    --frameworks bessemer-candidate,bessemer-main --wait-all-workers --worker-census

  PYTHON_VERSION=$abi CANDIDATE_REPO="$candidate_repo" \
    CANDIDATE_REF="$candidate_commit" "$runner" "$server" "$client" \
    "$server_private_ip" "$results/census-capacity-$abi" \
    --configs 4-core --rounds 2 --duration 4 --warmup 1 --connections 256 \
    --routes json,items \
    --frameworks bessemer-candidate,bessemer-main --wait-all-workers --worker-census
done

PYTHONDONTWRITEBYTECODE=1 python3 /absolute/path/to/harness/render_diagnostics.py \
  "$results/census-focus-3.14.7" "$results/census-focus-3.14.7t" \
  "$results/census-capacity-3.14.7" "$results/census-capacity-3.14.7t" \
  --output "$results/census.csv"
```

The separate diagnostic runs sample Linux CPU counters and TCP socket
ownership before, during and after load. The CSV includes ordered socket
counts, per-worker CPU ticks per successful reply, and host IRQ and
softirq deltas. Process identifiers, IP addresses and shell commands stay
in the private raw receipt. A single midpoint sample measures placement
during that part of the load.

## Recreate the exact fixture tree

From the report directory, use `benchmark-source.patch` with the original
fixture revision. Set `report_dir` and `candidate_repo` to absolute paths.

```bash
base=678e3184f6280eae287a5e19616f7747e9ef20f1
scratch=$(mktemp -d)
git -C "$candidate_repo" archive "$base" \
  benchmarks/compare/bessemer_app.py \
  benchmarks/compare/fastapi_app.py \
  benchmarks/compare/measurement.py \
  benchmarks/compare/remote/bootstrap.sh \
  benchmarks/compare/remote/run_two_machines.sh \
  benchmarks/compare/run_compare.py \
  benchmarks/compare/server_agent.py \
  benchmarks/compare/servers.py \
  benchmarks/compare/summarise.py | tar -x -C "$scratch"
(cd "$scratch" && git apply "$report_dir/benchmark-source.patch")
cp "$report_dir/render_results.py" "$report_dir/render_diagnostics.py" "$scratch/"
```
