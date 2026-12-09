"""Write the RC14 study overview from the validated public CSVs and provenance."""

import argparse
import csv
import json
from pathlib import Path
from statistics import median

ABIS = {"3.14.7": "Standard", "3.14.7t": "Free-threaded"}
ROUTES = {
    "json": "Small JSON",
    "items": "Typed path and query",
    "echo": "20-item typed echo",
    "echo-c16": "20-item typed echo, 16 clients",
    "cpu-inline": "Inline CPU checksum",
    "cpu-sync": "Sync CPU checksum",
    "large-echo": "1,000-item typed echo",
    "bytes": "256 KiB download",
    "models256": "256-model response",
    "models256-c16": "256-model response, 16 clients",
    "io": "Yielding I/O",
}

COUNT_FIELDS = (
    "qualified",
    "planned",
    "timed_http_200",
    "timed_non_200",
    "timed_transport",
    "warmup_http_200",
    "warmup_non_200",
    "warmup_transport",
)
METRICS = (
    "RC14 replies/s",
    "RC13 replies/s",
    "FastAPI replies/s",
    "RC14 vs RC13 throughput",
    "RC14 vs RC13 p99",
    "RC14 / FastAPI throughput",
)


def read_rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def percent(ratio):
    if ratio is None or ratio == "":
        return "—"
    value = round((float(ratio) - 1) * 100, 1)
    return f"{value:+.1f}%" if value else "0.0%"


def table_row(*cells):
    return "| " + " | ".join(map(str, cells)) + " |"


def comparison_table(title, first_column, second_column, entries):
    lines = [
        title,
        "",
        table_row(first_column, second_column, *METRICS),
        table_row("---", *(["---:"] * (len(METRICS) + 1))),
    ]
    for first, second, case in entries:
        rates = [case[f"{role}_rps"] for role in ("rc14", "rc13", "fastapi")]
        fastapi_ratio = case["rc14_fastapi_rps_ratio"]
        lines.append(
            table_row(
                first,
                second,
                *(f"{float(rate):,.0f}" if rate else "—" for rate in rates),
                percent(case["rc14_rc13_rps_ratio"]),
                percent(case["rc14_rc13_p99_ratio"]),
                f"{float(fastapi_ratio):.2f}×" if fastapi_ratio else "—",
            )
        )
    return lines


def phase_counts(provenance, phase):
    counts = [
        count for abi in provenance[phase].values() for count in abi["counts"].values()
    ]
    return {field: sum(int(count[field]) for count in counts) for field in COUNT_FIELDS}


def verified_zone(receipt):
    kinds = {"instances", "disks", "firewall-rules", "networks subnets", "networks"}
    if not receipt or not receipt.get("zone"):
        raise ValueError("The overview needs provenance rendered with --allocation")
    remaining = receipt["resources_remaining"]
    if remaining.keys() != kinds or any(count != 0 for count in remaining.values()):
        raise ValueError(
            "The teardown receipt must show zero resources in every category"
        )
    return receipt["zone"]


def release_changes(cases, paired):
    lines = ["## Release changes across the paired rounds", ""]
    for abi, label in ABIS.items():
        four = [row for row in paired if row["python"] == abi and row["workers"] == "4"]
        if not four:
            continue
        largest = max(four, key=lambda row: abs(float(row["rc14_rc13_rps_ratio"]) - 1))
        workload = ROUTES[largest["workload"]]
        lines.extend(
            [
                (
                    f"For {label.lower()} Python, **{workload}** had the largest four-worker throughput "
                    f"change. RC14 differed from RC13 by {percent(largest['rc14_rc13_rps_ratio'])} "
                    f"at the paired median, with individual rounds from {percent(largest['rc14_rc13_rps_min'])} "
                    f"to {percent(largest['rc14_rc13_rps_max'])}. The paired median p99 latency changed "
                    f"by {percent(largest['rc14_rc13_p99_ratio'])}."
                ),
                "",
            ]
        )
    models = cases["3.14.7t", 1, "models256-c16"]
    standard_echo = cases["3.14.7", 4, "large-echo"]
    ft_echo = cases["3.14.7t", 1, "large-echo"]
    ft_bytes = cases["3.14.7t", 1, "bytes"]
    lines.extend(
        [
            (
                f"With one free-threaded worker and 16 clients, the 256-model response’s throughput "
                f"changed by {percent(models['rc14_rc13_rps_ratio'])} against RC13 (round range "
                f"{percent(models['rc14_rc13_rps_min'])} to {percent(models['rc14_rc13_rps_max'])})."
            ),
            "",
            (
                f"The 1,000-item echo’s p99 latency changed by {percent(standard_echo['rc14_rc13_p99_ratio'])} "
                f"with four standard workers and by {percent(ft_echo['rc14_rc13_p99_ratio'])} with one "
                f"free-threaded worker. For the one-worker free-threaded 256 KiB download, p99 changed by "
                f"{percent(ft_bytes['rc14_rc13_p99_ratio'])} (round range {percent(ft_bytes['rc14_rc13_p99_min'])} "
                f"to {percent(ft_bytes['rc14_rc13_p99_max'])})."
            ),
        ]
    )
    return lines


