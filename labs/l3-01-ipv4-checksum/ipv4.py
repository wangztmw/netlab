#!/usr/bin/env python3
"""IPv4 头构造/解析 + Internet checksum（RFC 1071）+ 增量更新（RFC 1624）。

这个文件存在的意义：让你亲手把 20 个字节摆到正确的位置上，
并且用自己的加法验证"内核算出来的和我是同一个数"。

零第三方依赖。用法：

    python3 ipv4.py demo                    # 打印一个头 + 校验和过程
    python3 ipv4.py checksum 0001f203f4f5f6f7   # RFC 1071 的经典向量 → 0x220d
"""
from __future__ import annotations

import argparse
import struct
import sys
from dataclasses import dataclass, field

# ---------------------------------------------------------------- checksum

def ones_complement_sum(data: bytes) -> int:
    """16 位反码和，含末尾进位回卷。奇数长度按右补零处理。"""
    if len(data) % 2:
        data = data + b"\x00"
    total = 0
    for i in range(0, len(data), 2):
        total += (data[i] << 8) | data[i + 1]
        # 每加一次就回卷，避免 Python 大整数把进位信息丢掉
        total = (total & 0xFFFF) + (total >> 16)
    return total & 0xFFFF


def checksum(data: bytes) -> int:
    """RFC 1071：反码和的二进制反码。"""
    return (~ones_complement_sum(data)) & 0xFFFF


def verify(data: bytes) -> bool:
    """校验和正确的报文，其整段（含校验和字段）反码和应为 0xFFFF。"""
    return ones_complement_sum(data) == 0xFFFF


def update_checksum(old_ck: int, old_word: int, new_word: int) -> int:
    """RFC 1624 的增量更新：只改一个 16 位字时不必重算全头。

    注意公式用 ~ 而不是直接相减——直接减会在结果为 0 时把 0x0000
    和 0xFFFF 搞混（这是 RFC 1624 修正的那个经典 bug）。
    """
    s = (~old_ck & 0xFFFF) + (~old_word & 0xFFFF) + new_word
    s = (s & 0xFFFF) + (s >> 16)
    s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF

# ---------------------------------------------------------------- header

PROTO_ICMP, PROTO_TCP, PROTO_UDP = 1, 6, 17

FLAG_DF, FLAG_MF = 0x4000, 0x2000


@dataclass
class IPv4Header:
    version: int = 4
    ihl: int = 5                 # 单位是 4 字节，所以 5 = 20 字节
    tos: int = 0
    total_length: int = 20       # 头 + 负载
    identification: int = 0
    flags_frag: int = 0          # 高 3 位 flags，低 13 位片偏移
    ttl: int = 64
    protocol: int = PROTO_ICMP
    checksum: int = 0
    src: str = "0.0.0.0"
    dst: str = "0.0.0.0"
    options: bytes = field(default=b"", repr=False)

    # -- 序列化 ----------------------------------------------------
    def build(self, payload: bytes = b"", auto_length: bool = True,
              auto_checksum: bool = True) -> bytes:
        if auto_length:
            self.total_length = self.ihl * 4 + len(payload)
        if self.options:
            self.ihl = (20 + len(self.options)) // 4
        raw = struct.pack(
            "!BBHHHBBH4s4s",
            (self.version << 4) | self.ihl,
            self.tos,
            self.total_length,
            self.identification,
            self.flags_frag,
            self.ttl,
            self.protocol,
            0,                      # 先填 0，最后再算
            _pack_ip(self.src),
            _pack_ip(self.dst),
        ) + self.options
        assert len(raw) == self.ihl * 4, f"头长 {len(raw)} != ihl*4 {self.ihl * 4}"
        if auto_checksum:
            self.checksum = checksum(raw)
            raw = raw[:10] + struct.pack("!H", self.checksum) + raw[12:]
        return raw

    # -- 反序列化 --------------------------------------------------
    @classmethod
    def parse(cls, raw: bytes) -> "IPv4Header":
        if len(raw) < 20:
            raise ValueError(f"太短：{len(raw)} 字节")
        vihl, tos, total, ident, ff, ttl, proto, ck, src, dst = \
            struct.unpack("!BBHHHBBH4s4s", raw[:20])
        version, ihl = vihl >> 4, vihl & 0x0F
        if version != 4:
            raise ValueError(f"不是 IPv4（version={version}）")
        if ihl < 5:
            raise ValueError(f"ihl={ihl} < 5")
        opt_len = ihl * 4 - 20
        return cls(version, ihl, tos, total, ident, ff, ttl, proto, ck,
                   _unpack_ip(src), _unpack_ip(dst), raw[20:20 + opt_len])


def _pack_ip(s: str) -> bytes:
    return bytes(int(x) for x in s.split("."))


def _unpack_ip(b: bytes) -> str:
    return ".".join(str(x) for x in b)

# ---------------------------------------------------------------- demo


def demo() -> None:
    h = IPv4Header(total_length=0, identification=0x1C46, flags_frag=FLAG_DF,
                   ttl=64, protocol=PROTO_TCP,
                   src="192.168.1.10", dst="93.184.216.34")
    raw = h.build(payload=b"\x00" * 20)
    print("IPv4 头（20 字节）")
    for off in range(0, 20, 4):
        word = raw[off:off + 4]
        print(f"  +{off:>2}  {' '.join(f'{b:02x}' for b in word)}")
    print()
    print(f"  total_length = {h.total_length}  (20 头 + 20 负载)")
    print(f"  checksum     = 0x{h.checksum:04x}")
    print(f"  整段反码和   = 0x{ones_complement_sum(raw):04x}  (应为 ffff)")
    print(f"  验证通过     = {verify(raw)}")
    print()
    print("改一个字节（TTL 64 → 63），校验和应失效：")
    bad = bytearray(raw)
    bad[8] = 63
    print(f"  整段反码和   = 0x{ones_complement_sum(bytes(bad)):04x}  (应为 ffff)")
    print(f"  验证通过     = {verify(bytes(bad))}  ← 必须为 False")
    print()
    print("用 RFC 1624 增量更新修正校验和（不重算全头）：")
    new_ck = update_checksum(h.checksum, 0x4000, 0x3F00)  # ttl+proto 那个字
    bad[10:12] = struct.pack("!H", new_ck)
    print(f"  新 checksum  = 0x{new_ck:04x}")
    print(f"  验证通过     = {verify(bytes(bad))}  ← 必须为 True")


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo")
    p = sub.add_parser("checksum")
    p.add_argument("hex")
    a = ap.parse_args()
    if a.cmd == "demo":
        demo()
        return 0
    data = bytes.fromhex(a.hex.replace(" ", ""))
    print(f"0x{checksum(data):04x}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
