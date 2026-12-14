# 01 – Architecture & Test Environment

## 1. Repo layout

```
hands/
  web/                   TS + Vite + Canvas2D (static build)
    src/main.ts            UI wiring, URL params (?variant=v1&auto=1[&strip=0][&gaps=0][&graph=1])
    src/signaling.ts       WebSocket client: pairing, offer/answer/ICE relay, control messages
    src/peer.ts            the single RTCPeerConnection + Transport to the other peer
    src/transport.ts       Transport interface + V1/V2 (plain DataChannel)
    src/reliable.ts        V3 reliability layer (wraps an unreliable DataChannel)
    src/whiteboard.ts      canvas rendering: true color + latency heatmap
    src/workload.ts        seeded deterministic stroke generator
    src/metrics.ts         in-memory event log, getStats sampling, dump()
  server/signaling.py    aiohttp: pairs the 2 peers, relays signaling, serves web/dist (~50 lines)
  harness/
    orchestrator.py        runs the experiment matrix (as root)
    netns.py               create/destroy namespaces, bridge, veth (idempotent)
    netem.py               apply/clear profiles, read `tc -s`
    chrome-ns.sh           2-line wrapper: start Chrome inside a namespace
  configs/experiment.yaml  variants, profiles, sweep, repetitions, durations, seed
  analysis/analyze.py      logs → metric tables (pandas)
  analysis/plots.py        matplotlib figures for the report
  runs/                    results (gitignored)
  README.md                setup + run instructions
```

**Stack:**

- Web: TypeScript, Vite, Canvas2D.
- Python 3, managed with `uv`: `playwright`, `aiohttp`, `pyyaml`, `pandas`, `matplotlib`.

## 2. Application components

### Peers: exactly 2

The app connects **exactly two peers**, A and B (confirmed with the professor on 2026-11-06), over **one `RTCPeerConnection` with one DataChannel**. No mesh, no rooms, no media server.