def capacity_table(capacity):
    rounds = {
        (row["python"], row["route"], row["framework"], int(row["round"])): row
        for row in capacity
    }
    if len(rounds) != len(capacity) or len(capacity) != 16:
        raise ValueError("Expected 16 distinct capacity observations")
    lines = [
        "## Four workers at 256 connections",
        "",
        (
            "Each capacity workload ran for two rounds per Python build with 256 persistent "
            "connections. Throughput and p99 changes use the median of the two within-round "
            "ratios. CPU time is the median across rounds of total worker CPU time per successful reply."
        ),
        "",
        table_row(
            "Python",
            "Workload",
            "RC14 vs RC13 throughput",
            "RC14 vs RC13 p99",
            "Worker CPU µs/reply, RC14 / RC13",
        ),
        table_row("---", "---", "---:", "---:", "---:"),
    ]
    for abi, label in ABIS.items():
        for route in ("json", "items"):
            candidate = [rounds[abi, route, "rc14", index] for index in (1, 2)]
            baseline = [rounds[abi, route, "rc13", index] for index in (1, 2)]
            changes = [
                percent(
                    median(
                        float(a[field]) / float(b[field])
                        for a, b in zip(candidate, baseline, strict=True)
                    )
                )
                for field in ("ok_rps", "p99_ms")
            ]
            cpu = [
                median(float(row["worker_total_us_per_reply"]) for row in group)
                for group in (candidate, baseline)
            ]
            lines.append(
                table_row(
                    label,
                    ROUTES[route],
                    *changes,
                    " / ".join(f"{value:.2f}" for value in cpu),
                )
            )
    complete = sum(row["complete_socket_pool"].lower() == "true" for row in capacity)
    lines.extend(
        [
            "",
            (
                f"The midpoint worker census accounted for all 256 connections in {complete} "
                f"of {len(capacity)} observations. The per-worker counts and CPU measurements "
                "are in [capacity.csv](capacity.csv)."
            ),
        ]
    )
    return lines


