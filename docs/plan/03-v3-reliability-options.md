# 03 – V3: Options for Our Own Reliability Layer

All options **A–E stay candidates**. Implementing one is required; implementing several as a comparison is optional but welcome. Every implemented option is compared against the others and against V1 and V2.

**Hard rule:** V3 uses only `{ordered:false, maxRetransmits:0}` DataChannels. No reliable DataChannel may be used, not even as a side channel for repair. All reliability is our own code.

## Common framework

- **Sequence numbers:** the op's `seq` (assigned per drawing peer, see `01` §2) is the only sequence number. Acknowledgements, NACKs and repair requests all refer to op `seq`s.
- **Both directions:** V3 runs in both directions on the one connection. Each peer is the "sender" for its own ops and the "receiver" for the other peer's ops, as below.
  - Feedback for one direction (ACK, NACK, …) travels alongside data of the other direction; the packet `type` keeps them apart. The two directions share only the DataChannel and the RTT estimator.
  - An op leaves the sender's history buffer once the other peer has acked it.
  - Measurements use one direction (A→B).
- **Packet format** (JSON). A packet has no sequence number of its own:

  ```ts
  { type: 'DATA', ops: [op, ...] }                          // live op + redundant copies (option C)
  { type: 'ACK',  cumAck, sack: [[from, to], ...], echoTs }  // option A
  { type: 'NACK', missing: [[from, to], ...] }              // option B
  { type: 'HEARTBEAT', highestSeq }                         // option B
  { type: 'STROKE_END' | 'STROKE_STATUS' | 'REPAIR', ... }  // option D
  ```

- **Rendering:** the receiver **renders every op immediately when it arrives**, with no head-of-line blocking, and drops duplicates by `seq`. Since segments are idempotent and order-independent, ordering never matters for the final picture.
- **Mechanisms as config flags:** `reliable.ts` implements each mechanism once, and a variant is just a named set of flags. The page owns them, next to `CHANNEL_OPTIONS` in `web/src/transport.ts` (registered in `parseVariant`); `configs/experiment.yaml` lists only variant names, and `meta.json` records the options the page reports (see `01` §4):

  ```ts
  { ack: 'none' | 'sack' | 'nack', redundancyK: 0..3, strokeRepair: bool, liveFirst: bool, adaptiveK: bool }
  ```

- **Shared building blocks:**
  - Sender history buffer: `seq → op`, with `tFirstSent` and `retries`.
  - Receiver received-set: highest seq, plus a list of received ranges.
  - RTT estimator: srtt/rttvar (Jacobson/Karels), fed by echoed timestamps in the feedback messages.
  - Tick timer: `setInterval` at about 10 ms, drives retransmission checks and feedback sending.

## Option A: Selective-repeat ARQ with SACK (sender-driven)

**Mechanism:**

- The receiver sends `ACK` every 30–50 ms, and right away when it detects a gap:

  ```
  { cumAck, sack: [[from, to], ...], echoTs }
  ```

  The SACK is a list of received ranges above `cumAck`. A fixed-size bitmap (e.g. 64 ops ≈ 1 s at 60 ops/s) would be too small for long bursts. Ranges are simpler in JSON and have no window limit.
- The sender keeps unacked ops in its buffer and retransmits:
  - **Fast retransmit:** when 3 or more later seqs are acked and the op is still missing.
  - **Timeout:** after `RTO = srtt + 4·rttvar` (floor of 50 ms), with exponential backoff on repeated loss.
- Buffer entries are freed once they are acked.

| Pros | Cons |
|---|---|
| Textbook design, exact completeness, tail loss handled naturally (RTO) | Constant feedback traffic, even without loss |
| Easy to explain and to relate to TCP/SCTP | Repair always costs ≥ 1 RTT |

**Expected:** `C_final` ≈ 1. p50 ≈ V1. p99 improves on V2 because there is no head-of-line blocking. Moderate overhead.

## Option B: NACK-based, receiver-driven (as in RTP / RFC 4585)

**Mechanism:**

