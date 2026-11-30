"""Audit two completed candidate comparison phases and render publishable results."""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from hashlib import sha256
from itertools import product
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "benchmarks/compare"))
sys.path.insert(0, str(ROOT / "benchmarks/compare/remote"))
from inspect_install import COMMON, FASTAPI
from measurement import counts, finite, measurement_reasons
from run_compare import CLIENT_BOUND, LARGE_ECHO, ROUTES

CONFIGS = {"1-core": 1, "4-core": 4}
ROLES = {
    "bessemer-candidate": "candidate",
    "bessemer-main": "main",
    "fastapi-standard": "fastapi",
}
LABELS = {
    "3.14.7": "Standard CPython 3.14.7",
    "3.14.7t": "Free-threaded CPython 3.14.7t",
}
BODY_BYTES = {
    "json": 22,
    "items": 18,
    "echo": 1133,
    "echo-c16": 1133,
    "cpu-inline": 19,
    "cpu-sync": 19,
    "large-echo": 60403,
    "bytes": 262144,
    "models256": 14885,
    "models256-c16": 14885,
    "io": 11,
}
PAIRS = {
    "candidate_main": ("candidate", "main"),
    "candidate_fastapi": ("candidate", "fastapi"),
    "main_fastapi": ("main", "fastapi"),
}


def check(condition, message):
    if not condition:
        raise ValueError(message)


def digest(value, size=64):
    return (
        isinstance(value, str)
        and len(value) == size
        and re.fullmatch("[0-9a-f]+", value)
    )


def read_json(path):
    return json.loads(path.read_text())


def same_runtime(receipt, abi):
    free_threaded = abi.endswith("t")
    return (
        receipt.get("python_version") == abi.removesuffix("t")
        and receipt.get("free_threaded") is free_threaded
        and receipt.get("gil_enabled") is not free_threaded
        and type(receipt.get("gil_enabled")) is bool
        and receipt.get("jit_enabled") is False
    )


def verify_build(directory, build):
    abi = build["python"]
    check(abi in LABELS, "Unexpected Python ABI")
    check(
        build["rustc"].startswith("rustc 1.92.0 ")
        and build["maturin"] == "maturin 1.16.0",
        "Candidate toolchain mismatch",
    )
    builds = build["roles"]
    check(set(builds) == set(ROLES.values()), "Missing installed role")
    for role, receipt in builds.items():
        check(same_runtime(receipt, abi), f"Installed interpreter mismatch for {role}")
        expected = COMMON | (
            FASTAPI
            if role == "fastapi"
            else {"bessemer": receipt["versions"]["bessemer"]}
        )
        check(receipt["versions"] == expected, f"Dependency mismatch for {role}")
        freeze = (directory / f"python-packages-{role}.txt").read_text().splitlines()
        expected_freeze = {
            f"{name}=={version}"
            for name, version in expected.items()
            if name != "bessemer"
        }
        if role != "fastapi":
            wheel_paths = [
                line.removeprefix("bessemer @ ")
                for line in freeze
                if line.startswith("bessemer @ ")
            ]
            check(len(wheel_paths) == 1, f"Missing direct installation for {role}")
            wheel = urlsplit(wheel_paths[0])
            check(
                wheel.scheme == "file"
                and Path(wheel.path).name == receipt["wheel_filename"],
                f"Wheel filename mismatch for {role}",
            )
            check(
                digest(receipt["native_sha256"]) and digest(receipt["wheel_sha256"]),
                f"Wheel digest mismatch for {role}",
            )
            expected_freeze.add("bessemer @ " + wheel_paths[0])
        check(
            set(freeze) == expected_freeze, f"Unexpected installed packages for {role}"
        )
    tag = "cp314t" if abi.endswith("t") else "cp314"
    for role in ("candidate", "main"):
        receipt = builds[role]
        package = receipt["versions"]["bessemer"]
        check(
            receipt["wheel_filename"]
            == f"bessemer-{package}-cp314-{tag}-linux_x86_64.whl"
            and receipt["wheel_url"] is None,
            f"Source-built {role} wheel ABI or platform mismatch",
        )
    return builds


