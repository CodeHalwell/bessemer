"""Audit the published RC13, RC12 and FastAPI comparisons on GCP."""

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

from render_diagnostics import value_row

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent / "harness"
sys.path.insert(0, str(ROOT / "benchmarks/compare"))
sys.path.insert(0, str(ROOT / "benchmarks/compare/remote"))
from inspect_install import COMMON, FASTAPI
from measurement import counts, finite, measurement_reasons
from run_compare import CLIENT_BOUND, LARGE_ECHO, ROUTES

CONFIGS = {"1-core": 1, "4-core": 4}
ROLES = {
    "bessemer-rc13": "rc13",
    "bessemer-rc12": "rc12",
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
BODY_SHA256 = {
    "json": "3262e4f8bb30ebbea6ef9d5adc6aa5f5a816583da694bf328a931f55d1440fd4",
    "items": "204f4c451eeceb70d50b20eab79eb9fe38759ce0baf72fbf5af2e5806c8919a3",
    "echo": "c13b329947343402a7a81565c84e2ef9b4b01c05398629067c185652fdd8fe2c",
    "echo-c16": "c13b329947343402a7a81565c84e2ef9b4b01c05398629067c185652fdd8fe2c",
    "cpu-inline": "838390002215a1d37dfaf8a1d02cad2b5f5e23fd3b7f2e4c1ea0415170b646f4",
    "cpu-sync": "838390002215a1d37dfaf8a1d02cad2b5f5e23fd3b7f2e4c1ea0415170b646f4",
    "large-echo": "661c4460f2bcb7b3f2df749418ad11408d5b9bfd58c215bb32ffdb5aced06329",
    "bytes": "d509bff642a353f88582e8a846ecae041c333b79c57a7a24ff310fbdb7e914e9",
    "models256": "d45370c6eea126c551f92a0111d54d3c117213cb96b8391909f9a704016e2135",
    "models256-c16": "d45370c6eea126c551f92a0111d54d3c117213cb96b8391909f9a704016e2135",
    "io": "4062edaf750fb8074e7e83e0c9028c94e32468a8b6f1614774328ef045150f93",
}
PAIRS = {
    "rc13_rc12": ("rc13", "rc12"),
    "rc13_fastapi": ("rc13", "fastapi"),
    "rc12_fastapi": ("rc12", "fastapi"),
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


RELEASES = {"rc13": "1.0.0rc13", "rc12": "1.0.0rc12"}
RELEASE_COMMITS = {
    "rc13": "68ef1b3eb9fde4fc7355ce1e86a31618d7869e75",
    "rc12": "5a24978ba057f400c3d594e7f878fbe8e793a1b3",
}
FASTAPI_TRANSITIVE = {
    "annotated-doc": "0.0.7",
    "anyio": "4.16.0",
    "click": "8.5.1",
    "h11": "0.16.0",
    "idna": "3.20",
    "opentelemetry-api": "1.45.2",
}
SCORED_SETTINGS = {
    "rounds": 3,
    "duration": 4,
    "warmup": 1,
    "connections": 64,
    "route_connections": {
        route: 16
        for route in (
            "echo-c16",
            "cpu-inline",
            "cpu-sync",
            "large-echo",
            "bytes",
            "models256-c16",
        )
    },
}
CAPACITY_SETTINGS = {
    "configs": "4-core",
    "connections": 256,
    "rounds": 2,
    "duration": 4,
    "warmup": 1,
    "route_connections": {},
    "routes": "json,items",
    "frameworks": "bessemer-rc13,bessemer-rc12",
    "worker_census": True,
}


def published_artifact(role, abi):
    release = RELEASES[role]
    tag = "cp314t" if abi.endswith("t") else "cp314"
    metadata = read_json(HERE / f"pypi-{role}.json")
    filename = f"bessemer-{release}-cp314-{tag}-manylinux_2_28_x86_64.whl"
    matches = [entry for entry in metadata["urls"] if entry["filename"] == filename]
    check(
        metadata["info"]["version"] == release and len(matches) == 1,
        f"Missing exact published wheel for {role} / {abi}",
    )
    record = matches[0]
    url = urlsplit(record["url"])
    check(
        record["packagetype"] == "bdist_wheel"
        and record["yanked"] is False
        and url.scheme == "https"
        and url.hostname == "files.pythonhosted.org"
        and Path(url.path).name == filename
        and digest(record["digests"]["sha256"]),
        f"Invalid PyPI release record for {role} / {abi}",
    )
    return {
        "wheel_filename": filename,
        "wheel_url": record["url"],
        "wheel_sha256": record["digests"]["sha256"],
    }


def verify_build(directory, build):
    abi = build["python"]
    check(abi in LABELS, "Unexpected Python ABI")
    builds = build["roles"]
    check(set(builds) == set(ROLES.values()), "Missing installed role")
    wheel_inventory = read_json(ROOT / "offline-wheel-validation/verified.json")
    for role, receipt in builds.items():
        check(same_runtime(receipt, abi), f"Installed interpreter mismatch for {role}")
        expected = COMMON | (
            FASTAPI if role == "fastapi" else {"bessemer": RELEASES[role]}
        )
        check(receipt["versions"] == expected, f"Dependency mismatch for {role}")
        freeze = (directory / f"python-packages-{role}.txt").read_text().splitlines()
        expected_freeze = {
            f"{name}=={version}"
            for name, version in expected.items()
            if name != "bessemer"
        }
        if role == "fastapi":
            expected_freeze.update(
                f"{name}=={version}" for name, version in FASTAPI_TRANSITIVE.items()
            )
        else:
            artifact = published_artifact(role, abi)
            check(
                all(receipt.get(key) == value for key, value in artifact.items())
                and receipt.get("native_sha256")
                == wheel_inventory[role][abi]["native_sha256"]
                and digest(receipt["native_sha256"]),
                f"Wheel or native digest differs from the published artifact for {role}",
            )
            wheel_paths = [
                line.removeprefix("bessemer @ ")
                for line in freeze
                if line.startswith("bessemer @ ")
            ]
            check(len(wheel_paths) == 1, f"Missing direct installation for {role}")
            wheel = urlsplit(wheel_paths[0])
            check(
                wheel.scheme == "file"
                and not (wheel.netloc or wheel.query or wheel.fragment)
                and Path(wheel.path).is_absolute()
                and Path(wheel.path).name == receipt["wheel_filename"],
                f"Direct wheel installation differs from the PyPI receipt for {role}",
            )
            expected_freeze.add("bessemer @ " + wheel_paths[0])
        check(
            set(freeze) == expected_freeze, f"Unexpected installed packages for {role}"
        )
    check(
        builds["rc13"]["native_sha256"] != builds["rc12"]["native_sha256"],
        "RC13 and RC12 used the same native artifacts",
    )
    return builds


def verify_source(source):
    check(
        source.get("prepare_only", False) is False, "Expected a timed comparison phase"
    )
    check(
        digest(source["bundle_sha256"]) and digest(source["source_commit"], 40),
        "Invalid source digest or base revision",
    )
    check(source["release_commits"] == RELEASE_COMMITS, "Wrong release commits")
    verified = []
    for name, expected in source["files"].items():
        path = (ROOT / name).resolve()
        check(
            path.is_relative_to(ROOT / "benchmarks/compare")
            and sha256(path.read_bytes()).hexdigest() == expected,
            f"Harness source validation failed for {name}",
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
    check(
        meta["client"]["oha"] == "oha 1.16.0"
        and meta["client"]["cpus"] == 16
        and host["cpus"] == 4,
        "Unexpected benchmark hardware or load generator",
    )
    if full_matrix:
        check(
            all(
                settings[field] == expected
                for field, expected in SCORED_SETTINGS.items()
            ),
            "Scored phase differs from the matched workload plan",
        )
    check(
        host["native_artifacts"]
        == {
            framework: builds[ROLES[framework]]["native_sha256"]
            for framework in ("bessemer-rc13", "bessemer-rc12")
        },
        "Controller artifact receipts mismatch",
    )
    check(
        host["versions"]["bessemer"] == builds["rc13"]["versions"]["bessemer"]
        and host["baseline_versions"]["bessemer"]
        == builds["rc12"]["versions"]["bessemer"]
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
    if before_body != {"bytes": expected_bytes, "sha256": BODY_SHA256[route]}:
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
    verify_source(source)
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
        "server_identity": meta["server"]["hostname"],
        "client_identity": meta["client"]["hostname"],
        "target_address": next(iter(hosts)),
        "hardware": {
            role: {
                field: meta[role][field] for field in ("kernel", "cpu_model", "cpus")
            }
            for role in ("server", "client")
        },
        "raw_sha256": sha256((directory / "raw.json").read_bytes()).hexdigest(),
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


def paired_values(numerator, denominator, field):
    return [
        left[field] / right[field]
        for (left, reasons_l), (right, reasons_r) in zip(
            numerator, denominator, strict=True
        )
        if not reasons_l and not reasons_r
    ]


def ratio(numerator, denominator, field):
    values = paired_values(numerator, denominator, field)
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
                values = paired_values(
                    groups[config, route, left], groups[config, route, right], field
                )
                complete = len(values) == rounds
                row[f"{pair}_{metric}_ratio"] = median(values) if complete else None
                row[f"{pair}_{metric}_min"] = min(values) if complete else None
                row[f"{pair}_{metric}_max"] = max(values) if complete else None
                row[f"{pair}_pairs"] = len(values)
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
            and before_body["sha256"] == BODY_SHA256[route]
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
    rounds = row["rc13_planned"]
    if count == rounds:
        return f"{row[f'{pair}_rps_ratio']:.3f}× / {row[f'{pair}_p99_ratio']:.3f}×"
    return f"— ({count}/{rounds})"


def cross_abi_rows(rows):
    by_cell = {(row["python"], row["workers"], row["workload"]): row for row in rows}
    standard, free_threaded = LABELS
    for workers, workload in product(CONFIGS.values(), ROUTES):
        left = by_cell[standard, workers, workload]
        right = by_cell[free_threaded, workers, workload]
        out = {"workers": workers, "workload": workload, "clients": left["clients"]}
        for role in ROLES.values():
            complete = all(
                row[f"{role}_qualified"] == row[f"{role}_planned"]
                for row in (left, right)
            )
            for metric in ("rps", "p99_ms"):
                key = f"{role}_{metric}"
                out[f"{key}_ft_over_standard"] = (
                    right[key] / left[key] if complete else None
                )
        yield out


def write_markdown(
    studies, rows, abi_rows, smoke, capacity, teardown, capacity_teardown, destination
):
    source = studies[0]["source"]
    lines = [
        "# Bessemer RC13 vs RC12 and FastAPI on GCP",
        "",
        (
            f"Release commits `{source['release_commits']['rc13']}` (RC13) and `{source['release_commits']['rc12']}` (RC12). "
            "Two dedicated Linux x86-64 VMs, with "
            f"{studies[0]['server_cpus']} server vCPUs and {studies[0]['client_cpus']} client vCPUs. "
            "Each framework used one worker per pinned server vCPU. HTTP/1.1 benchmarks used oha 1.16.0."
        ),
        "",
        (
            "Both Bessemer versions used the exact published PyPI manylinux x86-64 wheels. "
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
    if smoke:
        passes = [
            f"{study['abi']} {sum(not reasons for _, reasons in study['samples'].values())}/{len(study['samples'])}"
            for study in smoke
        ]
        lines.extend(["Smoke qualification was " + " and ".join(passes) + ".", ""])
    if capacity:
        lines.extend(
            [
                (
                    "The [separate capacity census](capacity.csv) records connection placement and worker "
                    "CPU for small JSON and path/query at four workers and 256 clients. It includes two "
                    "rounds per Bessemer release and per Python ABI."
                ),
                "",
            ]
        )
    if capacity_teardown:
        hardware = capacity_teardown["machine_shapes"]
        lines += [
            (
                f"Both capacity passes ran on a separate allocation with the same VM types and CPU counts as the scored pair "
                f"({hardware['server']['machine_type']} server and {hardware['client']['machine_type']} load generator). "
                "The scored throughput and latency matrix uses the original allocation."
            ),
            "",
        ]
    if teardown:
        lines.extend(
            [
                (
                    "Independent teardown checks found zero remaining instances, disks, firewall rules, subnets or VPCs in both allocations."
                    if capacity_teardown
                    else "The independent teardown check found zero remaining instances, disks, firewall rules, subnets or VPCs."
                ),
                "",
            ]
        )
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
                "| Workload | Clients | RC13 | RC12 | FastAPI | RC13 / RC12 | RC13 / FastAPI | RC12 / FastAPI |",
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
        "| Python | Workload | RC13 | RC12 | FastAPI |",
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
        "## Free-threaded over standard Python",
        "",
        (
            "Ratios of the separate pass medians for each framework at the same worker and client counts. "
            "Values are throughput and p99 ratios, in that order. Each pass ran sequentially on the same hosts."
        ),
        "[All 22 direct ABI comparisons](abi-comparison.csv) include the one-worker controls.",
        "",
        "| Four-worker workload | Clients | RC13 | RC12 | FastAPI |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for row in abi_rows:
        if row["workers"] != 4:
            continue
        cells = [f"`{row['workload']}`", str(row["clients"])]
        for role in ROLES.values():
            rps = row[f"{role}_rps_ft_over_standard"]
            p99 = row[f"{role}_p99_ms_ft_over_standard"]
            cells.append(f"{rps:.3f}× / {p99:.3f}×" if rps is not None else "—")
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
            "All scored observations and their warmups passed the qualification checks."
        )
    lines += [
        "",
        "## Wheel receipts",
        "",
        "| Python | Framework | Wheel SHA-256 | Native SHA-256 |",
        "| --- | --- | --- | --- |",
    ]
    for study in studies:
        for role in ("rc13", "rc12"):
            receipt = study["builds"][role]
            lines.append(
                f"| {study['abi']} | {role} | `{receipt['wheel_sha256']}` | `{receipt['native_sha256']}` |"
            )
    destination.write_text("\n".join(lines) + "\n")


def matching_platform(left, right):
    for field in ("server_identity", "client_identity", "target_address", "hardware"):
        check(left[field] == right[field], f"Phases differ in {field}")
    matching_fixture(left, right)


def matching_fixture(left, right):
    for field in ("source_commit", "release_commits", "files"):
        check(left["source"][field] == right["source"][field], "Fixture inputs differ")


def capacity_rows(capacity, studies, *, separate_hosts=False):
    rows = []
    if separate_hosts:
        check(
            len(capacity) == 2,
            "Separate capacity allocation requires both census phases",
        )
        matching_platform(capacity[0], capacity[1])
    for phase, (census, scored) in enumerate(
        zip(capacity, studies if capacity else [], strict=True), start=1
    ):
        if separate_hosts:
            matching_fixture(census, scored)
            check(
                census["server_cpus"] == scored["server_cpus"]
                and census["client_cpus"] == scored["client_cpus"],
                "Capacity and scored allocations expose different CPU counts",
            )
        else:
            matching_platform(census, scored)
        check(
            census["abi"] == scored["abi"] and census["builds"] == scored["builds"],
            "Capacity wheels or ABI differ from scored phase",
        )
        check(
            all(
                census["settings"][field] == value
                for field, value in CAPACITY_SETTINGS.items()
            )
            and len(census["samples"]) == 8,
            "Capacity observations differ from the planned worker census",
        )
        for key, (sample, reasons) in sorted(census["samples"].items()):
            check(not reasons, f"Ineligible capacity sample in {census['abi']} / {key}")
            rows.append(
                value_row(
                    census,
                    phase,
                    key,
                    sample,
                    reasons,
                    workers=CONFIGS[key[0]],
                    role=ROLES[key[2]],
                )
            )
    return rows


def verify_cleanup(allocation, studies):
    run = read_json(allocation / "run.json")
    for study in studies:
        check(
            study["server_identity"] == run["server"]
            and study["client_identity"] == run["client"]
            and study["target_address"] == run["server_ip"],
            "Benchmark phases and allocation identity disagree",
        )
    prefix = run["prefix"]
    expected = {
        "instances": [run["server"], run["client"]],
        "disks": [run["server"], run["client"]],
        "firewall-rules": [f"{prefix}-iap", f"{prefix}-traffic"],
        "networks subnets": [prefix],
        "networks": [prefix],
    }
    live = read_json(allocation / "cleanup-positive-control.json")
    after = read_json(allocation / "cleanup-verified.json")
    for receipt in (live, after):
        check(
            receipt["verified"] is True
            and receipt["allocation_prefix"] == prefix
            and receipt["resources_found"].keys() == expected.keys(),
            "Incomplete allocation-linked cloud verification",
        )
    check(
        all(
            sorted(live["resources_found"][key]) == sorted(names)
            for key, names in expected.items()
        ),
        "Missing resources in the positive allocation control",
    )
    check(
        after["all_absent"] is True and not any(after["resources_found"].values()),
        "Cloud teardown left benchmark resources",
    )
    return {
        "zone": run["zone"],
        "verified_at_utc": after["verified_at"],
        "resources_remaining": {
            kind: len(found) for kind, found in after["resources_found"].items()
        },
    }


def machine_shapes(allocation):
    run = read_json(allocation / "run.json")
    machines = read_json(allocation / "machines.json")
    shapes = {}
    for role in ("server", "client"):
        name = run[role]
        machine = machines[name]
        check(
            machine["name"] == name
            and machine["networkIP"] == run[f"{role}_ip"]
            and machine["status"] == "RUNNING",
            f"Machine receipt differs from the allocated {role}",
        )
        kind = machine["machineType"].rsplit("/", 1)[-1]
        threads = (machine.get("advancedMachineFeatures") or {}).get("threadsPerCore")
        check(
            kind == {"server": "c3-standard-8", "client": "e2-highcpu-16"}[role]
            and (role != "server" or threads == 1),
            f"Unexpected capacity machine shape for {role}",
        )
        shapes[role] = {"machine_type": kind, "threads_per_core": threads}
    return shapes


def phase_receipt(study):
    source = study["source"]
    samples = study["samples"]
    return {
        "python": study["abi"],
        "settings": study["settings"],
        "hardware": study["hardware"],
        "raw_sha256": study["raw_sha256"],
        "source": {
            key: source[key]
            for key in ("source_commit", "release_commits", "files", "bundle_sha256")
        },
        "builds": {
            role: {
                name: receipt[name]
                for name in (
                    "python_version",
                    "free_threaded",
                    "gil_enabled",
                    "jit_enabled",
                    "versions",
                    "wheel_filename",
                    "wheel_sha256",
                    "wheel_url",
                    "native_sha256",
                )
                if name in receipt
            }
            for role, receipt in study["builds"].items()
        },
        "counts": {
            role: aggregate(
                [sample for key, sample in samples.items() if key[2] == name]
            )
            for name, role in ROLES.items()
            if name in study["settings"]["frameworks"].split(",")
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phases", type=Path, nargs="*", help="two completed scored phase directories"
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="write audited results here",
    )
    parser.add_argument(
        "--check-phase", type=Path, help="qualify one complete smoke or focused phase"
    )
    parser.add_argument(
        "--smoke", type=Path, nargs=2, help="two smoke phase directories"
    )
    parser.add_argument(
        "--capacity", type=Path, nargs=2, help="two capacity census phase directories"
    )
    parser.add_argument(
        "--allocation", type=Path, help="verify allocation and teardown receipts here"
    )
    parser.add_argument(
        "--capacity-allocation",
        type=Path,
        help="verify the separate allocation and teardown used for both capacity phases",
    )
    args = parser.parse_args()
    try:
        if args.check_phase:
            study = audit_phase(args.check_phase, full_matrix=False)
            excluded = [
                (key, reasons)
                for key, (_, reasons) in study["samples"].items()
                if reasons
            ]
            check(not excluded, f"{len(excluded)} ineligible samples: {excluded}")
            print(f"{study['abi']} · {len(study['samples'])} qualified")
            return
        check(
            len(args.phases) == 2 and args.output is not None,
            "Expected two scored phase paths and --output",
        )
        studies = sorted(
            (audit_phase(path) for path in args.phases), key=lambda phase: phase["abi"]
        )
        first, second = studies
        check(
            [study["abi"] for study in studies] == list(LABELS),
            "Expected one phase per Python ABI",
        )
        matching_platform(first, second)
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
        smoke = sorted(
            (audit_phase(path, full_matrix=False) for path in args.smoke or []),
            key=lambda study: study["abi"],
        )
        for dry, scored in zip(smoke, studies if smoke else [], strict=True):
            matching_platform(dry, scored)
            check(
                dry["abi"] == scored["abi"] and dry["builds"] == scored["builds"],
                "Smoke wheels or ABI differ from scored phase",
            )
            check(
                dry["settings"]["configs"] == "4-core" and len(dry["samples"]) == 33,
                "Unexpected smoke coverage",
            )
        capacity = sorted(
            (audit_phase(path, full_matrix=False) for path in args.capacity or []),
            key=lambda study: study["abi"],
        )
        separate_hosts = args.capacity_allocation is not None
        census_rows = capacity_rows(capacity, studies, separate_hosts=separate_hosts)
        capacity_teardown = None
        if separate_hosts:
            check(
                args.allocation is not None,
                "--capacity-allocation also requires --allocation",
            )
            check(
                {first["server_identity"], first["client_identity"]}.isdisjoint(
                    {capacity[0]["server_identity"], capacity[0]["client_identity"]}
                ),
                "Separate allocations require distinct host identities",
            )
            teardown = verify_cleanup(args.allocation, studies + smoke)
            capacity_teardown = verify_cleanup(args.capacity_allocation, capacity)
            teardown["machine_shapes"] = machine_shapes(args.allocation)
            capacity_teardown["machine_shapes"] = machine_shapes(
                args.capacity_allocation
            )
            check(
                teardown["machine_shapes"] == capacity_teardown["machine_shapes"],
                "Scored and capacity GCP machine shapes differ",
            )
        else:
            teardown = (
                verify_cleanup(args.allocation, studies + smoke + capacity)
                if args.allocation
                else None
            )
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        parser.exit(1, f"Benchmark audit failed: {error}\n")
    rows = [row for study in studies for row in matrix_rows(study)]
    samples = [row for study in studies for row in sample_rows(study)]
    args.output.mkdir(parents=True, exist_ok=True)
    abi_rows = list(cross_abi_rows(rows))
    for filename, records in (
        ("comparison.csv", rows),
        ("samples.csv", samples),
        ("abi-comparison.csv", abi_rows),
        ("capacity.csv", census_rows),
    ):
        if not records:
            continue
        with (args.output / filename).open("w", newline="") as stream:
            writer = csv.DictWriter(stream, list(records[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(records)
    write_markdown(
        studies,
        rows,
        abi_rows,
        smoke,
        capacity,
        teardown,
        capacity_teardown,
        args.output / "report.md",
    )
    provenance = {
        "scored": {study["abi"]: phase_receipt(study) for study in studies},
        "smoke": {study["abi"]: phase_receipt(study) for study in smoke},
        "capacity": {study["abi"]: phase_receipt(study) for study in capacity},
        "teardown": teardown,
    }
    if capacity_teardown is not None:
        provenance["capacity_teardown"] = capacity_teardown
    (args.output / "provenance.json").write_text(
        json.dumps(provenance, indent=2) + "\n"
    )


if __name__ == "__main__":
    main()
