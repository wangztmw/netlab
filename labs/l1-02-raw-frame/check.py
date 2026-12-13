#!/usr/bin/env python3
"""check.py — L1-2 验收

黑盒验收：不看你的代码，只验证三件可测量的事。

  1. 帧长 = 60 字节（不含 FCS）—— 太短会被驱动丢弃
  2. ARP 请求字段逐字段正确
  3. B 的内核回了 ARP reply（证明帧被真实网卡接受）

1 和 2 在本进程内验证（不需要 VM）；3 需要拓扑在跑。
"""

from __future__ import annotations

import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tool"))
from rawframe import arp_request  # noqa: E402

MAC_A = bytes.fromhex("020000000001")
fail: list[str] = []
ok: list[str] = []


def check(name: str, cond: bool, detail: str = ""):
    (ok if cond else fail).append(f"{name}  {detail}")
    print(f"  {'PASS' if cond else 'FAIL'}  {name}  {detail}")


print("== 1/2  帧格式（本地验证）==")
f = arp_request(MAC_A, "10.0.0.1", "10.0.0.2")

check("帧长 = 60", len(f) == 60, f"实际 {len(f)}")
check("目的 MAC = 广播", f[0:6] == b"\xff" * 6)
check("源 MAC", f[6:12] == MAC_A, ":".join(f"{b:02x}" for b in f[6:12]))
check("ethertype = 0x0806", f[12:14] == b"\x08\x06")

arp = f[14:]
check("htype=1 ptype=0x0800", struct.unpack(">HH", arp[0:4]) == (1, 0x0800))
check("hlen=6 plen=4", (arp[4], arp[5]) == (6, 4))
check("op = 1 (request)", struct.unpack(">H", arp[6:8])[0] == 1)
check("sender IP = 10.0.0.1", arp[14:18] == bytes([10, 0, 0, 1]))
check("target IP = 10.0.0.2", arp[24:28] == bytes([10, 0, 0, 2]))
check("target MAC = 全零", arp[18:24] == b"\x00" * 6)

print("\n== 3  B 的内核应答（需要拓扑在跑）==")
state = ROOT / ".run" / "topo.json"
if not state.exists():
    print("  SKIP  拓扑未运行。先 make up TOPO=p2p")
else:
    try:
        r = subprocess.run(
            [sys.executable, str(ROOT / "tool" / "vm.py"), "exec",
             "--name", "B", "--cmd",
             "ip neigh show 10.0.0.1 || true"],
            capture_output=True, text=True, timeout=45,
        )
        out = r.stdout.strip()
        if "10.0.0.1" in out:
            check("B 的 ARP 表里有 A", True, out.splitlines()[0].strip())
        else:
            check("B 的 ARP 表里有 A", False, f"没找到 — A 还没发帧？输出: {out[:120]}")
    except subprocess.TimeoutExpired:
        check("B 的 ARP 表里有 A", False, "连不上 B 的控制台")

print()
if fail:
    print(f"{len(fail)} 项失败 / {len(ok)} 项通过")
    sys.exit(1)
print(f"全部通过（{len(ok)} 项）")
sys.exit(0)
