"""Render the measured comparisons from the verified CSVs."""

import csv
import json
from pathlib import Path

root = Path(__file__).resolve().parent
with (root / "comparison.csv").open() as f:
    rows = list(csv.DictReader(f))
with (root / "samples.csv").open() as f:
    samples = list(csv.DictReader(f))
meta = json.loads((root / "provenance.json").read_text())
results = json.loads((root / "audit.json").read_text())
labels = {
    "json": "Small JSON",
    "items": "Typed path and query",
    "echo": "20-item typed echo",
    "echo-c16": "20-item typed echo",
    "cpu-inline": "Inline CPU checksum",
    "cpu-sync": "Sync CPU checksum",
    "large-echo": "1,000-item typed echo",
    "bytes": "256 KiB download",
    "models256": "256-model response",
    "models256-c16": "256-model response",
    "io": "Yielding I/O",
}
abis = {"3.14.7": "Standard", "3.14.7t": "Free-threaded"}
roles = ["candidate", "release", "fastapi", "axum"]
names = ["Candidate", "1.0.0", "FastAPI", "Axum"]
assert len(rows) == 44 and len(samples) == 528 and len(results["phases"]) == 4
assert results["comparisons"] == 44 and results["pairs"] == 792
index = {(r["python"], int(r["workers"]), r["workload"]): r for r in rows}
assert len(index) == 44


def fmt(value, pattern=",.0f"):
    return format(float(value), pattern) if value != "" else "—"


def percent(n):
    if abs(n - 1) < 0.0005:
        return "≈0%"
    return f"{n - 1:+.1%}"


def ratio(r, role, metric="rps", extent=False):
    key = "candidate_" + role
    pairs = int(r[key + "_pairs"])
    if not pairs:
        return "—"
    numbers = [float(r[f"{key}_{metric}_{s}"]) for s in ("ratio", "min", "max")]
    val, lo, hi = numbers
    if role == "release":
        text = percent(val)
        span = f"{percent(lo)} to {percent(hi)}"
    else:
        text = f"{val:.3f}×" if role == "axum" else f"{val:.2f}×"
        span = f"{lo:.2f}× to {hi:.2f}×"
    return (
        text + (f" [{span}]" if extent else "") + (f" ({pairs}/3)" if pairs < 3 else "")
    )


def table(titles, entries):
    def line(xs):
        return "| " + " | ".join(str(x) for x in xs) + " |"

    return "\n".join(
        [
            line(titles),
            line(["---"] + ["---:"] * (len(titles) - 1)),
            *map(line, entries),
        ]
    )


def block(abi, n, metric):
    heading = (
        "HTTP 200 replies per second"
        if metric == "rps"
        else "p99 latency in milliseconds"
    )
    out = []
    for route, title in labels.items():
        r = index[abi, n, route]
        values = [
            fmt(r[f"{role}_rps"])
            if metric == "rps"
            else fmt(r[f"{role}_p99_ms"], ".3f")
            for role in roles
        ]
        out.append(
            [
                title,
                r["clients"],
                *values,
                *[ratio(r, role, metric) for role in roles[1:]],
            ]
        )
    return f"### {heading}\n\n" + table(
        ["Workload", "Clients", *names, "vs 1.0.0", "/ FastAPI", "/ Axum"], out
    )


def statement(rows, role):
    complete = [r for r in rows if r["candidate_" + role + "_pairs"] == "3"]
    keys = ("min", "max")
    low, high = (
        [r for r in complete if compared(float(r[f"candidate_{role}_rps_{s}"]), 1)]
        for s, compared in zip(keys, (float.__gt__, float.__lt__))
    )
    return len(complete), len(low), len(high)


