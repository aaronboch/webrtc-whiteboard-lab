# 02 – Measurement & Visualization

## 1. Clock

Both browsers run on the same kernel, so they share one clock. Timestamps use `performance.timeOrigin + performance.now()`, which gives sub-millisecond, directly comparable times on both peers. One-way latency therefore needs **no clock synchronization**. State this explicitly in the report.

- Latency is measured when the message arrives at the app (`onmessage`), not when the canvas is painted.
- **Sanity check:** under the `ideal` profile, latencies must never be negative, and p50 should be about 0.1–1 ms.

## 2. Workload

An in-page, seeded, deterministic stroke generator lives in `workload.ts`:

- Strokes are random Bézier curves.
- Points are sampled at 60 Hz with `setInterval`, which gives about 60 ops/s while drawing. `requestAnimationFrame` is not used, because it pauses in headless and background pages.
- Each stroke lasts 1–2 s, followed by a 0.3 s pause.
- One run draws for 30 s, which is about 1,500 ops (60 ops/s while drawing; the pauses take the rest). Seed 42 gives 1,494 ops in 18 strokes, about 124 bytes of JSON each.

Playwright only calls `page.evaluate("app.startWorkload(seed, durationS)")`.

**Repetitions** use the **same workload seed**, so every variant and every repetition sends an identical op stream. The only thing that varies between repetitions is netem's randomness, which is fixed per repetition by a netem seed (`01` §4), so every run can be reproduced.

**Direction:** the app has exactly 2 peers, and both can draw (`01` §2). Measurements use one direction (A draws, B receives), which keeps the metrics clean. Drawing on both sides at once is for the demo only.

## 3. Logging

Logs are kept in memory in the page and dumped once at the end through `page.evaluate("app.dumpMetrics()")`. Avoid per-event `console.log`, because it disturbs the timing.

| Where | What |
|---|---|
| Sender | `send {seq, t, bytes, kind: data \| retransmit \| redundant \| control}` |
| Sender | `dc.bufferedAmount` sampled every 50 ms. SCTP congestion control throttles even V1 under loss, and this makes it visible. |
| Receiver | `recv {seq, tSend, t, bytes, duplicate}` (V3 adds a repaired flag) |
| Receiver (V3) | feedback messages sent (ACK / NACK / stroke status) |
| Both | `pc.getStats()` snapshot at start and end: data-channel `messagesSent`/`messagesReceived` and `bytesSent`/`bytesReceived`, transport bytes, candidate-pair RTT |
| Orchestrator | `tc -s qdisc show` per namespace, final screenshots of both canvases, `meta.json` |

**Wire bytes come from `tc -s`; no tcpdump needed.** For each namespace's `eth0`, `tc -s` reports `Sent <bytes> <packets>` and `dropped`. Each namespace only carries its own peer's traffic, and netem is freshly added per run, so these counters are the exact per-run wire volume, including IP/UDP/DTLS/SCTP headers. They also include V2's internal SCTP retransmissions and ACKs, which are invisible at app level.

`meta.json` contains:

- variant name and full option set
- profile and the exact netem command
- workload seed, netem seed, repetition index
- Chrome, kernel and iproute2 versions
- git commit
- timestamps (start, netem applied, workload start/end, drain end)

## 4. Run flow (per variant × profile × repetition)

Once per session: set up the namespaces (idempotent) and start the signaling server.

Per run:

1. Launch **two separate Chrome processes**, A in `ns_a` and B in `ns_b`, via `chrome-ns.sh`, each with a fresh profile.
2. Open the page, signal, and wait for `dc.onopen` on both sides.
3. Apply netem to both namespaces.
4. Warm up for 3 s.
5. Start the workload and draw for 30 s.
6. Drain for 10 s, which lets V2's backlog and V3's repair finish.
7. Collect the logs, getStats data, `tc -s` output and screenshots.
8. Clear netem and close both browsers.

Output goes to `runs/<campaign>/<variant>/<profile>/rep<k>/` (`<campaign>` is `--out`, default a timestamp; see `01` §4):

```
events_a.json  events_b.json  meta.json  canvas_a.png  canvas_b.png  heatmap_b.png
```