def verify_source(source, builds, *, full_matrix=True):
    check(source["prepare_only"] is False, "Expected a timed comparison phase")
    for field in ("bundle_sha256", "candidate_source_sha256", "main_source_sha256"):
        check(digest(source[field]), "Invalid source digest")
    check(digest(source["source_commit"], 40), "Missing harness base revision")
    check(
        all(digest(commit, 40) for commit in source["build_commits"].values())
        and set(source["build_commits"]) == {"candidate", "main"},
        "Missing compared revisions",
    )
    check(
        not full_matrix
        or source["build_commits"]["candidate"] != source["build_commits"]["main"],
        "A scored comparison requires distinct candidate and baseline revisions",
    )
    for role in ("candidate", "main"):
        check(
            builds[role]["commit"] == source["build_commits"][role]
            and builds[role]["source_sha256"] == source[f"{role}_source_sha256"],
            f"{role} source and installed build receipts disagree",
        )
    verified = []
    for name, expected in source["files"].items():
        path = (ROOT / name).resolve()
        check(
            path.is_relative_to(ROOT / "benchmarks/compare")
            and sha256(path.read_bytes()).hexdigest() == expected,
            "Harness source validation failed",
        )
        verified.append(path)
    expected_paths = sorted(
        path
        for path in (ROOT / "benchmarks/compare").rglob("*")
        if path.suffix in (".py", ".sh") and path.is_file() and not path.is_symlink()
    )
    check(sorted(verified) == expected_paths, "Incomplete harness source manifest")


def verify_settings(meta, abi, builds, *, full_matrix=True):
    settings = meta["settings"]
    host = meta["server"]
    check(
        meta["mode"] == "two-machine"
        and host["hostname"] != meta["client"]["hostname"],
        "Expected a two-machine benchmark",
    )
    check(same_runtime(host, abi), "Controller Python or GIL state mismatch")
    check(meta["client"]["oha"] == "oha 1.16.0", "Unexpected load generator build")
    check(
        host["native_artifacts"]
        == {
            framework: builds[ROLES[framework]]["native_sha256"]
            for framework in ("bessemer-candidate", "bessemer-main")
        },
        "Controller artifact receipts mismatch",
    )
    check(
        host["versions"]["bessemer"] == builds["candidate"]["versions"]["bessemer"]
        and host["baseline_versions"]["bessemer"]
        == builds["main"]["versions"]["bessemer"]
        and host["fastapi_versions"]["fastapi"] == FASTAPI["fastapi"],
        "Controller version receipts mismatch",
    )
    for field, expected in (
        ("configs", CONFIGS),
        ("routes", ROUTES),
        ("frameworks", ROLES),
    ):
        values = settings[field].split(",")
        check(
            len(values) == len(set(values))
            and set(values) <= set(expected)
            and (not full_matrix or set(values) == set(expected)),
            f"Unexpected {field} in measurement settings",
        )
    for field in ("rounds", "duration", "warmup", "connections"):
        check(type(settings[field]) is int and settings[field] > 0, f"Invalid {field}")
    check(
        settings["check_bodies"] is True and settings["wait_all_workers"] is True,
        "Expected body checks and all-worker readiness",
    )
    check(
        "large-echo" not in settings["routes"].split(",")
        or settings["large_echo_input"]
        == {"bytes": len(LARGE_ECHO), "sha256": sha256(LARGE_ECHO).hexdigest()},
        "Large typed echo fixture mismatch",
    )
    check(
        all(
            route in ROUTES and type(value) is int and value > 0
            for route, value in settings["route_connections"].items()
        ),
        "Invalid route connections",
    )
    return settings


def verify_command(observation, route, duration, connections, client_threads):
    method, path, body = ROUTES[route]
    command = observation["command"]
    url = urlsplit(command[-1])

    def option(flag):
        return command[command.index(flag) + 1]

    destination = url.path + (f"?{url.query}" if url.query else "")
    check(
        url.scheme == "http"
        and destination == path
        and option("-m") == method
        and option("-z") == f"{duration}s"
        and int(option("-c")) == connections
        and int(option("--worker-threads")) == client_threads
        and {"--wait-ongoing-requests-after-deadline", "--disable-compression"}
        <= set(command),
        "Load command differs from the configured measurement",
    )
    if route == "large-echo":
        check(
            option("-D").endswith(".large-echo"),
            "Missing large typed echo request body",
        )
    elif body:
        check(option("-d").encode() == body, "Typed echo request body mismatch")
    return url.hostname


