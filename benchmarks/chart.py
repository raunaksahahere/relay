# /// script
# requires-python = ">=3.10"
# dependencies = ["matplotlib>=3.9"]
# ///
"""Draws results/results.json. Run with: uv run benchmarks/chart.py"""

import json
from pathlib import Path

import matplotlib

matplotlib.use("svg")
import matplotlib.pyplot as plt  # noqa: E402

HERE = Path(__file__).resolve().parent
INK, MUTED, GRID = "#18181b", "#52525b", "#e4e4e7"
SERIES = {"p50": ("P50", "#00b894"), "p95": ("P95", "#257de0"), "p99": ("P99", "#6a4ce2")}

r = json.loads((HERE / "results" / "results.json").read_text())
runs = r["concurrency"]
clients = [str(x["clients"]) for x in runs]
plt.rcParams |= {"font.size": 10, "text.color": INK, "svg.fonttype": "none"}
plt.rcParams["font.family"] = "sans-serif"
fig, (left, right) = plt.subplots(1, 2, figsize=(11, 4.2), facecolor="white")

bars = left.bar(clients, [x["rps"] for x in runs], width=0.55, color="#257de0")
left.bar_label(bars, fmt="%.0f", padding=3, color=INK)
left.set_title("Requests per second", loc="left", fontweight="bold")

for key, (label, color) in SERIES.items():
    values = [x["ms"][key] for x in runs]
    right.plot(clients, values, color=color, linewidth=2, marker="o", markersize=6, label=label)
    right.annotate(
        f"{label} {values[-1]:.0f} ms", (len(clients) - 1, values[-1]), xytext=(9, 0),
        textcoords="offset points", va="center", color=INK,
    )  # fmt: skip
right.axhline(r["provider_ms"], color=MUTED, linewidth=1, linestyle=(0, (4, 3)))
right.set_title("Latency in ms, provider included", loc="left", fontweight="bold")
right.set_ylim(0)
right.legend(frameon=False, loc="upper left")
right.margins(x=0.04)

for ax in (left, right):
    ax.set_xlabel("Concurrent clients", color=MUTED)
    ax.set_axisbelow(True)
    ax.grid(axis="y", color=GRID, linewidth=1)
    ax.tick_params(length=0, colors=MUTED)
    ax.spines[:].set_visible(False)
fig.text(
    0.008, 0.01,
    f"{r['workers']} workers, {r['machine']['cpu']}, {r['measured_at'][:10]}. "
    "Dashed line: the simulated provider's own "
    f"{r['provider_ms']} ms. Load generator, API, PostgreSQL and Redis share the machine.",
    color=MUTED, fontsize=8.5,
)  # fmt: skip
fig.tight_layout(rect=(0, 0.04, 0.97, 1))
fig.savefig(HERE / "results" / "throughput-latency.svg")
