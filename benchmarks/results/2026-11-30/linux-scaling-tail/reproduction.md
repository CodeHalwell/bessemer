# Reproduce the Linux comparison

Use two Ubuntu x86_64 hosts with a private network. The timed comparison
used four exposed CPUs on the server and a dedicated 16-vCPU client. The
runner installs oha 1.16.0 on the client and builds the candidate wheel in
a separate environment on the server. RC11 is installed from its pinned
PyPI wheel. The source patch below contains the exact benchmark runner and
fixtures used in the measurement.

From a checkout of Bessemer, select a fresh scratch directory. Extract the
fixture files listed by the provenance receipt at its base revision. The
patch creates the additional inspection and validation files.

```bash
base=678e3184f6280eae287a5e19616f7747e9ef20f1
report_dir=/absolute/path/to/linux-scaling-tail
candidate_repo=/absolute/path/to/bessemer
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
cp "$report_dir/render_results.py" "$scratch/render_results.py"
```

Set `server` and `client` to the SSH destinations, `server_private_ip` to
the private server address, and `results` to a fresh absolute output path.
For GCP SSH via IAP, export `TRANSPORT=gcloud`, `ZONE`, and `IAP=1`. Run
the phases sequentially on the allocated pair.

```bash
candidate_commit=b2513c3edaa3a074806c7dba95b21930e5f73a4a
runner="$scratch/benchmarks/compare/remote/run_two_machines.sh"
for abi in 3.14.7 3.14.7t; do
  PYTHON_VERSION=$abi CANDIDATE_REPO="$candidate_repo" \
    CANDIDATE_REF="$candidate_commit" \
    "$runner" "$server" "$client" "$server_private_ip" "$results/$abi" \
    --configs 1-core,4-core --rounds 3 --warmup 1 --duration 4 --connections 64 \
    --routes json,items,echo,echo-c16,cpu-inline,cpu-sync,large-echo,bytes,models256,models256-c16,io \
    --route-connections echo-c16=16,cpu-inline=16,cpu-sync=16,large-echo=16,bytes=16,models256-c16=16 \
    --wait-all-workers
done
PYTHONDONTWRITEBYTECODE=1 python3 "$scratch/render_results.py" \
  "$results/3.14.7" "$results/3.14.7t" --output "$results/report"
```

The two timed phase directories contain raw responses, wheel and source
receipts, dependency versions, and the worker qualification records. The
renderer verifies inputs and publishes medians, paired ratios, and sanitized
per-observation results. Independent reruns will vary with host scheduling
and TCP connection placement.