def worker_pids(row, expected):
    startup = row["worker_startup"]
    observed = startup["observed_ready_pids"]
    check(
        startup["all_workers_observed"] is True
        and startup["expected_workers"] == expected
        and len(observed) == expected
        and len(set(observed)) == expected
        and all(type(pid) is int and pid > 0 for pid in observed)
        and 0 < startup["first_health_elapsed_ns"] <= startup["gate_elapsed_ns"],
        "Incomplete all-worker readiness receipt",
    )
    return set(observed)


def audit_row(row, abi, build, settings, client_threads):
    route = row["route"]
    framework = row["framework"]
    role = ROLES[framework]
    connections = settings["route_connections"].get(route, settings["connections"])
    label = f"{row['config']}/{route}/{role}/round-{row['round'] + 1}"
    check(row["connections"] == connections, f"Unexpected connection count for {label}")
    receipt = build[role]
    runtime_version = receipt["versions"][
        "fastapi" if role == "fastapi" else "bessemer"
    ]
    pids = worker_pids(row, CONFIGS[row["config"]])
    reasons = []
    for name in ("runtime_before", "runtime_after"):
        live = row[name]
        check(
            same_runtime(live, abi) and live["framework_version"] == runtime_version,
            f"Live runtime mismatch for {label}",
        )
        if role == "fastapi":
            check(
                live["event_loop"] == "uvloop",
                f"FastAPI event loop mismatch for {label}",
            )
        else:
            check(
                live["native_sha256"] == receipt["native_sha256"],
                f"Native extension mismatch for {label}",
            )
        if live["pid"] not in pids:
            reasons.append("worker PID changed after readiness")
    expected_bytes = BODY_BYTES[route]
    before_body = row["body_before"]
    if before_body["bytes"] != expected_bytes or not digest(before_body["sha256"]):
        reasons.append("response fixture observation invalid")
    if row.get("body_after") != before_body:
        reasons.append("response fixture changed or could not be read")
    hosts = set()
    for label, obs, seconds in (
        ("timed", row, settings["duration"]),
        ("warmup", row["warmup"], settings["warmup"]),
    ):
        hosts.add(verify_command(obs, route, seconds, connections, client_threads))
        errors = measurement_reasons(obs)
        if (
            not errors
            and obs.get("response_body_bytes")
            != obs["successful_responses"] * expected_bytes
        ):
            errors.append("response body byte count mismatch")
        reasons.extend(f"{label} {reason}" for reason in errors)
    if not finite(row.get("p99_ms")) or row["p99_ms"] <= 0:
        reasons.append("missing positive timed p99")
    if not finite(row.get("server_cpu")) or not 0 <= row["server_cpu"] <= 1:
        reasons.append("server CPU observation unavailable")
    if (
        not finite(row.get("client_cpu"))
        or not 0 <= row["client_cpu"] < CLIENT_BOUND
        or row.get("client_bound") is not False
    ):
        reasons.append("client CPU unavailable or at least 85% busy")
    # Runner error messages may include private addresses. Recompute common
    # reasons above and preserve any other exclusion as a fixed-purpose label.
    if (
        row.get("eligible") is not True or row.get("eligibility_reasons")
    ) and not reasons:
        reasons.append("runner marked the sample ineligible")
    return tuple(dict.fromkeys(reasons)), hosts


def audit_phase(directory, *, full_matrix=True):
    build = read_json(directory / "build-receipt.json")
    abi = build["python"]
    builds = verify_build(directory, build)
    source = read_json(directory / "source.json")
    verify_source(source, builds, full_matrix=full_matrix)
    raw = read_json(directory / "raw.json")
    meta = raw["meta"]
    settings = verify_settings(meta, abi, builds, full_matrix=full_matrix)
    client_cpus = settings["client_cpus"]
    check(client_cpus is None, "Expected the load generator to use every client CPU")
    client_threads = meta["client"]["cpus"]
    expected = set(
        product(
            settings["configs"].split(","),
            settings["routes"].split(","),
            settings["frameworks"].split(","),
            range(settings["rounds"]),
        )
    )
    samples = {}
    hosts = set()
    for row in raw["samples"]:
        key = (row["config"], row["route"], row["framework"], row["round"])
        check(
            type(row["round"]) is int and key in expected and key not in samples,
            "Unexpected or duplicate sample",
        )
        reasons, destinations = audit_row(row, abi, builds, settings, client_threads)
        samples[key] = (row, reasons)
        hosts.update(destinations)
    check(
        set(samples) == expected,
        f"Incomplete {'full matrix' if full_matrix else 'diagnostic phase'} for {abi}: "
        f"{len(samples)}/{len(expected)} samples",
    )
    check(
        len(hosts) == 1 and None not in hosts,
        "Timed and warmup runs used different destination hosts",
    )
    return {
        "abi": abi,
        "settings": settings,
        "samples": samples,
        "builds": builds,
        "source": source,
        "server_cpus": meta["server"]["cpus"],
        "client_cpus": client_threads,
    }


