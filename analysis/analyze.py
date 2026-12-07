"""Metrics for a measurement campaign (docs/plan/02-measurement.md §5, 04 Phase 4).

    uv run analysis/analyze.py runs/<campaign>          all runs -> metrics.csv, summary.csv, checks
    uv run analysis/analyze.py runs/<campaign>/<v>/<p>/rep0   one run: per-op table and its metrics

Per run (one row in metrics.csv): completeness, latency percentiles, the
share of ops on time (R_D), the capped mean lateness (+ a 1000 ms cap as sensitivity check), wire
overhead and packets per direction. summary.csv: mean and 95 % CI over the
repetitions of each (variant, profile). Sanity checks are printed at the end.
"""

# pandas' type stubs type df["col"] as Series | DataFrame, itertuples() rows as
# plain tuples and groupby keys as Hashable, so every Series operation would be
# flagged. These are false positives; the checks stay on everywhere else.
# pyright: reportAttributeAccessIssue=false, reportArgumentType=false, reportCallIssue=false, reportGeneralTypeIssues=false

import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats

DEADLINES_MS = (50, 150, 500)  # R_D: excess latency E = L - d_base <= D
PERCENTILES = (50, 95, 99)
# Mean lateness: excess latency capped at LATE_CAP_MS, a missing op counts as
# the cap ("more than 500 ms late is as useless for the live view as never").
LATE_CAP_MS = 500
LATE_CAP_CHECK_MS = 1000  # sensitivity: does the ranking survive another cap?


# --- One run (4.1, 4.2) ------------------------------------------------------

def load_run(folder: Path) -> tuple[dict, dict, dict]:
    """meta.json and the two page dumps (A = sender, B = receiver)."""
    meta = json.loads((folder / "meta.json").read_text())
    a = json.loads((folder / "events_a.json").read_text())
    b = json.loads((folder / "events_b.json").read_text())
    return meta, a, b


def ops_table(meta: dict, a: dict, b: dict) -> pd.DataFrame:
    """One row per op A sent: send time, first arrival at B, latency.

    `seq` is the op id; duplicates at B (never with V1/V2) only count once,
    with the first arrival. L = t_recv - t_send (one clock, ms),
    E = L - d_base (the delay beyond the configured base delay).
    """
    sends = pd.DataFrame(a["sends"]).rename(columns={"t": "t_send"})
    recvs = pd.DataFrame(b["recvs"], columns=["seq", "tSend", "t", "bytes", "duplicate"])
    first = recvs.sort_values("t").drop_duplicates("seq")[["seq", "t"]].rename(columns={"t": "t_recv"})
    ops = sends.merge(first, on="seq", how="left")
    ops["received"] = ops["t_recv"].notna()
    ops["L"] = ops["t_recv"] - ops["t_send"]
    ops["E"] = ops["L"] - meta["d_base_ms"]
    return ops.sort_values("seq").reset_index(drop=True)


def run_metrics(meta: dict, a: dict, b: dict, ops: pd.DataFrame) -> dict:
    """All per-run metrics of 02 §5 plus context (packets, drops, checks)."""
    data = ops[ops["kind"] == "data"]  # the original ops (V3 adds other kinds)
    n = len(data)
    got = data[data["received"]]
    lat = got["L"]
    t = meta["timestamps"]
    tc_a, tc_b = meta["tc"]["ns_a"], meta["tc"]["ns_b"]  # egress: ns_a = A->B
    payload = int(data["bytes"].sum())

    m = {
        "variant": meta["variant"],
        "profile": meta["profile"],
        "rep": meta["rep"],
        "d_base_ms": meta["d_base_ms"],
        "sweep_loss_pct": meta["sweep_loss_pct"],
        "loss_pct": configured_loss(meta["netem_args"]),
        "n_sent": n,
        "n_received": len(got),
        "duplicates": int(sum(r["duplicate"] for r in b["recvs"])),
        # Vollständigkeit
        "C_final": len(got) / n,
        # time from the end of drawing until the last op arrived
        "time_to_complete_ms": got["t_recv"].max() - t["workload_end"] if len(got) else np.nan,
        # Aktualität
        **{f"p{q}_ms": lat.quantile(q / 100) for q in PERCENTILES},
        "max_ms": lat.max(),
        "min_ms": lat.min(),
        **{f"R_{d}": (got["E"] <= d).sum() / n for d in DEADLINES_MS},
        "late_ms": mean_lateness(data, LATE_CAP_MS),
        f"late_{LATE_CAP_CHECK_MS}_ms": mean_lateness(data, LATE_CAP_CHECK_MS),
        # context only: hides loss (V1 drops exactly the ops that would be late)
        "mean_received_ms": lat.mean(),
        # share of ops that arrived far before the base delay (reordering)
        "early_share": (lat < meta["d_base_ms"] / 2).sum() / max(len(got), 1) if meta["d_base_ms"] else np.nan,
        # Kommunikationsaufwand
        "payload_bytes": payload,
        "wire_bytes": tc_a["sent_bytes"] + tc_b["sent_bytes"],
        "overhead": (tc_a["sent_bytes"] + tc_b["sent_bytes"]) / payload,
        "packets_ab": tc_a["sent_packets"],
        "packets_ba": tc_b["sent_packets"],
        "dropped_ab": tc_a["dropped"],
        "dropped_ba": tc_b["dropped"],
        **{f"msgs_{kind}": count for kind, count in ops["kind"].value_counts().items()},
        # for the checks
        "isolated": a["meta"]["crossOriginIsolated"] and b["meta"]["crossOriginIsolated"],
        "reliable": is_reliable(meta.get("channel")),
        "workload_seed": meta["workload_seed"],
        "duration_s": meta["duration_s"],
    }
    return m


