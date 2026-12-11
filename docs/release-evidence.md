# Candidate evidence

## 11 December 2026 local 1.0.1 builds

The fixes in [PR #163](https://github.com/CodeHalwell/bessemer/pull/163)
apply to the 1.0.0 codebase. A separate build with version 1.0.1 passed
the tag consistency and release notes checks. These are local Linux
x86-64 test artifacts. Publication requires the release workflow's own
source distribution and wheels.

| Artifact | SHA-256 |
| --- | --- |
| CPython 3.12.14, manylinux 2.34 | `355218939b4cf8bb16338d0d263fd3e065b3938942c52fc4f05731133823f159` |
| Source distribution | `8067f5397331e92696237112eedafb8ebfa4375d1dfc0017e910cda8922baff2` |
| Docker build inputs | `3da1c3f738f0c16f5f183e7ee0c518c11b74a9b8bd0cc853bc9037758581e6de` |
| Runtime image | `602b18792eb4a9757afed051fcb7fb45456940dc4cba13e0c19a0227eb9ae2f5` |
| Production image | `0b471b42b55cd3a7926c5ec5e25b5ddb3e58624bdcf5e9301aef6fb20740ca0d` |

- Both the PR wheel and the 1.0.1 wheel passed the eight original regression
  scripts and the installed-package checks. Each run passed 450 Rust tests,
  1,331 Python tests and 95 benchmark tests. Two Rust microbenchmarks were
  ignored and eight conditional Python checks were skipped.
- A clean 1.0.1 source install loaded the extension and served native health
  and Python JSON. The 1.0.1 wheel handled 60,003 requests in ten minutes
  with no unexpected errors. Resident memory fell by 0.48 MiB after a 150-second
  warm-up, within the 8 MiB limit for this test.
- The 1.0.1 runtime image passed all five scenarios at 256 and 512 MiB.
  The production image passed 13 HTTP and configuration checks. It completed
  598 of 600 scheduled requests in ten minutes with zero errors.
- The release dry run on the fixes uses version 1.0.0. Repeat it on the final
  1.0.1 release commit. Long-duration and dedicated performance testing
  remain open.

## 11 December 2026 review builds before the rebase

These historical artifacts contain the working-tree changes on top
of `d433f4b8e2d29d38df63f89eb832e779de7f2abc` and still identify as
`1.0.0rc13`. These hashes apply only to the review builds. The fixes were later
rebased onto the tagged 1.0.0 release. The 1.0.1 results are recorded above.

The Linux x86-64 wheels below were built with Rust 1.92.0, locked Cargo
dependencies, Maturin 1.16.0 and the release profile. Their platform tag
is `manylinux_2_34_x86_64`. The release workflow targets manylinux 2.28.
Both Docker targets were built from the same frozen inputs and exercised
using their immutable image IDs. The source hash covers the Docker build
context only.

| Artifact | SHA-256 |
| --- | --- |
| CPython 3.12.14 | `1b1d1b5c1f00051dfed98bf4cc23b72ce15185bd49e3f4723ef42a65490ee6b0` |
| CPython 3.13.16 | `f0f902116196e8ad131acb9295b77e2383377996284d0b4ccf98dbb0eec6c5c4` |
| CPython 3.14.8 | `8bfffe2a93bab5222888bf22ff5b2f908754219ab3485c3a211cff4d13adb087` |
| CPython 3.14.8 free-threaded | `22fd18febc53d4ace2c899d4bad0ea53ce63103a7993b9cf53338f2b257415af` |
| Source distribution | `e0d78b3f9484978971c6a622586f9723ebd3e0b4f2b0f08689da9e5c6d43a81c` |
| Docker build inputs | `b3d0ed8037521ba0e5d47cf39afb74a9000efcb6e3cd2d3a2402164f7bfb4d3d` |
| Runtime image | `447291477a0be3281040809bbd3976d123862538380d2913f6dd075183aad2dd` |
| Production image | `a9c9ee6d4cfca487fccc2442315a8cf22885c96d98b11ea24ca8024eb6f5ac84` |

### Checks and limits

| Check | Outcome |
| --- | --- |
| Installed CPython 3.12 suite | `scripts/check.sh` passed with native, Redis and AG-UI required, and h2 installed. Rust passed 450 tests with two ignored microbenchmarks. Python passed 1,331 with eight platform, loop or GIL skips. All 95 benchmark tests passed. Formatting, lint, shell syntax and release version checks passed. |
| Review reproductions | All eight scripts passed against the installed optimized 3.12 wheel. Both TLS clients received 65,536 bytes. The minimum Pydantic 2.10.6 run passed 168 repository tests and six validation cases. |
| Event loops | Each forced loop passed 109 tests. The check for an unset loop was skipped in each forced run. Saturation and disconnect tests use one and three sync workers and one and two loop lanes. |
| Other Linux wheels | 3.13, 3.14 and free-threaded 3.14 each passed 154 focused tests. A second pass covered cleanup and delivery on each, plus the free-threaded stress tests with the GIL disabled. |
| Source distribution | Built the archive and installed it into a fresh CPython 3.12 environment. Verified the native import, version, native health endpoint and a Python JSON route. |
| Two-worker wheel soak | 60,002 requests over 600 seconds at a target of 100 requests/s, including the final drain. Zero unexpected errors. Timeout cleanup and lifespan markers verified. After 150 seconds of warm-up the resident memory window medians grew from 131.55 to 133.16 MiB, within the 8 MiB bound for this run. |
| Separate worker fault | One deliberate SIGKILL caused six transport errors in 4,004 requests. The replacement served a probe after 1.84 seconds. The harness returned nonzero and retained the errors and missing lifespan marker for the killed worker. |
| Runtime container | All five scenarios passed at both 256 and 512 MiB with a one-CPU limit. The original two-second hold sometimes ended before overlap could be measured. Both original reruns passed. The revised harness also passed at both sizes with an explicit release after observing both PIDs. |
| Production container | All 11 normal and two missing-key checks passed. Over 600 seconds the low-rate soak completed 597 of 600 scheduled requests with no errors, above the 97% minimum. Both scenarios passed again with the updated container helper. |

Initial runs under concurrent builds hit a loop admission assertion and a
50 ms startup cleanup assertion. One development install predated the SSE
constructor check, and activating the optimized environment initially hid
Redis from the test runner. The full optimized rerun above used the current
wheel and restored the Redis path. No assertions or runtime timeouts were
relaxed.

### Performance evidence

These were shared-host diagnostics. The original M0 binary ran five
60-second samples per mode after warm-up. The Rust sample spread was
58.52%, exceeding the 3% limit. Two of six exploratory fixed-rate latency
trials missed their requested rate. No M0 comparison qualifies.

Separately, the installed application wheel, Axum and FastAPI completed
36 same-host samples over four routes. No HTTP or transport errors were
recorded. The load generator limited ten samples. The comparison tool
withheld ratios. These measurements do not support a performance ranking.

The small-JSON recheck used the original and patched 3.12 release-profile
wheels with the Bessemer loop on one server CPU. A second CPU ran wrk2 at
2,000 requests/s over 16 connections. All six 20-second runs met the
delivery criterion. Across three runs per wheel, the median of the p50
values was 0.857 ms before and 0.821 ms after. The individual p99 values
ranged from 12.719 to 39.519 ms before and 8.887 to 22.351 ms after. With
concurrent host work and this much variation, the effect of the HTTP/1
flush change cannot be isolated.

The [readiness record](production-readiness.md) describes the changes.
The [deployment guide](deployment.md) and [qualification history](qualification-results.md)
describe earlier builds. Their results apply to the artifacts tested then.

## Open gates

- Run the release workflow against the final version and commit, including
  Linux manylinux 2.28, macOS arm64 and Intel, and Windows. Record the hashes
  of those exact distributions before publication.
- Repeat lifecycle and sustained-load checks on the final images. Short
  functional runs cannot establish the long-duration reliability targets.
- Keep M0 performance acceptance separate from API stabilization. It requires
  independent server and load-generator machines, verified isolation,
  repeatable throughput samples and valid fixed-rate latency measurements.
  Python routes remain Tier 2. Native health remains Tier 0.
