#!/usr/bin/env python3
"""Turn a results/run-*.json file into charts.

    python3 plot_results.py                      # newest results/run-*.json -> results/*.png
    python3 plot_results.py results/run-X.json --out docs

Draws whatever the run contains: the T3 chart needs failover measurements, the T4 chart
needs scheduler runs (a partial run, e.g. one scenario, gives a partial chart).
"""
from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).resolve().parent
BLUE, ORANGE = "#257de0", "#f47230"            # categorical slots 1 and 2 (validated)
INK, INK2, GRID, NEUTRAL = "#191919", "#666666", "#e7e7e7", "#9c9c9c"

plt.rcParams.update({
    "font.size": 10, "text.color": INK, "axes.labelcolor": INK2, "axes.edgecolor": GRID,
    "xtick.color": INK2, "ytick.color": INK2, "axes.spines.top": False, "axes.spines.right": False,
    "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.8, "axes.axisbelow": True,
    "figure.facecolor": "white", "axes.facecolor": "white", "savefig.dpi": 160,
})

T3_LABELS = {
    "link-down": "Cable pulled",
    "silent-no-bfd": "Silent failure, no BFD",
    "silent-bfd": "Silent failure, with BFD",
}


def plot_t3(records, out: Path) -> Path | None:
    rows = []
    for r in records:
        if r.get("kind") not in T3_LABELS:
            continue
        vals = [x["outage_ms"] for x in r["runs"]]
        pair = r["link"].replace("--", "–")
        label = f"{T3_LABELS[r['kind']]}\n{pair}"
        rows.append((label, statistics.median(vals), min(vals), max(vals), len(vals)))
    if not rows:
        return None
    rows.sort(key=lambda x: x[1])
    fig, ax = plt.subplots(figsize=(8, 0.75 * len(rows) + 1.6))
    y = range(len(rows))
    med = [r[1] for r in rows]
    ax.barh(list(y), med, height=0.55, color=BLUE, edgecolor="white", linewidth=2)
    ax.errorbar(med, list(y), xerr=[[m - r[2] for m, r in zip(med, rows)], [r[3] - m for m, r in zip(med, rows)]],
                fmt="none", ecolor=INK2, elinewidth=1.2, capsize=4)
    for i, r in enumerate(rows):
        txt = f"{r[1]:,.0f} ms" if r[1] < 1000 else f"{r[1] / 1000:.1f} s"
        ax.text(r[3] * 1.25, i, txt, va="center", color=INK, fontweight="bold")
    ax.set_yticks(list(y))
    ax.set_yticklabels([r[0] for r in rows])
    ax.set_xscale("log")
    ax.set_xlim(10, max(r[3] for r in rows) * 6)
    ax.set_xticks([10, 100, 1000, 10000])
    ax.set_xticklabels(["10 ms", "100 ms", "1 s", "10 s"])
    ax.grid(axis="y", visible=False)
    ax.set_xlabel("Traffic interrupted (median of runs, whiskers = min–max; log scale)")
    n = rows[0][4]
    fig.suptitle("T3 · How long tc1 → tc2 traffic stops when a link fails", x=0.01, ha="left",
                 fontsize=13, fontweight="bold")
    ax.set_title(f"Ping every 10 ms across the failing link · {n} runs each · same leaf-spine fabric",
                 loc="left", color=INK2, fontsize=10)
    fig.tight_layout()
    path = out / "t3-recovery.png"
    fig.savefig(path)
    plt.close(fig)
    return path