def mean_lateness(data: pd.DataFrame, cap: float) -> float:
    """Mean excess latency over all sent ops, capped at `cap` ms (02 §5).

    Received: E clipped to [0, cap] (earlier than the base delay counts as
    on time, not as a bonus). Missing: `cap`. Equals cap * the share of ops
    that are late, averaged over all deadlines D in [0, cap] (mean of 1 - R_D),
    so it is the averaged form of R_D, independent of run and drain length.
    """
    late = np.where(data["received"], data["E"].clip(0, cap), cap)
    return float(late.mean())


def configured_loss(netem_args: str) -> float | None:
    """`loss N%` (random loss) from netem args; None for none or a loss model."""
    match = re.search(r"\bloss\s+(?:random\s+)?(\d+(?:\.\d+)?)%", netem_args)
    return float(match.group(1)) if match else None


def is_reliable(channel: dict | None) -> bool:
    """A channel without retransmission limits delivers everything (V2)."""
    return bool(channel) and channel["maxRetransmits"] is None and channel["maxPacketLifeTime"] is None


# --- Campaign (4.2, 4.3) -----------------------------------------------------

def campaign_metrics(campaign: Path) -> tuple[pd.DataFrame, list[Path]]:
    """metrics of every finished run (meta.json), and the failed ones."""
    rows, failed = [], []
    for folder in sorted(p.parent for p in campaign.glob("*/*/rep*/meta.json")):
        meta, a, b = load_run(folder)
        rows.append(run_metrics(meta, a, b, ops_table(meta, a, b)))
    for error in campaign.glob("*/*/rep*/error.txt"):
        if not (error.parent / "meta.json").exists():
            failed.append(error.parent)
    return pd.DataFrame(rows), failed


def campaign_ops(campaign: Path) -> pd.DataFrame:
    """The per-op tables of all finished runs, with run columns (for plots)."""
    tables = []
    for folder in sorted(p.parent for p in campaign.glob("*/*/rep*/meta.json")):
        meta, a, b = load_run(folder)
        tables.append(ops_table(meta, a, b).assign(
            variant=meta["variant"], profile=meta["profile"], rep=meta["rep"],
            d_base_ms=meta["d_base_ms"], workload_start=meta["timestamps"]["workload_start"]))
    return pd.concat(tables, ignore_index=True)


SUMMARY_METRICS = ["C_final", "R_50", "R_150", "R_500", "late_ms", f"late_{LATE_CAP_CHECK_MS}_ms",
                   "p50_ms", "p95_ms", "p99_ms", "max_ms", "mean_received_ms", "time_to_complete_ms",
                   "overhead", "packets_ab", "packets_ba", "early_share"]


def summarize(metrics: pd.DataFrame) -> pd.DataFrame:
    """Mean and 95 % CI half-width (t-distribution) per (variant, profile)."""
    return summarize_columns(metrics, SUMMARY_METRICS)


