# /// script
# requires-python = ">=3.10"
# dependencies = ["matplotlib>=3.9"]
# ///
"""Draws results/python.json and results/rust.json. Run with: uv run benchmarks/chart.py"""

import json
from pathlib import Path

import matplotlib

matplotlib.use("svg")
import matplotlib.pyplot as plt  # noqa: E402

RESULTS = Path(__file__).resolve().parent / "results"
INK, MUTED, GRID = "#18181b", "#52525b", "#e4e4e7"
ENGINES = {"rust": ("Rust", "#c2571a"), "python": ("Python", "#257de0")}

data = {name: json.loads((RESULTS / f"{name}.json").read_text()) for name in ENGINES}
r = data["rust"]
clients = [str(x["clients"]) for x in r["concurrency"]]
plt.rcParams |= {"font.size": 10, "text.color": INK, "svg.fonttype": "none"}
plt.rcParams |= {"font.family": "sans-serif", "svg.hashsalt": "relay"}
fig, (left, right) = plt.subplots(1, 2, figsize=(11, 4.2), facecolor="white")

for i, (name, (label, color)) in enumerate(ENGINES.items()):
    runs = data[name]["concurrency"]
    at = [x + (i - 0.5) * 0.4 for x in range(len(runs))]
    bars = left.bar(at, [x["rps"] for x in runs], width=0.37, color=color, label=label)
    left.bar_label(bars, fmt="%.0f", padding=3, color=INK, fontsize=8.5)
    p95 = [x["ms"]["p95"] for x in runs]
    right.plot(clients, p95, color=color, linewidth=2, marker="o", markersize=6, label=label)
    right.annotate(
        f"{label} {p95[-1]:.0f} ms", (len(clients) - 1, p95[-1]), xytext=(9, 0),
        textcoords="offset points", va="center", color=INK,
    )  # fmt: skip
left.set_xticks(range(len(clients)), clients)
left.set_title("Requests per second", loc="left", fontweight="bold")
left.legend(frameon=False, loc="upper left")
right.axhline(r["provider_ms"], color=MUTED, linewidth=1, linestyle=(0, (4, 3)))
right.set_title("P95 latency in ms, provider included", loc="left", fontweight="bold")
right.set_ylim(0)
right.margins(x=0.04)

for ax in (left, right):
    ax.set_xlabel("Concurrent clients", color=MUTED)
    ax.set_axisbelow(True)
    ax.grid(axis="y", color=GRID, linewidth=1)
    ax.tick_params(length=0, colors=MUTED)
    ax.spines[:].set_visible(False)
fig.text(
    0.008, 0.01,
    f"Each engine limited to {r['limits']['cpus']} CPUs and 1 GiB. {r['machine']['cpu'].split(' with')[0]}, "
    f"{r['measured_at'][:10]}. Dashed line: the provider's own {r['provider_ms']} ms. "
    "Load generator and stores share the machine.",
    color=MUTED, fontsize=8.5,
)  # fmt: skip
fig.tight_layout(rect=(0, 0.04, 0.97, 1))
fig.savefig(RESULTS / "engines.svg", metadata={"Date": None})