- `events_*.json` is each page's dump, including its getStats snapshots.
- `meta.json` (written last, marks the run as finished) also holds the `tc -s` counters per namespace, the negotiated channel options and the versions (Chrome, kernel, iproute2, git commit + dirty flag). No separate `stats.json` or `tc.txt`.
- `heatmap_b.png` is B's canvas in the latency heatmap view.

## 5. Metrics (`analysis/analyze.py`)

**Definitions:**

- For op *i*, identified by its `seq`: `L_i = t_recv_first(i) − t_send(i)`.
- `d_base` = the profile's configured one-way base delay (e.g. 30 ms for `loss10`, 80 ms for `bad`, 0 for `ideal`).
- Excess latency: `E_i = L_i − d_base`. This is the delay caused by loss, jitter and retransmission, beyond the unavoidable network delay.

### Aktualität (timeliness)

- p50, p95, p99 and max of `L` over delivered ops.
- **Live ratio `R_D`:** the share of *all* sent ops delivered with excess latency `E_i ≤ D`, for D ∈ {50, 150, 500} ms. This is the headline metric, because it penalizes both loss and lateness.
  - Deadlines are relative to `d_base`, so profiles with a large base delay can still separate the variants. With absolute deadlines, `R_100` under `bad` would be about 0 for everyone.
- Latency over send time. This plot shows head-of-line blocking spikes in V2.

### Vollständigkeit (completeness)

- **`C_final`** = delivered / sent after the drain phase. This is computed exactly from the `seq` sets.
- *Not implemented for V1/V2:* the `C(t)` curve (completeness over time). V1 never repairs and V2 is always complete, so `C_final` plus time-to-complete say the same. Keep it in mind as a V3 figure, where it shows how fast each option closes the gaps (dropped from 4.2 on 2026-12-14).
- Time-to-complete: the last op's arrival relative to the end of drawing.

### Kommunikationsaufwand (overhead)

- **Wire overhead ratio** = wire bytes in both directions (`tc -s` Sent, summed over both namespaces) / useful payload bytes. Useful payload bytes = the summed JSON size of all original ops.
- App-level message and byte counts, split into data, retransmit, redundant and control.
- Packets dropped by netem (from `tc -s`), for context.

### Mean behavior ("verbessertes mittleres Verhalten")

**Mean lateness** (`late_ms`, decided 2026-12-07): the mean over *all* sent ops of the excess latency, capped at **500 ms**:

- a received op counts `E_i` clipped to [0, 500] ms (arriving earlier than the base delay counts as on time, not as a bonus);
- a missing op counts 500 ms: more than 500 ms late is as useless for the live view as never arriving.
- It equals 500 ms × the share of late ops averaged over all deadlines D ∈ [0, 500] ms (the mean of `1 − R_D`), so it is the averaged form of the headline metric, and it does not depend on the run or drain length.
- **Sensitivity:** the same with a 1000 ms cap (`late_1000_ms`). `analyze.py` prints the profiles whose best variant changes between the two caps (quick-1: only `loss20`, a borderline case).
- **Missing is not weighted extra on purpose:** that a missing op is worse for the *final picture* is what `C_final` measures. Folding both into one number with an exchange rate ("one missing op = X ms") lets that rate decide the winner (quick-1: from about X = 1000 ms V2 wins every profile, i.e. the metric collapses into `C_final`). Aktualität and Vollständigkeit are separate criteria in the assignment, and V3's goal is to win on both, so they are reported side by side.

**Rejected: censored mean effective latency** (the original plan): a missing op counted `t_end_of_drain − t_send(i)`. Its weight then depends on when the op was sent (3–18 s in the quick config, 10–40 s in the full one), so the value is roughly loss rate × (drain + half the run length): driven by the configuration, not the network, and not comparable across configs (quick-1, `loss20`: V1 2193 ms vs V2 156 ms although V2 delivers fewer ops on time).

The mean latency of the *received* ops (`mean_received_ms`) is context only: it hides loss, because V1 drops exactly the ops that would be late.

## 6. Statistics & plots (`analysis/plots.py`)

Use 5 repetitions per cell (10 for the final key comparisons if time allows), and report mean ± 95% CI. Figures:

- A latency CDF per profile, with one line per variant.
- `R_150` and `C_final` against loss rate (sweep).
- Overhead ratio per variant (bar chart).
- Latency over send time for one representative run per variant (head-of-line blocking).
- The V3 comparison: all implemented options side by side on the same axes.
- The ground-truth overlay figure (see §7).

