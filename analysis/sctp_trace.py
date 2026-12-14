"""SCTP packet timeline around a run's send-buffer stalls (02 §9, configs/sctp-stall.yaml).

    uv run analysis/sctp_trace.py runs/sctp-stall/v1/loss20/rep2

Needs a run recorded with `chrome_vmodule: "*/webrtc/*=1"`: then Chrome's
SCTP stack (dcsctp) logs every SCTP packet in plain text, before encryption
("O", sent) and after decryption ("I", received), into chrome_a.log and
chrome_b.log. A packet A sent that never shows up at B was dropped by netem
(and vice versa for B's acknowledgements).

A stall is a stretch where A's bufferedAmount stays above one op (the 50 ms
samples in events_a.json). For each stall the script prints every SCTP packet
from shortly before it until shortly after, and a summary.
"""

import argparse
import itertools
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

ONE_OP_BYTES = 130    # bufferedAmount above this = more than one op waiting
MERGE_MS = 60         # samples closer than this belong to the same stall
MIN_STALL_MS = 200    # shorter ones are ordinary send jitter
BEFORE_MS, AFTER_MS = 300, 200  # timeline window around a stall

PREFIX = re.compile(r"^\[\d+:\d+:(\d{4})/(\d{6}\.\d{6}):[^\]]*text_pcap_packet_observer")
CHUNK_NAMES = {0: "DATA", 3: "SACK", 4: "HEARTBEAT", 5: "HEARTBEAT-ACK", 6: "ABORT",
               192: "FORWARD-TSN", 194: "I-FORWARD-TSN"}
SEQ = re.compile(rb'"seq":(\d+)')


@dataclass
class Packet:
    t: float        # epoch ms (Chrome's log time; A and B share the clock)
    out: bool       # True = sent by this peer, False = received
    raw: bytes

    def chunks(self) -> list[str]:
        """Short description of each chunk (SCTP common header = 12 bytes)."""
        result, i = [], 12
        while i + 4 <= len(self.raw):
            kind, length = self.raw[i], int.from_bytes(self.raw[i + 2:i + 4])
            body = self.raw[i + 4:i + length]
            if kind == 0:     # TSN, stream, SSN, PPID, then the op's JSON
                match = SEQ.search(body[12:])
                seq = f" seq={match.group(1).decode()}" if match else ""
                result.append(f"DATA tsn={int.from_bytes(body[:4])}{seq}")
            elif kind == 3:   # cumulative TSN ack, a_rwnd, gap blocks
                cum, n_gaps = int.from_bytes(body[:4]), int.from_bytes(body[8:10])
                gaps = [(cum + int.from_bytes(body[12 + 4 * g:14 + 4 * g]),
                         cum + int.from_bytes(body[14 + 4 * g:16 + 4 * g])) for g in range(n_gaps)]
                result.append(f"SACK cum={cum}" + (f" gaps={gaps}" if gaps else ""))
            elif kind == 192:  # new cumulative TSN: "skip everything up to here"
                result.append(f"FORWARD-TSN to={int.from_bytes(body[:4])}")
            else:
                result.append(CHUNK_NAMES.get(kind, f"chunk{kind}"))
            if length < 4:
                break
            i += (length + 3) // 4 * 4
        return result


def read_log(path: Path, year: int) -> list[Packet]:
    """The text-pcap lines of one Chrome log; each follows its log prefix."""
    packets, t = [], None
    for line in path.read_text(errors="replace").splitlines():
        if match := PREFIX.match(line):
            day, clock = match.groups()
            t = datetime.strptime(f"{year}{day}{clock}", "%Y%m%d%H%M%S.%f").timestamp() * 1000
        elif t is not None and line[:2] in ("O ", "I "):
            fields = line.split("#")[0].split()
            packets.append(Packet(t, fields[0] == "O", bytes.fromhex("".join(fields[3:]))))
            t = None
    return packets


def stalls(samples: list[dict]) -> list[tuple[float, float, int]]:
    """(start, end, max bytes) of each stretch with more than one op buffered."""
    found: list[list] = []
    for s in samples:
        if s["bufferedAmount"] <= ONE_OP_BYTES:
            continue
        if found and s["t"] - found[-1][1] <= MERGE_MS:
            found[-1][1] = s["t"]
            found[-1][2] = max(found[-1][2], s["bufferedAmount"])
        else:
            found.append([s["t"], s["t"], s["bufferedAmount"]])
    return [(a, b, m) for a, b, m in found if b - a >= MIN_STALL_MS]


def lost(sent: list[Packet], received: list[Packet]) -> set[int]:
    """Indices in `sent` that never arrived (matched by identical bytes)."""
    arrived = Counter(p.raw for p in received)
    missing = set()
    for i, p in enumerate(sent):
        if arrived[p.raw]:
            arrived[p.raw] -= 1
        else:
            missing.add(i)
    return missing


def main() -> None:
    parser = argparse.ArgumentParser(description="SCTP packet timeline around send-buffer stalls.")
    parser.add_argument("run", type=Path, help="run folder with chrome_a.log and chrome_b.log")
    folder = parser.parse_args().run
    meta = json.loads((folder / "meta.json").read_text())
    if not (folder / "chrome_a.log").exists():
        sys.exit(f"{folder}: no chrome_a.log (record with chrome_vmodule, see configs/sctp-stall.yaml)")
    year = datetime.fromisoformat(meta["started"]).year
    # Only until the drain ends: at teardown one browser closes first, and the
    # other's last packets (stream reset, ABORT) would look lost.
    drain_end = meta["timestamps"]["drain_end"]
    a, b = ([p for p in read_log(folder / f"chrome_{n}.log", year) if p.t <= drain_end]
            for n in "ab")
    a_out, a_in = [p for p in a if p.out], [p for p in a if not p.out]
    b_out, b_in = [p for p in b if p.out], [p for p in b if not p.out]
    lost_ab, lost_ba = lost(a_out, b_in), lost(b_out, a_in)
    print(f"{folder}: A sent {len(a_out)} packets ({len(lost_ab)} lost), "
          f"B sent {len(b_out)} ({len(lost_ba)} lost)")

    t0 = meta["timestamps"]["workload_start"]
    samples = json.loads((folder / "events_a.json").read_text())["samples"]
    found = stalls(samples)
    if not found:
        print("no stall (bufferedAmount never above one op for >= 200 ms)")
    for start, end, peak in found:
        print(f"\n=== stall at {(start - t0) / 1000:.2f} s after workload start: "
              f"{end - start:.0f} ms, up to {peak} bytes buffered")
        rows = [(p.t, "A->B", p, i in lost_ab) for i, p in enumerate(a_out)]
        rows += [(p.t, "B->A", p, i in lost_ba) for i, p in enumerate(b_out)]
        window = sorted((r for r in rows if start - BEFORE_MS <= r[0] <= end + AFTER_MS),
                        key=lambda r: r[0])
        for t, direction, p, gone in window:
            mark = "LOST " if gone else "     "
            print(f"{t - start:+8.1f} ms  {direction}  {mark}{' | '.join(p.chunks())}")
        inside = [p for p in a_out if start <= p.t <= end]
        gaps = [q.t - p.t for p, q in itertools.pairwise(inside)]
        print(f"--- A sent {len(inside)} packets during the stall"
              + (f", longest pause {max(gaps):.0f} ms" if gaps else ""))


if __name__ == "__main__":
    main()
