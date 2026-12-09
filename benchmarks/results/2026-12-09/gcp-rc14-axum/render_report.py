"""Render qualified two-host measurements for the published RC14, FastAPI and Axum study."""

from itertools import product

ROUTE_NAMES = {
    "json": "Small JSON",
    "items": "Typed path and query",
    "echo": "20-item typed echo",
    "echo-c16": "20-item typed echo (16 clients)",
    "cpu-inline": "Inline CPU checksum",
    "cpu-sync": "Sync CPU checksum",
    "large-echo": "1,000-item typed echo",
    "bytes": "256 KiB download",
    "models256": "256-model response",
    "models256-c16": "256-model response (16 clients)",
    "io": "Yielding I/O",
}
ABI_NAMES = {
    "3.14.7": "Standard CPython 3.14.7",
    "3.14.7t": "Free-threaded CPython 3.14.7t",
}
FRAMEWORK_NAMES = {"rc14": "Bessemer RC14", "fastapi": "FastAPI", "axum": "Axum"}


def fraction(value, places=2):
    return f"{value:.{places}f}×" if value is not None else "—"


def integer(value):
    return f"{value:,}" if value is not None else "unavailable"


def table(headers):
    return [
        "| " + " | ".join(headers) + " |",
        "| --- |" + " ---: |" * (len(headers) - 1),
    ]


def line(*cells):
    return "| " + " | ".join(str(c) for c in cells) + " |"


def total_counts(phase):
    rows = [arm for s in phase.values() for arm in s["counts"].values()]
    fields = (
        "qualified",
        "planned",
        "timed_http_200",
        "warmup_http_200",
        "timed_non_200",
        "warmup_non_200",
        "timed_transport",
        "warmup_transport",
    )
    return {
        name: sum(r[name] for r in rows)
        if all(r[name] is not None for r in rows)
        else None
        for name in fields
    }


def qpair(row, pair, field, places=2):
    n = row[pair + "_pairs"]
    value = fraction(row[f"{pair}_{field}_ratio"], places)
    return value if n == 3 else f"{value} ({n}/3)"


def matrix_report(matrix, samples, roles):
    headers = [
        "Workload",
        "Clients",
        *FRAMEWORK_NAMES.values(),
        "RC14 / FastAPI",
        "RC14 / Axum",
        "FastAPI / Axum",
    ]
    out = [
        "# Full RC14, FastAPI and Axum matrix",
        "",
        "Each framework cell gives median successful replies/s, median round p99 in milliseconds, and qualified/planned rounds. Each pair cell gives its median within-round throughput ratio, median within-round p99 ratio, and qualifying pair count. Higher throughput and lower latency are faster. Every pair uses its own jointly qualified rounds.",
        "",
        "The Axum binary is identical across the two passes. The Python build names describe Bessemer and FastAPI.",
        "",
    ]
    by = {(r["python"], r["workers"], r["workload"]): r for r in matrix}
    for abi, label in ABI_NAMES.items():
        for workers in (1, 4):
            out.extend(
                [
                    f"## {label} · {workers} server {'CPU' if workers == 1 else 'CPUs'}",
                    "",
                    *table(headers),
                ]
            )
            for route, name in ROUTE_NAMES.items():
                row = by[abi, workers, route]
                cells = [name, row["clients"]]
                for role in roles.values():
                    n = row[role + "_qualified"]
                    rate_latency = (
                        f"{row[role + '_rps']:,.0f} / {row[role + '_p99_ms']:.3f}"
                        if n
                        else "—"
                    )
                    cells.append(f"{rate_latency} ({n}/{row[role + '_planned']})")
                for pair in ("rc14_fastapi", "rc14_axum", "fastapi_axum"):
                    cells.append(
                        f"{fraction(row[pair + '_rps_ratio'], 3)} / {fraction(row[pair + '_p99_ratio'], 3)} ({row[pair + '_pairs']}/3)"
                    )
                out.append(line(*cells))
            out.append("")
    out += ["## Excluded scored observations", ""]
    excluded = [r for r in samples if r["qualified"] == "false"]
    if excluded:
        out += table(
            [
                "CPython pass",
                "Server CPUs",
                "Workload",
                "Framework",
                "Round (1–3)",
                "Reason",
            ]
        )
        out.extend(
            line(
                r["python"],
                r["workers"],
                r["route"],
                r["framework"],
                r["round"] + 1,
                r["qualification_reasons"].replace(" | ", ", "),
            )
            for r in excluded
        )
    else:
        out.append("All 396 scored observations qualified.")
    out += [
        "",
        "Per-round observations include both timed and warmup counts. [Scored observations](samples.csv) · [Smoke observations](smoke.csv) · [Paired ratios by round](pairs.csv) · [All pair medians and ranges](comparison.csv)",
    ]
    return "\n".join(out) + "\n"