Implemented in `analysis/plots.py` (2026-12-07), German labels, variant colors as in the HUD badges, PDF + PNG in `runs/<campaign>/figures/`: `uebersicht_profile` (mean lateness + `C_final` per profile), `verlustreihe` (`R_150`, mean lateness, `C_final` vs loss), `latenz_cdf` (share of *all* sent ops arrived within x ms, so loss shows as a plateau), `latenz_zeitverlauf` (rep 0 of `loss10`, `burst`, `jitter`), `overhead` (wire bytes per payload byte, B→A acknowledgements per op). The ground truth is the receiver's `heatmap_b.png` screenshot (received segments in latency colors, missing ones as dashed lines), copied as `heatmap_<profile>_<variant>.png`; the event logs have no coordinates to redraw it. CI bars are clipped at the metric's possible range (0 ms, 100 %).

## 7. Visualization in the whiteboard: core (kept minimal)

- **Canvas** with two modes, toggled by the control bar or the `H` key:
  - **True color:** the segments as drawn.
  - **Latency heatmap:** each segment is colored by `L` on a continuous scale from green (≤ 50 ms) through yellow to red (≥ 500 ms, clamped). A small legend sits in the corner.
- Repairs by V3 are marked in the packet strip (N1) as a blue band on the cell; an outline on the canvas would hide the latency color.
- Missing segments are drawn as dashed grey gap lines within a stroke (N3).
- **Both peers visualize what they receive:** the heatmap, packet strip, gap lines and HUD always describe the ops that arrived from the other peer, whichever side drew them (`01` §2 "Symmetric peers").
- **HUD:** variant, current network profile, connection state, received / sent, and the live p95 of received ops.
- **Control bar** (live testing only): profile dropdown, clear local / clear all, view mode (see `01` §2 "Live controls").
- **Ground-truth overlay (report figure):** the receiver's `heatmap_b.png` screenshot (received segments in latency colors, missing ones as gap lines); the event logs have no coordinates to redraw it (see §6).
- *Only if time:* the pixel-diff percentage between the sender's and receiver's final canvas. Completeness is already exact via `seq`.

## 8. Nice-to-have live visualizations (decide later)

These are optional additions for live testing and the demo. None of them is needed for the measurements. Some show things the numbers already measure but that are much easier to understand visually; others add information the core view lacks. Each one is independent of the others.

Effort: **S** ≈ a few hours, **M** ≈ 1–2 days, **L** ≈ several days.

