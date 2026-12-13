#!/usr/bin/env python3
"""L3-1 验收：IPv4 头 + Internet checksum。

硬标准（全 PASS 才算过）：
  1. RFC 1071 官方测试向量
  2. 构造的头 20 字节布局逐字段正确
  3. 正确校验和 → verify() == True
  4. 改任意一位 → verify() == False
  5. RFC 1624 增量更新结果 == 全头重算结果
  6. 与 scapy 解析结果逐字段相等（scapy 不存在则 SKIP）
退出码 0 = 通过。
"""
from __future__ import annotations

import random
import struct
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ipv4 import (FLAG_DF, PROTO_TCP, IPv4Header, checksum,  # noqa: E402
                  ones_complement_sum, update_checksum, verify)

results: list[tuple[str, str, str]] = []


def rec(name: str, ok: bool | None, detail: str = "") -> None:
    if ok is None:
        results.append(("SKIP", name, detail))
    else:
        results.append(("PASS" if ok else "FAIL", name, detail))


# 1. RFC 1071 测试向量
vec = bytes.fromhex("0001f203f4f5f6f7")
rec("RFC1071 测试向量", checksum(vec) == 0x220D,
    f"got 0x{checksum(vec):04x}, want 0x220d")

# 2. 头布局
h = IPv4Header(total_length=0, identification=0x1C46, flags_frag=FLAG_DF,
               ttl=64, protocol=PROTO_TCP,
               src="192.168.1.10", dst="93.184.216.34")
raw = h.build(payload=b"\x00" * 20)
rec("头长度 = 20", len(raw) == 20, f"{len(raw)}")
rec("version/IHL = 0x45", raw[0] == 0x45, f"0x{raw[0]:02x}")
rec("total_length = 40", struct.unpack("!H", raw[2:4])[0] == 40,
    f"{struct.unpack('!H', raw[2:4])[0]} (20 头 + 20 负载)")
rec("flags 含 DF", struct.unpack("!H", raw[6:8])[0] & FLAG_DF != 0)
rec("TTL = 64", raw[8] == 64, f"{raw[8]}")
rec("protocol = TCP(6)", raw[9] == 6, f"{raw[9]}")
rec("源 IP 字节序", raw[12:16] == bytes([192, 168, 1, 10]), raw[12:16].hex())
rec("目的 IP 字节序", raw[16:20] == bytes([93, 184, 216, 34]), raw[16:20].hex())

# 3/4. 校验和有效性与敏感性
rec("正确校验和 → 验证通过", verify(raw),
    f"反码和=0x{ones_complement_sum(raw):04x}")
bad = 0
for bit in (0, 3, 8, 9, 15, 16, 19):
    b = bytearray(raw)
    b[bit] ^= 0x01
    if verify(bytes(b)):
        bad += 1
rec("改任意一位 → 验证失败", bad == 0, f"{bad} 个位置未检出")

# 5. RFC 1624 增量更新 == 全量重算
ok_inc = True
rng = random.Random(20260101)
for _ in range(200):
    hh = IPv4Header(total_length=0, identification=rng.randrange(1 << 16),
                    ttl=rng.randrange(1, 255), protocol=rng.choice([1, 6, 17]),
                    src="10.0.0.1", dst="10.0.0.2")
    r1 = bytearray(hh.build(payload=b"x" * 8))
    old_word = struct.unpack("!H", r1[8:10])[0]           # ttl + protocol
    new_ttl = rng.randrange(1, 255)
    new_ck = update_checksum(hh.checksum, old_word, (new_ttl << 8) | hh.protocol)
    r2 = bytearray(r1)
    r2[8] = new_ttl
    r2[10:12] = struct.pack("!H", 0)
    full = checksum(bytes(r2))
    r2[10:12] = struct.pack("!H", full)
    if new_ck != full or not verify(bytes(r2)):
        ok_inc = False
        break
rec("RFC1624 增量更新 == 全量重算 (200 轮)", ok_inc)

# 6. 与 scapy 对照（可选）
try:
    from scapy.layers.inet import IP  # type: ignore

    sp = IP(bytes(raw))
    same = (sp.ttl == h.ttl and sp.proto == h.protocol and sp.src == h.src
            and sp.dst == h.dst and sp.len == h.total_length
            and sp.chksum == h.checksum)
    rec("与 scapy 逐字段相等", same,
        f"scapy chksum=0x{sp.chksum:04x} vs 0x{h.checksum:04x}")
except ImportError:
    rec("与 scapy 逐字段相等", None, "未安装 scapy（pip install scapy 可启用）")

# ---------------------------------------------------------------- report
print("L3-1 IPv4 头 + Internet checksum")
print("=" * 62)
for status, name, detail in results:
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "-"}[status]
    print(f" [{mark}] {status:<4} {name:<34} {detail}")
fails = sum(1 for s, _, _ in results if s == "FAIL")
print("-" * 62)
print(f" PASS {sum(1 for s,_,_ in results if s == 'PASS')}  "
      f"FAIL {fails}  SKIP {sum(1 for s,_,_ in results if s == 'SKIP')}")
sys.exit(0 if fails == 0 else 1)
