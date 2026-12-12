# Candidate evidence

## 12 December 2026 local 1.1.0 build

The local build uses `10a20e5` with the 1.1.0 version and documentation
changes. Maturin 1.16.0 built the macOS arm64 wheel for CPython 3.13.18
with Rust 1.92.0, the release profile and locked Cargo dependencies.

| Local artifact | SHA-256 |
| --- | --- |
| `bessemer-1.1.0-cp313-cp313-macosx_11_0_arm64.whl` | `0f2d0206f509e7451b1d4cec066a305dac8d84174f2babfc76d625d074655486` |

- The release check accepted `v1.1.0` and generated stable release notes.
  The wheel metadata, file checksums and installed modules matched the build.
- All nine release tests and 100 focused tests passed with the installed
  wheel. The latter covered dependency limits and cleanup, form binding,
  application migrations, generators, hosted ASGI, imports, OpenAPI and
  WebSocket behaviour with FastAPI 0.165.0 and Starlette 1.7.0 installed.
- The README application served native health, returned the expected typed
  response and a 422 for an invalid quantity, generated its OpenAPI document
  and shut down cleanly.

The [release workflow](../.github/workflows/release.yml) must still qualify
the source distribution and ten wheels for this version. The
[12 December GCP measurements](production-readiness.md#gcp-comparison-of-the-local-build)
belong to the earlier development build.

## 11 December 2026 review builds before the rebase

These historical artifacts contain the working-tree changes on top
of `d433f4b8e2d29d38df63f89eb832e779de7f2abc` and still identify as
`1.0.0rc13`. These hashes apply only to the review builds. The fixes were later
rebased onto the tagged 1.0.0 release.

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

## Checks and limits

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

## Performance evidence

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