def aggregate(samples):
    qualified = [row for row, reasons in samples if not reasons]
    result = {"qualified": len(qualified), "planned": len(samples)}
    for phase in ("timed", "warmup"):
        observations = [
            row if phase == "timed" else row["warmup"] for row, _ in samples
        ]
        distributions = [
            (counts(row.get("status_codes")), counts(row.get("error_distribution")))
            for row in observations
        ]
        complete = [
            (status, errors)
            for status, errors in distributions
            if status is not None and errors is not None
        ]
        result[f"{phase}_counts_n"] = len(complete)
        for counter in ("http_200", "non_200", "transport", "failures", "attempts"):
            result[f"{phase}_{counter}"] = None
        if len(complete) == len(observations):
            result[f"{phase}_http_200"] = sum(
                status.get("200", 0) for status, _ in complete
            )
            result[f"{phase}_non_200"] = sum(
                sum(status.values()) - status.get("200", 0) for status, _ in complete
            )
            result[f"{phase}_transport"] = sum(
                sum(errors.values()) for _, errors in complete
            )
            result[f"{phase}_failures"] = (
                result[f"{phase}_non_200"] + result[f"{phase}_transport"]
            )
            result[f"{phase}_attempts"] = (
                result[f"{phase}_http_200"] + result[f"{phase}_failures"]
            )
    result["rps"] = median(row["ok_rps"] for row in qualified) if qualified else None
    result["p99_ms"] = median(row["p99_ms"] for row in qualified) if qualified else None
    return result


def ratio(numerator, denominator, field):
    values = [
        left[field] / right[field]
        for (left, reasons_l), (right, reasons_r) in zip(
            numerator, denominator, strict=True
        )
        if not reasons_l and not reasons_r
    ]
    return (median(values) if len(values) == len(numerator) else None, len(values))


def matrix_rows(study):
    settings = study["settings"]
    rounds = settings["rounds"]
    groups = {
        (config, route, role): [
            study["samples"][config, route, arm, r] for r in range(rounds)
        ]
        for config, route, (arm, role) in product(CONFIGS, ROUTES, ROLES.items())
    }
    for config, route in product(CONFIGS, ROUTES):
        row = {
            "python": study["abi"],
            "workers": CONFIGS[config],
            "workload": route,
            "clients": settings["route_connections"].get(
                route, settings["connections"]
            ),
        }
        for role in ROLES.values():
            cell = aggregate(groups[config, route, role])
            row.update({f"{role}_{field}": value for field, value in cell.items()})
            value, count = None, None
            if config == "4-core":
                value, count = ratio(
                    groups[config, route, role], groups["1-core", route, role], "ok_rps"
                )
            row[f"{role}_scaling_4_over_1"] = value
            row[f"{role}_scaling_pairs"] = count
        for pair, (left, right) in PAIRS.items():
            for metric, field in (("rps", "ok_rps"), ("p99", "p99_ms")):
                value, count = ratio(
                    groups[config, route, left], groups[config, route, right], field
                )
                row[f"{pair}_{metric}_ratio"] = value
                row[f"{pair}_pairs"] = count
        yield row


def sample_counts(observation, phase):
    status = counts(observation.get("status_codes"))
    transport = counts(observation.get("error_distribution"))
    completed = sum(status.values()) if status is not None else None
    http_200 = status.get("200", 0) if status is not None else None
    failed = completed - http_200 if completed is not None else None
    transport_total = sum(transport.values()) if transport is not None else None
    http_codes = None
    if status is not None and all(
        re.fullmatch("[1-5][0-9]{2}", code) for code in status
    ):
        http_codes = json.dumps(status, sort_keys=True, separators=(",", ":"))
    return {
        f"{phase}_http_200": http_200,
        f"{phase}_non_200": failed,
        f"{phase}_transport": transport_total,
        f"{phase}_attempts": completed + transport_total
        if completed is not None and transport_total is not None
        else None,
        f"{phase}_http_status_counts": http_codes,
    }


