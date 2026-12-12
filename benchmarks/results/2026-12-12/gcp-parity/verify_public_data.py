"""Recompute the Axum study's published comparisons from its observation CSVs."""

import argparse
import csv
import json
from collections import defaultdict
from hashlib import sha256
from itertools import product
from math import isclose
from pathlib import Path
from statistics import median

ARMS = {
    "candidate": "bessemer-candidate",
    "release": "bessemer-release",
    "fastapi": "fastapi-standard",
    "axum": "axum",
}
PAIRS = (
    ("candidate", "release"),
    ("candidate", "fastapi"),
    ("candidate", "axum"),
    ("release", "axum"),
    ("release", "fastapi"),
    ("fastapi", "axum"),
)
PASSES = ("3.14.7", "3.14.7t")


def require(value, message):
    if not value:
        raise ValueError(message)


def read_json(path):
    return json.loads(path.read_bytes())


def read_table(directory, name):
    with (directory / (name + ".csv")).open(newline="") as f:
        return list(csv.DictReader(f))


def key_samples(rows):
    by = {
        (r["python"], int(r["workers"]), r["route"], r["framework"], int(r["round"])): r
        for r in rows
    }
    require(len(by) == len(rows), "Duplicate observation")
    return by


def check_number(actual, expected, field):
    equal = (
        (actual is None or actual == "")
        if expected is None
        else actual not in (None, "")
        and isclose(float(actual), float(expected), rel_tol=1e-11, abs_tol=1e-11)
    )
    require(equal, f"Mismatch for {field}: {actual} vs {expected}")


def check_aggregate(row, samples, prefix=""):
    eligible = [r for r in samples if r["qualified"] == "true"]
    check_number(row[prefix + "qualified"], len(eligible), "qualified")
    check_number(row[prefix + "planned"], len(samples), "planned")
    for field, source in (("rps", "ok_rps"), ("p99_ms", "p99_ms")):
        check_number(
            row[prefix + field],
            median(float(r[source]) for r in eligible) if eligible else None,
            field,
        )
    for phase in ("timed", "warmup"):
        keys = [
            phase + "_" + field
            for field in ("http_200", "non_200", "transport", "attempts")
        ]
        valid = [s for s in samples if all(s[k] != "" for k in keys)]
        check_number(row[prefix + phase + "_counts_n"], len(valid), phase + "_counts_n")
        for key in keys:
            check_number(
                row[prefix + key],
                sum(int(s[key]) for s in samples)
                if len(valid) == len(samples)
                else None,
                key,
            )
        expected = (
            sum(
                int(s[phase + "_non_200"]) + int(s[phase + "_transport"]) for s in valid
            )
            if len(valid) == len(samples)
            else None
        )
        check_number(row[prefix + phase + "_failures"], expected, phase + " failures")


def check_live_sample(sample, receipt, role, abi):
    if sample["qualified"] != "true":
        require(
            bool(sample["qualification_reasons"]), "Excluded observation lacks a reason"
        )
        return
    require(not sample["qualification_reasons"], "Qualified observation has exclusions")
    expected_count = int(sample["workers"])
    require(
        sample["server_affinity"] == " ".join(str(n) for n in range(expected_count)),
        "Unexpected server affinity",
    )
    check_number(
        sample["ready_tokio_threads"]
        if role == "axum"
        else sample["ready_python_workers"],
        expected_count,
        "worker count",
    )
    build = receipt["builds"][role]
    body_size = int(sample["body_bytes"])
    require(body_size > 0 and len(sample["body_sha256"]) == 64, "Missing body probe")
    for edge in ("before", "after"):
        require(
            sample["body_sha256_" + edge] == sample["body_sha256"],
            "Body digest differs",
        )
        check_number(sample["body_bytes_" + edge], body_size, "body size")
        require(
            sample["live_process_in_ready_set_" + edge].lower() == "true",
            "Live process not observed ready",
        )
        native = build.get("native_sha256") or build.get("axum_sha256") or ""
        require(
            sample["live_native_sha256_" + edge] == native,
            "Live artifact differs from build receipt",
        )
        if role != "axum":
            ft = abi.endswith("t")
            for f, val in (
                ("gil_enabled", not ft),
                ("free_threaded", ft),
                ("jit_enabled", False),
            ):
                require(
                    sample[f + "_" + edge].lower() == str(val).lower(),
                    "Python GIL or JIT state differs",
                )
    for phase in ("timed", "warmup"):
        ok = int(sample[phase + "_http_200"])
        require(
            ok > 0 and json.loads(sample[phase + "_http_status_counts"]) == {"200": ok},
            "Qualified observation has unsuccessful responses",
        )
        check_number(sample[phase + "_transport"], 0, "transport errors")
        check_number(
            sample[phase + "_response_body_bytes"],
            ok * body_size,
            "aggregate body bytes",
        )
    check_number(
        sample["ok_rps"],
        int(sample["timed_http_200"]) / float(sample["elapsed_seconds"]),
        "successful throughput",
    )
    require(
        0 <= float(sample["client_cpu"]) < 0.85
        and 0 <= float(sample["server_cpu"]) <= 1,
        "CPU qualification failed",
    )
    require(float(sample["p99_ms"]) > 0, "Qualified observation lacks a positive p99")