- The receiver detects gaps in `seq` and waits a short reorder tolerance (about 1× the jitter estimate, or a fixed 20 ms). It then sends `NACK` with the missing ranges, and repeats the NACK if the op is still missing after about 1 RTT.
- The sender retransmits from a **bounded** history buffer, limited by a time window.
- **Tail loss:** while idle, the sender sends `HEARTBEAT {highestSeq}` every 100 ms. This lets the receiver detect lost final ops.
- **Completeness guarantee:** only within the history window. Ops older than the window can no longer be repaired. Size the window larger than run duration + drain (e.g. 60 s) for the measurements, so completeness is effectively guaranteed. State the limitation in the report.

| Pros | Cons |
|---|---|
| Almost zero overhead at low loss, since feedback is only sent on loss | Tail loss needs heartbeats |
| Repair starts as soon as a gap is noticed | Without ACKs the sender never knows when it is safe to free buffer space, so the buffer must be bounded |
| Same approach as RTP video retransmission, which is good material for the report | NACKs themselves can be lost, so they need repetition |

**Expected:** similar to A in timeliness, lower overhead at low loss, slightly worse tail-loss handling.

## Option C: Proactive redundancy (piggyback last K ops)

**Mechanism:**

- Each `DATA` packet carries the new op **plus the last K ops**, the same idea as RFC 2198 / Opus RED. The receiver deduplicates.
- There is no feedback channel at all.

| Pros | Cons |
|---|---|
| Zero-RTT recovery: the biggest timeliness win under random loss | Bandwidth roughly × (K+1) |
| No feedback traffic, so it is simple | Fails when bursts are longer than K (see the `burst` profile) |
| | **No completeness guarantee on its own.** Use it standalone only as a reference, otherwise combine it with A, B or D. |

**Expected:** a big `R_50`/`R_150` gain at 2–10% random loss, weak under burst loss, `C_final` < 1.

## Option D: Application-aware stroke reconciliation (semantic repair)

**Mechanism:**

- Live segments are sent once, best-effort, and are **never retransmitted individually**. The reasoning: a segment that arrives late adds little to the *live* view.
- When a stroke ends, the sender sends `STROKE_END {strokeId, firstSeq, lastSeq}`. It retries this every RTO until the receiver answers.
- The receiver answers `STROKE_STATUS {strokeId, missing: [[from, to], ...] | complete}`.
- The sender then resends the missing segments as `REPAIR` (D1).
- *Only if time:* D2, which resends the whole stroke as one compact simplified polyline (Ramer-Douglas-Peucker) instead.

| Pros | Cons |
|---|---|
| Truly *anwendungsbezogen*, which is the assignment's own wording | Repair latency ≥ stroke length, so long strokes stay incomplete for longer |
| Lowest overhead: feedback only once per stroke | `STROKE_END`/`STROKE_STATUS` need their own small retry logic |
| Clean story: the live path optimizes Aktualität, the repair path optimizes Vollständigkeit | |

**Expected:** the lowest overhead and live behavior equal to V1, but slower completeness than A or B. The most interesting option for discussion in the presentation.

## Option E: Deadline-aware hybrid (A or B + C, live-first)

**Mechanism:**

- Redundancy K = 1–2 covers most random losses immediately.
- SACK (A) or NACK (B) repairs whatever redundancy missed.
- **Live-first (`liveFirst`):** `dc.send()` sends immediately, so there is no queue to prioritize in. "Live first" therefore means that retransmissions are **throttled** and live ops never are:
  - Retransmissions pass through a token bucket limited to ≤ 20% of the current live send rate.
  - Retransmissions are only sent while `dc.bufferedAmount` is below a small threshold (e.g. 16 KB), so they never queue up in front of live ops inside SCTP.
  - Retransmissions that are not allowed yet wait in our own repair queue (oldest first).
- *Only if time:* `adaptiveK`, which adjusts K from the loss rate measured through feedback. For example, K = 0 below 1% loss, K = 1 below 5%, otherwise K = 2.

| Pros | Cons |
|---|---|
| Combines the strengths of A/B and C: best expected "mean behavior" | The most code: it builds on A/B and C |
| Repair never hurts the live view | More parameters to tune and justify |

**Expected:** the best `R_150` and mean lateness under `loss10`/`bad`, and `C_final` ≈ 1, at the cost of more overhead than D.

## Comparison overview