def write_overview(root):
    provenance = json.loads((root / "provenance.json").read_text(encoding="utf-8"))
    zone = verified_zone(provenance.get("teardown"))
    capacity_teardown = provenance.get("capacity_teardown")
    capacity_zone = (
        verified_zone(capacity_teardown) if capacity_teardown is not None else None
    )
    hardware = provenance["scored"]["3.14.7"]["hardware"]
    rows = read_rows(root / "comparison.csv")
    cases = {(row["python"], int(row["workers"]), row["workload"]): row for row in rows}
    expected = {
        (abi, workers, route) for abi in ABIS for workers in (1, 4) for route in ROUTES
    }
    if set(cases) != expected or len(rows) != len(expected):
        raise ValueError(
            "Expected 44 distinct workload, worker count and Python build combinations"
        )
    paired = [row for row in rows if row["rc14_rc13_rps_ratio"]]
    near = sum(abs(float(row["rc14_rc13_rps_ratio"]) - 1) <= 0.03 for row in paired)
    totals = {
        phase: phase_counts(provenance, phase)
        for phase in ("smoke", "scored", "capacity")
    }
    scored = totals["scored"]
    lines = [
        "# Bessemer RC14, RC13 and FastAPI on GCP Linux",
        "",
        (
            "The published RC14 and RC13 wheels and FastAPI 0.165.0 served 11 HTTP/1.1 workloads "
            "on standard CPython 3.14.7 and free-threaded CPython 3.14.7t. "
            f"The scored runs qualified {scored['qualified']} of {scored['planned']} samples, "
            f"with {scored['timed_http_200']:,} timed HTTP 200 responses, "
            f"{scored['timed_non_200']:,} other HTTP responses and {scored['timed_transport']:,} transport errors."
        ),
        "",
        (
            f"RC14’s median within-round throughput ratio was within 3% of parity with RC13 "
            f"in {near} of {len(paired)} fully paired cases. The scored matrix covers {len(expected)} "
            "combinations of Python build, worker count and workload. Scored throughput and p99 "
            "comparisons use the median of three within-round ratios. Absolute rates are the "
            "median successful replies per second across rounds."
        ),
        "",
    ]
    lines.extend(
        comparison_table(
            "## Typed path and query",
            "Python",
            "Workers",
            (
                (label, workers, cases[abi, workers, "items"])
                for workers in (1, 4)
                for abi, label in ABIS.items()
            ),
        )
    )
    lines.extend(
        [
            "",
            *release_changes(cases, paired),
            "",
            "## Four pinned workers",
            "",
            (
                "Negative p99 changes mean lower tail latency. The lines in the figure span "
                "the three observed round-by-round changes."
            ),
            "",
            "![RC14 versus RC13 four-worker throughput and p99 with observed round ranges](rc14-vs-rc13-four-workers.png)",
        ]
    )
    for abi, label in ABIS.items():
        entries = (
            (name, cases[abi, 4, route]["clients"], cases[abi, 4, route])
            for route, name in ROUTES.items()
        )
        lines.extend(
            [
                "",
                *comparison_table(
                    f"### {label} Python", "Workload", "Clients", entries
                ),
            ]
        )
    abi_rows = {
        row["workload"]: row
        for row in read_rows(root / "abi-comparison.csv")
        if row["workers"] == "4"
    }
    lines.extend(
        [
            "",
            "## Free-threaded versus standard RC14",
            "",
            (
                "Each Python build ran in its own pass on the same hosts. These comparisons "
                "use the ratio of the two pass medians."
            ),
            "",
            table_row(
                "Four-worker workload",
                "Free-threaded vs standard throughput",
                "Free-threaded vs standard p99",
            ),
            table_row("---", "---:", "---:"),
        ]
    )
    for route in ("json", "items", "large-echo", "models256", "cpu-sync"):
        row = abi_rows[route]
        lines.append(
            table_row(
                ROUTES[route],
                percent(row["rc14_rps_ft_over_standard"]),
                percent(row["rc14_p99_ms_ft_over_standard"]),
            )
        )
    lines.extend(
        [
            "",
            *capacity_table(read_rows(root / "capacity.csv")),
            "",
            "## Qualification and method",
            "",
            table_row(
                "Phase",
                "Qualified / planned",
                "Timed HTTP 200s",
                "Warmup HTTP 200s",
                "Other HTTP replies, timed / warmup",
                "Transport errors, timed / warmup",
            ),
            table_row("---", "---:", "---:", "---:", "---:", "---:"),
        ]
    )
    for phase, count in totals.items():
        lines.append(
            table_row(
                phase.capitalize(),
                f"{count['qualified']} / {count['planned']}",
                f"{count['timed_http_200']:,}",
                f"{count['warmup_http_200']:,}",
                f"{count['timed_non_200']:,} / {count['warmup_non_200']:,}",
                f"{count['timed_transport']:,} / {count['warmup_transport']:,}",
            )
        )
    lines.extend(
        [
            "",
            (
                f"The scored runs used a c3-standard-8 server with {hardware['server']['cpus']} exposed CPUs "
                f"and one thread per core ({hardware['server']['cpu_model']}). A separate e2-highcpu-16 client "
                f"({hardware['client']['cpu_model']}) generated traffic in {zone}. "
                "Each scored round used a one-second warmup and four seconds of timed traffic, with "
                "16 or 64 connections depending on the workload."
            ),
        ]
    )
    if capacity_zone:
        lines.extend(
            [
                "",
                f"The two capacity phases used a separate server and client in {capacity_zone}.",
            ]
        )
    lines.extend(
        [
            "",
            (
                "FastAPI ran with Uvicorn 0.55.0, uvloop 0.23.0 and httptools 0.9.0. The study used Pydantic "
                "2.14.4 and oha 1.16.0. The harness checked worker readiness, live GIL state, response "
                "bodies and the installed native library. All four Linux wheels matched their published "
                "PyPI hashes. RC13 was remeasured alongside RC14 in this study."
            ),
            "",
            (
                "The live GCP inventory identified the benchmark VMs, disks, firewall rules, subnet and network. "
                "Independent post-run queries verified their removal."
            ),
            "",
            "- [Complete throughput and p99 matrix, including one worker](matrix.md)",
            "- [Paired comparisons and observed round ranges](comparison.csv), [all scored observations](samples.csv) and [direct Python-build comparisons](abi-comparison.csv)",
            "- [Worker CPU and socket census](capacity.csv), [provenance and teardown receipts](provenance.json), [wheel inventory](published-wheel-inventory.json) and [reproduction guide](reproduction.md)",
        ]
    )
    (root / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "results", type=Path, help="directory containing the validated public results"
    )
    write_overview(parser.parse_args().results)