| # | Idea | What you see | Why it's worth it | Effort |
|---|---|---|---|---|
| N1 | **Packet strip** ✅ *done 2026-12-03, with changes: received cells use the heatmap colors, missing = dark grey, repaired (V3) = blue band on top (an outline hides the color at ~5 px), no grey "not yet due" (the receiver can't know which ops are due); toggle P / `?strip=0` / config `strip:`* | A horizontal strip of the last ~200 ops received from the other peer, one cell per `seq`: green = on time, yellow = late, red = missing, blue = repaired (V3), and gray = not yet due. It scrolls with time. | Shows loss, lateness and repair at a glance. V1 shows red holes that stay red. V2 shows red that turns yellow in blocks (head-of-line blocking). V3 shows red that quickly turns blue. **Probably the best single visual for the talk.** | S–M |
| N2 | **Live latency graph** ✅ *done 2026-12-03: panel in the board's lower right, dots in the heatmap colors over send time (V2's head-of-line blocking shows as a sawtooth), log y-axis 1 ms–2 s, dashed base-delay line from the profile's netem args (manual mode); toggle L, off in automated runs (`?graph=1`)* | A rolling line chart of per-op latency over the last 10 s, with a dashed line at the base delay. | Makes V2's latency spikes and catch-up bursts visible as they happen. It's the live version of the "latency over send time" report plot. | S |
| N3 | **Inferred missing segments** ✅ *done 2026-12-03: dashed grey line between the received neighbors within a stroke (exact for one missing op, straight for several); toggle G / `?gaps=0` / config `gaps:`; also in the screenshots* | Missing segments drawn as thin gray dashed lines while they're missing. They disappear once repaired. | Consecutive segments of a stroke share endpoints (`x1,y1` of op k = `x0,y0` of op k+1), so a single missing segment can be reconstructed exactly from its neighbors. This makes *missing* visible, not just absent, without any extra network traffic. | S |
| N4 | **Late-arrival flash** | Segments that arrive later than a threshold (e.g. base delay + 150 ms) briefly flash or fade in. | V2's catch-up bursts look like a wave of flashes, and V3's repairs look like individual flashes. Shows *when* things arrive, not just how late. | S |
| N5 | **Fading heatmap** | Heatmap colors fade back to the true color after ~5 s. | Combines both modes: the board stays readable, and only recent network behavior is highlighted. Good for long live sessions. | S |
| N6 | **Network panel** | Live numbers for the connection: RTT (getStats), send rate and receive rate (kbit/s), wire overhead ratio, `bufferedAmount` gauge, and V3 loss estimate / retransmit count. | The `bufferedAmount` gauge shows SCTP's congestion backlog growing under loss, an effect that is hard to explain otherwise. The overhead ratio shows the cost of V3's redundancy live. | M |
| N8 | **Live variant switch** ✅ *done 2026-12-03: click the variant badge; the request goes through the signaling server to both peers, the offerer opens a new channel on the running connection, both boards clear once it is open, the URL keeps the variant* | A dropdown that changes the variant without reloading: the DataChannel is closed and recreated with the new options. | More convenient than reloading the page with a different `?variant=`, and the way to compare variants live during the demo. | M |
| N9 | **Replay mode** | Load a recorded run (`events_*.json`) into the page and replay it in real time, showing how the receiver experienced it. Includes the heatmap and the packet strip. | Presentations can show real measurement runs without the VM or live network risk. | M–L |
| N10 | **Freeze / scrub** | Pause the live view and inspect a segment: hover shows `seq`, latency and whether it was repaired. | Helpful for debugging V3, and for answering questions in the talk. | M |
| N11 | **Color picker** | A small color control in the control bar; each peer picks its own stroke color. The default could be derived from the offer/answer role (e.g. offerer blue, answerer red). | Today each tab picks a random color from a palette of five, so both peers end up with the same color 1 in 5 times. Distinct colors show at a glance who drew what in the demo. Not relevant for the measurements. | S |

**Suggested picks if time is limited:**

- N1 (packet strip) and N3 (inferred missing segments) are cheap and explain the core behavior best.
- N8 (live variant switch) makes comparing variants in the demo quick.
- N2 (latency graph) is close to free once N1 exists, because it uses the same data.

## 9. Stage-1 results (`runs/full-1`, 2026-12-14)

30 s × 5 repetitions, 110 runs on commit `6d07136` (clean), all sanity checks pass. Mean ± 95 % CI:

| Profile | `R_150` V1 | `R_150` V2 | `late_ms` V1 | `late_ms` V2 | p99 V2 |
|---|---|---|---|---|---|
| `loss2` | 0.976 ± 0.003 | 0.997 ± 0.004 | 12.9 | 12.4 | 148 ms |
| `loss10` | 0.899 ± 0.015 | 0.961 ± 0.021 | 51.6 | 48.7 | 360 ms |
| `loss20` | 0.774 ± 0.038 | 0.803 ± 0.029 | 111.7 | 101.3 | 499 ms |
| `burst` | 0.931 ± 0.017 | 0.927 ± 0.063 | 35.1 | 37.7 ± 28 | 911 ms |
| `bad` | 0.950 ± 0.007 | 0.743 ± 0.042 | 37.7 | 86.4 | 428 ms |
| `jitter` | 1.0 | 1.0 | 10.4 | 12.8 | p50: V1 51 ms, V2 60 ms |

`ideal`, `loss0` and `reorder` show no V1/V2 difference.

