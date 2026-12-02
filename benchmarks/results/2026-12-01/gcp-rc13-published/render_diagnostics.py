"""Audit focused worker census runs and export anonymised CPU and socket measurements."""

from __future__ import annotations

import argparse
import csv
from pathlib import Path


def check(condition, message):
    if not condition:
        raise ValueError(message)


def time_delta(before, after, fields):
    delta = sum(after[field] - before[field] for field in fields)
    check(delta >= 0, "A CPU counter went backwards")
    return delta


def process_ticks(before, after, expected_pids, fields):
    observed = []
    for census in (before, after):
        entries = {proc["pid"]: proc for proc in census["workers"]}
        check(set(entries) == expected_pids, "Census missed a ready worker")
        observed.append(entries)
    first, last = observed
    check(
        all(
            first[pid]["start_jiffies"] == last[pid]["start_jiffies"]
            for pid in expected_pids
        ),
        "Worker identity changed during load",
    )
    ordered = [
        time_delta(first[pid], last[pid], fields) for pid in sorted(expected_pids)
    ]
    leader_first, leader_last = before["leader"], after["leader"]
    check(
        leader_first is not None
        and leader_last is not None
        and (leader_first["pid"], leader_first["start_jiffies"])
        == (leader_last["pid"], leader_last["start_jiffies"]),
        "Server leader identity changed during load",
    )
    leader = (
        time_delta(leader_first, leader_last, fields)
        if leader_first["pid"] not in expected_pids
        else 0
    )
    return ordered, leader


def value_row(study, phase, key, sample, reasons, *, workers, role):
    _, route, _, index = key
    observed = sample["worker_census"]
    before, during, after = (observed[name] for name in ("before", "during", "after"))
    ready = set(sample["worker_startup"]["observed_ready_pids"])
    tick_rate = before["clock_ticks_per_second"]
    check(
        type(tick_rate) is int
        and tick_rate > 0
        and tick_rate == after["clock_ticks_per_second"],
        "Inconsistent Linux clock tick rate",
    )
    check(
        during is not None
        and before["monotonic_ns"] < during["monotonic_ns"] < after["monotonic_ns"],
        "Measurement is missing a midpoint census",
    )
    midpoint = {proc["pid"]: proc for proc in during["workers"]}
    check(
        set(midpoint) == ready and len(ready) == workers,
        "Midpoint census did not capture the confirmed worker pool",
    )
    ordered = sorted(ready)
    counts = [midpoint[pid]["established"] for pid in ordered]
    user_ticks, leader_user_ticks = process_ticks(
        before, after, ready, ("user_jiffies",)
    )
    sys_ticks, leader_sys_ticks = process_ticks(
        before, after, ready, ("system_jiffies",)
    )
    worker_ticks = [
        user + system for user, system in zip(user_ticks, sys_ticks, strict=True)
    ]
    timed_ok = sample["successful_responses"]
    per_reply = 1_000_000 / (tick_rate * timed_ok) if timed_ok and not reasons else None
    cpu_totals = {
        field: sum(
            time_delta(before["per_cpu"][cpu], after["per_cpu"][cpu], (field,))
            for cpu in before["per_cpu"]
        )
        for field in (
            "idle_jiffies",
            "user_jiffies",
            "system_jiffies",
            "irq_jiffies",
            "softirq_jiffies",
            "steal_jiffies",
            "net_rx",
            "net_tx",
        )
    }

    def cpu_per_reply(ticks):
        return round(ticks * per_reply, 6) if per_reply is not None else None

    return {
        "phase": phase,
        "python": study["abi"],
        "workers": workers,
        "route": route,
        "framework": role,
        "round": index + 1,
        "connections": sample["connections"],
        "qualified": not reasons,
        "qualification_reasons": ", ".join(reasons),
        "ok_rps": sample["ok_rps"],
        "p99_ms": sample["p99_ms"],
        "http_200": timed_ok,
        "server_cpu": sample["server_cpu"],
        "client_cpu": sample["client_cpu"],
        "worker_sockets": " ".join(map(str, counts)),
        "port_established": during["port_established"],
        "complete_socket_pool": sum(counts)
        == during["port_established"]
        == sample["connections"],
        "worker_socket_spread": max(counts) - min(counts),
        "worker_cpu_ticks": " ".join(map(str, worker_ticks)),
        "worker_user_us_per_reply": cpu_per_reply(sum(user_ticks)),
        "worker_system_us_per_reply": cpu_per_reply(sum(sys_ticks)),
        "worker_total_us_per_reply": cpu_per_reply(sum(worker_ticks)),
        "leader_cpu_us_per_reply": cpu_per_reply(leader_user_ticks + leader_sys_ticks),
        **{f"host_{field}": amount for field, amount in cpu_totals.items()},
    }


def main():
    from render_results import CONFIGS, ROLES, audit_phase

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phases", nargs="+", type=Path, help="completed worker census phases"
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        rows = []
        for index, phase in enumerate(args.phases, start=1):
            study = audit_phase(phase, full_matrix=False)
            check(
                study["settings"].get("worker_census") is True,
                "Worker census was disabled",
            )
            for key, (sample, reasons) in sorted(study["samples"].items()):
                rows.append(
                    value_row(
                        study,
                        index,
                        key,
                        sample,
                        reasons,
                        workers=CONFIGS[key[0]],
                        role=ROLES[key[2]],
                    )
                )
        with args.output.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, list(rows[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Diagnostic audit failed: {error}\n")


if __name__ == "__main__":
    main()
