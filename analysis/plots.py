"""Figures for the report (docs/plan/02-measurement.md §6, 04 step 4.4).

    uv run analysis/plots.py runs/<campaign>

Writes PDF (vector, for the report) and PNG into runs/<campaign>/figures/.
Labels are German, like the report. Variant colors match the HUD badges.
"""

# pandas' type stubs type df["col"] as Series | DataFrame, itertuples() rows as
# plain tuples and groupby keys as Hashable, so every Series operation would be
# flagged. These are false positives; the checks stay on everywhere else.
# pyright: reportAttributeAccessIssue=false, reportArgumentType=false, reportCallIssue=false, reportGeneralTypeIssues=false

import argparse
import shutil
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # files only, no window
import analyze
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.ticker import FuncFormatter

# Same colors as the variant badges in the app (web/src/style.css).
COLORS = {"v1": "#e07b00", "v2": "#1f6fb4"}
VARIANT_NAMES = {"v1": "V1 (unzuverlässig)", "v2": "V2 (zuverlässig, geordnet)"}
INK, MUTED, GRID = "#222222", "#666666", "#e4e4e4"

# Named profiles in display order; sweep-only points (loss0, loss5, ...) are
# shown in the sweep figure.
PROFILE_NAMES = {
    "ideal": "ungestört",
    "delay": "Jitter 40±10",
    "jitter": "Jitter 50±40",
    "reorder": "Umordnung",
    "loss2": "2 % Verlust",
    "loss10": "10 % Verlust",
    "burst": "Burst-Verlust",
    "bad": "schlechtes Netz",
}
TIMELINE_PROFILES = ("loss10", "burst", "jitter")
WIDTH_IN = 6.3  # 16 cm: text width of an A4 report

plt.rcParams.update({
    "font.size": 8.5,
    "axes.titlesize": 9,
    "axes.labelsize": 8.5,
    "axes.edgecolor": MUTED,
    "axes.labelcolor": INK,
    "axes.titlecolor": INK,
    "xtick.color": MUTED,
    "ytick.color": MUTED,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "axes.grid": True,
    "grid.color": GRID,
    "grid.linewidth": 0.6,
    "axes.axisbelow": True,
    "legend.frameon": False,
    "lines.linewidth": 1.6,
    "savefig.bbox": "tight",
})


def de(x: float, _pos=None) -> str:
    """Axis numbers the German way (decimal comma)."""
    return f"{x:g}".replace(".", ",")


def percent(x: float, _pos=None) -> str:
    return f"{x * 100:g} %".replace(".", ",")


def save(fig, figures: Path, name: str) -> None:
    for ext in ("pdf", "png"):
        fig.savefig(figures / f"{name}.{ext}", dpi=200)
    plt.close(fig)
    print(f"  {name}.pdf/.png")


def variants_in(df: pd.DataFrame) -> list[str]:
    return sorted(df["variant"].unique())


def legend_top(fig, axes) -> None:
    """One legend above all panels (never over tick labels)."""
    handles, labels = axes.get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=len(labels), bbox_to_anchor=(0.5, 1.0))


def clipped_ci(mean: pd.Series, ci: pd.Series, lo: float, hi: float | None) -> np.ndarray:
    """Asymmetric error bars: the 95 % CI cut at the metric's possible range
    (with 2 repetitions t = 12.7, and a CI below 0 ms or above 100 % is
    meaningless)."""
    ci = ci.fillna(0)
    lower = np.minimum(ci, mean - lo)
    upper = ci if hi is None else np.minimum(ci, hi - mean)
    return np.vstack([lower.clip(lower=0), upper.clip(lower=0)])


# --- 1: overview per profile ---------------------------------------------------

def grouped_bars(ax, summary: pd.DataFrame, profiles: list[str], metric: str,
                 bounds: tuple[float, float | None] = (0, None)) -> None:
    """One group per profile, one thin bar per variant, with the 95 % CI."""
    variants = variants_in(summary)
    width = min(0.8 / len(variants), 0.3)
    x = np.arange(len(profiles))
    for i, v in enumerate(variants):
        rows = summary[summary["variant"] == v].set_index("profile").reindex(profiles)
        offset = (i - (len(variants) - 1) / 2) * width
        ax.bar(x + offset, rows[metric], width * 0.9, color=COLORS.get(v, MUTED),
               label=VARIANT_NAMES.get(v, v),
               yerr=clipped_ci(rows[metric], rows[f"{metric}_ci"], *bounds), ecolor=INK,
               error_kw={"elinewidth": 0.8, "capsize": 2})
    ax.set_xticks(x, [PROFILE_NAMES.get(p, p) for p in profiles], rotation=30, ha="right")
    ax.grid(axis="x", visible=False)