def write_reports(output, provenance, matrix, samples, roles):
    (output / "matrix.md").write_text(matrix_report(matrix, samples, roles))
    by = {(r["python"], r["workers"], r["workload"]): r for r in matrix}
    stages = {k: total_counts(provenance[k]) for k in ("smoke", "scored")}
    scored = stages["scored"]
    meta = provenance["scored"]["3.14.7"]
    builds = meta["builds"]
    axum = builds["axum"]
    hardware = meta["hardware"]
    receipt = provenance["teardown"]
    out = [
        "# Published Bessemer RC14, FastAPI and native Axum on GCP",
        "",
        f"Bessemer 1.0.0rc14, FastAPI {builds['fastapi']['versions']['fastapi']} and native Rust Axum {axum['axum_version']} served the same 11 HTTP/1.1 workloads. {scored['qualified']} of {scored['planned']} scored observations qualified. The timed runs recorded {integer(scored['timed_http_200'])} HTTP 200 replies, {integer(scored['timed_non_200'])} other HTTP replies and {integer(scored['timed_transport'])} transport errors, counting every recorded round.",
        "",
    ]

    def with_range(abi, workers, route, places=3):
        case = by[abi, workers, route]
        if not case["rc14_axum_pairs"]:
            return "unavailable (0/3 pairs)"
        return (
            f"{qpair(case, 'rc14_axum', 'rps', places)} "
            f"(observed {fraction(case['rc14_axum_rps_min'], places)}–{fraction(case['rc14_axum_rps_max'], places)})"
        )

    out += [
        f"On typed path/query with one server CPU, Bessemer delivered {qpair(by['3.14.7', 1, 'items'], 'rc14_fastapi', 'rps')} FastAPI throughput and {with_range('3.14.7', 1, 'items')} Axum throughput on standard Python. The free-threaded pass measured {qpair(by['3.14.7t', 1, 'items'], 'rc14_fastapi', 'rps')} FastAPI and {with_range('3.14.7t', 1, 'items')} Axum throughput.",
        "",
        f"With four server CPUs, the 20-item typed JSON echo delivered {with_range('3.14.7', 4, 'echo')} Axum throughput on standard Python and {with_range('3.14.7t', 4, 'echo')} on free-threaded Python. The inline integer checksum, which runs in Python for Bessemer and in compiled Rust for Axum, delivered {with_range('3.14.7', 4, 'cpu-inline', 4)} and {with_range('3.14.7t', 4, 'cpu-inline', 4)}, respectively.",
        "",
    ]
    out += [
        "## Typed path and query",
        "",
        "Ratios are medians of within-round comparisons. Throughput counts HTTP 200 replies per second. The p99 ratio divides Bessemer latency by Axum latency. The brackets in the last column show the lowest and highest observed within-round throughput ratios.",
        "",
        *table(
            [
                "Python pass",
                "Server CPUs",
                "RC14 replies/s",
                "FastAPI replies/s",
                "Axum replies/s",
                "RC14 / FastAPI throughput",
                "RC14 / Axum p99",
                "RC14 / Axum throughput [range]",
            ]
        ),
    ]
    for n, abi in product((1, 4), ABI_NAMES):
        row = by[abi, n, "items"]
        cells = [
            abi,
            n,
            *[
                f"{row[role + '_rps']:,.0f}" if row[role + "_qualified"] else "—"
                for role in roles.values()
            ],
        ]
        ranged = (
            f"{qpair(row, 'rc14_axum', 'rps')} [{fraction(row['rc14_axum_rps_min'])}–{fraction(row['rc14_axum_rps_max'])}]"
            if row["rc14_axum_pairs"]
            else "— (0/3)"
        )
        out.append(
            line(
                *cells,
                qpair(row, "rc14_fastapi", "rps"),
                qpair(row, "rc14_axum", "p99"),
                ranged,
            )
        )
    out += [
        "",
        "![Bessemer RC14 versus native Axum throughput and p99 ratios on one and four CPUs in the standard and free-threaded Python passes](rc14-vs-axum.png)",
        "",
        "## Four server CPUs",
        "",
        "The absolute rates are medians across each framework’s qualified observations. A ratio based on fewer than three paired rounds shows its pair count. Lower p99 ratios mean lower tail latency.",
        "",
    ]
    for abi, label in ABI_NAMES.items():
        out += [
            f"### {label}",
            "",
            *table(
                [
                    "Workload",
                    "Clients",
                    "RC14 replies/s",
                    "FastAPI replies/s",
                    "Axum replies/s",
                    "RC14 / FastAPI throughput",
                    "RC14 / Axum throughput",
                    "RC14 / Axum p99",
                ]
            ),
        ]
        for route, name in ROUTE_NAMES.items():
            row = by[abi, 4, route]
            out.append(
                line(
                    name,
                    row["clients"],
                    *[
                        f"{row[role + '_rps']:,.0f}"
                        if row[role + "_qualified"]
                        else "—"
                        for role in roles.values()
                    ],
                    qpair(row, "rc14_fastapi", "rps"),
                    qpair(row, "rc14_axum", "rps"),
                    qpair(row, "rc14_axum", "p99"),
                )
            )
        out.append("")
    out += [
        "The 20-item typed echo returns 1,133 bytes. The 1,000-item echo sends 69,403 request bytes and returns 60,403 bytes, and all three 256-model responses contain 14,885 bytes. The binary fixture sends 262,144 bytes per reply. The inline CPU case executes on the request thread, while the sync case uses the framework’s blocking-worker path. The yielding I/O route requests a one-millisecond sleep. Python’s event-loop timer and Tokio’s timer contribute to that comparison.",
        "",
        "## Qualification and environment",
        "",
        *table(
            [
                "Phase",
                "Qualified / planned",
                "Timed HTTP 200s",
                "Warmup HTTP 200s",
                "Other HTTP replies (timed / warmup)",
                "Transport errors (timed / warmup)",
            ]
        ),
    ]
    for stage, c in stages.items():
        out.append(
            line(
                stage.capitalize(),
                f"{c['qualified']} / {c['planned']}",
                integer(c["timed_http_200"]),
                integer(c["warmup_http_200"]),
                integer(c["timed_non_200"]) + " / " + integer(c["warmup_non_200"]),
                integer(c["timed_transport"]) + " / " + integer(c["warmup_transport"]),
            )
        )
    out += [
        "",
        f"The dedicated server exposed {hardware['server']['cpus']} CPUs ({hardware['server']['cpu_model']}). The separate load generator exposed {hardware['client']['cpus']} ({hardware['client']['cpu_model']}) and ran {meta['oha']}. Each smoke pass used one round, four server CPUs and four connections, with one second each of warmup and timed traffic. Each scored case rotated the three arms across three rounds, with one second of warmup and four seconds of timed traffic. Scored requests used 16 or 64 persistent connections depending on workload.",
        "",
        f"Bessemer used the published x86-64 Linux wheel for each CPython 3.14.7 build. FastAPI ran with Uvicorn {builds['fastapi']['versions']['uvicorn']}, uvloop {builds['fastapi']['versions']['uvloop']} and httptools {builds['fastapi']['versions']['httptools']}. Both Python arms used Pydantic {builds['rc14']['versions']['pydantic']} with the GIL enabled on standard Python and disabled on the free-threaded build. Axum used one release-mode, Cargo-locked Rust binary across both passes, built with {axum['rustc']} and Tokio {axum['tokio_version']}.",
        "",
        "The Python servers ran one worker process per assigned CPU. Axum used one process with one Tokio worker thread per assigned CPU. The analyzer checked affinity, readiness, live identities, Python GIL state, and the Axum executable and worker-thread set. Before and after each sample, the harness checked the response body. Axum’s small JSON response has the same keys and values in a different key order, with a separately verified digest. Timed and warmup response byte counts must match the successful reply count times the expected body size.",
        "",
        "A sample qualifies only with usable counters and timing, the expected body and runtime observations, and load-generator CPU utilization below 85%. Each comparison pairs the same round number in its two arms. An excluded third-arm observation leaves the comparison between the other two eligible arms usable. Source and build digests, environment details and all-round totals are in [provenance.json](provenance.json).",
    ]
    if receipt:
        stats = receipt["machine_shapes"]
        out += [
            "",
            f"The GCP allocation used a {stats['server']['machine_type']} server and {stats['client']['machine_type']} client in {receipt['zone']}. Independent verification at {receipt['verified_at_utc']} found zero remaining study VMs, disks, firewall rules, subnets or networks.",
        ]
    out += [
        "",
        "[Full throughput and p99 matrix](matrix.md) · [Aggregate comparisons and observed ranges](comparison.csv) · [Per-round pairs](pairs.csv) · [Scored observations](samples.csv) · [Smoke observations](smoke.csv) · [Reproduction guide](reproduction.md)",
    ]
    (output / "report.md").write_text("\n".join(out) + "\n")
