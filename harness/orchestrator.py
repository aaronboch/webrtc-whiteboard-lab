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
import contextlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import traceback
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import netem
import netns
import yaml
from playwright.sync_api import Browser, Page, Playwright, sync_playwright

REPO = Path(__file__).resolve().parent.parent
WRAPPER = Path(__file__).with_name("chrome-ns.sh")
SERVER = REPO / "server" / "signaling.py"
SERVER_HOST, SERVER_PORT = netns.GATEWAY, 8000  # br0, reachable from both namespaces
NS_A, NS_B = netns.PEERS  # A draws (sender), B receives

# Besides --no-sandbox from chrome-ns.sh (01 §4). Playwright's launch() gives
# every browser its own temporary profile, so no --user-data-dir is needed.
CHROME_FLAGS = [
    "--disable-features=WebRtcHideLocalIpsWithMdns",  # .local candidates don't resolve here
    "--disable-gpu",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    # Cross-origin isolation (the 5 µs timer) needs a secure context;
    # localhost is one, http://10.10.0.1 is not without this.
    f"--unsafely-treat-insecure-origin-as-secure=http://{SERVER_HOST}:{SERVER_PORT}",
]
OPEN_TIMEOUT_S = 20   # pairing + ICE + DataChannel open
EMPTY_TIMEOUT_S = 10  # old pages leaving the server
MAX_FAILS_IN_A_ROW = 3  # then the setup is broken, not the run: stop
# Rough time per run beyond warm-up + workload + drain: browser start,
# pairing, dumps, screenshots, teardown. Only used for the estimate.
RUN_OVERHEAD_S = 2  # measured in the VM: under 1 s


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
    if not sweep:
        return {}
    points = {}
    for n in sweep["loss"]:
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

def server_status(base_url: str) -> dict:
    with urllib.request.urlopen(f"{base_url}/status", timeout=2) as response:
        return json.load(response)


def start_server(host: str, port: int, log: Path | None, extra_args: tuple[str, ...] = ()) -> subprocess.Popen:
    """Start server/signaling.py as a child process; return once it answers.

    Its output goes to `log`, or to this terminal if None (manual mode).
    If it exits early (e.g. the port is taken by another server), stop with
    its last lines instead of timing out later.
    """
    if not (REPO / "web" / "dist" / "index.html").exists():
        sys.exit("web/dist missing: run `npm run build` in web/ first")
    base_url = f"http://{host}:{port}"
    # Otherwise the readiness check below would be answered by that server.
    try:
        server_status(base_url)
        sys.exit(f"a signaling server already runs on {base_url}; stop it first")
    except OSError:
        pass
    output = None
    if log is not None:
        log.parent.mkdir(parents=True, exist_ok=True)
        output = log.open("a")
    proc = subprocess.Popen(
        [sys.executable, str(SERVER), "--host", host, "--port", str(port), *extra_args],
        stdout=output, stderr=subprocess.STDOUT,
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            tail = log.read_text().strip().splitlines()[-5:] if log else ["(see above)"]
            sys.exit(f"signaling server exited (code {proc.returncode}):\n" + "\n".join(tail))
        try:
            server_status(base_url)
            return proc
        except OSError:
            time.sleep(0.1)
    proc.terminate()
    sys.exit(f"signaling server did not answer on {base_url}")


def stop_server(proc: subprocess.Popen) -> None:
    proc.terminate()  # SIGTERM: the server closes its sockets cleanly
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def wait_server_empty(base_url: str, timeout_s: float = EMPTY_TIMEOUT_S) -> None:
    """Poll the server's /status until no peers are connected.

    A new page can otherwise pair with a still-closing page from the
    previous run, and the ops after the break are never sent.
    """
    deadline = time.monotonic() + timeout_s
    while (peers := server_status(base_url)["peers"]) > 0:
        if time.monotonic() > deadline:
            raise RuntimeError(f"{peers} peer(s) still connected after {timeout_s} s")
        time.sleep(0.1)


def first_missing(path: Path) -> Path:
    """The topmost folder of `path` that doesn't exist yet (`path` if all do)."""
    top = path
    while not top.parent.exists():
        top = top.parent
    return top if not top.exists() else path


def chown_to_sudo_user(path: Path) -> None:
    """Give `path` and everything below to the user who ran sudo.

    Files written as root would otherwise need sudo to delete or edit.
    """
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if uid is None or gid is None:
        return
    for p in [path, *path.rglob("*")]:
        os.chown(p, int(uid), int(gid))


# --- One run (steps 3.2, 3.3) ------------------------------------------------

def wayland_env() -> dict[str, str]:
    """The desktop session's Wayland socket, for headed Chrome as root.

    sudo drops WAYLAND_DISPLAY and XDG_RUNTIME_DIR, so unless they were
    passed through, use the sudo user's runtime dir and its wayland socket.
    (Through XWayland, root's Chrome windows stay empty; docs/vm-setup.md.)
    """
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.environ.get('SUDO_UID', os.getuid())}"
    display = os.environ.get("WAYLAND_DISPLAY")
    if not display:
        sockets = sorted(p.name for p in Path(runtime).glob("wayland-*") if p.suffix != ".lock")
        if not sockets:
            sys.exit(f"no Wayland socket in {runtime}; run from the desktop session or pass "
                     "WAYLAND_DISPLAY and XDG_RUNTIME_DIR through sudo")
        display = sockets[0]
    return {"XDG_RUNTIME_DIR": runtime, "WAYLAND_DISPLAY": display}