def summarize_columns(metrics: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    """`summarize` for any metric columns: `<col>` mean and `<col>_ci`."""
    rows = []
    for (variant, profile), group in metrics.groupby(["variant", "profile"], sort=False):
        n = len(group)
        row = {"variant": variant, "profile": profile, "n": n,
               "d_base_ms": group["d_base_ms"].iloc[0],
               "sweep_loss_pct": group["sweep_loss_pct"].iloc[0]}
        t = stats.t.ppf(0.975, n - 1) if n > 1 else np.nan
        for col in columns:
            values = group[col].dropna()
            row[col] = values.mean()
            row[f"{col}_ci"] = t * values.std(ddof=1) / np.sqrt(len(values)) if len(values) > 1 else np.nan
        rows.append(row)
    return pd.DataFrame(rows)


# --- Sanity checks (4.5) -----------------------------------------------------

def cap_sensitivity(summary: pd.DataFrame) -> list[str]:
    """Profiles whose best variant by mean lateness changes with the other cap."""
    changed = []
    for profile, group in summary.groupby("profile", sort=False):
        if len(group) < 2:
            continue
        best = group.loc[group["late_ms"].idxmin(), "variant"]
        best_check = group.loc[group[f"late_{LATE_CAP_CHECK_MS}_ms"].idxmin(), "variant"]
        if best != best_check:
            changed.append(f"{profile} ({best} -> {best_check})")
    return changed


def sanity_checks(metrics: pd.DataFrame, failed: list[Path]) -> list[tuple[str, bool, str]]:
    """(check, passed, details) for the verification checklist in 04."""
    def offenders(mask: pd.Series) -> str:
        bad = metrics[mask]
        return ", ".join(f"{r.variant}/{r.profile}/rep{r.rep}" for r in bad.itertuples())[:300]

    checks = []
    ok = metrics["isolated"]
    checks.append(("pages cross-origin isolated (5 µs timer)", ok.all(), offenders(~ok)))
    ok = metrics["min_ms"] >= 0
    checks.append(("no negative latencies (shared clock)", ok.all(), offenders(~ok)))
    ideal = metrics["profile"] == "ideal"
    ok = ~ideal | ((metrics["C_final"] == 1) & (metrics["p50_ms"] < 1))
    checks.append(("ideal: everything delivered, p50 < 1 ms", ok.all(), offenders(~ok)))
    ok = ~metrics["reliable"] | (metrics["C_final"] == 1)
    checks.append(("reliable channels (V2) deliver everything", ok.all(), offenders(~ok)))
    ok = metrics["duplicates"] == 0
    checks.append(("no duplicate receives", ok.all(), offenders(~ok)))
    # Same seed and duration -> the identical op stream in every run.
    counts = metrics.groupby(["workload_seed", "duration_s"])["n_sent"].nunique()
    checks.append(("same workload -> same number of ops", (counts == 1).all(),
                   ", ".join(f"seed {s} {d} s" for (s, d), c in counts.items() if c > 1)))
    # netem drops per direction match the configured random loss within 3 sigma.
    lossy = metrics["loss_pct"].notna()
    bad = []
    for r in metrics[lossy].itertuples():
        p = r.loss_pct / 100
        for sent, dropped, side in ((r.packets_ab, r.dropped_ab, "A->B"), (r.packets_ba, r.dropped_ba, "B->A")):
            total = sent + dropped
            if total and abs(dropped / total - p) > 3 * np.sqrt(p * (1 - p) / total) + 1e-9:
                bad.append(f"{r.variant}/{r.profile}/rep{r.rep} {side} {dropped / total:.1%}")
    checks.append(("netem drops match the configured loss (3 sigma)", not bad, ", ".join(bad)[:300]))
    checks.append(("no failed runs", not failed, ", ".join(str(f) for f in failed)[:300]))
    return checks


# --- CLI ---------------------------------------------------------------------

def print_run(folder: Path) -> None:
    """Step 4.1: the per-op table of one run, then its metrics."""
    meta, a, b = load_run(folder)
    ops = ops_table(meta, a, b)
    # Times relative to the start of drawing, easier to read than epoch ms.
    shown = ops.assign(t_send=ops["t_send"] - meta["timestamps"]["workload_start"],
                       t_recv=ops["t_recv"] - meta["timestamps"]["workload_start"])
    print("times in ms since the workload started")
    with pd.option_context("display.max_rows", 20, "display.max_columns", None, "display.width", 140):
        print(shown[["seq", "kind", "bytes", "t_send", "t_recv", "received", "L", "E"]])
    print()
    for key, value in run_metrics(meta, a, b, ops).items():
        print(f"{key:<20} {value:.4g}" if isinstance(value, float) else f"{key:<20} {value}")


def print_summary(summary: pd.DataFrame) -> None:
    cols = ["variant", "profile", "n", "C_final", "R_150", "late_ms", "p50_ms", "p99_ms", "overhead"]
    with pd.option_context("display.max_rows", 200, "display.width", 140,
                           "display.float_format", lambda v: f"{v:.3f}"):
        print(summary.sort_values(["profile", "variant"])[cols].to_string(index=False))


def main() -> None:
    parser = argparse.ArgumentParser(description="Metrics for a campaign or a single run.")
    parser.add_argument("folder", type=Path, help="runs/<campaign>, or one run folder")
    args = parser.parse_args()

    if (args.folder / "meta.json").exists():
        print_run(args.folder)
        return
    metrics, failed = campaign_metrics(args.folder)
    if metrics.empty:
        sys.exit(f"no finished runs in {args.folder}")
    metrics.to_csv(args.folder / "metrics.csv", index=False)
    summary = summarize(metrics)
    summary.to_csv(args.folder / "summary.csv", index=False)
    print_summary(summary)
    print(f"\n{len(metrics)} runs -> {args.folder / 'metrics.csv'}, {args.folder / 'summary.csv'}")
    changed = cap_sensitivity(summary)
    print(f"mean lateness, cap {LATE_CAP_MS} vs {LATE_CAP_CHECK_MS} ms: "
          + (f"best variant changes for {', '.join(changed)}" if changed else "same best variant in every profile")
          + "\n")
    checks = sanity_checks(metrics, failed)
    for name, ok, details in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f": {details}"))
    if not all(ok for _, ok, _ in checks):
        sys.exit(1)


if __name__ == "__main__":
    main()