- **`bad` clearly favors V1** (CIs far apart), as in both quick campaigns.
- **No crossover in the loss sweep:** at `delay 30ms`, V2 beats V1 on `R_150` at every loss rate (CIs separate at 5–15 %, overlapping at 20 %); mean lateness is equal within the CIs. The short RTT (60 ms) lets most of V2's retransmissions arrive within 150 ms. What separates the profiles is the RTT relative to the deadline, not the loss rate: under `bad` (RTT ≈ 160 ms + jitter) the repairs come too late.
- **`burst` is a tie** on `R_150` and `late_ms`; V2 varies a lot (one run with a 2.9 s stall). The only profile whose winner changes between the 500 and 1000 ms caps.
- **V1 stalls inside SCTP too:** at `loss20`, 3 of 5 V1 runs have one stall of 1.35–2.65 s in which the sender's `bufferedAmount` grows to 6.5–15 KB (up to ~120 ops) and live ops arrive up to 2.1 s late (hence `R_150` < `C_final` and p99 530 ms); milder under `bad` (up to 6.4 KB) and in one `burst` run, never at ≤ 15 %. V2 has the same stalls (`burst` 2/5, quick-1 `loss20`). Cause: see below.
- **V1's overhead falls with loss** (2.63 at `loss2` → 2.35 at `loss20`): B acknowledges fewer packets when fewer arrive, while the payload counts every op sent.
- Figure notes: `latenz_zeitverlauf` shows rep 0, which has no SCTP stall; the wide `burst` CI of V2 comes from one run.

### SCTP send-buffer stalls (diagnostic, `runs/sctp-stall`)

`configs/sctp-stall.yaml`: V1 at `loss20`, 20 repetitions, with Chrome's SCTP packet log (dcsctp logs every SCTP packet in plain text, before encryption and after decryption; `analysis/sctp_trace.py` matches both sides and marks netem drops).

**Observed:**

- Stalls in 7 of 20 runs, always late (13.8–28.5 s into the run), up to 5.3 s and 21.7 KB buffered. Rare and random rather than tied to the netem seed: the repetitions with `full-1`'s seeds had none (the logging shifts the packet timing slightly).
- A never stops sending during a stall; it sends at a reduced rate (e.g. 49 packets in 2.35 s instead of ~140). The receive window B advertises (~4.7 MB) is never the limit. V1 never retransmits (no TSN sent twice); lost ops are skipped via `FORWARD-TSN` (350–570 per run).
- B's cumulative ack (`cum`) falls further behind what A has sent as the run goes on (rep8: from 3 to over 120 TSNs within 17 s). Everything above it is reported as gap blocks, never more than 20 per `SACK`.
- Runs whose `SACK`s reach 20 gap blocks: 5 of 6 stall, 0.2–2 s after first reaching it. Runs that never reach it: 1 of 14 (0.8 s, 18 blocks).

**Mechanism (dcsctp source, `main` branch):**

1. The receiver reports at most 20 gap blocks per `SACK`, the lowest ones (`kMaxGapAckBlocksReported = 20`, `rx/data_tracker.h`).
2. The sender marks chunks as missing only below the highest reported gap block (`NackBetweenAckBlocks`, `tx/outstanding_data.cc`). Above it, lost chunks are never abandoned and received ones never acknowledged; both stay counted as bytes in flight, which are checked against the congestion window (`GetChunksToSend`, `tx/retransmission_queue.cc`).
3. With `maxRetransmits: 0`, a chunk is abandoned on its third miss indication or on the retransmission timeout (T3), and every abandonment counts as a loss that halves the congestion window (`HandlePacketLoss`).
4. `FORWARD-TSN` only skips a contiguous run of abandoned chunks starting at `cum`, so under heavy loss in both directions (lost `FORWARD-TSN`s and `SACK`s) `cum` creeps forward slowly.

Together: under heavy loss `cum` lags; beyond 20 gaps nothing above the 20th gap is resolved; that data fills the congestion window, and A can send only as fast as `cum` advances. This explains why the stalls come late in a run (the lag has to build up) and only at high loss.

**Still open:** how a stall ends. Large `FORWARD-TSN` jumps (40–95 TSNs at once, as after a T3 that abandons everything) appear only in stalling runs, but 1–3 s after the stall ended. The congestion window itself is not visible in the packets.

**Fix:** none at page level. The limit and the marking logic are compiled into Chrome; `maxPacketLifeTime` would not help (time-based expiry also only applies to chunks already marked as missing) and would change V1's definition and break the V3 rule. Sending fewer, larger messages would only delay the limit. The effect is documented as a finding: it affects V1, V2 and V3 alike, and 30 s runs underestimate how often it occurs in long sessions at heavy loss. Whether V3 reacts to it is a V3 design question.