- **Who offers:** the peer that connects to the signaling server second creates the DataChannel and sends the offer; the first one answers. Only one side ever offers, so glare cannot happen.
- **Both peers can draw**, in the live demo at the same time. Measurements are one-way: the orchestrator starts the workload on A (`app.startWorkload()` on A's page), and B only receives.

**Symmetric peers:** both peers run the same code with both halves always active. There is no sender-only or receiver-only code path.

- **Sending half:** assigns its own `seq`, stamps `tSend`, logs sends; for V3 also the history buffer, retransmissions and redundancy.
- **Receiving half:** drops duplicates by `seq`, logs receives with their latency, and feeds the heatmap and HUD; for V3 also the received-set and ACK/NACK feedback.
- So whichever peer draws, the *other* peer visualizes the metrics for those ops (A draws → B shows them, B draws → A shows them, both draw → both show them).
- There is no role parameter: which peer draws is decided only by which page the automation calls `startWorkload()` on. No code is switched off on either side.

### Transport abstraction

The whiteboard only calls `transport.send(op)` and `transport.onOp(cb)`. The variants differ only in their DataChannel options and in whether the V3 layer is used:

| Variant | DataChannel options | Extra layer |
|---|---|---|
| V1 | `{ordered:false, maxRetransmits:0}` | – |
| V2 | `{ordered:true}` (default) | – |
| V3-* | `{ordered:false, maxRetransmits:0}` | `reliable.ts` with option flags (see `03-…`) |

### Op model

One op is one line segment:

```ts
{ seq, strokeId, x0, y0, x1, y1, color, width, tSend }
```

- **`seq`** is assigned by the drawing peer, once per op, counting up. It is the op id and the **only** sequence number in the system. Each peer only ever receives the other peer's ops, so `seq` is unique per direction and no peer id is needed.
  - Metrics join sends and receives by it.
  - V3 acknowledges ops by `seq`.
  - V3 packets have no packet-level sequence number of their own (see `03`).
- `strokeId` is also counted per drawing peer.
- Segments are **idempotent and order-independent**: the final picture is correct no matter in which order, or how late, they arrive.
- Messages are encoded as JSON. Every variant uses the same encoding, so overhead comparisons stay relative and fair.

### Signaling server

- A minimal aiohttp app with one WebSocket endpoint. It also serves `web/dist`.
- It holds at most 2 clients. When the second connects, the server tells it to offer and tells the first to answer. A third client is rejected. When one disconnects, the other gets `peer_left` and waits for a new partner (e.g. after a page reload).
- Offer, answer and ICE messages are simply forwarded to the other client. No addressing is needed.
- It is started **once per session** (not per run), in the root namespace on `10.10.0.1`.
- It is used in both automated and manual mode.
- No STUN or TURN is needed, because the peers reach each other directly on the emulated network.

### Two ways to use it: automated tests and live testing

The same web app serves both. URL parameters and the orchestrator flags decide which mode runs.

**Automated tests** (the measurements):

- `sudo uv run harness/orchestrator.py configs/experiment.yaml`
- Playwright opens two headless Chromes (A in `ns_a`, B in `ns_b`) with `auto=1`, triggers the scripted workload, and collects the logs (see `02` §4).
- Mouse input is disabled.

**Live testing** (manual drawing, demo, presentation):

| Where | How | Netem |
|---|---|---|
| Dev server, during development | `npm run dev`, then open 2 tabs on `localhost` | none |
| VM, with network emulation | `sudo uv run harness/orchestrator.py --manual [--profile loss10] [--variant v3-hybrid]` | yes, switchable live |

In the VM, `--manual`:

1. Sets up the namespaces and starts the signaling server.
2. Opens **2 headed Chrome windows** with no workload: A in `ns_a`, B in `ns_b`.
3. Applies the starting profile, then waits until you press Ctrl+C, and clears netem on exit.

Both peers draw with the mouse, and each one shows the metrics for the strokes it receives.

### Live controls (control bar in the page)

A small control bar, shown only when `auto=1` is not set:

| Control | What it does | How |
|---|---|---|
| **Network profile dropdown** | Switches the netem profile **without restarting** browsers or connections. The current profile is shown in both peers' HUDs. | The page sends `{type:'set_profile', name}` over the signaling WebSocket. In `--manual` mode, the server runs `tc qdisc replace dev eth0 root netem <args>` in both namespaces (`ideal` applies netem with no arguments: no impairment, but the `tc -s` byte counters keep running, which the default veth qdisc does not), then sends `profile_changed` to both peers. `replace` changes the parameters in place, and the WebRTC connections stay up. |
| **Clear (local)** | Clears only my own canvas and resets my HUD counters. | Purely local. |
| **Clear all** | Clears both peers' canvases and resets their counters. | Sent as `{type:'clear'}` over the **signaling WebSocket**, not the DataChannel. If it went over the DataChannel, V1 could lose it and leave the other peer uncleared. |
| **View mode** | Toggles true color / latency heatmap (also on a key, e.g. `H`). | Local. |

Notes:

- `--manual` starts the server with `--profiles <JSON name→args> --profile <start>`; only then does it send the profiles (name → netem args, for the latency graph's base-delay line) to each joining page and act on `set_profile`. The dropdown offers the named profiles plus the sweep's worst case (`loss20`). The dropdown appears only after that list arrives and stays disabled until the server answers (it always does, with the old profile if `tc` failed).
- Profile switching only works in `--manual` mode. That is when the orchestrator runs the signaling server as root with access to `netem.py`. On the Mac (no netem), the dropdown is hidden.
- Control messages (profile, clear) use the signaling WebSocket. That keeps them out of the measured DataChannel traffic and independent of the variant. In the VM they still pass through the emulated link, so they arrive with the profile's delay, which is fine.
- **Variant:** set per page load via `?variant=` or `--variant`. DataChannel options are fixed when the channel is created, so a live switch (N8, click the variant badge) replaces the channel: `{type:'set_variant'}` goes over the signaling WebSocket to both peers, the offerer opens a new channel on the running connection, and both boards clear once it is open.

## 3. Test environment: Linux VM + network namespaces (decided)

**Core requirement:** netem must impair **only the WebRTC traffic between the two browsers**. It must not impair:

- Playwright control traffic
- the signaling setup
- the host

Both browsers run on **the same kernel**. They then share one clock, which lets us measure one-way latency exactly without any clock synchronization.

### 3.1 Topology and browser launch

```
root ns: br0 10.10.0.1  (signaling server + orchestrator run here)
  ├── veth-a  <->  ns_a: eth0 10.10.0.2   (Chrome A)
  └── veth-b  <->  ns_b: eth0 10.10.0.3   (Chrome B)
```

- `netns.py` creates the topology with about 10 `ip` commands.
- Each namespace has only `lo` + `eth0`, so ICE can only choose the emulated path.
- Each namespace needs a **default route** (via `10.10.0.1`). Without one, Chrome treats the host as offline and gathers no ICE candidates, so the DataChannel never opens (found in step 1.7). A↔B traffic still goes directly over the bridge.
- netem goes on each namespace's `eth0` egress, which allows the two directions to be set independently.

**Why a wrapper script is needed.** A process starts in the network namespace of the program that launched it. The orchestrator, and with it Playwright, runs in the root namespace, because it has to control both browsers and run `tc`. If Playwright started Chrome directly, Chrome's traffic would bypass netem. Playwright has no "launch in namespace X" option, so we hand it a wrapper as the Chrome executable (`executable_path=harness/chrome-ns.sh`). The wrapper enters the namespace and then becomes Chrome:

```sh
#!/bin/sh
exec ip netns exec "$NETNS" google-chrome --no-sandbox "$@"
```

- Playwright talks to Chrome over a **pipe** (`--remote-debugging-pipe`). Pipes are inherited through `ip netns exec`, so control traffic never touches the emulated network, and a single orchestrator process controls both browsers.
- The alternatives are worse:
  - Connecting to a debugging *port* inside the namespace would send the control traffic through the impaired interface.
  - A Playwright process per namespace would need its own coordination protocol.

**Why `--no-sandbox` and root.**

- `ip netns exec` requires root, so the orchestrator runs as root (`sudo uv run …`), and Chrome inherits root.
- Chrome refuses to run as root with its sandbox enabled.
- The sandbox only protects the system against malicious website code. Our VM only ever loads our own page, and the sandbox has no influence on networking or timing.
- Dropping back to a normal user (e.g. `sudo -u`) is **not** an option:
  - sudo closes the inherited file descriptors, which kills Playwright's control pipe.
  - Playwright would also create Chrome's temporary profile directory as root, and the unprivileged Chrome couldn't write to it.
- For headed windows (`--manual`, demo): Plasma 6 runs Wayland, and root Chrome windows stay empty through XWayland. Chrome therefore runs natively on Wayland (`--ozone-platform=wayland`), and the orchestrator passes the session's `WAYLAND_DISPLAY` and `XDG_RUNTIME_DIR` through to it (see `docs/vm-setup.md`). No `xhost` is needed.

### 3.2 Considered alternative: Docker containers

We considered running one Docker container per browser. A container *is* a network namespace plus a filesystem, so Docker adds no isolation we don't already have. It does add problems:

- The orchestrator would have to control Chrome over the network. That needs a second, unimpaired "control" network.
- With two networks, Chrome can pick the unimpaired one for WebRTC, which silently invalidates the measurements.
- Headed demos need X11 forwarding or VNC.

Reproducibility comes from the step-by-step VM guide in `docs/vm-setup.md` instead. This paragraph is worth keeping in the report as a justification of the design.

### 3.3 VM, Chrome, Debian

- **Hardware:** the development Mac is an M4 Pro (arm64). The UTM VM runs **arm64 Debian 13** with Google Chrome's arm64 `.deb`.
  - Don't emulate amd64, because emulation distorts timing.
  - Give the VM ≥ 4 vCPUs, and keep the Mac idle during measurement campaigns.
- **Why Debian 13 rather than Fedora:**

  | | Debian 13 (trixie) | Fedora 44 |
  |---|---|---|
  | Playwright support | Official; `playwright install-deps` works | Not official; manual dependency setup |
  | netem | In the default kernel package | Separate `kernel-modules-extra` package |
  | Stability over the semester | 6.12 LTS kernel, fixed versions | Frequent kernel/package updates |
  | Friction | – | SELinux can interfere with netns/Chrome |

- **Pin Chrome:** run `apt-mark hold google-chrome-stable` (see `docs/vm-setup.md`), so Chrome doesn't auto-update mid-campaign. Record the Chrome, kernel and iproute2 versions in `meta.json`.
- Use a light desktop (XFCE, or KDE) for headed demos. Measurement campaigns run headless.

## 4. Network emulation (tc/netem)

- **When to apply netem:** after the DataChannel is open, followed by a **3 s warm-up** before the workload starts. The warm-up lets SCTP's and V3's RTT estimators adapt to the new conditions. Clear netem before teardown. Signaling and ICE setup are then never impaired, and no tc filter rules are needed.
- **Where to apply it:** on the egress of each namespace's `eth0`, which gives symmetric impairment by default. A per-direction setting is possible for asymmetric experiments.
- **Chrome flags** (besides `--no-sandbox`):

  | Flag | Purpose |
  |---|---|
  | `--disable-features=WebRtcHideLocalIpsWithMdns` | Without it, `.local` ICE candidates are used, and they don't resolve in the namespaces. |
  | `--unsafely-treat-insecure-origin-as-secure=http://10.10.0.1:8000` | Cross-origin isolation (the 5 µs timer instead of 100 µs) needs a secure context. `localhost` is one, `http://10.10.0.1` is not (found in step 3.2). The orchestrator also fails a run whose page is not isolated. |
  | `--disable-gpu` | Avoids GPU-process errors inside the namespace; the VM has no real GPU anyway. |
  | `--disable-background-timer-throttling` | Keeps timers accurate in background windows. |
  | `--disable-renderer-backgrounding` | Prevents background renderers from being deprioritized. |
  | `--disable-backgrounding-occluded-windows` | Keeps covered windows running at full speed. |

  Each browser also gets a fresh profile directory. Measurements run headless.

### Profiles

Profiles are plain netem argument strings, so they can be copied into the report directly.

| Name | netem args (per direction) | Purpose |
|---|---|---|
| ideal | *(none)* | Baseline / sanity |
| jitter | `delay 50ms 40ms` | Strong jitter (uniform 10–90 ms). Ops are 16.7 ms apart, so packets often overtake each other and arrive **later** than the base delay: the realistic case where V2's in-order delivery costs latency. Replaced `delay 40ms 10ms distribution normal` on 2026-12-07, which barely reordered and gave identical V1/V2 results. |
| loss2 | `delay 30ms loss 2%` | Mild loss |
| loss10 | `delay 30ms loss 10%` | Heavy loss |
| burst | `delay 30ms loss gemodel 2% 30% 100% 0%` | Gilbert-Elliott burst loss: average about 6% loss, mean burst about 3 packets (breaks redundancy) |
| reorder | `delay 30ms reorder 25%` | Reordering: 25 % of packets skip the delay. Without correlation since 2026-12-07: `25% 50%` gave only ~6 % early packets (measured in `runs/reorder-test`). |
| bad | `delay 80ms 30ms distribution normal loss 5%` | Combined "difficult network" |

In addition, a **loss sweep** (loss ∈ {0, 5, 10, 15, 20}% at `delay 30ms`; 1 % and 2 % were dropped on 2026-12-03 because they only look like small versions of 5 %; the V1/V2 crossover suspected between 15 and 20 % from quick-1 did not hold in the full campaign, see `02` §9) is generated from the `sweep:` config key for line plots. It is not a profile itself.

Notes:

- netem `reorder` requires `delay`, and large jitter alone already reorders packets.
- **netem `reorder` only makes packets earlier** (they skip the delay), never later. An early packet in V2 waits at most until its predecessor arrives, i.e. its latency stays ≤ the base delay, so the excess latency `E` and with it `R_D`/p99 cannot get worse (measured 2026-12-07: V2 held early ops ~14 ms, V1 delivered them at ~1 ms). That is a finding for the report, not a bug. The cost of in-order delivery under reordering shows in `jitter`, where packets also arrive late.
- Optionally add `rate 1mbit` to make overhead costs visible.
- **netem `seed` is supported** (verified 2026-11-05 on the VM's Debian 13 kernel and iproute2: `tc qdisc show` lists a `seed`, which netem picks at random when none is given). Each repetition gets a fixed netem seed (`netem_seed + repetition index`), appended to the profile's args as `seed <n>`. Repetition k then uses the same random sequence in every variant, so the runs are reproducible.
  - A shared seed does not mean identical drops across variants: the random sequence is consumed per packet, and the variants send different packet streams (e.g. V3 adds ACKs and retransmissions).

### Config sketch

```yaml
seed: 42                # workload seed, the same for every repetition
netem_seed: 1000        # netem seed of repetition k = netem_seed + k
duration_s: 30
warmup_s: 3
drain_s: 10
repetitions: 5
headless: true

# Names only: the web app owns each variant's options (transport.ts), and
# meta.json records the options the page reports. V3 names are added here
# once the page supports them (e.g. v3-arq, v3-nack, v3-red, v3-hybrid, v3-sem).
variants: [v1, v2]

profiles:
  ideal:  ""
  loss10: "delay 30ms loss 10%"
  bad:    "delay 80ms 30ms distribution normal loss 5%"
  # ...

sweep:
  base: "delay 30ms"
  loss: [0, 5, 10, 15, 20]
  variants: [v1, v2]   # later also v3-hybrid; only the interesting ones (runtime)
```

**How the loader expands the matrix** (`orchestrator.py --dry-run` prints the result):

- Runs = variants × profiles × repetitions, plus sweep variants × sweep points × repetitions.
- Sweep point N is named `loss<N>` with args `<base> loss <N>%`, the same naming the profiles use.
  - A sweep point whose name is already a profile **with the same args** is the same cell and runs once (e.g. `loss2`, `loss10`). Running it twice would repeat the same conditions with the same netem seed and add no information.
  - The same name with **different args** is a config error, so two conditions never share a folder.
- Per run, `meta.json` also stores `d_base_ms` (the first `delay` in the args, 0 if none) and `sweep_loss_pct` (N if the run is a sweep point, e.g. also `loss10` for a sweep variant; null otherwise, even for `bad` with its 5% loss). The analysis reads these instead of parsing netem strings, and selects sweep runs by `sweep_loss_pct`.
- Output goes to `runs/<campaign>/<variant>/<profile>/rep<k>/`. `--out runs/<campaign>` picks the folder (default: a new timestamp). Rerunning with the same `--out` resumes: runs that already have `meta.json` (written last) are skipped.
