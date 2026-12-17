#!/usr/bin/env python3
"""wire.py — 线路仿真器（帧级损伤注入）

这是整个项目的核心工具：**它就是那根"可以被你任意糟蹋的网线"**。

原理：QEMU 的 socket 网络后端协议极简 —— 每条报文是
    4 字节大端长度 | 负载（一个完整的以太网帧，不含 FCS）
所以我们可以坐在两台 QEMU 中间，逐帧篡改、延迟、丢弃、重排。

        VM-A ──connect──►  wire.py:1234  ──forward──►  wire.py:1235 ──listen──► VM-B
                            │
                            ├── delay / jitter      时延与抖动
                            ├── loss / dup          丢包与重复
                            ├── flip                位翻转（考验 FCS/校验和）
                            ├── rate                令牌桶限速（拥塞实验的前提）
                            ├── reorder             乱序
                            └── pcap                录制 / 回放

控制口（运行时可改参数，L7 分区注入用）：
    printf 'cut\\n'    | nc 127.0.0.1 1299
    printf 'heal\\n'   | nc 127.0.0.1 1299
    printf 'loss 0.05\\n' | nc 127.0.0.1 1299
    printf 'stats\\n'  | nc 127.0.0.1 1299

用法：
    python3 tool/wire.py --a 1234 --b 1235 --delay 20 --loss 0.01 --pcap .run/wire.pcap

为什么不用 tc netem：
    tc 只在 Linux 上、需要 root、需要 netns/veth。这个工具在 macOS 上一样跑，
    而且能精确到"翻转第 37 个字节的第 3 位"。
"""

from __future__ import annotations

import argparse
import asyncio
import heapq
import random
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path


# ---------------------------------------------------------------- PCAP

class PcapWriter:
    """最小 pcap 写出器（经典格式，LINKTYPE_ETHERNET）。"""

    MAGIC = 0xA1B2C3D4
    LINKTYPE_ETHERNET = 1

    def __init__(self, path: Path, snaplen: int = 65535):
        self.f = open(path, "wb")
        self.snaplen = snaplen
        self.f.write(struct.pack("<IHHiIII", self.MAGIC, 2, 4, 0, 0, snaplen,
                                 self.LINKTYPE_ETHERNET))

    def write(self, frame: bytes, ts: float | None = None):
        ts = ts if ts is not None else time.time()
        sec = int(ts)
        usec = int((ts - sec) * 1_000_000)
        self.f.write(struct.pack("<IIII", sec, usec, len(frame), len(frame)))
        self.f.write(frame)

    def close(self):
        try:
            self.f.close()
        except Exception:
            pass


class PcapReader:
    """最小 pcap 读取器（用于回放）。自动识别大小端。"""

    def __init__(self, path: Path):
        raw = open(path, "rb").read()
        magic = struct.unpack("<I", raw[:4])[0]
        if magic == 0xA1B2C3D4:
            self.end = "<"
        elif magic == 0xD4C3B2A1:
            self.end = ">"
        elif magic == 0xA1B23C4D:          # 纳秒精度
            self.end = "<"
        else:
            raise ValueError(f"不是 pcap 文件: {magic:#x}")
        self.data = raw
        self.off = 24

    def frames(self):
        o = self.off
        n = len(self.data)
        while o + 16 <= n:
            sec, usec, caplen, _ = struct.unpack(self.end + "IIII", self.data[o:o + 16])
            o += 16
            yield self.data[o:o + caplen]
            o += caplen


# ---------------------------------------------------------------- 损伤模型

@dataclass
class Impair:
    delay_ms: float = 0.0
    jitter_ms: float = 0.0
    loss: float = 0.0            # 0..1
    dup: float = 0.0             # 0..1 重复概率
    flip: float = 0.0            # 0..1 每帧翻转一位的概率
    rate_kbps: float = 0.0       # 0 = 不限速
    reorder: float = 0.0         # 0..1 额外加一段随机时延，制造乱序
    cut: bool = False            # 断路
    seed: int = 0

    rng: random.Random = field(default_factory=random.Random, repr=False)

    def __post_init__(self):
        self.rng = random.Random(self.seed)

    def damage(self, frame: bytes) -> bytes | None:
        if self.flip and self.rng.random() < self.flip and len(frame) > 14:
            b = bytearray(frame)
            i = self.rng.randrange(14, len(b))
            b[i] ^= 1 << self.rng.randrange(8)
            return bytes(b)
        return frame

    def extra_delay(self) -> float:
        d = 0.0
        if self.jitter_ms:
            d += self.rng.uniform(0, self.jitter_ms) / 1000
        if self.reorder and self.rng.random() < self.reorder:
            d += self.rng.uniform(1, 5) / 1000
        return d


