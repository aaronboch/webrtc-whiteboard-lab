"""Run the experiment matrix (docs/plan/02-measurement.md §4, 04 Phase 3).

Loads configs/experiment.yaml, expands it into a list of runs and executes
them one by one: two Chromes (A in ns_a, B in ns_b), netem, the seeded
workload on A, then logs, tc counters and screenshots into the run folder.

Usage:
    uv run harness/orchestrator.py configs/experiment.yaml --dry-run
    sudo "$(which uv)" run harness/orchestrator.py configs/experiment.yaml [--out runs/<campaign>]
    sudo "$(which uv)" run harness/orchestrator.py configs/experiment.yaml --manual [--profile P] [--variant V]
"""

import argparse
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
# Rough time per run beyond warm-up + workload + drain: browser start,
# pairing, dumps, screenshots, teardown. Only used for the estimate.
RUN_OVERHEAD_S = 5


# --- Config (step 3.1) -------------------------------------------------------

@dataclass(frozen=True)
class Run:
    """One cell of the matrix: a variant under a profile, one repetition."""
    variant: str
    profile: str
    netem_args: str     # without the seed; see netem_command()
    rep: int
    netem_seed: int
    d_base_ms: float    # configured one-way base delay (first `delay`), 0 if none
    sweep_loss_pct: float | None  # loss of the sweep point; None if not one

    def path(self, out: Path) -> Path:
        return out / self.variant / self.profile / f"rep{self.rep}"

    def netem_command(self) -> str:
        """The args actually applied: profile + per-repetition seed."""
        return f"{self.netem_args} seed {self.netem_seed}".strip()


REQUIRED = ("seed", "netem_seed", "duration_s", "warmup_s", "drain_s",
            "repetitions", "variants", "profiles")
NAME = re.compile(r"[A-Za-z0-9_-]+")  # variant/profile names become folder names


def parse_delay_ms(args: str) -> float:
    """First `delay <n><unit>` in netem args, in ms; 0 if there is none."""
    match = re.search(r"\bdelay\s+(\d+(?:\.\d+)?)(us|ms|s)\b", args)
    if not match:
        return 0.0
    scale = {"us": 0.001, "ms": 1.0, "s": 1000.0}[match.group(2)]
    return float(match.group(1)) * scale


def load_config(path: Path) -> dict:
    """Read the YAML and check the keys the orchestrator relies on."""
    cfg = yaml.safe_load(path.read_text())
    missing = [key for key in REQUIRED if key not in cfg]
    if missing:
        sys.exit(f"{path}: missing keys {missing}")
    if cfg["repetitions"] < 1:
        sys.exit(f"{path}: repetitions must be >= 1")
    for name in [*cfg["variants"], *cfg["profiles"]]:
        if not NAME.fullmatch(name):
            sys.exit(f"{path}: invalid name {name!r} (letters, digits, - and _ only)")
    sweep = cfg.get("sweep")
    if sweep:
        unknown = set(sweep["variants"]) - set(cfg["variants"])
        if unknown:
            sys.exit(f"{path}: sweep variants {sorted(unknown)} not in variants")
    return cfg


def sweep_points(cfg: dict) -> dict[str, tuple[str, float]]:
    """Sweep point name -> (netem args, loss %).

    Point N is profile `loss<N>` with args "<base> loss <N>%". A profile of
    the same name must have the same args (then it is the same cell);
    otherwise two conditions would share a folder, so that is an error.
    """
    sweep = cfg.get("sweep")
    points = {}
    for n in sweep["loss"] if sweep else []:
        name, args = f"loss{n:g}", f"{sweep['base']} loss {n:g}%"
        existing = cfg["profiles"].get(name)
        if existing is not None and existing != args:
            sys.exit(f"sweep point {name} = {args!r} conflicts with profile {name} = {existing!r}")
        points[name] = (args, float(n))
    return points


def cells(cfg: dict) -> list[tuple[str, str, str]]:
    """(variant, profile, netem args) for every cell; sweep points that
    equal a profile cell are added only once."""
    result = [(v, p, args) for p, args in cfg["profiles"].items() for v in cfg["variants"]]
    for name, (args, _) in sweep_points(cfg).items():
        for v in cfg["sweep"]["variants"]:
            if (v, name, args) not in result:
                result.append((v, name, args))
    return result