def audit_raw(directory, provenance, stage, data):
    for abi in PASSES:
        mode = "ft" if abi.endswith("t") else "standard"
        phase = directory / f"{stage}-{mode}"
        raw = phase / "raw.json"
        require(
            sha256(raw.read_bytes()).hexdigest()
            == provenance[stage][abi]["raw_sha256"],
            f"Raw {phase.name} digest mismatch",
        )
        samples = read_json(raw)["samples"]
        require(
            sum(k[0] == abi for k in data) == len(samples), "Wrong raw sample count"
        )
        for r in samples:
            key = (
                abi,
                int(r["config"].split("-")[0]),
                r["route"],
                r["framework"],
                r["round"],
            )
            public = data[key]
            for col in (
                "connections",
                "ok_rps",
                "p99_ms",
                "p50_ms",
                "server_cpu",
                "client_cpu",
                "elapsed_seconds",
            ):
                check_number(public[col], r.get(col), col)
            for label, measurement in (("timed", r), ("warmup", r["warmup"])):
                codes = measurement.get("status_codes")
                if isinstance(codes, dict):
                    require(
                        json.loads(public[label + "_http_status_counts"]) == codes,
                        "HTTP statuses differ",
                    )
                errors = measurement.get("error_distribution")
                check_number(
                    public[label + "_transport"],
                    sum(errors.values()) if isinstance(errors, dict) else None,
                    "transport",
                )
                check_number(
                    public[label + "_response_body_bytes"],
                    measurement.get("response_body_bytes"),
                    "response bytes",
                )
            for side in ("before", "after"):
                probe = r.get("body_" + side) or {}
                live = r.get("runtime_" + side) or {}
                require(
                    public["body_sha256_" + side] == (probe.get("sha256") or ""),
                    "Body probe differs",
                )
                check_number(
                    public["body_bytes_" + side], probe.get("bytes"), "body bytes"
                )
                require(
                    public["live_native_sha256_" + side]
                    == (live.get("native_sha256") or live.get("binary_sha256") or ""),
                    "Native probe differs",
                )


def audit(directory, raw_directory=None):
    receipt = read_json(directory / "provenance.json")
    samples = key_samples(read_table(directory, "samples"))
    smoke = key_samples(read_table(directory, "smoke"))
    require(
        len(samples) == 528 and len(smoke) == 88, "Wrong scored or smoke sample count"
    )
    for stage, data in (("scored", samples), ("smoke", smoke)):
        if raw_directory is not None:
            audit_raw(raw_directory, receipt, stage, data)
        for abi, role in product(PASSES, ARMS):
            phase = [
                r for key, r in data.items() if key[0] == abi and key[3] == ARMS[role]
            ]
            check_aggregate(receipt[stage][abi]["counts"][role], phase)
            for sample in phase:
                check_live_sample(sample, receipt[stage][abi], role, abi)
    comps = read_table(directory, "comparison")
    require(
        len(comps) == 44
        and len({(r["python"], r["workers"], r["workload"]) for r in comps}) == 44,
        "Wrong number of comparison cells",
    )
    observations = read_table(directory, "pairs")
    detail = {
        (r["python"], int(r["workers"]), r["route"], int(r["round"]), r["pair"]): r
        for r in observations
    }
    require(len(observations) == len(detail) == 792, "Wrong pair coverage")
    cardinality = defaultdict(int)
    for c in comps:
        abi, n, route = c["python"], int(c["workers"]), c["workload"]
        group = {
            role: [samples[abi, n, route, arm, i] for i in range(3)]
            for role, arm in ARMS.items()
        }
        for role, rows in group.items():
            check_aggregate(c, rows, role + "_")
            require(
                all(r["connections"] == c["clients"] for r in rows),
                "Unexpected connection count",
            )
            if n == 4:
                ratios = [
                    float(r["ok_rps"]) / float(single["ok_rps"])
                    for i, r in enumerate(rows)
                    if (single := samples[abi, 1, route, ARMS[role], i])["qualified"]
                    == r["qualified"]
                    == "true"
                ]
                check_number(
                    c[role + "_scaling_pairs"], len(ratios), "scaling pair count"
                )
                check_number(
                    c[role + "_scaling_4_over_1"],
                    median(ratios) if ratios else None,
                    "throughput scaling",
                )
        for left, right in PAIRS:
            pair = f"{left}_{right}"
            values = {"rps": [], "p99": []}
            for i, (a, b) in enumerate(zip(group[left], group[right], strict=True)):
                measured = detail[abi, n, route, i, pair]
                ok = a["qualified"] == b["qualified"] == "true"
                require(
                    measured["qualified"].lower() == str(ok).lower(),
                    "Pair qualification differs",
                )
                for arm, s in (("numerator", a), ("denominator", b)):
                    require(
                        measured[arm + "_qualification_reasons"]
                        == s["qualification_reasons"],
                        "Pair reasons differ",
                    )
                for name, field in (("rps", "ok_rps"), ("p99", "p99_ms")):
                    ratio = float(a[field]) / float(b[field]) if ok else None
                    check_number(measured[name + "_ratio"], ratio, "per-round " + name)
                    if ok:
                        values[name].append(ratio)
            count = len(values["rps"])
            cardinality[count] += 1
            check_number(c[pair + "_pairs"], count, "aggregate pair count")
            for name, vals in values.items():
                for label, fn in (("ratio", median), ("min", min), ("max", max)):
                    check_number(
                        c[f"{pair}_{name}_{label}"],
                        fn(vals) if vals else None,
                        pair + " " + name + " " + label,
                    )
    print(
        f"Verified {len(samples)} scored observations, {len(smoke)} smoke observations, {len(detail)} pairs and {len(comps)} workload/configuration cells"
    )
    print(
        "Jointly qualified rounds per three-round comparison:",
        dict(sorted(cardinality.items())),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("results", type=Path)
    p.add_argument(
        "--raw-directory",
        type=Path,
        help="also compare to the operator's original raw observations",
    )
    a = p.parse_args()
    audit(a.results, a.raw_directory)
