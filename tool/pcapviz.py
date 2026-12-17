#!/usr/bin/env python3
"""pcapviz.py — pcap → 时序图 / 流统计（OX-1 的实现）

这是"网络版的 CPU 仿真图"的最小可用版本：
把一堆包变成一眼能看懂的时间线。

  python3 tool/pcapviz.py timeline .run/wire.pcap          # ASCII 时序
  python3 tool/pcapviz.py mermaid  .run/wire.pcap > t.md   # Mermaid 时序图
  python3 tool/pcapviz.py flows    .run/wire.pcap          # 五元组流统计

关键实现点：
  - 必须做流重组：按 5 元组分组，再按序号排序
  - 重传识别：同一序号出现两次 → 重传
  - 乱序识别：收到序号 < 已收最大序号的包 → 乱序
  - 零窗口：win=0 的 ACK
  - QEMU 不写 FCS，所以 pcap 里的帧长已经不含 4 字节 CRC
"""

from __future__ import annotations

import argparse
import struct
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from wire import PcapReader  # noqa: E402


# ---------------------------------------------------------------- 解析

@dataclass
class Pkt:
    ts: float
    src: str
    dst: str
    proto: str
    sport: int = 0
    dport: int = 0
    seq: int = 0
    ack: int = 0
    flags: str = ""
    win: int = 0
    length: int = 0
    payload: int = 0

    @property
    def flow(self) -> str:
        return f"{self.src}:{self.sport}->{self.dst}:{self.dport}"


TCP_FLAGS = [(0x01, "F"), (0x02, "S"), (0x04, "R"), (0x08, "P"),
             (0x10, "A"), (0x20, "U"), (0x40, "E"), (0x80, "C")]


def flags_str(b: int) -> str:
    return "".join(n for m, n in TCP_FLAGS if b & m) or "-"


def parse_frames(path: Path, start: float | None = None):
    """逐帧解析出我们关心的时间线字段。只处理 IPv4/TCP/UDP/ARP/ICMP。"""
    pkts: list[Pkt] = []
    t0 = None
    for fr in PcapReader(path).frames():
        if len(fr) < 14:
            continue
        et = struct.unpack(">H", fr[12:14])[0]
        off = 14
        while et == 0x8100 and len(fr) >= off + 4:      # VLAN
            et = struct.unpack(">H", fr[off + 2:off + 4])[0]
            off += 4

        mac_s = ":".join(f"{b:02x}" for b in fr[6:12])
        mac_d = ":".join(f"{b:02x}" for b in fr[0:6])

        if et == 0x0806:                                 # ARP
            if len(fr) < off + 28:
                continue
            op = struct.unpack(">H", fr[off + 6:off + 8])[0]
            sip = ".".join(str(b) for b in fr[off + 14:off + 18])
            tip = ".".join(str(b) for b in fr[off + 24:off + 28])
            pkts.append(Pkt(0, sip, tip, "ARP", flags=f"op{op}", length=len(fr)))
            continue

        if et != 0x0800 or len(fr) < off + 20:
            continue

        iph = fr[off:]
        ihl = (iph[0] & 0x0F) * 4
        proto = iph[9]
        sip = ".".join(str(b) for b in iph[12:16])
        dip = ".".join(str(b) for b in iph[16:20])
        tot = struct.unpack(">H", iph[2:4])[0]

        p = Pkt(0, sip, dip, {6: "TCP", 17: "UDP", 1: "ICMP"}.get(proto, str(proto)),
                length=tot)
        l4 = iph[ihl:]
        if proto == 6 and len(l4) >= 20:
            p.sport, p.dport = struct.unpack(">HH", l4[0:4])
            p.seq, p.ack = struct.unpack(">II", l4[4:12])
            p.flags = flags_str(l4[13])
            p.win = struct.unpack(">H", l4[14:16])[0]
            p.payload = tot - ihl - (l4[12] >> 4) * 4
        elif proto == 17 and len(l4) >= 8:
            p.sport, p.dport = struct.unpack(">HH", l4[0:4])
            p.payload = tot - ihl - 8
        pkts.append(p)
    return pkts


