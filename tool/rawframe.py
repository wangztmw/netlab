#!/usr/bin/env python3
"""rawframe.py — 裸以太网帧收发（L1 / L2 的核心工具）

不需要 libpcap、不需要 scapy。用 AF_PACKET 直接跟网卡打交道。
必须在 Linux guest 里跑（macOS 没有 AF_PACKET）。

用法：
  # 抓所有帧，打印头部
  python3 rawframe.py sniff eth0

  # 发一个 ARP 请求（A 问：谁是 10.0.0.2？）
  python3 rawframe.py arp eth0 10.0.0.1 10.0.0.2

  # 发任意十六进制帧
  python3 rawframe.py send eth0 ffffffffffff0200000000010806...

为什么这一步重要：
  这是你第一次**完全绕过内核的网络栈**。发出去的帧内核不知道，
  但对面内核会正常回应 —— 边界一下就清楚了：帧层是你的代码，
  帧以上是内核的代码。
"""

from __future__ import annotations

import argparse
import socket
import struct
import sys
import time

ETH_P_ALL = 3
BROADCAST = b"\xff" * 6


def mac(iface: str) -> bytes:
    with open(f"/sys/class/net/{iface}/address") as f:
        return bytes(int(x, 16) for x in f.read().strip().split(":"))


def ip4(s: str) -> bytes:
    return socket.inet_aton(s)


def frame(dst: bytes, src: bytes, ethertype: int, payload: bytes,
          pad: bool = True) -> bytes:
    """组装以太网帧。

    最小帧长 60 字节（不含 FCS）。小于 60 会被网卡补齐或被丢弃（取决于驱动），
    所以这里主动补齐 —— 否则对端可能收不到，而且你会误以为是代码 bug。
    """
    f = dst + src + struct.pack(">H", ethertype) + payload
    if pad and len(f) < 60:
        f += b"\x00" * (60 - len(f))
    return f


def arp_request(src_mac: bytes, src_ip: str, dst_ip: str) -> bytes:
    """ARP 请求（28 字节）。

    op=1 请求，op=2 应答。sender/target 字段总是 6+4 字节，
    即使是以太网（唯一的常见情况）也不能变 —— 这是把它设计成通用格式的代价。
    """
    body = struct.pack(">HHBBH", 1, 0x0800, 6, 4, 1)   # htype ptype hlen plen op
    body += src_mac + ip4(src_ip)
    body += b"\x00" * 6 + ip4(dst_ip)
    return frame(BROADCAST, src_mac, 0x0806, body)


def open_sock(iface: str) -> socket.socket:
    try:
        s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
    except AttributeError:
        sys.exit("AF_PACKET 不存在 —— 这是 Linux 专属。macOS 上请在 QEMU guest 里跑。")
    except PermissionError:
        sys.exit("需要 root（或用 CAP_NET_RAW）")
    s.bind((iface, 0))
    return s


def cmd_sniff(a):
    s = open_sock(a.iface)
    print(f"[raw] 抓 {a.iface}，Ctrl-C 停")
    n = 0
    try:
        while n < a.count:
            data, addr = s.recvfrom(65535)
            if len(data) < 14:
                continue
            dst, src, et = data[:6], data[6:12], struct.unpack(">H", data[12:14])[0]
            kind = {0x0800: "IPv4", 0x0806: "ARP", 0x8100: "VLAN",
                    0x86DD: "IPv6"}.get(et, f"0x{et:04x}")
            print(f"{':'.join(f'{b:02x}' for b in src)} -> "
                  f"{':'.join(f'{b:02x}' for b in dst)}  {kind:<6} {len(data)}B")
            n += 1
    except KeyboardInterrupt:
        pass


def cmd_arp(a):
    s = open_sock(a.iface)
    my = a.mac and bytes(int(x, 16) for x in a.mac.split(":")) or mac(a.iface)
    f = arp_request(my, a.src, a.dst)
    s.send(f)
    print(f"[raw] 发出 {len(f)}B ARP 请求：{a.src} 问 {a.dst}")
    print(f"[raw] 十六进制：{f.hex()}")
    print("[raw] 等应答（3s）…")
    s.settimeout(3)
    try:
        while True:
            data, _ = s.recvfrom(65535)
            if len(data) >= 42 and data[12:14] == b"\x08\x06":
                op = struct.unpack(">H", data[20:22])[0]
                if op == 2:
                    who = socket.inet_ntoa(data[28:32])
                    hw = ":".join(f"{b:02x}" for b in data[22:28])
                    print(f"[raw] 收到 ARP 应答：{who} is at {hw}")
                    return
    except socket.timeout:
        print("[raw] 没有应答 —— 对端 IP 不在该网段？ARP 被过滤？")


def cmd_send(a):
    s = open_sock(a.iface)
    data = bytes.fromhex(a.hex)
    s.send(data)
    print(f"[raw] 发出 {len(data)}B")


def main():
    p = argparse.ArgumentParser(description="裸以太网帧收发")
    sub = p.add_subparsers(dest="cmd", required=True)

    sn = sub.add_parser("sniff"); sn.add_argument("iface")
    sn.add_argument("--count", type=int, default=10**9); sn.set_defaults(func=cmd_sniff)

    ar = sub.add_parser("arp"); ar.add_argument("iface")
    ar.add_argument("src"); ar.add_argument("dst")
    ar.add_argument("--mac", help="覆盖源 MAC（冒号分隔）")
    ar.set_defaults(func=cmd_arp)

    se = sub.add_parser("send"); se.add_argument("iface")
    se.add_argument("hex"); se.set_defaults(func=cmd_send)

    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