def launch_browser(playwright: Playwright, ns: str, headless: bool,
                   vmodule: str | None = None, log: Path | None = None) -> Browser:
    """Chrome in `ns` via chrome-ns.sh, with the measurement flags and a fresh profile.

    Headed (manual mode) runs natively on Wayland. With `vmodule` (config key
    chrome_vmodule, e.g. "*/webrtc/*=1": then dcsctp logs every SCTP packet in plain
    text; a per-file pattern like "*/dcsctp/*=1" logs nothing),
    Chrome logs at that verbosity and its stderr goes to `log`.
    """
    # The type Playwright declares for env; it replaces the env, so keep the rest.
    env: dict[str, str | float | bool] = {**os.environ, "NETNS": ns}
    args = list(CHROME_FLAGS)
    if vmodule and log:
        env["CHROME_STDERR"] = str(log)
        args += ["--enable-logging=stderr", "--v=0", f"--vmodule={vmodule}"]
    if not headless:
        env |= wayland_env()
        args.append("--ozone-platform=wayland")
    return playwright.chromium.launch(
        executable_path=str(WRAPPER), headless=headless, args=args, env=env)


def wait_open(page: Page, timeout_s: float = OPEN_TIMEOUT_S) -> str:
    """app.waitOpen() with a timeout (evaluate itself would wait forever)."""
    return page.evaluate(
        """ms => Promise.race([
            app.waitOpen(),
            new Promise((_, reject) => setTimeout(
                () => reject(new Error(`DataChannel not open after ${ms} ms`)), ms)),
        ])""",
        timeout_s * 1000,
    )


def now_ms() -> float:
    """Wall clock in ms, the same scale as the pages' now() (timeOrigin + performance.now())."""
    return time.time() * 1000


def system_versions() -> dict:
    """Kernel, iproute2 and git state, once per session (Chrome is per run)."""
    def out(*cmd: str) -> str:
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip()
    # As root, git refuses a repo owned by another user unless it is marked safe.
    git = ("git", "-c", f"safe.directory={REPO}", "-C", str(REPO))
    return {
        "kernel": platform.release(),
        "iproute2": out("ip", "-V"),
        "git_commit": out(*git, "rev-parse", "HEAD"),
        # Uncommitted changes in tracked files: the commit alone doesn't describe the code.
        "git_dirty": bool(out(*git, "status", "--porcelain", "--untracked-files=no")),
    }


def screenshots(page_a: Page, page_b: Page, folder: Path) -> None:
    """Final canvases of both peers; B also as latency heatmap (H key).

    `#board > canvas` is the whiteboard itself; the latency graph has its
    own canvas inside #board too (a plain `#board canvas` matches both).
    """
    page_a.locator("#board > canvas").screenshot(path=folder / "canvas_a.png")
    page_b.locator("#board > canvas").screenshot(path=folder / "canvas_b.png")
    page_b.keyboard.press("h")
    # The whole board: the legend is an element next to the canvas.
    page_b.locator("#board").screenshot(path=folder / "heatmap_b.png")


def page_query(cfg: dict, variant: str) -> str:
    """URL query for a measurement page: auto mode, plus the optional
    `strip` / `gaps` config keys (packet strip, gap lines; both default on)."""
    query = f"variant={variant}&auto=1"
    for key in ("strip", "gaps"):
        if not cfg.get(key, True):
            query += f"&{key}=0"
    return query


