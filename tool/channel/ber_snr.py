#!/usr/bin/env python3
"""ber_snr.py — L0 信道模型：线路码 × 噪声 × 时钟抖动 → BER

这是"网络版的 CPU 仿真图"。你控制噪声，观察误码。
QEMU 帮不了你这一层：它的抽象边界是**以太网帧**，前导码/SFD/FCS/IFG
都不建模。所以这一层必须自己写。

模型：
    比特 → 线路编码 → 波形(采样点序列) → 加高斯噪声 + 时钟抖动
         → 采样判决 → 比特' → 统计误码

三种线路码：
    NRZ        电平 = 比特，无自同步，长串 0/1 会丢时钟
    MANCHESTER 每比特中点必跳变，自同步，带宽翻倍
    4B5B       5 比特码字保证游程 ≤ 4，用于 100BASE-TX

输出：CSV（SNR_dB, ber_nrz, ber_manchester, ber_4b5b）
     make l0  →  .run/l0-ber-snr.csv

理论对照：
    2-PSK/AWGN 的 BER = Q(sqrt(2*Eb/N0))
    本项目用"每比特采样 n 次 + 匹配滤波"，因此 Eb/N0 = SNR_dB（已归一化）
"""

from __future__ import annotations

import argparse
import math
import random
from pathlib import Path


# ---------------------------------------------------------------- 线路码

def encode_nrz(bits: list[int]) -> list[float]:
    """NRZ：+1 / -1，每比特一个符号。"""
    return [1.0 if b else -1.0 for b in bits]


def encode_manchester(bits: list[int]) -> list[float]:
    """曼彻斯特：每比特两个符号，中点必跳变。

    0 -> +1,-1    1 -> -1,+1
    关键性质：**无论发送什么，中点总有跳变** —— 接收端可以从跳变恢复时钟。
    代价：符号率翻倍，占用带宽翻倍。
    """
    out = []
    for b in bits:
        out += [1.0, -1.0] if b == 0 else [-1.0, 1.0]
    return out


# 4B5B 标准码表（IEEE 802.3，只列数据码字 0x0-0xF）
_4B5B = {
    0x0: 0b11110, 0x1: 0b01001, 0x2: 0b10100, 0x3: 0b10101,
    0x4: 0b01010, 0x5: 0b01011, 0x6: 0b01110, 0x7: 0b01111,
    0x8: 0b10010, 0x9: 0b10011, 0xA: 0b10110, 0xB: 0b10111,
    0xC: 0b11010, 0xD: 0b11011, 0xE: 0b11100, 0xF: 0b11101,
}
_4B5B_INV = {v: k for k, v in _4B5B.items()}


def encode_4b5b(bits: list[int]) -> list[float]:
    """4B5B：4 比特 → 5 比特码字，然后 NRZ 发。

    为什么值得：5 比特码字保证游程 ≤ 4，接收端最多 4 个符号没有跳变，
    时钟不会漂走。100BASE-TX 和 FDDI 都用它。
    """
    out: list[float] = []
    for i in range(0, len(bits) - 3, 4):
        nib = (bits[i] << 3) | (bits[i + 1] << 2) | (bits[i + 2] << 1) | bits[i + 3]
        code = _4B5B[nib]
        out += [1.0 if (code >> (4 - k)) & 1 else -1.0 for k in range(5)]
    return out


def decode_4b5b(syms: list[float]) -> list[int]:
    bits = []
    for i in range(0, len(syms) - 4, 5):
        code = 0
        for k in range(5):
            code = (code << 1) | (1 if syms[i + k] > 0 else 0)
        nib = _4B5B_INV.get(code)
        if nib is None:                 # 非法码字 → 全 0（真实 FDDI 会报错）
            nib = 0
        bits += [(nib >> 3) & 1, (nib >> 2) & 1, (nib >> 1) & 1, nib & 1]
    return bits


# ---------------------------------------------------------------- 信道

