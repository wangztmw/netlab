#!/usr/bin/env python3
"""doctor.py — 环境自检

不是"打印一堆版本号"，而是逐项判定**能不能跑这个项目**。
每一项给出 PASS / FAIL / WARN 和修复命令。
"""

from __future__ import annotations

import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".cache"

OK, FAIL, WARN = "\033[32mPASS\033[0m", "\033[31mFAIL\033[0m", "\033[33mWARN\033[0m"
results: list[tuple[str, str, str]] = []


def add(status: str, item: str, detail: str):
    results.append((status, item, detail))


def run(*cmd) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        return r.returncode, (r.stdout + r.stderr).strip()
    except Exception as e:
        return 1, str(e)


def main() -> int:
    arch = platform.machine()
    add(OK, "系统", f"{platform.system()} {platform.release()} / {arch}")

    # Python
    if sys.version_info >= (3, 10):
        add(OK, "Python", f"{sys.version.split()[0]}")
    else:
        add(FAIL, "Python", f"{sys.version.split()[0]} 太旧，需要 ≥ 3.10")

    # QEMU
    qarch = "aarch64" if arch in ("arm64", "aarch64") else "x86_64"
    qemu = shutil.which(f"qemu-system-{qarch}")
    if qemu:
        rc, out = run(qemu, "--version")
        ver = out.splitlines()[0] if out else "?"
        major = 0
        try:
            major = int(ver.split("version")[1].split(".")[0].strip())
        except Exception:
            pass
        if major >= 9:
            add(OK, "QEMU", f"{ver} ({qarch})")
        else:
            add(WARN, "QEMU", f"{ver} — 建议 ≥ 9，socket 后端行为更稳")
    else:
        add(FAIL, "QEMU", f"缺 qemu-system-{qarch}。修复：brew install qemu")

    # 加速器
    if qemu:
        rc, out = run(qemu, "-accel", "help")
        accel = "hvf" if platform.system() == "Darwin" else "kvm"
        if accel in out:
            add(OK, "加速器", accel)
        else:
            add(WARN, "加速器", f"没看到 {accel}，会退回 TCG（慢 5-20×）")

    # 镜像
    iso = [p for p in CACHE.glob("alpine-virt-*.iso") if qarch in p.name]
    if iso:
        mb = iso[-1].stat().st_size / 1e6
        if mb > 40:
            add(OK, "镜像", f"{iso[-1].name}  {mb:.0f}MB")
        else:
            add(WARN, "镜像", f"{iso[-1].name} 只有 {mb:.0f}MB，可能是半截下载 → make reset && make image")
    else:
        add(WARN, "镜像", f"未下载。修复：make image（约 60MB，需联网）")

    # 工具
    for tool, why in [("tcpdump", "L1/L2 抓包验证"), ("nc", "wire.py 控制口"),
                      ("curl", "L6 HTTP 验收"), ("dig", "L6 DNS 验收")]:
        p = shutil.which(tool)
        add(OK if p else WARN, tool, p or f"未安装（用于{why}，非必需）")

    # Mac 特有
    if platform.system() == "Darwin":
        add(WARN, "netns/tc", "macOS 无 network namespace / tc；"
                              "netns 实验请用 Linux 主机，或走 wire.py 的等效实现")
        rc, _ = run("sysctl", "-n", "kern.hv_support")
        add(OK if _.strip() == "1" else FAIL, "Hypervisor",
            "HVF 可用" if _.strip() == "1" else "HVF 不可用，检查是否被虚拟机嵌套")

    print()
    w = max(len(i) for _, i, _ in results) + 2
    for status, item, detail in results:
        print(f"  {status}  {item:<{w}} {detail}")
    print()

    fatal = [r for r in results if r[0] == FAIL]
    if fatal:
        print(f"{len(fatal)} 项阻塞。修完再跑 make up。")
        return 1
    print("环境就绪。下一步：make image && make up TOPO=p2p")
    return 0


if __name__ == "__main__":
    sys.exit(main())
