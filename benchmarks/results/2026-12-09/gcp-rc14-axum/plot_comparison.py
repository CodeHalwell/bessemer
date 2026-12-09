"""Plot qualified Bessemer/Axum throughput and latency ratios from the public CSVs."""

import argparse
import csv
import math
from itertools import product
from pathlib import Path
from statistics import median

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.ticker import FixedFormatter, FixedLocator, NullLocator

ROUTES = {
    "json": ("Small JSON", 64),
    "items": ("Typed path and query", 64),
    "echo": ("20-item echo", 64),
    "echo-c16": ("20-item echo", 16),
    "cpu-inline": ("Inline CPU checksum", 16),
    "cpu-sync": ("Sync CPU checksum", 16),
    "large-echo": ("1,000-item echo", 16),
    "bytes": ("256 KiB download", 16),
    "models256": ("256-model response", 64),
    "models256-c16": ("256-model response", 16),
    "io": ("1 ms timer", 64),
}
BUILDS = {
    "3.14.7": ("Standard CPython", "#007284", "o", -0.16),
    "3.14.7t": ("Free-threaded CPython", "#B34D27", "D", 0.16),
}
METRICS = ("rps", "p99")
WORKERS = (1, 4)
ROUND_IDS = {0, 1, 2}


def csv_rows(path):
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def measured_cells(directory):
    expected = set(product(BUILDS, WORKERS, ROUTES))
    comparisons = {}
    for row in csv_rows(directory / "comparison.csv"):
        key = row["python"], int(row["workers"]), row["workload"]
        if (
            key not in expected
            or key in comparisons
            or int(row["clients"]) != ROUTES[key[2]][1]
        ):
            raise ValueError(f"Unexpected aggregate or client count: {key}")
        comparisons[key] = row
    if set(comparisons) != expected:
        raise ValueError("Aggregate matrix is incomplete")

    pairs = {key: {} for key in expected}
    for row in csv_rows(directory / "pairs.csv"):
        if row["pair"] != "rc14_axum":
            continue
        key = row["python"], int(row["workers"]), row["route"]
        index = int(row["round"])
        if key not in pairs or index not in ROUND_IDS or index in pairs[key]:
            raise ValueError(f"Unexpected paired row: {key}, round {index}")
        eligible = row["qualified"].lower()
        if eligible not in ("true", "false"):
            raise ValueError(f"Invalid pair qualification: {key}, round {index}")
        values = {}
        for metric in METRICS:
            value = row[f"{metric}_ratio"]
            if eligible == "true":
                ratio = float(value)
                if not math.isfinite(ratio) or ratio <= 0:
                    raise ValueError(f"Invalid {metric} ratio: {key}, round {index}")
                values[metric] = ratio
            elif value:
                raise ValueError(f"Excluded pair has a ratio: {key}, round {index}")
        pairs[key][index] = values

    cells = {}
    for key, row in comparisons.items():
        if pairs[key].keys() != ROUND_IDS:
            raise ValueError(f"Missing paired rounds: {key}")
        included = [v for v in pairs[key].values() if v]
        count = len(included)
        if count != int(row["rc14_axum_pairs"]):
            raise ValueError(f"Qualification count disagrees: {key}")
        for metric in METRICS:
            published = [
                row[f"rc14_axum_{metric}_{s}"] for s in ("min", "ratio", "max")
            ]
            values = [v[metric] for v in included]
            if not values:
                if any(published):
                    raise ValueError(
                        f"Missing pairs have a published {metric} ratio: {key}"
                    )
                cells[*key, metric] = (0, None)
                continue
            bounds = min(values), median(values), max(values)
            if not all(
                math.isclose(a, float(b), rel_tol=1e-10)
                for a, b in zip(bounds, published)
            ):
                raise ValueError(
                    f"Paired {metric} values disagree with comparison.csv: {key}"
                )
            cells[*key, metric] = (count, bounds)
    return cells


def ratio_scale(cells, metric):
    endpoints = [1.0]
    for key, (_, bounds) in cells.items():
        if key[-1] == metric and bounds:
            endpoints.extend((bounds[0], bounds[2]))
    low = min(min(endpoints) / 1.15, 0.8)
    high = max(max(endpoints) * 1.15, 1.25)
    ticks = [
        base * 10.0**power
        for power in range(math.floor(math.log10(low)), math.ceil(math.log10(high)) + 1)
        for base in (1, 2, 5)
        if low <= base * 10.0**power <= high
    ]
    return (low, high), ticks