def run_once(playwright: Playwright, cfg: dict, run: Run, folder: Path,
             base_url: str, versions: dict) -> None:
    """Execute one run and write its folder (02 §4); meta.json comes last.

    Netem is cleared and both browsers are closed however the run ends.
    """
    folder.mkdir(parents=True, exist_ok=True)
    url = f"{base_url}/?{page_query(cfg, run.variant)}"
    browsers: list[Browser] = []
    t: dict[str, float] = {}
    try:
        # A fresh qdisc per run, so the tc counters start at 0.
        netem.clear()
        wait_server_empty(base_url)
        t["launch"] = now_ms()
        # Appended one by one, so A is closed even if B fails to start.
        vmodule = cfg.get("chrome_vmodule")
        for ns, name in ((NS_A, "a"), (NS_B, "b")):
            browsers.append(launch_browser(playwright, ns, cfg.get("headless", True),
                                           vmodule, folder / f"chrome_{name}.log"))
        page_a, page_b = (b.new_page() for b in browsers)
        page_a.goto(url)
        page_b.goto(url)
        for name, page in (("A", page_a), ("B", page_b)):
            variant = wait_open(page)
            if variant != run.variant:
                raise RuntimeError(f"peer {name} runs {variant!r}, expected {run.variant!r}")
            # Without isolation, timestamps are rounded to 100 µs.
            if not page.evaluate("() => crossOriginIsolated"):
                raise RuntimeError(f"peer {name} is not cross-origin isolated")
        t["open"] = now_ms()

        netem.apply(run.netem_command())
        t["netem_applied"] = now_ms()
        time.sleep(cfg["warmup_s"])
        for page in (page_a, page_b):
            page.evaluate("label => app.snapshotStats(label)", "start")

        timing = page_a.evaluate("([seed, d]) => app.startWorkload(seed, d)",
                                 [cfg["seed"], cfg["duration_s"]])
        t["workload_start"], t["workload_end"] = timing["tStart"], timing["tEnd"]
        time.sleep(cfg["drain_s"])
        t["drain_end"] = now_ms()
        for page in (page_a, page_b):
            page.evaluate("label => app.snapshotStats(label)", "end")

        dumps = {}
        for name, page in (("a", page_a), ("b", page_b)):
            dumps[name] = page.evaluate("() => app.dumpMetrics()")
            (folder / f"events_{name}.json").write_text(json.dumps(dumps[name]))
        tc = netem.stats()
        screenshots(page_a, page_b, folder)
        write_meta(cfg, run, folder, {
            "timestamps": t, "tc": tc, "channel": dumps["b"]["meta"]["channel"],
            "versions": {"chrome": browsers[0].version, **versions},
        })
    finally:
        netem.clear()
        for browser in browsers:
            # After Ctrl+C, Chrome and Playwright's driver may already be gone
            # and close() raises a plain Exception (see manual()); that must
            # not replace the interrupt. Nothing is lost: meta.json, if any,
            # is already written.
            with contextlib.suppress(Exception):
                browser.close()


def write_meta(cfg: dict, run: Run, folder: Path, measured: dict) -> None:
    """Describe the run in meta.json. Written last: its presence marks the
    run as finished (resume skips it).

    Timestamps are epoch ms, the same clock as the events; the workload
    times come from page A. `tc` holds the per-namespace egress counters
    (ns_a = A's sending side) since the qdisc was created at run start.
    """
    meta = {
        "variant": run.variant,
        "channel": measured["channel"],  # as negotiated, read from peer B
        "profile": run.profile,
        "netem_args": run.netem_args,
        "netem_command": run.netem_command(),
        "netem_seed": run.netem_seed,
        "rep": run.rep,
        "d_base_ms": run.d_base_ms,
        "sweep_loss_pct": run.sweep_loss_pct,
        "workload_seed": cfg["seed"],
        "duration_s": cfg["duration_s"],
        "warmup_s": cfg["warmup_s"],
        "drain_s": cfg["drain_s"],
        "page_query": page_query(cfg, run.variant),
        "chrome_vmodule": cfg.get("chrome_vmodule"),
        "started": datetime.fromtimestamp(measured["timestamps"]["launch"] / 1000).isoformat(),
        "timestamps": measured["timestamps"],
        "tc": measured["tc"],
        "versions": measured["versions"],
    }
    (folder / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")


# --- Matrix and manual mode (steps 3.4, 3.5) ---------------------------------

def run_matrix(cfg: dict, runs: list[Run], out: Path, limit: int | None = None) -> None:
    """Run every unfinished run (or the first `limit` of them) in one session.

    Resume: a run with meta.json is finished and skipped; any other run
    folder is a leftover of a failed or interrupted run and starts over.
    A failed run gets error.txt and the campaign goes on; after
    MAX_FAILS_IN_A_ROW failures in a row it stops (the setup is broken).
    """
    todo = [run for run in runs if not (run.path(out) / "meta.json").exists()][:limit]
    print(f"{len(runs) - len(todo)} of {len(runs)} runs already done, {len(todo)} to run -> {out}")
    if not todo:
        return
    netns.up()
    # Everything created from here (e.g. runs/ itself) goes back to the user.
    owned = first_missing(out)
    versions = system_versions()
    server = start_server(SERVER_HOST, SERVER_PORT, out / "server.log")
    base_url = f"http://{SERVER_HOST}:{SERVER_PORT}"
    failed: list[Run] = []
    fails_in_a_row = 0
    try:
        with sync_playwright() as playwright:
            for i, run in enumerate(todo, 1):
                folder = run.path(out)
                print(f"[{i}/{len(todo)}] {run.variant} {run.profile} rep{run.rep}", flush=True)
                shutil.rmtree(folder, ignore_errors=True)  # leftovers of an earlier attempt
                try:
                    run_once(playwright, cfg, run, folder, base_url, versions)
                    fails_in_a_row = 0
                # Deliberately everything: whatever breaks one run goes to
                # error.txt and the campaign goes on (Ctrl+C is not an Exception).
                except Exception as error:  # noqa: BLE001
                    failed.append(run)
                    fails_in_a_row += 1
                    print(f"  FAILED: {error!r}", flush=True)
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / "error.txt").write_text(traceback.format_exc())
                    if fails_in_a_row >= MAX_FAILS_IN_A_ROW:
                        print(f"{fails_in_a_row} failures in a row, stopping", flush=True)
                        break
                finally:
                    chown_to_sudo_user(owned)
    finally:
        stop_server(server)
        chown_to_sudo_user(owned)
    for run in failed:
        print(f"failed: {run.path(out) / 'error.txt'}")
    print(f"{len(failed)} failed; rerun with the same --out to retry them")