def plot_t4(records, out: Path) -> Path | None:
    runs = [r for r in records if r.get("kind") == "t4"]
    if not runs:
        return None
    scenarios = sorted({r["scenario_name"] for r in runs}, key=lambda s: -int(s.split("-")[-1]))
    scheds = [s for s in ("static", "deadline-aware") if any(r["scheduler"] == s for r in runs)]
    fig, axes = plt.subplots(len(scenarios), len(scheds), figsize=(5.4 * len(scheds), 3.2 * len(scenarios) + 1.3),
                             sharex=True, sharey=True, squeeze=False)
    x_max = max(max(r["a_finish_s"], r["scenario"]["duration_s"]) for r in runs) + 3
    for i, sc_name in enumerate(scenarios):
        for j, sched in enumerate(scheds):
            ax = axes[i][j]
            r = next((x for x in runs if x["scenario_name"] == sc_name and x["scheduler"] == sched), None)
            if r is None:
                ax.set_visible(False)
                continue
            sc = r["scenario"]
            tl = r["timeline"]
            t = [0] + [p["t"] for p in tl]
            a_end = r["a_finish_s"] + 1
            ta = [x for x in t if x <= a_end]
            a = ([0] + [p["A_mbps"] for p in tl])[:len(ta)]
            tb = [x for x in t if x <= sc["duration_s"]]
            b = ([0] + [p["B_mbps"] for p in tl])[:len(tb)]
            ax.axvspan(sc["drop_at_s"], x_max, color="#f4f4f4", zorder=0)
            ax.axhline(sc["b_min_mbps"], color=NEUTRAL, lw=1, ls=(0, (4, 3)))
            ax.axvline(sc["a_deadline_s"], color=INK2, lw=1.2, ls=(0, (2, 2)))
            ax.plot(tb, b, color=ORANGE, lw=2, solid_capstyle="round")
            ax.plot(ta, a, color=BLUE, lw=2, solid_capstyle="round")
            ax.plot([r["a_finish_s"]], [2], marker="o", ms=8, color=BLUE, mec="white", mew=2, zorder=5)
            ok = r["a_met_deadline"]
            ax.set_title(f"{sched}: A done at {r['a_finish_s']:.0f} s, {'met' if ok else 'MISSED'} · "
                         f"B {r['b_delivered_mb']:.0f} MB", loc="left", fontsize=10,
                         fontweight="bold", color=INK)
            ax.set_ylim(0, 118)
            ax.set_xlim(0, x_max)
            ax.grid(axis="x", visible=False)
            if j == 0:
                ax.set_ylabel(f"p1 drops to {sc['drop_to_mbps']:g} Mbit/s\n\nMbit/s")
            if i == len(scenarios) - 1:
                ax.set_xlabel("seconds")
            if i == 0 and j == 0:  # annotate the reference lines once
                ax.text(sc["drop_at_s"] + 0.8, 110, "p1 drops", color=INK2, fontsize=9)
                ax.text(sc["a_deadline_s"] + 0.8, 110, "A's deadline", color=INK2, fontsize=9)
                ax.text(1, sc["b_min_mbps"] + 3, "B's minimum", color=INK2, fontsize=9, ha="left")
                ax.text(r["a_finish_s"], 8, "A done", color=INK2, fontsize=9, ha="center")
    sc = runs[0]["scenario"]
    head = 1.1 / fig.get_figheight()  # inches reserved for title, subtitle and legend
    fig.text(0.01, 1 - 0.28 / fig.get_figheight(), "T4 · Static vs deadline-aware scheduling when one path loses capacity",
             ha="left", va="center", fontsize=13, fontweight="bold")
    fig.text(0.01, 1 - 0.58 / fig.get_figheight(),
             f"A must move {sc['a_mb']} MB before {sc['a_deadline_s']:g} s; B must never fall under "
             f"{sc['b_min_mbps']:g} Mbit/s · two 100 Mbit/s paths · rate per user, 1 s samples",
             ha="left", va="center", color=INK2, fontsize=10)
    handles = [plt.Line2D([], [], color=BLUE, lw=2), plt.Line2D([], [], color=ORANGE, lw=2)]
    fig.legend(handles, ["User A (deadline transfer)", "User B (bulk, guaranteed minimum)"], ncol=2,
               loc="center left", bbox_to_anchor=(0.005, 1 - 0.88 / fig.get_figheight()), frameon=False)
    fig.tight_layout(rect=(0, 0, 1, 1 - head))
    path = out / "t4-scheduler.png"
    fig.savefig(path)
    plt.close(fig)
    return path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("results", nargs="?", help="results JSON (default: newest results/run-*.json)")
    ap.add_argument("--out", default="results", help="output folder (default: results)")
    args = ap.parse_args()
    src = Path(args.results) if args.results else max((ROOT / "results").glob("run-*.json"), default=None,
                                                       key=lambda p: p.stat().st_mtime)
    if src is None:
        raise SystemExit("no results/run-*.json yet: run pytest first")
    records = json.loads(Path(src).read_text())
    out = Path(args.out)
    out.mkdir(exist_ok=True, parents=True)
    made = [p for p in (plot_t3(records, out), plot_t4(records, out)) if p]
    print(f"from {src.name}:", *(f"  {p}" for p in made) or ["  nothing to plot in this run"], sep="\n")


if __name__ == "__main__":
    main()
