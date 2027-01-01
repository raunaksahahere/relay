# /// script
# requires-python = ">=3.10"
# dependencies = ["matplotlib>=3.9"]
# ///
"""Summarises results/semantic/<model>.json as text and as a chart.

uv run benchmarks/semantic/chart.py nomic-embed-text
"""

import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("svg")
import matplotlib.pyplot as plt  # noqa: E402

RESULTS = Path(__file__).resolve().parents[1] / "results" / "semantic"
INK, MUTED, GRID = "#18181b", "#52525b", "#e4e4e7"
SAME, DIFFERENT = "#257de0", "#c2571a"

name = sys.argv[1]
data = json.loads((RESULTS / f"{name}.json").read_text())
steps, pairs = data["thresholds"], data["pairs"]
RULES = {
    "Similarity alone": lambda p, i: p["similarity"] >= steps[i] and not p["not_eligible"],
    "Decisive words agree": lambda p, i: p["subject_free"].split()[i] == "H",
    "All subject words agree (default)": lambda p, i: p["subject_required"].split()[i] == "H",
}
same = [p for p in pairs if p["same"]]
different = [p for p in pairs if not p["same"]]


def count(found: list, rule, i: int) -> int:
    return sum(rule(p, i) for p in found)


for split in ("calibration", "held_out", "second", "third", "fresh"):
    for label, rule in RULES.items():
        for step in (0.7, 0.8, 0.85, 0.9, 0.95, 0.97, 0.99):
            i = steps.index(step)
            s = [p for p in same if p["split"] == split]
            d = [p for p in different if p["split"] == split]
            right, wrong = count(s, rule, i), count(d, rule, i)
            precision = f"{right / (right + wrong):.0%}" if right + wrong else "none"
            print(f"{split:12}{label:34}{step:5}  found {right:3} of {len(s):3}  "
                  f"wrong {wrong:3} of {len(d):3}  precision {precision}")  # fmt: skip

# The chart is about the pairs that neither the rules nor their authors had seen.
same = [p for p in same if p["split"] == "fresh"]
different = [p for p in different if p["split"] == "fresh"]
plt.rcParams |= {"font.size": 10, "text.color": INK, "svg.fonttype": "none"}
plt.rcParams |= {"font.family": "sans-serif", "svg.hashsalt": "relay"}
fig, axes = plt.subplots(1, 3, figsize=(13, 4.2), facecolor="white")
bins = [0.4 + 0.02 * i for i in range(31)]
for found, color, label in ((different, DIFFERENT, "Different answer"), (same, SAME, "Same answer")):
    axes[0].hist([p["similarity"] for p in found], bins=bins, color=color, alpha=0.6, label=label)
axes[0].axvline(0.95, color=INK, lw=1, ls="--")
axes[0].set(title="Similarity of the pairs", xlabel="Cosine similarity", ylabel="Pairs")
axes[0].legend(frameon=False, loc="upper left")
for ax, found, title in (
    (axes[1], different, "Different questions answered wrongly"),
    (axes[2], same, "Paraphrases answered"),
):
    for (label, rule), color in zip(RULES.items(), ("#a1a1aa", DIFFERENT, SAME), strict=True):
        share = [100 * count(found, rule, i) / len(found) for i in range(len(steps))]
        ax.plot(steps, share, color=color, lw=2, label=label)
    ax.axvline(0.95, color=INK, lw=1, ls="--")
    ax.set(title=f"{title} (of {len(found)})", xlabel="Threshold", ylim=(-2, 102))
    ax.yaxis.set_major_formatter("{x:.0f}%")
axes[1].legend(frameon=False, loc="upper right", fontsize=9)
for ax in axes:
    ax.title.set_fontsize(11)
    ax.spines[["top", "right"]].set_visible(False)
    ax.grid(axis="y", color=GRID)
    ax.set_axisbelow(True)
    ax.tick_params(colors=MUTED)
fig.tight_layout()
fig.savefig(RESULTS / f"{name}.svg", metadata={"Date": None})