def expand(cfg: dict) -> list[Run]:
    """All runs, repetition-major: rep 0 of every cell, then rep 1, ...

    Interleaving the cells spreads slow drifts of the VM (load, thermal)
    evenly over all variants and profiles, and an interrupted campaign
    already has a complete first repetition to look at.
    """
    sweep = sweep_points(cfg)
    sweep_variants = cfg["sweep"]["variants"] if sweep else []
    return [
        Run(variant=v, profile=p, netem_args=args, rep=k,
            netem_seed=cfg["netem_seed"] + k, d_base_ms=parse_delay_ms(args),
            # e.g. loss10 is a sweep point for the sweep variants only
            sweep_loss_pct=sweep[p][1] if p in sweep and v in sweep_variants else None)
        for k in range(cfg["repetitions"])
        for v, p, args in cells(cfg)
    ]


def dry_run(cfg: dict, runs: list[Run], out: Path) -> None:
    """Print every run, mark finished ones, and estimate the remaining time."""
    per_run = cfg["warmup_s"] + cfg["duration_s"] + cfg["drain_s"] + RUN_OVERHEAD_S
    todo = 0
    for run in runs:
        done = (run.path(out) / "meta.json").exists()
        todo += not done
        print(f"{'done' if done else '    '} {run.variant:<10} {run.profile:<8} rep{run.rep} "
              f"d_base={run.d_base_ms:g}ms sweep={run.sweep_loss_pct}  netem: {run.netem_command()}")
    cell_count = len(runs) // cfg["repetitions"]
    minutes = todo * per_run / 60
    print(f"\n{len(runs)} runs ({cell_count} cells x {cfg['repetitions']} reps), "
          f"{len(runs) - todo} done, {todo} to go")
    print(f"estimate: {todo} x {per_run} s = {minutes:.0f} min ({minutes / 60:.1f} h) -> {out}")


# --- Session: network + signaling server (step 3.2) --------------------------

def start_server():
    """Start server/signaling.py as a child process on 10.10.0.1:8000."""
    raise NotImplementedError("step 3.2")


def wait_server_empty(timeout_s: float = 10) -> None:
    """Poll the server's /status until no peers are connected.

    A new page can otherwise pair with a still-closing page from the
    previous run, and the ops after the break are never sent.
    """
    raise NotImplementedError("step 3.2")


# --- One run (steps 3.2, 3.3) ------------------------------------------------

def launch_browser(playwright, ns: str, headless: bool):
    """Chrome in `ns` via chrome-ns.sh, with the measurement flags and a fresh profile."""
    raise NotImplementedError("step 3.2")


def run_once(playwright, cfg: dict, run: Run, out: Path) -> None:
    """Execute one run and write its folder (02 §4).

    wait server empty -> launch A + B -> waitOpen -> netem (+seed) ->
    warm-up -> snapshotStats('start') -> workload on A -> drain ->
    snapshotStats('end') -> dumps, tc stats, screenshots -> meta.json last.
    """
    raise NotImplementedError("step 3.2")


def write_meta(cfg: dict, run: Run, folder: Path, timestamps: dict, dumps: dict) -> None:
    """meta.json: variant + page options, profile, netem command, seeds,
    d_base_ms, sweep_loss_pct, Chrome/kernel/iproute2 versions, git commit,
    timestamps. Written last: its presence marks the run as finished."""
    raise NotImplementedError("step 3.3")


# --- Matrix and manual mode (steps 3.4, 3.5) ---------------------------------

def run_matrix(cfg: dict, runs: list[Run], out: Path) -> None:
    """Run everything not yet finished; a failed run gets error.txt and the
    campaign continues. netem is always cleared and browsers closed."""
    raise NotImplementedError("step 3.4")


def manual(cfg: dict, profile: str, variant: str) -> None:
    """Two headed Chromes (Wayland), no workload, until Ctrl+C."""
    raise NotImplementedError("step 3.5")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the experiment matrix.")
    parser.add_argument("config", type=Path)
    parser.add_argument("--out", type=Path,
                        help="campaign folder; rerun with the same one to resume "
                             "(default: runs/<timestamp>)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the runs and the time estimate, no root needed")
    parser.add_argument("--manual", action="store_true",
                        help="open 2 headed browsers for drawing by hand")
    parser.add_argument("--profile", default="ideal", help="starting profile for --manual")
    parser.add_argument("--variant", default="v1", help="variant for --manual")
    args = parser.parse_args()

    cfg = load_config(args.config)
    out = args.out or REPO / "runs" / datetime.now().strftime("%Y-%m-%d_%H%M%S")

    if args.dry_run:
        dry_run(cfg, expand(cfg), out)
        return
    if os.geteuid() != 0:
        sys.exit("orchestrator.py must run as root (sudo); --dry-run works without")
    if args.manual:
        manual(cfg, args.profile, args.variant)
    else:
        run_matrix(cfg, expand(cfg), out)


if __name__ == "__main__":
    main()