def report():
    text = [
        "# Bessemer on Google Cloud",
        "12 December 2026 · Bessemer development build compared with [published Bessemer 1.0.0](https://pypi.org/project/bessemer/1.0.0/), FastAPI 0.165.0 and Rust Axum 0.8.9.",
    ]
    scored = [s for k, s in results["phases"].items() if k.startswith("scored-")]

    def tally(field):
        return sum(s["timed"][field] for s in scored)

    text.append(
        f"{sum(s['qualified'] for s in scored)}/528 scored observations qualified across 11 HTTP/1.1 workloads. Timed traffic recorded {tally('http_200'):,} HTTP 200 replies, {tally('non_200'):,} other HTTP responses and {tally('transport'):,} transport errors across all rounds."
    )
    text.append("## Typed path and query")
    text.append(
        "Rates are median HTTP 200 replies per second. Each comparison takes the median of the ratios within paired rounds. A ratio can favour a different build from the two standalone medians. Brackets show the observed range against the release. Negative percentages mean the candidate served fewer requests."
    )
    out = []
    for n in [1, 4]:
        for abi, label in abis.items():
            r = index[abi, n, "items"]
            out.append(
                [
                    label,
                    n,
                    *[fmt(r[role + "_rps"]) for role in roles],
                    ratio(r, "release", extent=True),
                    ratio(r, "fastapi"),
                    ratio(r, "axum"),
                ]
            )
    text.append(
        table(["Python", "CPUs", *names, "vs 1.0.0", "/ FastAPI", "/ Axum"], out)
    )
    text.append("## Changes from Bessemer 1.0.0")
    for abi, label in abis.items():
        group = [r for r in rows if r["python"] == abi]
        total, faster, slower = statement(group, "release")
        text.append(
            f"**{label} CPython {abi}** had {total}/22 cases with three qualified pairs. The candidate was faster in all three rounds in {faster} cases and slower in all three in {slower}. The remaining {total - faster - slower} overlapped or tied."
        )

        def describe(row):
            return [
                labels[row["workload"]],
                row["workers"],
                row["clients"],
                ratio(row, "release", extent=True),
                ratio(row, "release", "p99", True),
            ]

        ranked = sorted(
            (r for r in group if r["candidate_release_pairs"] == "3"),
            key=lambda row: float(row["candidate_release_rps_ratio"]),
        )
        if len(ranked) > 3:
            text.append(
                "Two lowest and two highest median throughput changes. For p99 latency, lower is better."
            )
            text.append(
                table(
                    ["Workload", "CPUs", "Clients", "Throughput change", "p99 change"],
                    [describe(r) for r in ranked[:2] + ranked[-2:]],
                )
            )
    text.append(
        "Three rotating rounds cover three of four possible starting positions. These ranges describe this run. A small difference or a single outlying round is weak evidence of a repeatable change."
    )
    text.append("## Qualification")
    counts = []
    for k in ("smoke-standard", "smoke-ft", "scored-standard", "scored-ft"):
        s = results["phases"][k]
        counts.append(
            [
                k,
                f"{s['qualified']}/{s['planned']}",
                *[f"{s[t]['http_200']:,}" for t in ("timed", "warmup")],
                *[
                    f"{s['timed'][key]:,} / {s['warmup'][key]:,}"
                    for key in ("non_200", "transport")
                ],
            ]
        )
    text.append(
        table(
            [
                "Phase",
                "Qualified",
                "Timed 200",
                "Warmup 200",
                "Other HTTP, timed / warmup",
                "Transport errors, timed / warmup",
            ],
            counts,
        )
    )
    excluded = [
        [
            r["python"],
            r["config"],
            r["framework"],
            r["route"],
            str(int(r["round"]) + 1),
            r["qualification_reasons"].replace("|", "/"),
        ]
        for r in samples
        if r["qualified"] != "true"
    ]
    if excluded:
        text.append(
            table(["Python", "CPUs", "Arm", "Route", "Round", "Exclusion"], excluded)
        )
    text.append(
        "The analyser checked every planned combination, process and CPU affinity, worker readiness, native library digests, Python build and live GIL state. Each warmup and timed run had to satisfy status, byte count and transport checks. The runner compared body hashes before and after load. Axum serialises the same small JSON object with a different key order and a separate expected digest. Client CPU at or above 85% excludes a sample. Excluding a sample removes only pairs that use it."
    )
    text.append(
        "The SSH progress feed stopped after 240 of 264 free-threaded samples. The client completed all 264. The controller reported exit 255 when the stalled connection was closed. A separate download matched the remote SHA-256 and the runner’s results file byte for byte. All 240 streamed samples matched the completed file exactly. The complete files passed the four phase checks, export checks and an independent recomputation of all 792 round pairs. [Recovery details](recovery.json)"
    )
    text.append("## What ran")
    s = meta["scored"]["3.14.7"]
    hw = s["hardware"]
    text.append(
        f"Google Cloud in {meta['teardown']['zone']} hosted a c3-standard-8 server ({hw['server']['cpu_model']}, four exposed cores, SMT off) and an e2-highcpu-16 load generator ({hw['client']['cpu_model']}, 16 CPUs) on a private network. The client used {s['oha']}. Each scored round used 1 second of warmup and 4 seconds of timing per cell with 16 or 64 persistent connections. Smoke checks used four connections on four cores for one second each of warmup and timing."
    )
    text.append(
        "Both Bessemer wheels report 1.0.0. The baseline came from PyPI. The candidate was built with maturin in release mode from the sources recorded in [6df9eeb](https://github.com/CodeHalwell/bessemer/commit/6df9eeb5680ab25b9a3e8a0b6ca4f381b3c952f9). The [109 build inputs](candidate-inputs.sha256) and [restoration script](restore_fixture.py) reproduce the measured archive. The harness derives from the earlier Axum study based on `678e318`. This comparison includes build and packaging differences."
    )
    text.append(
        "Standard CPython 3.14.7 ran with the GIL enabled and 3.14.7t with it disabled. Each Python server used one worker process per assigned core and Pydantic 2.14.4. FastAPI used Starlette 1.10.0, Uvicorn 0.55.0, uvloop 0.23.0 and httptools 0.9.0. Axum ran the same locked Rust 1.92.0 binary with Tokio 1.54.1 in both passes. It used a single process with one scheduler thread per assigned core. The CPU checksum runs in Python for both Python frameworks and in Rust for Axum. The I/O cases include event-loop timer behaviour."
    )
    t = meta["teardown"]
    assert not any(t["resources_remaining"].values())
    text.append(
        f"After teardown, independent inventory checks at {t['verified_at_utc']} found no remaining study instances, disks, firewall rules, subnets or networks."
    )
    text.append(
        "[Interactive comparison (download and open locally)](index.html) · [Full throughput and p99 matrix](matrix.md) · [Comparisons](comparison.csv) · [Round pairs](pairs.csv) · [Scored observations](samples.csv) · [Smoke observations](smoke.csv) · [Build and teardown evidence](provenance.json) · [Independent audit](audit.json) · [Reproduction](reproduction.md)"
    )
    return "\n\n".join(text) + "\n"


matrix = [
    "# Throughput and tail latency",
    "The candidate is the Bessemer development build. The 1.0.0 column is the PyPI release. Higher throughput and lower p99 are better. Values are medians. Comparisons use within-round ratios of the candidate to each other arm. A count in parentheses indicates fewer than three available pairs. A dash means there was no qualified result.",
]
for abi, label in abis.items():
    for n in (1, 4):
        matrix.extend(
            [
                f"## {label} Python {abi} · {n} server "
                + ("CPU" if n == 1 else "CPUs"),
                block(abi, n, "rps"),
                block(abi, n, "p99"),
            ]
        )
(root / "matrix.md").write_text("\n\n".join(matrix) + "\n")
(root / "report.md").write_text(report())
page = (root / "explorer.template").read_text()
page = page.replace(
    "__DATA__", json.dumps(rows, ensure_ascii=True).replace("<", r"\u003c")
)
page = page.replace("__LABELS__", json.dumps(labels))
(root / "index.html").write_text(page)