def sample_rows(study):
    rounds = range(study["settings"]["rounds"])
    for config, index, route, framework in product(CONFIGS, rounds, ROUTES, ROLES):
        row, reasons = study["samples"][config, route, framework, index]
        before_body = row["body_before"]
        matches = (
            before_body == row.get("body_after")
            and before_body["bytes"] == BODY_BYTES[route]
            and digest(before_body["sha256"])
        )
        record = {
            "phase": "free-threaded" if study["abi"].endswith("t") else "standard",
            "python": study["abi"],
            "config": config,
            "workers": CONFIGS[config],
            "round": index,
            "route": route,
            "framework": framework,
            "connections": row["connections"],
            "qualified": "false" if reasons else "true",
            "qualification_reasons": " | ".join(reasons),
            "body_bytes": before_body["bytes"] if matches else None,
            "body_sha256": before_body["sha256"] if matches else None,
        }
        for field in (
            "ok_rps",
            "p50_ms",
            "p99_ms",
            "elapsed_seconds",
            "server_cpu",
            "client_cpu",
        ):
            value = row.get(field)
            record[field] = value if finite(value) else None
        warmup_elapsed = row["warmup"].get("elapsed_seconds")
        record["warmup_elapsed_seconds"] = (
            warmup_elapsed if finite(warmup_elapsed) else None
        )
        record.update(sample_counts(row, "timed"))
        record.update(sample_counts(row["warmup"], "warmup"))
        yield record


def metric_cell(row, role):
    qualified = row[f"{role}_qualified"]
    rounds = row[f"{role}_planned"]
    coverage = f" ({qualified}/{rounds})"
    summary = (
        f"{row[f'{role}_rps']:,.0f} / {row[f'{role}_p99_ms']:.3f}" if qualified else "—"
    )
    failures = row.get(f"{role}_timed_failures")
    attempts = row.get(f"{role}_timed_attempts")
    if failures:
        coverage += f" · {failures:,}/{attempts:,} failed"
    elif failures is None:
        coverage += " · missing counts"
    return summary + coverage


def ratio_cell(row, pair):
    count = row[f"{pair}_pairs"]
    rounds = row["candidate_planned"]
    if count == rounds:
        return f"{row[f'{pair}_rps_ratio']:.3f}× / {row[f'{pair}_p99_ratio']:.3f}×"
    return f"— ({count}/{rounds})"