| | A SACK-ARQ | B NACK | C Redundancy | D Semantic | E Hybrid |
|---|---|---|---|---|---|
| Live timeliness under loss | + | + | ++ | + (≈V1) | ++ |
| Final completeness | ++ | ++ (within window) | – | ++ (slower) | ++ |
| Overhead | medium (constant ACKs) | low | high (×K+1) | lowest | medium–high |
| Burst loss | ok | ok | weak | ok | ok |
| Complexity | medium | medium | low | medium | high (but reuses A/B + C) |
| Report value | baseline, TCP analogy | RTP analogy | FEC analogy | application-specific design | "best mean behavior" |

## Implementation order

Each step builds on the previous one, and each intermediate state is a measurable variant for the ablation in the report (same workload, same profiles, one mechanism added at a time):

1. **Shared framework:** packet format, history buffer, received-set, tick timer. With every mechanism off it behaves like V1.
2. **C (redundancy K):** the first part of E.
3. **Feedback (A, SACK):** repairs what redundancy misses, incl. tail loss; RTT estimator.
4. **E = C + A.** Before the full campaign, a short targeted campaign decides whether live-first is added (see §V3 nice-to-haves).
5. *If time:* **D (semantic)**, a separate repair path that reuses the framework.

## Decision (2026-12-14)

**First approach: E (hybrid). Second, if time allows: D (semantic).** A, B and C are not implemented on their own; they only appear as E's building blocks.

### Criteria

1. **Completeness has to be timely.** Completeness matters, but waiting a second or more for it is unacceptable for a real-time application.
2. **Moderate profiles weigh more than `bad`.** Moderate loss (`loss2`, `loss10`, `burst`) is what usually happens; a line as bad as `bad` is unusable whatever the protocol does.
3. **Overhead is secondary.** It is worth keeping low, but the ops are so small that it hardly matters here.
4. **Build towards the best approach first.** The second approach may build on the first, but implementing B or C first and then running out of time for E would be worse than starting with E.
5. **Report story:** D and E tell the best story (E: best mean behavior; D: application-specific design).

### Evaluation of the options

| Option | Verdict | Reasoning |
|---|---|---|
| A SACK-ARQ | not first | Besides being V2 without head-of-line blocking, it only offers that it mirrors TCP/SCTP. There are likely better options both for performance and for how interesting the approach is. |
| B NACK | backburner | Interesting, but doesn't stand out, and it brings its own problems (lost NACKs, tail loss). |
| C Redundancy | only as a part of E | Appealing because it is simple, but it does not guarantee completeness, which goes against what V3 is meant to do. |
| D Semantic | second approach | The most application-specific and the most interesting approach, and very good for the write-up. But repairs arrive only after the stroke ends (1–2 s), so timeliness stays at V1's level (criterion 1). |
| **E Hybrid** | **first approach** | Good expected results, and it builds on A/B and C, so the report can present it step by step (ablation). It also shows why A/B alone and C alone fall short. |

### Still open

- **K for the redundancy part**, given the `burst` profile (mean burst about 3 packets). Decide later.

### E's feedback part: A (SACK)

Inside E, redundancy already recovers most losses, so the feedback only repairs what it misses (bursts longer than K, the last ops of a stroke). No measurable difference between A and B is expected there. A is chosen because it is much simpler: each ACK carries the full state, so a lost ACK is replaced by the next one; the sender's RTO covers tail loss without heartbeats; acks free the history buffer exactly; and every ACK gives an RTT sample. B would need NACK retries, heartbeats and a time-limited history on top.

### V3 nice-to-haves

- **Live-first** (repair queue behind a `bufferedAmount` gate and a token bucket, so repairs never queue in front of live ops in SCTP's send buffer). In quick-2 the sender's `bufferedAmount` never exceeded one op (123 B), once ~7 ops (V1, `bad`), so SCTP practically never queues at this load. **Decided by a targeted test once E is finished, before any full campaign:** run only the profiles where queuing is most likely (`bad`, `burst`, `loss20`; few repetitions) and check E's `bufferedAmount` and whether live ops are delayed. Implement live-first only if they show queuing in front of live ops. Also revisit if a `rate` limit is added to the profiles.
- **`adaptiveK`**: adjust K from the measured loss rate. Needs the receiver to report the packet loss rate, since redundancy hides losses from op-level ACKs.

**Division of work (assignment rule: architecture and fine-tuning are our own work):** the design is ours. Claude explains background, reviews our design and writes only the parts we specify.
