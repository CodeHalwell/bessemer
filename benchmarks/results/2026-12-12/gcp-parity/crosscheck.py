"""Read-only, standard-library cross-check of raw GCP phase data and exported tables."""

import argparse
import csv
import hashlib
import itertools
import json
import math
from collections import Counter
from pathlib import Path
from statistics import median

ABIS = {"standard": "3.14.7", "ft": "3.14.7t"}
ROUTES = [
    "json",
    "items",
    "echo",
    "echo-c16",
    "cpu-inline",
    "cpu-sync",
    "large-echo",
    "bytes",
    "models256",
    "models256-c16",
    "io",
]
SMALL = {"echo-c16", "cpu-inline", "cpu-sync", "large-echo", "bytes", "models256-c16"}
CANDIDATES = {"bessemer-candidate": "candidate", "bessemer-release": "release"}
OTHERS = {"fastapi-standard": "fastapi", "axum": "axum"}


def check(condition, message):
    if not condition:
        raise ValueError(message)


def verify(record, expected, label):
    for field, target in expected.items():
        actual = record[field]
        if isinstance(target, float):
            ok = actual not in ("", None) and math.isclose(
                float(actual), target, rel_tol=1e-12
            )
        else:
            ok = str(actual) == ("" if target is None else str(target))
        check(ok, f"{label} {field}: {actual!r}, expected {target!r}")


def index(rows, *keys):
    result = {}
    for row in rows:
        key = tuple(str(row[k]) for k in keys)
        check(key not in result, f"Duplicate {key}")
        result[key] = row
    return result


def table(path, *keys):
    with path.open(newline="") as stream:
        return index(csv.DictReader(stream), *keys)


def measure(obs, line, prefix, label):
    statuses, errors = obs["status_codes"], obs["error_distribution"]
    for counts in (statuses, errors):
        check(
            isinstance(counts, dict)
            and all(type(n) is int and n >= 0 for n in counts.values()),
            f"{label} incomplete {prefix} distribution",
        )
    check(
        json.loads(line[prefix + "_http_status_counts"]) == statuses,
        f"{label} HTTP status mismatch",
    )
    completed, successful, failed = (
        sum(statuses.values()),
        statuses.get("200", 0),
        sum(errors.values()),
    )
    elapsed = obs["elapsed_seconds"]
    check(
        elapsed > 0 and math.isfinite(elapsed), f"{label} invalid {prefix} elapsed time"
    )
    rate = successful / elapsed
    verify(
        obs,
        {
            "completed_responses": completed,
            "successful_responses": successful,
            "non_200": completed - successful,
            "errors": failed,
            "ok_rps": rate,
        },
        label,
    )
    totals = Counter(
        counts_n=1,
        attempts=completed + failed,
        http_200=successful,
        non_200=completed - successful,
        transport=failed,
        failures=completed - successful + failed,
    )
    verify(
        line,
        {
            prefix + "_" + k: totals[k]
            for k in ("http_200", "non_200", "transport", "attempts")
        },
        label,
    )
    verify(
        line,
        {
            prefix + "_response_body_bytes": obs["response_body_bytes"],
            ("warmup_" if prefix == "warmup" else "") + "elapsed_seconds": elapsed,
        },
        label,
    )
    return rate, totals


def summarize(rows):
    rows = list(rows)
    valid = [r for r in rows if r["valid"]]
    summary = {"planned": len(rows), "qualified": len(valid)}
    for field in ("rps", "p99_ms"):
        summary[field] = median(r[field] for r in valid) if valid else None
    for phase in ("timed", "warmup"):
        for key in rows[0][phase]:
            summary[f"{phase}_{key}"] = sum(r[phase][key] for r in rows)
    return summary


def paired(left, right):
    if left["valid"] and right["valid"]:
        return left["rps"] / right["rps"], left["p99_ms"] / right["p99_ms"]
    return None, None


def compare(abi, data, roles, rounds, matrix, pairs):
    paired_count = 0
    for workers, route in itertools.product((1, 4), ROUTES):
        row = matrix.pop((abi, str(workers), route))
        label = f"{abi} {workers}w {route}"
        verify(row, {"clients": 16 if route in SMALL else 64}, label)
        for role in roles:
            group = [data[workers, route, role, i] for i in range(rounds)]
            expected = summarize(group)
            scale = [
                paired(r, data[1, route, role, i])[0]
                for i, r in enumerate(group)
                if workers == 4
            ]
            scale = [v for v in scale if v is not None]
            expected.update(
                scaling_pairs=len(scale) if workers == 4 else None,
                scaling_4_over_1=median(scale) if scale else None,
            )
            verify(row, {role + "_" + k: v for k, v in expected.items()}, label)
        for a, b in itertools.combinations(roles, 2):
            name = a + "_" + b
            ratios = []
            for i in range(rounds):
                key = (abi, str(workers), route, str(i), name)
                detail = pairs.pop(key)
                left, right = data[workers, route, a, i], data[workers, route, b, i]
                rate, latency = paired(left, right)
                verify(
                    detail,
                    {
                        "qualified": rate is not None,
                        "rps_ratio": rate,
                        "p99_ratio": latency,
                        "numerator_qualification_reasons": left["reason"],
                        "denominator_qualification_reasons": right["reason"],
                    },
                    key,
                )
                if rate is not None:
                    ratios.append((rate, latency))
            paired_count += len(ratios)
            verify(row, {name + "_pairs": len(ratios)}, label)
            for pos, metric in enumerate(("rps", "p99")):
                values = [v[pos] for v in ratios]
                for suffix, fn in (("ratio", median), ("min", min), ("max", max)):
                    verify(
                        row,
                        {f"{name}_{metric}_{suffix}": fn(values) if values else None},
                        label,
                    )
    return paired_count


