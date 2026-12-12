"""Audit published 1.0.0, FastAPI and native Axum on GCP."""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import tomllib
from datetime import datetime
from hashlib import sha256
from itertools import product
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent / "harness"
sys.path.insert(0, str(ROOT / "benchmarks/compare"))
sys.path.insert(0, str(ROOT / "benchmarks/compare/remote"))
from inspect_install import COMMON, FASTAPI
from measurement import counts, finite, measurement_reasons
from run_compare import CLIENT_BOUND, LARGE_ECHO, ROUTES

CONFIGS = {"1-core": 1, "4-core": 4}
ROLES = {
    "bessemer-candidate": "candidate",
    "bessemer-release": "release",
    "fastapi-standard": "fastapi",
    "axum": "axum",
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
AXUM_JSON = "e8c2ef11947aaaed4e937de0c54f276609ecc918021893604bcaa1922077e0c6"
FIXTURE_BASE = "678e3184f6280eae287a5e19616f7747e9ef20f1"
PAIRS = {
    "candidate_release": ("candidate", "release"),
    "candidate_axum": ("candidate", "axum"),
    "candidate_fastapi": ("candidate", "fastapi"),
    "release_axum": ("release", "axum"),
    "release_fastapi": ("release", "fastapi"),
    "fastapi_axum": ("fastapi", "axum"),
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


RELEASES = {"release": "1.0.0", "candidate": "1.0.0"}
RELEASE_COMMITS = {}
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
    check(set(builds) == {"release", "candidate", "fastapi"}, "Missing installed role")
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
            if role == "candidate":
                tag = "cp314t" if abi.endswith("t") else "cp314"
                source = sha256(
                    (ROOT / "benchmarks/compare/candidate.tar.gz").read_bytes()
                ).hexdigest()
                check(
                    receipt["wheel_filename"]
                    == f"bessemer-1.0.0-cp314-{tag}-linux_x86_64.whl",
                    "Bad local wheel ABI",
                )
                check(
                    receipt["wheel_url"] == "sha256:" + source, "Local source changed"
                )
                check(
                    digest(receipt["wheel_sha256"])
                    and digest(receipt["native_sha256"]),
                    "Missing candidate hash",
                )
                check(
                    receipt["native_sha256"] != builds["release"]["native_sha256"],
                    "Same binary for both roles",
                )
            else:
                artifact = published_artifact(role, abi)
                check(
                    all(receipt.get(key) == value for key, value in artifact.items())
                    and artifact["wheel_sha256"]
                    == wheel_inventory[role][abi]["wheel_sha256"]
                    and artifact["wheel_filename"]
                    == wheel_inventory[role][abi]["wheel"]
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
    axum_dir = ROOT / "benchmarks/compare/axum_app"
    for key, name in (
        ("axum_lock_sha256", "Cargo.lock"),
        ("axum_manifest_sha256", "Cargo.toml"),
        ("axum_source_sha256", "src/main.rs"),
    ):
        check(
            build[key] == sha256((axum_dir / name).read_bytes()).hexdigest(),
            f"Axum build input mismatch for {name}",
        )
    locked = tomllib.loads((axum_dir / "Cargo.lock").read_text())["package"]
    versions = {
        entry["name"]: entry["version"]
        for entry in locked
        if entry["name"] in ("axum", "tokio")
    }
    check(
        versions == {"axum": "0.8.9", "tokio": "1.54.1"}
        and build["axum_version"] == versions["axum"],
        "Unexpected Axum or Tokio dependency",
    )
    check(
        digest(build["axum_sha256"])
        and re.fullmatch(
            r"rustc 1\.92\.0 \([0-9a-f]+ [0-9]{4}-[0-9]{2}-[0-9]{2}\)", build["rustc"]
        ),
        "Invalid Axum executable or Rust toolchain receipt",
    )
    return {
        **builds,
        "axum": {
            key: build[key]
            for key in (
                "axum_sha256",
                "axum_lock_sha256",
                "axum_manifest_sha256",
                "axum_source_sha256",
                "axum_version",
                "rustc",
            )
        }
        | {"tokio_version": versions["tokio"]},
    }


def verify_source(source):
    check(
        source.get("prepare_only", False) is False, "Expected a timed comparison phase"
    )
    check(
        digest(source["bundle_sha256"]) and source["source_commit"] == FIXTURE_BASE,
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
        if (
            path.suffix in (".py", ".sh")
            or path.name == "candidate.tar.gz"
            or path.relative_to(ROOT).as_posix()
            in {
                f"benchmarks/compare/axum_app/{f}"
                for f in ("Cargo.toml", "Cargo.lock", "src/main.rs")
            }
        )
        and path.is_file()
        and not path.is_symlink()
    )
    check(
        len(verified) == 15 and sorted(verified) == expected_paths,
        "Incomplete harness source manifest",
    )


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
    plan = (
        SCORED_SETTINGS
        if full_matrix
        else {
            "rounds": 1,
            "duration": 1,
            "warmup": 1,
            "connections": 4,
            "route_connections": {},
        }
    )
    check(
        all(settings[name] == value for name, value in plan.items()),
        "Measurement settings differ from phase plan",
    )
    check(
        settings["configs"] == ("1-core,4-core" if full_matrix else "4-core")
        and settings["frameworks"] == ",".join(ROLES)
        and settings["routes"] == ",".join(ROUTES)
        and settings["worker_census"] is False,
        "Unexpected arm, workload or CPU plan",
    )
    check(
        host["native_artifacts"]
        == {
            "bessemer-candidate": builds["candidate"]["native_sha256"],
            "bessemer-release": builds["release"]["native_sha256"],
            "axum": builds["axum"]["axum_sha256"],
        },
        "Controller native artifact mismatch",
    )
    check(
        host["versions"].get("bessemer") == RELEASES["release"]
        and host["fastapi_versions"].get("fastapi") == FASTAPI["fastapi"],
        "Controller Python framework versions mismatch",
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


def expected_body(framework, route):
    return {
        "sha256": AXUM_JSON
        if framework == "axum" and route == "json"
        else BODY_SHA256[route],
        "bytes": BODY_BYTES[route],
    }


def runtime_reasons(row, abi, role, receipt):
    reasons = []
    count = CONFIGS[row["config"]]
    affinity = list(range(count))
    startup = row.get("worker_startup") or {}
    if startup.get("affinity") != affinity:
        reasons.append("server CPU affinity mismatch")
    clocks = (startup.get("first_health_elapsed_ns"), startup.get("gate_elapsed_ns"))
    if not all(type(x) is int for x in clocks) or not 0 < clocks[0] <= clocks[1]:
        reasons.append("missing server readiness timing")
    if role == "axum":
        pid, threads = startup.get("pid"), startup.get("worker_thread_ids")
        if (
            startup.get("kind") != "tokio"
            or type(pid) is not int
            or pid <= 0
            or not isinstance(threads, list)
            or not all(type(t) is int and t > 0 for t in threads)
            or len(set(threads)) != count
            or len(threads) != count
        ):
            reasons.append("Axum process or Tokio readiness mismatch")
        for phase in ("worker_startup", "runtime_before", "runtime_after"):
            live = row.get(phase) or {}
            if (
                live.get("pid") != pid
                or live.get("binary_sha256") != receipt["axum_sha256"]
                or live.get("affinity") != affinity
                or live.get("worker_threads") != count
                or live.get("worker_thread_ids") != threads
            ):
                reasons.append(
                    "Axum binary, CPU affinity or live Tokio worker set mismatch"
                )
        return reasons
    try:
        pids = worker_pids(row, count)
    except (ValueError, KeyError, TypeError):
        pids = set()
        reasons.append("Python worker readiness mismatch")
    package = "fastapi" if role == "fastapi" else "bessemer"
    for phase in ("runtime_before", "runtime_after"):
        live = row.get(phase) or {}
        if (
            not same_runtime(live, abi)
            or live.get("framework_version") != receipt["versions"][package]
            or live.get("pid") not in pids
        ):
            reasons.append(
                "Python worker identity, framework version or GIL state mismatch"
            )
        if (
            role in ("candidate", "release")
            and live.get("native_sha256") != receipt["native_sha256"]
        ):
            reasons.append("live Bessemer native artifact mismatch")
        if role == "fastapi" and live.get("event_loop") != "uvloop":
            reasons.append("live FastAPI event loop mismatch")
    return reasons


def audit_row(row, abi, build, settings, client_threads):
    route, framework = row["route"], row["framework"]
    role = ROLES[framework]
    connections = settings["route_connections"].get(route, settings["connections"])
    check(row["connections"] == connections, "Unexpected connection count")
    reasons = runtime_reasons(row, abi, role, build[role])
    expected_bytes = BODY_BYTES[route]
    before_body = row.get("body_before")
    if before_body != expected_body(framework, route):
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
    if not finite(row.get("ok_rps")) or row["ok_rps"] <= 0:
        reasons.append("missing positive successful reply rate")
    if not finite(row.get("p50_ms")) or row["p50_ms"] < 0:
        reasons.append("missing timed p50")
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
    observed_order = {}
    for row in raw["samples"]:
        key = (row["config"], row["route"], row["framework"], row["round"])
        check(
            type(row["round"]) is int and key in expected and key not in samples,
            "Unexpected or duplicate sample",
        )
        reasons, destinations = audit_row(row, abi, builds, settings, client_threads)
        samples[key] = (row, reasons)
        sequence = observed_order.setdefault((key[0], key[3]), [])
        if not sequence or sequence[-1] != key[2]:
            sequence.append(key[2])
        hosts.update(destinations)
    arms = list(ROLES)
    for (_, index), observed in observed_order.items():
        offset = index % len(arms)
        check(
            observed == arms[offset:] + arms[:offset],
            "Frameworks did not rotate in the planned round order",
        )
    check(
        set(samples) == expected,
        f"Incomplete {'full matrix' if full_matrix else 'smoke phase'} for {abi}: "
        f"{len(samples)}/{len(expected)} samples",
    )
    check(
        len(hosts) == 1 and None not in hosts,
        "Timed and warmup runs used different destination hosts",
    )
    return {
        "abi": abi,
        "started": meta["started"],
        "oha": meta["client"]["oha"],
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
    return (median(values) if values else None, len(values))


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
                row[f"{pair}_{metric}_ratio"] = median(values) if values else None
                row[f"{pair}_{metric}_min"] = min(values) if values else None
                row[f"{pair}_{metric}_max"] = max(values) if values else None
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


def probe_evidence(row):
    # Export observations that establish identity without exposing process IDs, hostnames or request URLs.
    startup = row.get("worker_startup") or {}
    affinity = startup.get("affinity")
    evidence = {
        "server_affinity": " ".join(str(cpu) for cpu in affinity)
        if isinstance(affinity, list)
        and all(type(c) is int and 0 <= c < 4 for c in affinity)
        else None,
        "ready_python_workers": len(startup["observed_ready_pids"])
        if isinstance(startup.get("observed_ready_pids"), list)
        else None,
        "ready_tokio_threads": len(startup["worker_thread_ids"])
        if isinstance(startup.get("worker_thread_ids"), list)
        else None,
    }
    for side in ("before", "after"):
        body = row.get("body_" + side) or {}
        runtime = row.get("runtime_" + side) or {}
        evidence["body_bytes_" + side] = (
            body.get("bytes") if type(body.get("bytes")) is int else None
        )
        evidence["body_sha256_" + side] = (
            body.get("sha256") if digest(body.get("sha256")) else None
        )
        for name in ("gil_enabled", "free_threaded", "jit_enabled"):
            val = runtime.get(name)
            evidence[name + "_" + side] = val if type(val) is bool else None
        artifact = runtime.get("native_sha256", runtime.get("binary_sha256"))
        evidence["live_native_sha256_" + side] = artifact if digest(artifact) else None
        if row["framework"] == "axum":
            ready = [startup.get("pid")]
        else:
            ready = startup.get("observed_ready_pids") or []
        evidence["live_process_in_ready_set_" + side] = (
            type(runtime.get("pid")) is int and runtime["pid"] in ready
        )
    evidence["timed_response_body_bytes"] = (
        row.get("response_body_bytes")
        if type(row.get("response_body_bytes")) is int
        else None
    )
    warm = row.get("warmup") or {}
    evidence["warmup_response_body_bytes"] = (
        warm.get("response_body_bytes")
        if type(warm.get("response_body_bytes")) is int
        else None
    )
    return evidence


def sample_rows(study):
    rounds = range(study["settings"]["rounds"])
    for config, index, route, framework in product(
        study["settings"]["configs"].split(","), rounds, ROUTES, ROLES
    ):
        row, reasons = study["samples"][config, route, framework, index]
        before_body = row.get("body_before") or {}
        matches = before_body == row.get("body_after") and before_body == expected_body(
            framework, route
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
        record.update(probe_evidence(row))
        record.update(sample_counts(row, "timed"))
        record.update(sample_counts(row["warmup"], "warmup"))
        yield record


def matching_platform(left, right):
    for field in ("server_identity", "client_identity", "target_address", "hardware"):
        check(left[field] == right[field], f"Phases differ in {field}")
    matching_fixture(left, right)


def matching_fixture(left, right):
    for field in ("source_commit", "release_commits", "files"):
        check(left["source"][field] == right["source"][field], "Fixture inputs differ")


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
    check(
        datetime.fromisoformat(live["verified_at"])
        < datetime.fromisoformat(after["verified_at"]),
        "Teardown verification predates the live positive control",
    )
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
            f"Unexpected GCP machine shape for {role}",
        )
        shapes[role] = {"machine_type": kind, "threads_per_core": threads}
    return shapes


def paired_observations(study):
    names = {role: arm for arm, role in ROLES.items()}
    for config, route, (pair, (left, right)), idx in product(
        CONFIGS, ROUTES, PAIRS.items(), range(study["settings"]["rounds"])
    ):
        a, fail_a = study["samples"][config, route, names[left], idx]
        b, fail_b = study["samples"][config, route, names[right], idx]
        ok = not (fail_a or fail_b)
        yield {
            "python": study["abi"],
            "workers": CONFIGS[config],
            "route": route,
            "round": idx,
            "pair": pair,
            "qualified": ok,
            "numerator_qualification_reasons": " | ".join(fail_a),
            "denominator_qualification_reasons": " | ".join(fail_b),
            "rps_ratio": a["ok_rps"] / b["ok_rps"] if ok else None,
            "p99_ratio": a["p99_ms"] / b["p99_ms"] if ok else None,
        }


def phase_receipt(study):
    source = study["source"]
    safe_builds = {}
    for arm, rec in study["builds"].items():
        fields = (
            (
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
            if arm != "axum"
            else (
                "axum_sha256",
                "axum_lock_sha256",
                "axum_manifest_sha256",
                "axum_source_sha256",
                "axum_version",
                "tokio_version",
                "rustc",
            )
        )
        safe_builds[arm] = {key: rec[key] for key in fields if key in rec}
        if arm == "fastapi":
            safe_builds[arm]["installed_packages"] = (
                rec["versions"] | FASTAPI_TRANSITIVE
            )
        elif arm in ("candidate", "release"):
            safe_builds[arm]["installed_packages"] = rec["versions"]

    return {
        "python": study["abi"],
        "started_utc": study["started"],
        "settings": study["settings"],
        "hardware": study["hardware"],
        "oha": study["oha"],
        "raw_sha256": study["raw_sha256"],
        "source": {
            k: source[k]
            for k in ("source_commit", "release_commits", "files", "bundle_sha256")
        },
        "builds": safe_builds,
        "counts": {
            role: aggregate(
                [pair for key, pair in study["samples"].items() if key[2] == arm]
            )
            for arm, role in ROLES.items()
        },
    }


def run_analysis(scored_dirs, smoke_dirs, allocation, output):

    studies = sorted((audit_phase(p) for p in scored_dirs), key=lambda s: s["abi"])
    smoke = sorted(
        (audit_phase(p, full_matrix=False) for p in smoke_dirs), key=lambda s: s["abi"]
    )
    check(
        [s["abi"] for s in studies] == list(LABELS)
        and [s["abi"] for s in smoke] == list(LABELS),
        "Require both scored and smoke ABIs",
    )
    for study in [*studies, *smoke]:
        matching_platform(studies[0], study)
        check(
            study["builds"]["axum"] == studies[0]["builds"]["axum"],
            "Native Axum binary, toolchain or locked dependency changed across phases",
        )
    for a, b in zip(studies, smoke, strict=True):
        check(a["builds"] == b["builds"], "Smoke and scored build identities differ")
        check(
            all(not reasons for _, reasons in b["samples"].values()),
            "Smoke phase has excluded observations",
        )
    teardown = None
    if allocation:
        teardown = verify_cleanup(allocation, studies + smoke)
        teardown["machine_shapes"] = machine_shapes(allocation)
    provenance = {
        name: {s["abi"]: phase_receipt(s) for s in data}
        for name, data in (("scored", studies), ("smoke", smoke))
    }
    provenance["teardown"] = teardown
    matrix = [r for s in studies for r in matrix_rows(s)]
    records = {
        "comparison.csv": matrix,
        "samples.csv": [r for s in studies for r in sample_rows(s)],
        "smoke.csv": [r for s in smoke for r in sample_rows(s)],
        "pairs.csv": [r for s in studies for r in paired_observations(s)],
    }
    output.mkdir(parents=True, exist_ok=True)
    for filename, rows in records.items():
        with (output / filename).open("w", newline="") as stream:
            writer = csv.DictWriter(stream, list(rows[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    (output / "provenance.json").write_text(json.dumps(provenance, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phases", type=Path, nargs="*", help="two scored phase directories"
    )
    parser.add_argument(
        "--check-phase", type=Path, help="qualify a complete four-worker smoke phase"
    )
    parser.add_argument(
        "--smoke", type=Path, nargs=2, help="two smoke phase directories"
    )
    parser.add_argument(
        "--allocation",
        type=Path,
        help="completed GCP allocation and independent verification receipts",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="destination for reports, comparison data and provenance",
    )
    args = parser.parse_args()
    try:
        if args.check_phase:
            study = audit_phase(args.check_phase, full_matrix=False)
            excluded = [(k, v) for k, (_, v) in study["samples"].items() if v]
            check(not excluded, f"Smoke failed qualification: {excluded[:3]}")
            print(
                f"{args.check_phase.name}: {len(study['samples'])}/{len(study['samples'])} qualified"
            )
            return
        if len(args.phases) != 2 or not args.smoke or not args.output:
            parser.error("two scored phases, --smoke and --output are required")
        run_analysis(args.phases, args.smoke, args.allocation, args.output)
    except (ValueError, KeyError, TypeError, OSError, IndexError) as exc:
        parser.exit(1, f"Benchmark audit failed: {exc}\n")


if __name__ == "__main__":
    main()