def stamps(path: Path, pkts: list[Pkt]):
    """从 PcapReader 拿到每帧的时间戳，按顺序附到 pkts 上。"""
    raw = path.read_bytes()
    magic = struct.unpack("<I", raw[:4])[0]
    end = "<" if magic in (0xA1B2C3D4, 0xA1B23C4D) else ">"
    nano = magic == 0xA1B23C4D or struct.unpack(">I", raw[:4])[0] == 0xA1B23C4D
    off, ts, out = 24, [], 0
    while off + 16 <= len(raw):
        sec, frac, caplen, _ = struct.unpack(end + "IIII", raw[off:off + 16])
        ts.append(sec + frac / (1e9 if nano else 1e6))
        off += 16 + caplen
    for p, t in zip(pkts, ts):
        p.ts = t
    return pkts


# ---------------------------------------------------------------- 输出

def cmd_timeline(a):
    pkts = stamps(Path(a.path), parse_frames(Path(a.path)))
    if not pkts:
        print("没有可解析的包")
        return
    t0 = pkts[0].ts
    print(f"{'t(ms)':>9}  {'src':>21}  {'dst':>21}  {'proto':<5} {'flags':<6} {'len':>5}  note")
    print("-" * 100)
    # 重传 vs 乱序的判别（关键：seq 相同 = 重传，seq 更小但没见过 = 乱序）
    seen: set[tuple[str, int]] = set()
    max_end: dict[str, int] = {}
    for p in pkts:
        note = ""
        if p.proto == "TCP" and p.payload > 0:
            end = p.seq + p.payload
            key = (p.flow, p.seq)
            if key in seen:
                note = "RETRANSMIT"
            elif p.seq < max_end.get(p.flow, p.seq):
                note = "REORDER"
            seen.add(key)
            max_end[p.flow] = max(max_end.get(p.flow, end), end)
            if p.win == 0 and "A" in p.flags:
                note = (note + " ZERO-WIN").strip()
        elif p.proto == "ARP":
            note = "request" if p.flags == "op1" else "reply"
        print(f"{(p.ts - t0)*1000:9.2f}  {p.src:>21}  {p.dst:>21}  "
              f"{p.proto:<5} {p.flags:<6} {p.length:>5}  {note}")


def cmd_mermaid(a):
    pkts = stamps(Path(a.path), parse_frames(Path(a.path)))
    eps: list[str] = []
    for p in pkts:
        for e in (p.src, p.dst):
            if e not in eps:
                eps.append(e)
    print("```mermaid")
    print("sequenceDiagram")
    print("    autonumber")
    for e in eps:
        print(f"    participant {e.replace('.', '_')} as {e}")
    t0 = pkts[0].ts if pkts else 0
    for p in pkts[: a.limit]:
        src = p.src.replace(".", "_")
        dst = p.dst.replace(".", "_")
        label = p.proto if p.proto != "TCP" else f"{p.flags} seq={p.seq}"
        if p.payload:
            label += f" [{p.payload}B]"
        print(f"    {src}->>{dst}: {label}  ({(p.ts-t0)*1000:.1f}ms)")
    print("```")


def cmd_flows(a):
    pkts = parse_frames(Path(a.path))
    agg: dict[str, dict] = defaultdict(lambda: dict(n=0, bytes=0, syn=0, fin=0, rst=0))
    for p in pkts:
        k = p.flow if p.proto in ("TCP", "UDP") else f"{p.src}->{p.dst} {p.proto}"
        a_ = agg[k]
        a_["n"] += 1
        a_["bytes"] += p.length
        if "S" in p.flags:
            a_["syn"] += 1
        if "F" in p.flags:
            a_["fin"] += 1
        if "R" in p.flags:
            a_["rst"] += 1
    print(f"{'flow':<46} {'pkts':>6} {'bytes':>9} {'SYN':>4} {'FIN':>4} {'RST':>4}")
    print("-" * 84)
    for k, v in sorted(agg.items(), key=lambda kv: -kv[1]["bytes"]):
        print(f"{k:<46} {v['n']:>6} {v['bytes']:>9} {v['syn']:>4} {v['fin']:>4} {v['rst']:>4}")


def main():
    p = argparse.ArgumentParser(description="pcap 可视化")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn in (("timeline", cmd_timeline), ("mermaid", cmd_mermaid), ("flows", cmd_flows)):
        sp = sub.add_parser(name)
        sp.add_argument("path")
        sp.add_argument("--limit", type=int, default=200)
        sp.set_defaults(func=fn)
    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