def fig_overview(summary: pd.DataFrame, figures: Path) -> None:
    profiles = [p for p in PROFILE_NAMES if p in set(summary["profile"])]
    fig, (top, bottom) = plt.subplots(2, 1, figsize=(WIDTH_IN, 4.6), sharex=True)
    grouped_bars(top, summary, profiles, "late_ms")
    top.set_ylabel("mittlere Verspätung [ms]\n(gekappt bei 500 ms)")
    top.yaxis.set_major_formatter(FuncFormatter(de))
    grouped_bars(bottom, summary, profiles, "C_final", bounds=(0, 1))
    bottom.set_ylabel("Vollständigkeit $C_{final}$")
    bottom.set_ylim(min(0.7, summary["C_final"].min() - 0.05), 1.01)
    bottom.yaxis.set_major_formatter(FuncFormatter(percent))
    legend_top(fig, top)
    fig.align_ylabels()
    fig.tight_layout()
    save(fig, figures, "uebersicht_profile")


# --- 2: loss sweep -------------------------------------------------------------

def fig_sweep(summary: pd.DataFrame, figures: Path) -> None:
    sweep = summary[summary["sweep_loss_pct"].notna()].sort_values("sweep_loss_pct")
    if sweep.empty:
        return
    panels = [("R_150", "rechtzeitig ($R_{150}$)", percent, 1),
              ("late_ms", "mittlere Verspätung [ms]", de, None),
              ("C_final", "Vollständigkeit $C_{final}$", percent, 1)]
    fig, axes = plt.subplots(1, 3, figsize=(WIDTH_IN, 2.4))
    for ax, (metric, label, fmt, hi) in zip(axes, panels):
        for v in variants_in(sweep):
            rows = sweep[sweep["variant"] == v]
            ax.errorbar(rows["sweep_loss_pct"], rows[metric], yerr=clipped_ci(rows[metric], rows[f"{metric}_ci"], 0, hi),
                        color=COLORS.get(v, MUTED), marker="o", markersize=4,
                        markeredgecolor="white", markeredgewidth=1, capsize=2, elinewidth=0.8,
                        label=VARIANT_NAMES.get(v, v))
        ax.set_title(label)
        ax.set_xlabel("Verlustrate je Richtung [%]")
        ax.yaxis.set_major_formatter(FuncFormatter(fmt))
    legend_top(fig, axes[0])
    fig.tight_layout()
    save(fig, figures, "verlustreihe")


# --- 3: latency CDF -------------------------------------------------------------

def fig_cdf(ops: pd.DataFrame, figures: Path) -> None:
    """Share of *all* sent ops that arrived within x ms; ends at C_final."""
    profiles = [p for p in PROFILE_NAMES if p in set(ops["profile"])]
    cols = 4
    rows_n = int(np.ceil(len(profiles) / cols))
    fig, axes = plt.subplots(rows_n, cols, figsize=(WIDTH_IN, 1.75 * rows_n + 0.4),
                             sharey=True, squeeze=False)
    for ax, profile in zip(axes.flat, profiles):
        for v in variants_in(ops):
            sel = ops[(ops["profile"] == profile) & (ops["variant"] == v)]
            if sel.empty:
                continue
            lat = np.sort(sel["L"].dropna().clip(lower=0.05))
            share = np.arange(1, len(lat) + 1) / len(sel)  # over all sent ops
            ax.step(lat, share, where="post", color=COLORS.get(v, MUTED), label=VARIANT_NAMES.get(v, v))
        ax.set_xscale("log")
        ax.set_xlim(0.3, 3000)
        ax.set_ylim(0, 1.02)
        ax.set_title(PROFILE_NAMES.get(profile, profile))
        ax.set_xticks([1, 10, 100, 1000])
        ax.xaxis.set_major_formatter(FuncFormatter(de))
        ax.yaxis.set_major_formatter(FuncFormatter(percent))
    for ax in axes.flat[len(profiles):]:
        ax.set_visible(False)
    for ax in axes[-1]:
        ax.set_xlabel("Latenz [ms]")
    for ax in axes[:, 0]:
        ax.set_ylabel("angekommen")
    legend_top(fig, axes.flat[0])
    fig.tight_layout()
    save(fig, figures, "latenz_cdf")


# --- 4: latency over send time --------------------------------------------------