def run(args):
    output = args.output or args.study / "publication"
    arms = ({"bessemer-rc14": "rc14"} if args.reference else CANDIDATES) | OTHERS
    provenance = json.loads((output / "provenance.json").read_text())
    matrix = table(output / "comparison.csv", "python", "workers", "workload")
    pairs = table(output / "pairs.csv", "python", "workers", "route", "round", "pair")
    result = {
        "comparisons": len(matrix),
        "pairs": len(pairs),
        "qualified_pairs": 0,
        "phases": {},
    }
    for stage, filename in (("scored", "samples.csv"), ("smoke", "smoke.csv")):
        lines = table(
            output / filename, "python", "config", "route", "framework", "round"
        )
        scored = stage == "scored"
        workers, rounds = ((1, 4), args.rounds) if scored else ((4,), 1)
        for mode, abi in ABIS.items():
            name = stage + "-" + mode
            raw = (args.study / name / "raw.json").read_bytes()
            receipt = provenance[stage][abi]
            check(
                hashlib.sha256(raw).hexdigest() == receipt["raw_sha256"],
                f"{name} raw SHA mismatch",
            )
            data = {}
            rows = index(
                json.loads(raw)["samples"], "config", "route", "framework", "round"
            )
            for w, route, arm, i in itertools.product(
                workers, ROUTES, arms, range(rounds)
            ):
                key = (f"{w}-core", route, arm, str(i))
                sample = rows.pop(key)
                line = lines.pop((abi, *key))
                label = (name, *key)
                rate, timed = measure(sample, line, "timed", label)
                _, warmup = measure(sample["warmup"], line, "warmup", label)
                clients = (16 if route in SMALL else 64) if scored else 4
                check(
                    sample["connections"] == clients, f"{label} unexpected concurrency"
                )
                valid = sample["eligible"] is True and not sample["eligibility_reasons"]
                if valid:
                    check(
                        not timed["failures"]
                        and not warmup["failures"]
                        and rate > 0
                        and sample["p99_ms"] > 0,
                        f"{label} incorrectly qualified",
                    )
                expected = {
                    "workers": w,
                    "qualified": str(valid).lower(),
                    "ok_rps": rate,
                    "connections": sample["connections"],
                    "phase": "standard" if mode == "standard" else "free-threaded",
                }
                expected.update(
                    {
                        k: sample[k]
                        for k in ("p50_ms", "p99_ms", "client_cpu", "server_cpu")
                    }
                )
                verify(line, expected, label)
                check(
                    bool(line["qualification_reasons"]) != valid,
                    f"{label} qualification reason mismatch",
                )
                data[w, route, arms[arm], i] = {
                    "valid": valid,
                    "reason": line["qualification_reasons"],
                    "rps": rate,
                    "p99_ms": sample["p99_ms"],
                    "timed": timed,
                    "warmup": warmup,
                }
            check(not rows, f"{name} unexpected raw rows")
            for role in arms.values():
                group = (r for k, r in data.items() if k[2] == role)
                verify(receipt["counts"][role], summarize(group), f"{name} {role}")
            totals = summarize(data.values())
            summary = {"planned": totals["planned"], "qualified": totals["qualified"]}
            for phase in ("timed", "warmup"):
                counts = {
                    k: totals[phase + "_" + k]
                    for k in (
                        "attempts",
                        "http_200",
                        "non_200",
                        "transport",
                        "failures",
                    )
                }
                counts["completed"] = counts["http_200"] + counts["non_200"]
                summary[phase] = counts
            result["phases"][name] = summary
            if scored:
                result["qualified_pairs"] += compare(
                    abi, data, arms.values(), rounds, matrix, pairs
                )
            else:
                check(
                    summary["planned"] == summary["qualified"],
                    f"{name} did not qualify all smoke samples",
                )
        check(not lines, f"Unexpected rows in {filename}")
    check(not matrix and not pairs, "Unexpected matrix or pair rows")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "study", type=Path, help="Parent of the four raw phase directories"
    )
    parser.add_argument(
        "output",
        type=Path,
        nargs="?",
        help="Rendered CSV directory (default STUDY/publication)",
    )
    parser.add_argument("--rounds", type=int, default=3, help="Expected scored rounds")
    parser.add_argument(
        "--reference",
        action="store_true",
        help="Validate the historical RC14 three-arm fixture",
    )
    try:
        run(parser.parse_args())
    except (KeyError, TypeError, ValueError, OSError, ZeroDivisionError) as error:
        parser.exit(1, f"Cross-check failed: {error}\n")