def all_profiles(cfg: dict) -> dict[str, str]:
    """Profile name -> netem args, sweep points included."""
    return {**cfg["profiles"], **{name: args for name, (args, _) in sweep_points(cfg).items()}}


def manual(cfg: dict, profile: str, variant: str) -> None:
    """Two headed Chromes (A in ns_a, B in ns_b) for drawing by hand.

    No workload; the profile is applied once the channel is open and stays
    until Ctrl+C, which clears netem and closes everything.
    """
    profiles = all_profiles(cfg)
    if profile not in profiles:
        sys.exit(f"unknown profile {profile!r}; choose from {', '.join(profiles)}")
    if variant not in cfg["variants"]:
        sys.exit(f"unknown variant {variant!r}; choose from {', '.join(cfg['variants'])}")
    netns.up()
    # The server switches netem itself when a page picks another profile (3.6).
    # The dropdown offers the named profiles, the sweep's worst case (e.g.
    # loss20, good for demos) and the starting profile; the other sweep
    # points are for the automated loss sweep only.
    sweep = sweep_points(cfg)
    worst = {name: sweep[name][0] for name in sorted(sweep, key=lambda n: sweep[n][1])[-1:]}
    offered = {**cfg["profiles"], **worst, profile: profiles[profile]}
    server = start_server(SERVER_HOST, SERVER_PORT, None,
                          ("--profiles", json.dumps(offered), "--profile", profile))
    base_url = f"http://{SERVER_HOST}:{SERVER_PORT}"
    browsers: list[Browser] = []
    try:
        with sync_playwright() as playwright:
            try:
                pages = []
                for ns in (NS_A, NS_B):
                    browsers.append(launch_browser(playwright, ns, headless=False))
                    page = browsers[-1].new_page(no_viewport=True)  # page follows the window size
                    page.goto(f"{base_url}/?variant={variant}")
                    pages.append(page)
                for page in pages:
                    wait_open(page)
                netem.apply(profiles[profile])
                print(f"{variant} with profile {profile} ({profiles[profile] or 'netem without args'}); "
                      "draw in both windows, switch profiles in the control bar, Ctrl+C to quit",
                      flush=True)
                while True:
                    time.sleep(1)
            finally:
                netem.clear()
                for browser in browsers:
                    # Ctrl+C reaches the whole process group, so Chrome and
                    # Playwright's driver may already be gone. Then close()
                    # raises a plain Exception ("Connection closed while
                    # reading from the driver"), not a PlaywrightError
                    # (tested: 2 of 3 simulated Ctrl+C), so catch everything.
                    with contextlib.suppress(Exception):
                        browser.close()
    except KeyboardInterrupt:
        print("\nnetem cleared, browsers closed")
    finally:
        stop_server(server)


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
    parser.add_argument("--limit", type=int, help="only the first N runs (testing)")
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
        try:
            run_matrix(cfg, expand(cfg), out, args.limit)
        except KeyboardInterrupt:
            # The finally blocks have run: netem cleared, browsers closed, server stopped.
            sys.exit("\ninterrupted: netem cleared, browsers closed; "
                     f"rerun with --out {out} to resume")


if __name__ == "__main__":
    main()
