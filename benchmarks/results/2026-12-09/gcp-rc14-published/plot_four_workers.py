"""Plot four-worker release changes from the qualified RC14 study CSVs."""

import argparse
import csv
import math
from pathlib import Path
from statistics import median

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.ticker import FuncFormatter, MaxNLocator

ROUTES = {
    "json": "Small JSON",
    "items": "Typed path and query",
    "echo": "20-item echo",
    "echo-c16": "20-item echo",
    "cpu-inline": "Inline CPU checksum",
    "cpu-sync": "Sync CPU checksum",
    "large-echo": "1,000-item echo",
    "bytes": "256 KiB download",
    "models256": "256-model response",
    "models256-c16": "256-model response",
    "io": "Yielding I/O",
}
BUILDS = {
    "3.14.7": ("Standard CPython", "#006B80", "o", -0.16),
    "3.14.7t": ("Free-threaded CPython", "#B24E21", "D", 0.16),
}
METRICS = {
    "rps": ("ok_rps", "Throughput", "Higher is faster"),
    "p99": ("p99_ms", "p99 latency", "Lower is faster"),
}
RELEASES = ("bessemer-rc14", "bessemer-rc13")


def rows(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def measurements(results):
    samples = {}
    clients = {}
    for row in rows(results / "samples.csv"):
        if row["workers"] != "4" or row["framework"] not in RELEASES:
            continue
        route, abi, round_id = row["route"], row["python"], int(row["round"])
        key = (route, abi, round_id, row["framework"])
        if (
            key in samples
            or route not in ROUTES
            or abi not in BUILDS
            or round_id not in range(3)
        ):
            raise ValueError(f"Unexpected or duplicate scored sample {key}")
        if clients.setdefault(route, row["connections"]) != row["connections"]:
            raise ValueError(f"Mismatched client count for {route}")
        samples[key] = row
    if len(samples) != len(ROUTES) * len(BUILDS) * 3 * len(RELEASES):
        raise ValueError("Four-worker release matrix is incomplete")

    aggregate = {
        (row["workload"], row["python"]): row
        for row in rows(results / "comparison.csv")
        if row["workers"] == "4"
    }
    values = {}
    for route in ROUTES:
        for abi in BUILDS:
            comparison = aggregate[route, abi]
            for metric, (field, _, _) in METRICS.items():
                ratios = []
                for index in range(3):
                    a, b = (samples[route, abi, index, release] for release in RELEASES)
                    if a["qualified"] == b["qualified"] == "true":
                        ratio = float(a[field]) / float(b[field])
                        if not math.isfinite(ratio) or ratio <= 0:
                            raise ValueError(
                                f"Invalid {field} in {route}, {abi}, round {index}"
                            )
                        ratios.append(ratio)
                prefix = f"rc14_rc13_{metric}"
                if int(comparison["rc14_rc13_pairs"]) != len(ratios):
                    raise ValueError(f"Qualification mismatch for {route}, {abi}")
                if len(ratios) < 3:
                    if comparison[f"{prefix}_ratio"]:
                        raise ValueError(
                            f"Incomplete release comparison was reported for {route}, {abi}"
                        )
                    values[route, abi, metric] = None
                    continue
                triple = min(ratios), median(ratios), max(ratios)
                for column, computed in zip(("min", "ratio", "max"), triple):
                    if not math.isclose(
                        float(comparison[f"{prefix}_{column}"]), computed, rel_tol=1e-10
                    ):
                        raise ValueError(
                            f"{route}, {abi}, {metric} {column} differs from comparison.csv"
                        )
                values[route, abi, metric] = tuple(
                    100 * (ratio - 1) for ratio in triple
                )
    return clients, values


def plot(results, output):
    clients, values = measurements(results)
    ink, muted, rule = "#192C34", "#49606B", "#DDE5E6"
    plt.rcParams.update(
        {"font.family": "DejaVu Sans", "font.size": 10, "text.color": ink}
    )
    fig, axes = plt.subplots(1, 2, figsize=(11, 6.9), sharey=True)
    fig.subplots_adjust(left=0.29, right=0.965, bottom=0.14, top=0.76, wspace=0.22)
    fig.text(
        0.035,
        0.935,
        "RC14 versus RC13 on four workers",
        fontsize=20,
        fontweight="semibold",
        color=ink,
    )
    fig.text(
        0.036,
        0.885,
        "GCP Linux x86-64  ·  CPython 3.14.7  ·  HTTP/1.1  ·  three paired rounds",
        fontsize=10,
        color=muted,
    )
    handles = [
        Line2D([], [], color=c, marker=m, markersize=5.5, linewidth=1.3, label=t)
        for t, c, m, _ in BUILDS.values()
    ]
    fig.legend(
        handles=handles,
        loc="lower left",
        bbox_to_anchor=(0.029, 0.8),
        ncols=2,
        frameon=False,
        columnspacing=1.8,
        handlelength=2.2,
        fontsize=9.5,
    )
    fig.text(0.035, 0.786, "Workload", fontsize=11.5, fontweight="semibold")
    fig.text(0.254, 0.786, "Clients", fontsize=9, color=muted, ha="right")

    for ax, (metric, (_, title, direction)) in zip(axes, METRICS.items()):
        ax.set_title(title, loc="left", fontweight="semibold", fontsize=12, pad=13)
        ax.set_title(direction, loc="right", color=muted, fontsize=9, pad=13)
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color(rule)
        ax.tick_params(axis="y", left=False, labelleft=False)
        ax.tick_params(axis="x", colors=muted, labelsize=9, length=3)
        ax.axvline(0, color="#728790", linewidth=1.1, zorder=1)
        for i, (route, label) in enumerate(ROUTES.items()):
            ax.axhline(i + 0.5, color=rule, lw=0.55, zorder=0)
            if ax is axes[0]:
                y_fig = 0.76 - (i + 0.5) * (0.76 - 0.14) / len(ROUTES)
                fig.text(0.035, y_fig, label, fontsize=10, va="center")
                fig.text(
                    0.254,
                    y_fig,
                    clients[route],
                    fontsize=9.5,
                    va="center",
                    ha="right",
                    color=muted,
                )
            for abi, (_, color, marker, offset) in BUILDS.items():
                data, y = values[route, abi, metric], i + offset
                if data is None:
                    ax.text(
                        0.01,
                        y,
                        "incomplete",
                        transform=ax.get_yaxis_transform(),
                        size=7.5,
                        va="center",
                        color=color,
                    )
                    continue
                low, mid, high = data
                ax.hlines(y, low, high, color=color, lw=1.6, alpha=0.75, zorder=2)
                ax.plot(
                    mid,
                    y,
                    marker=marker,
                    color=color,
                    markeredgecolor="white",
                    markeredgewidth=0.55,
                    markersize=6.1,
                    zorder=3,
                )
        ax.set_ylim(len(ROUTES) - 0.5, -0.5)
        ax.margins(x=0.08)
        ax.xaxis.set_major_locator(MaxNLocator(nbins=5, min_n_ticks=3))
        ax.xaxis.set_major_formatter(
            FuncFormatter(lambda x, _: f"{x:g}%".replace("-", "−"))
        )
        ax.grid(axis="x", color=rule, lw=0.55, zorder=0)
    fig.text(
        0.035,
        0.043,
        "Change relative to RC13. Markers show the median within-round change. Lines span the three observed rounds.",
        fontsize=9.1,
        color=muted,
    )
    fig.savefig(
        output,
        dpi=220,
        facecolor="white",
        metadata={"Title": "Four-worker Bessemer RC14 and RC13 comparison"},
    )
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    plot(args.results, args.output)
