#!/usr/bin/env python3
"""fetch_image.py — 下载 Alpine virt 镜像

为什么是 Alpine virt：
  - ~60MB，启动 5 秒内，纯内存运行，不留状态（每次 make up 都是干净的）
  - 内核 config 里 E1000 / VETH / TUN / NETEM / BRIDGE 都是 M（模块），
    modloop 里有，自动加载
  - 默认 root 无密码，串口 auto-login，不需要 SSH 就能操作

只有 standard 版本带 libc 和完整 busybox；virt 够用且最小。
"""

from __future__ import annotations

import os
import platform
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".cache"
VER = os.environ.get("ALPINE_VER", "latest-stable")
BASE = f"https://dl-cdn.alpinelinux.org/alpine/{VER}/releases"


def arch() -> str:
    return "aarch64" if platform.machine() in ("arm64", "aarch64") else "x86_64"


def latest_iso() -> str:
    idx = f"{BASE}/{arch()}/"
    with urllib.request.urlopen(idx, timeout=30) as r:
        html = r.read().decode("utf-8", "replace")
    names = sorted({n for n in html.split('"')
                    if n.startswith("alpine-virt-") and n.endswith(f"-{arch()}.iso")})
    if not names:
        raise RuntimeError(f"在 {idx} 没找到 virt ISO")
    # 取版本号最大者
    return names[-1]


def main() -> int:
    CACHE.mkdir(exist_ok=True)
    name = latest_iso()
    dest = CACHE / name
    if dest.exists() and dest.stat().st_size > 40_000_000:
        print(f"已有 {dest}  ({dest.stat().st_size/1e6:.0f}MB)")
        return 0

    url = f"{BASE}/{arch()}/{name}"
    print(f"下载 {url}")
    tmp = dest.with_suffix(".part")
    with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while chunk := r.read(1 << 16):
            f.write(chunk)
            done += len(chunk)
            if total:
                pct = done * 100 // total
                print(f"\r  {done/1e6:6.1f}/{total/1e6:.1f} MB  {pct:3d}%", end="")
    print()
    tmp.rename(dest)
    print(f"完成：{dest}  ({dest.stat().st_size/1e6:.0f}MB)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"\n下载失败：{e}\n"
              f"手动方式：\n"
              f"  curl -L -o .cache/{'alpine-virt-3.21.0-' + arch() + '.iso'} \\\n"
              f"    https://dl-cdn.alpinelinux.org/alpine/v3.21/releases/{arch()}/alpine-virt-3.21.0-{arch()}.iso",
              file=sys.stderr)
        sys.exit(1)