def write_markdown(studies, rows, destination):
    source = studies[0]["source"]
    lines = [
        "# Bessemer candidate vs main and FastAPI on GCP",
        "",
        (
            f"Candidate commit `{source['build_commits']['candidate']}` and baseline main commit `{source['build_commits']['main']}`. "
            "Two dedicated Linux x86-64 VMs, with "
            f"{studies[0]['server_cpus']} server vCPUs and {studies[0]['client_cpus']} client vCPUs. "
            "Each framework used one worker per pinned server vCPU. HTTP/1.1 benchmarks used oha 1.16.0."
        ),
        "",
        (
            "Both Bessemer builds used source-built wheels on the same server with Rust 1.92.0 and Maturin 1.16.0. "
            "FastAPI 0.165.0 used Uvicorn 0.55.0, uvloop 0.23.0 "
            "and httptools 0.9.0. Both Python builds used Pydantic 2.14.4 and pydantic-core 2.50.5 with JIT disabled."
        ),
        "",
        (
            "Per-framework results show median HTTP 200 replies/s and median round p99 in milliseconds, "
            "followed by qualified rounds. Pair columns show median within-round throughput and p99 ratios. "
            "Ratios require all planned pairs to qualify. Lower p99 ratios mean lower latency. "
            "[Workload totals](comparison.csv) include errors and four-worker throughput scaling. "
            "[Per-round observations](samples.csv) include the response digest when both body probes match."
        ),
        "",
    ]
    for study in studies:
        abi = study["abi"]
        settings = study["settings"]
        qualified = sum(not reasons for _, reasons in study["samples"].values())
        planned = len(study["samples"])
        lines += [
            f"## {LABELS[abi]}",
            "",
            (
                f"{qualified}/{planned} qualified timed samples across {settings['rounds']} rounds, "
                f"{settings['warmup']} s warmup and {settings['duration']} s timed load per sample."
            ),
            "",
        ]
        for workers in CONFIGS.values():
            lines += [
                f"### {workers} pinned " + ("worker" if workers == 1 else "workers"),
                "",
                "| Workload | Clients | Candidate | Main | FastAPI | Candidate / Main | Candidate / FastAPI | Main / FastAPI |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
            for row in rows:
                if (row["python"], row["workers"]) != (abi, workers):
                    continue
                cells = [f"`{row['workload']}`", str(row["clients"])]
                cells.extend(metric_cell(row, role) for role in ROLES.values())
                cells.extend(ratio_cell(row, pair) for pair in PAIRS)
                lines.append("| " + " | ".join(cells) + " |")
            lines.append("")
    lines += [
        "## Four-worker throughput scaling",
        "",
        "Median ratio of successful replies/s with four pinned workers over one, paired by round.",
        "",
        "| Python | Workload | Candidate | Main | FastAPI |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for row in rows:
        if row["workers"] != 4:
            continue
        cells = [row["python"], f"`{row['workload']}`"]
        for role in ROLES.values():
            value = row[f"{role}_scaling_4_over_1"]
            pairs = row[f"{role}_scaling_pairs"]
            planned = row[f"{role}_planned"]
            cells.append(
                f"{value:.3f}×" if value is not None else f"— ({pairs}/{planned})"
            )
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    lines += [
        "## Timed and warmup response accounting",
        "",
        "| Python | Framework | Timed 200 | Timed non-200 | Timed transport | Warmup 200 | Warmup non-200 | Warmup transport |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for study in studies:
        for framework, role in ROLES.items():
            stats = aggregate(
                [
                    sample
                    for key, sample in study["samples"].items()
                    if key[2] == framework
                ]
            )
            cells = [study["abi"], role]
            for phase, status in product(
                ("timed", "warmup"), ("http_200", "non_200", "transport")
            ):
                count = stats.get(f"{phase}_{status}")
                cells.append(
                    f"{count:,}"
                    if count is not None
                    else f"— ({stats[f'{phase}_counts_n']}/{stats['planned']})"
                )
            lines.append("| " + " | ".join(cells) + " |")
    lines += ["", "## Excluded observations", ""]
    excluded = 0
    for study in studies:
        for (config, workload, framework, index), (_, reasons) in sorted(
            study["samples"].items()
        ):
            if reasons:
                excluded += 1
                lines.append(
                    f"- {study['abi']} · {config} · {workload} · {ROLES[framework]} · round {index + 1} · "
                    + ", ".join(reasons)
                )
    if not excluded:
        lines.append(
            "Every planned timed and warmup observation passed the qualification checks."
        )
    lines += [
        "",
        "## Wheel receipts",
        "",
        "| Python | Framework | Wheel SHA-256 | Native SHA-256 |",
        "| --- | --- | --- | --- |",
    ]
    for study in studies:
        for role in ("candidate", "main"):
            receipt = study["builds"][role]
            lines.append(
                f"| {study['abi']} | {role} | `{receipt['wheel_sha256']}` | `{receipt['native_sha256']}` |"
            )
    destination.write_text("\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phases", type=Path, nargs=2, help="completed phase directories"
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="write report.md, comparison.csv, and samples.csv here",
    )
    args = parser.parse_args()
    try:
        studies = sorted(
            (audit_phase(path) for path in args.phases), key=lambda phase: phase["abi"]
        )
        first, second = studies
        check(
            [study["abi"] for study in studies] == list(LABELS),
            "Expected one phase per Python ABI",
        )
        for field in (
            "source_commit",
            "build_commits",
            "candidate_source_sha256",
            "main_source_sha256",
            "files",
        ):
            check(
                first["source"][field] == second["source"][field],
                "Build or fixture inputs differ across ABIs",
            )
        for field in (
            "rounds",
            "warmup",
            "duration",
            "connections",
            "route_connections",
        ):
            check(
                first["settings"][field] == second["settings"][field],
                "Measurement settings differ across ABIs",
            )
        for field in ("server_cpus", "client_cpus"):
            check(first[field] == second[field], "CPU layout differs across ABIs")
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Benchmark audit failed: {error}\n")
    rows = [row for study in studies for row in matrix_rows(study)]
    samples = [row for study in studies for row in sample_rows(study)]
    args.output.mkdir(parents=True, exist_ok=True)
    for filename, records in (("comparison.csv", rows), ("samples.csv", samples)):
        with (args.output / filename).open("w", newline="") as stream:
            writer = csv.DictWriter(stream, list(records[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(records)
    write_markdown(studies, rows, args.output / "report.md")


if __name__ == "__main__":
    main()