class TokenBucket:
    """字节限速。没有它，你的拥塞控制永远看不到拥塞。"""

    def __init__(self, kbps: float, burst: float = 0.0):
        self.kbps = kbps
        self.burst = burst or max(kbps * 0.05, 1500)
        self.tokens = self.burst
        self.last = time.monotonic()

    async def take(self, n: int):
        if self.kbps <= 0:
            return
        while True:
            now = time.monotonic()
            self.tokens = min(self.burst, self.tokens + (now - self.last) * self.kbps * 1000 / 8)
            self.last = now
            if self.tokens >= n:
                self.tokens -= n
                return
            await asyncio.sleep(max((n - self.tokens) / (self.kbps * 1000 / 8), 0.0005))


# ---------------------------------------------------------------- 端口

class Endpoint:
    """一根网线的一端（一个 QEMU 连接）。"""

    def __init__(self, name: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.name = name
        self.reader = reader
        self.writer = writer

    async def read_frame(self) -> bytes | None:
        try:
            hdr = await self.reader.readexactly(4)
        except (asyncio.IncompleteReadError, ConnectionError):
            return None
        (n,) = struct.unpack(">I", hdr)
        try:
            return await self.reader.readexactly(n)
        except (asyncio.IncompleteReadError, ConnectionError):
            return None

    def write_frame(self, frame: bytes):
        if self.writer.is_closing():
            return
        self.writer.write(struct.pack(">I", len(frame)) + frame)


# ---------------------------------------------------------------- 主逻辑

class Wire:
    def __init__(self, impair: Impair, pcap: Path | None, verbose: bool = False):
        self.imp = impair
        self.verbose = verbose
        self.pcap = PcapWriter(pcap) if pcap else None
        self.bucket = TokenBucket(impair.rate_kbps)
        self.queue: list[tuple[float, int, Endpoint, bytes]] = []
        self.seq = 0
        self.endpoints: dict[str, Endpoint] = {}
        self.stats = dict(from_a=0, from_b=0, dropped=0, dup=0, flipped=0, bytes=0)
        self._drain_task: asyncio.Task | None = None

    # -- 调度 --------------------------------------------------------

    def schedule(self, at: float, ep: Endpoint, frame: bytes):
        self.seq += 1
        heapq.heappush(self.queue, (at, self.seq, ep, frame))

    async def _drain(self):
        while True:
            if not self.queue:
                await asyncio.sleep(0.001)
                continue
            at, _, ep, frame = self.queue[0]
            now = time.monotonic()
            if at > now:
                await asyncio.sleep(min(at - now, 0.02))
                continue
            heapq.heappop(self.queue)
            ep.write_frame(frame)
            await asyncio.sleep(0)          # 让出控制权

    # -- 转发 --------------------------------------------------------

    async def handle(self, side: str, ep: Endpoint):
        other = "b" if side == "a" else "a"
        while True:
            frame = await ep.read_frame()
            if frame is None:
                print(f"[wire] {side} 断开")
                self.endpoints.pop(side, None)
                return

            self.stats[f"from_{side}"] += 1
            self.stats["bytes"] += len(frame)
            if self.pcap:
                self.pcap.write(frame)

            if self.imp.cut:
                self.stats["dropped"] += 1
                continue
            if self.imp.loss and self.imp.rng.random() < self.imp.loss:
                self.stats["dropped"] += 1
                continue

            await self.bucket.take(len(frame))

            damaged = self.imp.damage(frame)
            if damaged is not None and damaged != frame:
                self.stats["flipped"] += 1
                frame = damaged

            dst = self.endpoints.get(other)
            if dst is None:
                continue

            base = self.imp.delay_ms / 1000 + self.imp.extra_delay()
            at = time.monotonic() + base
            self.schedule(at, dst, frame)

            if self.imp.dup and self.imp.rng.random() < self.imp.dup:
                self.stats["dup"] += 1
                self.schedule(at + self.imp.rng.uniform(0.001, 0.01), dst, frame)

            if self.verbose:
                print(f"[wire] {side}->{other} {len(frame)}B d={base*1000:.1f}ms")

    # -- 监听 --------------------------------------------------------

    async def listen(self, port: int, side: str):
        async def on_connect(reader, writer):
            peer = writer.get_extra_info("peername")
            print(f"[wire] {side} 接入 {peer}  (port {port})")
            ep = Endpoint(side, reader, writer)
            self.endpoints[side] = ep
            await self.handle(side, ep)

        server = await asyncio.start_server(on_connect, "127.0.0.1", port)
        print(f"[wire] {side} 监听 127.0.0.1:{port}")
        return server

    # -- 控制口 ------------------------------------------------------

    async def control(self, port: int):
        async def on_connect(reader, writer):
            while True:
                line = await reader.readline()
                if not line:
                    break
                cmd = line.decode().strip().split()
                if not cmd:
                    continue
                k, *rest = cmd
                if k == "cut":
                    self.imp.cut = True
                    writer.write(b"ok cut\n")
                elif k == "heal":
                    self.imp.cut = False
                    writer.write(b"ok heal\n")
                elif k == "stats":
                    writer.write((str(self.stats) + "\n").encode())
                elif k in ("loss", "delay", "jitter", "rate", "dup", "flip", "reorder"):
                    v = float(rest[0])
                    if k == "loss":
                        self.imp.loss = v
                    elif k == "delay":
                        self.imp.delay_ms = v
                    elif k == "jitter":
                        self.imp.jitter_ms = v
                    elif k == "rate":
                        self.imp.rate_kbps = v
                        self.bucket = TokenBucket(v)
                    elif k == "dup":
                        self.imp.dup = v
                    elif k == "flip":
                        self.imp.flip = v
                    elif k == "reorder":
                        self.imp.reorder = v
                    writer.write(f"ok {k}={v}\n".encode())
                else:
                    writer.write(b"err unknown\n")
                await writer.drain()
            writer.close()

        server = await asyncio.start_server(on_connect, "127.0.0.1", port)
        print(f"[wire] 控制口 127.0.0.1:{port}")
        return server


# ---------------------------------------------------------------- CLI

async def amain(a):
    imp = Impair(
        delay_ms=a.delay, jitter_ms=a.jitter, loss=a.loss, dup=a.dup,
        flip=a.flip, rate_kbps=a.rate, reorder=a.reorder, seed=a.seed,
    )
    w = Wire(imp, Path(a.pcap) if a.pcap else None, verbose=a.verbose)
    w._drain_task = asyncio.create_task(w._drain())

    servers = []
    if a.replay:
        # 回放模式：把 pcap 灌注给 a 端，用于"确定性复现"
        async def replay():
            await asyncio.sleep(1)
            for fr in PcapReader(Path(a.replay)).frames():
                dst = w.endpoints.get("a")
                if dst:
                    dst.write_frame(fr)
                await asyncio.sleep(a.replay_gap / 1000)
        asyncio.create_task(replay())
    else:
        servers.append(await w.listen(a.a, "a"))
        servers.append(await w.listen(a.b, "b"))

    if a.ctl:
        servers.append(await w.control(a.ctl))

    print(f"[wire] 损伤: delay={imp.delay_ms}ms jitter={imp.jitter_ms}ms "
          f"loss={imp.loss} dup={imp.dup} flip={imp.flip} "
          f"rate={imp.rate_kbps or '∞'}kbps reorder={imp.reorder}")

    try:
        await asyncio.Event().wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        print(f"[wire] 统计: {w.stats}")
        if w.pcap:
            w.pcap.close()


def main():
    p = argparse.ArgumentParser(description="线路仿真器：帧级损伤注入")
    p.add_argument("--a", type=int, default=1234, help="A 端监听端口")
    p.add_argument("--b", type=int, default=1235, help="B 端监听端口")
    p.add_argument("--delay", type=float, default=0, help="单向时延 ms")
    p.add_argument("--jitter", type=float, default=0, help="时延抖动 ms")
    p.add_argument("--loss", type=float, default=0, help="丢包率 0..1")
    p.add_argument("--dup", type=float, default=0, help="重复率 0..1")
    p.add_argument("--flip", type=float, default=0, help="位翻转率 0..1")
    p.add_argument("--rate", type=float, default=0, help="限速 kbps，0=不限")
    p.add_argument("--reorder", type=float, default=0, help="乱序率 0..1")
    p.add_argument("--pcap", help="录制到 pcap 文件")
    p.add_argument("--replay", help="回放 pcap 到 a 端")
    p.add_argument("--replay-gap", type=float, default=10, help="回放帧间隔 ms")
    p.add_argument("--ctl", type=int, help="控制端口")
    p.add_argument("--seed", type=int, default=0, help="随机种子（复现用）")
    p.add_argument("--verbose", action="store_true")
    a = p.parse_args()
    try:
        asyncio.run(amain(a))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