def fig_timeline(ops: pd.DataFrame, figures: Path) -> None:
    """One run (rep 0) per variant: V2's head-of-line sawtooth vs V1's gaps."""
    profiles = [p for p in TIMELINE_PROFILES if p in set(ops["profile"])]
    if not profiles:
        return
    variants = variants_in(ops)
    fig, axes = plt.subplots(len(profiles), len(variants), figsize=(WIDTH_IN, 1.8 * len(profiles) + 0.4),
                             sharex=True, sharey=True, squeeze=False)
    for r, profile in enumerate(profiles):
        for c, v in enumerate(variants):
            ax = axes[r, c]
            run = ops[(ops["profile"] == profile) & (ops["variant"] == v) & (ops["rep"] == 0)]
            t = (run["t_send"] - run["workload_start"]) / 1000
            got = run["received"]
            ax.scatter(t[got], run.loc[got, "L"].clip(lower=0.5), s=2, color=COLORS.get(v, MUTED), linewidths=0)
            # missing ops: ticks along the top edge
            ax.scatter(t[~got], np.full((~got).sum(), 2500), marker="|", s=14, color=INK, linewidths=0.6)
            ax.axhline(run["d_base_ms"].iloc[0] or 1, color=MUTED, linewidth=0.8, linestyle=(0, (3, 2)))
            ax.set_yscale("log")
            ax.set_ylim(0.5, 4000)
            ax.yaxis.set_major_formatter(FuncFormatter(de))
            ax.set_title(f"{VARIANT_NAMES.get(v, v)} · {PROFILE_NAMES.get(profile, profile)}")
            ax.grid(axis="x", visible=False)
    for ax in axes[-1]:
        ax.set_xlabel("Sendezeitpunkt [s]")
        ax.xaxis.set_major_formatter(FuncFormatter(de))
    for ax in axes[:, 0]:
        ax.set_ylabel("Latenz [ms]")
    fig.text(0.5, -0.01, "Striche oben: nie angekommene Segmente · gestrichelt: Grundverzögerung",
             ha="center", color=MUTED, fontsize=7.5)
    fig.tight_layout()
    save(fig, figures, "latenz_zeitverlauf")


# --- 5: overhead ----------------------------------------------------------------

def fig_overhead(summary: pd.DataFrame, metrics: pd.DataFrame, figures: Path) -> None:
    profiles = [p for p in PROFILE_NAMES if p in set(summary["profile"])]
    m = metrics.assign(ab_per_op=metrics["packets_ab"] / metrics["n_sent"],
                       ba_per_op=metrics["packets_ba"] / metrics["n_sent"])
    per_op = analyze.summarize_columns(m, ["ab_per_op", "ba_per_op"])
    fig, axes = plt.subplots(1, 2, figsize=(WIDTH_IN, 2.6))
    grouped_bars(axes[0], summary, profiles, "overhead")
    axes[0].set_title("Bytes auf der Leitung je Byte Nutzdaten")
    axes[0].yaxis.set_major_formatter(FuncFormatter(de))
    grouped_bars(axes[1], per_op, profiles, "ba_per_op")
    axes[1].set_title("Pakete B → A (Bestätigungen) je Segment")
    axes[1].yaxis.set_major_formatter(FuncFormatter(de))
    legend_top(fig, axes[0])
    fig.tight_layout()
    save(fig, figures, "overhead")


# --- 6: ground truth --------------------------------------------------------------

def copy_heatmaps(campaign: Path, figures: Path) -> None:
    """The receiver's heatmap screenshots (rep 0): received segments in their
    latency color, missing ones as dashed lines."""
    for profile in PROFILE_NAMES:
        for shot in sorted(campaign.glob(f"*/{profile}/rep0/heatmap_b.png")):
            variant = shot.parent.parent.parent.name
            shutil.copy(shot, figures / f"heatmap_{profile}_{variant}.png")


def main() -> None:
    parser = argparse.ArgumentParser(description="Figures for a campaign.")
    parser.add_argument("campaign", type=Path)
    args = parser.parse_args()

    metrics, _ = analyze.campaign_metrics(args.campaign)
    if metrics.empty:
        sys.exit(f"no finished runs in {args.campaign}")
    summary = analyze.summarize(metrics)
    ops = analyze.campaign_ops(args.campaign)
    figures = args.campaign / "figures"
    figures.mkdir(exist_ok=True)
    print(f"figures -> {figures}")
    fig_overview(summary, figures)
    fig_sweep(summary, figures)
    fig_cdf(ops, figures)
    fig_timeline(ops, figures)
    fig_overhead(summary, metrics, figures)
    copy_heatmaps(args.campaign, figures)


if __name__ == "__main__":
    main()