def add_noise(syms: list[float], snr_db: float, rng: random.Random) -> list[float]:
    """加性高斯白噪声。

    为什么用 SNR 而不是 Eb/N0：我们每个符号承载的能量是 1，所以
    符号 SNR = Eb/N0（对 NRZ）。曼彻斯特每比特 2 个符号，各占一半能量，
    所以同样的符号 SNR 下它的 Eb/N0 高 3dB —— 这就是"用带宽换抗噪"。
    """
    sigma = math.sqrt(1.0 / (2 * 10 ** (snr_db / 10)))
    return [s + rng.gauss(0, sigma) for s in syms]


def sample_with_jitter(syms: list[float], jitter_ui: float,
                       rng: random.Random, sps: int = 8) -> list[float]:
    """把符号序列上采样成波形，然后按一个漂移的采样相位取点。

    jitter_ui = 0.25 表示采样点最大偏移 25% 的比特周期。超过 0.4 基本就崩了。
    """
    wave: list[float] = []
    for s in syms:
        wave += [s] * sps
    phase = rng.uniform(-jitter_ui, jitter_ui) * sps
    out = []
    for i in range(len(syms)):
        idx = int(i * sps + sps / 2 + phase)
        idx = max(0, min(len(wave) - 1, idx))
        out.append(wave[idx])
    return out


def ber(n: int, snr_db: float, code: str, jitter: float, seed: int) -> float:
    rng = random.Random(seed)
    bits = [rng.getrandbits(1) for _ in range(n)]

    if code == "nrz":
        syms = encode_nrz(bits)
        rx = add_noise(syms, snr_db, rng)
        rx = sample_with_jitter(rx, jitter, rng)
        dec = [1 if s > 0 else 0 for s in rx]
        return sum(a != b for a, b in zip(bits, dec)) / len(bits)

    if code == "manchester":
        syms = encode_manchester(bits)
        rx = add_noise(syms, snr_db, rng)
        rx = sample_with_jitter(rx, jitter, rng)
        dec = []
        for i in range(0, len(rx) - 1, 2):
            # 差分判决：中点跳变方向决定比特（比单点判决抗噪）
            d = rx[i] - rx[i + 1]
            dec.append(0 if d > 0 else 1)
        k = min(len(bits), len(dec))
        return sum(bits[i] != dec[i] for i in range(k)) / k

    if code == "4b5b":
        syms = encode_4b5b(bits)
        rx = add_noise(syms, snr_db, rng)
        rx = sample_with_jitter(rx, jitter, rng)
        dec = decode_4b5b(rx)
        k = min(len(bits), len(dec))
        return sum(bits[i] != dec[i] for i in range(k)) / k

    raise ValueError(code)


# ---------------------------------------------------------------- 主程序

def main():
    p = argparse.ArgumentParser(description="L0 信道模型：BER–SNR 曲线")
    p.add_argument("--out", default=".run/l0-ber-snr.csv")
    p.add_argument("--bits", type=int, default=200_000, help="每点的比特数")
    p.add_argument("--jitter", type=float, default=0.15, help="时钟抖动（UI 比例）")
    p.add_argument("--seed", type=int, default=42)
    a = p.parse_args()

    snrs = list(range(0, 15))
    codes = ["nrz", "manchester", "4b5b"]

    print(f"{'SNR(dB)':>8} {'NRZ':>10} {'Manchester':>12} {'4B5B':>10}")
    print("-" * 44)
    rows = []
    for snr in snrs:
        vals = {c: ber(a.bits, snr, c, a.jitter, a.seed + snr) for c in codes}
        rows.append((snr, vals))
        print(f"{snr:>8} {vals['nrz']:>10.2e} {vals['manchester']:>12.2e} {vals['4b5b']:>10.2e}")

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w") as f:
        f.write("snr_db,ber_nrz,ber_manchester,ber_4b5b\n")
        for snr, v in rows:
            f.write(f"{snr},{v['nrz']:.6e},{v['manchester']:.6e},{v['4b5b']:.6e}\n")

    # 验收：曼彻斯特应在低 SNR 下明显优于 NRZ（用带宽换抗噪）
    low = rows[2][1]                     # SNR = 2 dB
    verdict = "PASS" if low["manchester"] < low["nrz"] * 0.5 else "FAIL"
    print(f"\n验收（SNR=2dB 时 Manchester < NRZ/2）：{verdict}")
    print(f"  NRZ={low['nrz']:.2e}  MAN={low['manchester']:.2e}")
    print(f"已写出 {out}")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