def make_plot(directory, destination):
    cells = measured_cells(directory)
    ink, muted, guide = "#192E36", "#49616A", "#D9E3E6"
    plt.rcParams.update(
        {"font.family": "DejaVu Sans", "font.size": 10, "text.color": ink}
    )
    fig, axes = plt.subplots(1, 4, figsize=(14.2, 7.6), sharey=True)
    fig.subplots_adjust(left=0.222, right=0.982, top=0.72, bottom=0.19, wspace=0.24)
    fig.text(
        0.035,
        0.928,
        "Bessemer RC14 versus native Rust Axum",
        size=23,
        weight="semibold",
        color=ink,
    )
    fig.text(
        0.036,
        0.877,
        "GCP Linux x86-64  ·  CPython 3.14.7  ·  Axum 0.8.9  ·  HTTP/1.1",
        size=11,
        color=muted,
    )
    legend = [
        Line2D([], [], color=c, marker=m, markersize=5.2, linewidth=1.25, label=label)
        for label, c, m, _ in BUILDS.values()
    ]
    fig.legend(
        handles=legend,
        loc="lower right",
        bbox_to_anchor=(0.983, 0.854),
        frameon=False,
        ncols=2,
        handlelength=1.65,
        columnspacing=1.65,
    )
    fig.text(0.035, 0.735, "Workload", size=11, weight="bold")
    fig.text(0.204, 0.735, "Clients", ha="right", color=muted, size=9)
    metric_titles = {
        "rps": "Throughput · higher is better",
        "p99": "p99 latency · lower is better",
    }
    for i, ((workers, metric), ax) in enumerate(zip(product(WORKERS, METRICS), axes)):
        (low, high), ticks = ratio_scale(cells, metric)
        ax.set_xscale("log")
        ax.set_xlim(low, high)
        ax.set_ylim(len(ROUTES) - 0.5, -0.5)
        ax.set_yticks([])
        ax.xaxis.set_major_locator(FixedLocator(ticks))
        ax.xaxis.set_major_formatter(FixedFormatter([f"{v:g}×" for v in ticks]))
        ax.xaxis.set_minor_locator(NullLocator())
        ax.tick_params(axis="x", labelsize=9, colors=muted, length=3, color=guide)
        ax.grid(axis="x", color=guide, linewidth=0.55, zorder=0)
        ax.axvline(1, color="#567079", linewidth=1.35, zorder=1)
        ax.spines[["top", "left", "right"]].set_visible(False)
        ax.spines["bottom"].set_color(guide)
        ax.set_title(metric_titles[metric], loc="left", pad=8, size=9, weight="bold")
        if i in (0, 2):
            x = ax.get_position().x0
            fig.text(
                x,
                0.79,
                f"{workers} pinned vCPU" + ("s" if workers > 1 else ""),
                weight="bold",
                size=15,
            )
            end = axes[i + 1].get_position().x1
            fig.add_artist(
                Line2D(
                    [x, end],
                    [0.777, 0.777],
                    transform=fig.transFigure,
                    color=guide,
                    lw=0.9,
                )
            )
        for pos, (route, (name, clients)) in enumerate(ROUTES.items()):
            ax.axhline(pos + 0.5, color=guide, lw=0.6, zorder=0)
            if i == 0:
                y = 0.72 - (pos + 0.5) * (0.72 - 0.19) / len(ROUTES)
                fig.text(0.035, y, name, va="center", size=10)
                fig.text(
                    0.204, y, str(clients), va="center", ha="right", size=9, color=muted
                )
            for abi, (_, color, marker, offset) in BUILDS.items():
                count, bounds = cells[abi, workers, route, metric]
                y = pos + offset
                if not count:
                    ax.text(
                        0.03,
                        y,
                        "0/3",
                        transform=ax.get_yaxis_transform(),
                        va="center",
                        size=8,
                        color=color,
                    )
                    continue
                lower, center, upper = bounds
                ax.hlines(
                    y, lower, upper, color=color, linewidth=1.6, alpha=0.8, zorder=2
                )
                ax.plot(
                    center,
                    y,
                    marker=marker,
                    markersize=4.8,
                    linestyle="none",
                    markerfacecolor=color if count == 3 else "white",
                    markeredgecolor=color,
                    markeredgewidth=0.8,
                    zorder=3,
                )
                if count < 3:
                    ax.annotate(
                        f"{count}/3",
                        (center, y),
                        xytext=(0, -5),
                        textcoords="offset points",
                        ha="center",
                        va="top",
                        size=6.5,
                        color=color,
                    )
    fig.text(
        0.035,
        0.104,
        "Ratios are Bessemer ÷ Axum on a log scale. The 1× line marks equal performance. "
        "Points show paired medians and lines span the observed rounds.",
        size=9.3,
        color=muted,
    )
    incomplete = any(count < 3 for count, _ in cells.values())
    footer = (
        "Labels give the number of qualified pairs out of three. "
        if incomplete
        else "All plotted comparisons use three qualified pairs. "
    )
    fig.text(
        0.035,
        0.067,
        footer
        + "The 1 ms timer includes differences between asyncio and Tokio scheduling.",
        size=9.3,
        color=muted,
    )
    fig.savefig(
        destination,
        dpi=185,
        facecolor="white",
        metadata={"Title": "Bessemer RC14 and native Axum throughput and p99 latency"},
    )
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "results", type=Path, help="directory containing pairs.csv and comparison.csv"
    )
    parser.add_argument("output", type=Path, help="destination PNG")
    args = parser.parse_args()
    make_plot(args.results, args.output)
