#!/usr/bin/env python3
"""vm.py — QEMU VM 编排（socket 网络后端 + 串口控制台）

零第三方依赖。两个运行模式：

  前台（默认）：-nographic，串口接 stdio，适合手动观察。Ctrl-a x 退出。
  后台（--bg）：-daemonize + 串口挂到 unix socket，之后用 exec 子命令喂命令。

网络后端（与 docs/00-map.md 第 4 节对应）：
  listen:PORT            QEMU 监听，等对端 connect
  connect:HOST:PORT      QEMU 主动连（wire.py 或另一台 QEMU）
  mcast:GROUP:PORT       虚拟 Hub（所有 VM 共享广播域）
  none                   无网卡

用法：
  python3 tool/vm.py up   --name A --net connect:127.0.0.1:1234 --ip 10.0.0.1/24 --bg
  python3 tool/vm.py exec --name A --cmd "ip -br addr"
  python3 tool/vm.py script --name A --file labs/l1-02-raw-frame/up.sh
  python3 tool/vm.py down --name A

三个必须记住的事实（写在这里防止以后忘）：
  1. 用 e1000 而不是 virtio-net。virtio-net 的 GSO/TSO offload 会把 64KB 的
     "超级帧"直接交给对端，你永远看不到 1500 字节分段 —— L1/L4 的实验会被毁掉。
  2. QEMU 不检查以太网 FCS(CRC32)。你算错的校验和不会被发现，只能自己验。
  3. QEMU 不做流量整形。拥塞实验必须靠 wire.py 限速，或 guest 内 tc（仅 Linux）。
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".cache"
RUN = ROOT / ".run"


# ================================================================ 环境

def qemu_binary(arch: str = "aarch64") -> str:
    name = f"qemu-system-{arch}"
    path = shutil.which(name)
    if not path:
        sys.exit(f"[vm] 找不到 {name}。安装：brew install qemu")
    return path


def host_arch() -> str:
    return "aarch64" if platform.machine() in ("arm64", "aarch64") else "x86_64"


def accel() -> str:
    if platform.system() == "Darwin":
        return "hvf"
    if platform.system() == "Linux":
        return "kvm"
    return "tcg"


def machine() -> str:
    return "virt" if host_arch() == "aarch64" else "q35"


def find_iso() -> Path | None:
    pats = [f"alpine-virt-*-{host_arch()}.iso"]
    for pat in pats:
        found = sorted(CACHE.glob(pat))
        if found:
            return found[-1]
    return None


# ================================================================ 网络

@dataclass
class Net:
    kind: str                       # listen | connect | mcast | none
    host: str = "127.0.0.1"
    port: int = 0
    group: str = "230.0.0.1"

    @classmethod
    def parse(cls, spec: str | None) -> "Net":
        if not spec or spec == "none":
            return cls("none")
        kind, _, rest = spec.partition(":")
        if kind == "listen":
            return cls("listen", "127.0.0.1", int(rest or 1234))
        if kind == "connect":
            host, _, port = rest.rpartition(":")
            return cls("connect", host or "127.0.0.1", int(port))
        if kind == "mcast":
            group, _, port = rest.rpartition(":")
            return cls("mcast", group=group or "230.0.0.1", port=int(port))
        raise ValueError(f"无法解析网络后端: {spec}")

    def netdev(self) -> str:
        if self.kind == "listen":
            return f"socket,id=n0,listen={self.host}:{self.port}"
        if self.kind == "connect":
            return f"socket,id=n0,connect={self.host}:{self.port}"
        if self.kind == "mcast":
            return f"socket,id=n0,mcast={self.group}:{self.port}"
        raise ValueError(self.kind)


# ================================================================ 控制台传输

class Console:
    """串口控制台的统一接口：前台走管道，后台走 unix socket。"""

    PROMPTS = ("localhost:~#", "~ #", "# ")

    def __init__(self, vm: "VM"):
        self.vm = vm
        self.sock: socket.socket | None = None
        self.buf = ""

    def open(self, timeout: float = 30.0):
        if self.vm.mode == "fg":
            return self
        path = self.vm.console_path
        deadline = time.time() + timeout
        while time.time() < deadline:
            if path.exists():
                try:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.connect(str(path))
                    s.settimeout(0.2)
                    self.sock = s
                    return self
                except (ConnectionRefusedError, FileNotFoundError):
                    pass
            time.sleep(0.1)
        raise TimeoutError(f"[vm:{self.vm.name}] 连不上控制台 {path}")

    def write(self, data: bytes) -> int:
        if self.sock:
            self.sock.sendall(data)
            return len(data)
        assert self.vm.proc and self.vm.proc.stdin
        self.vm.proc.stdin.write(data)
        self.vm.proc.stdin.flush()
        return len(data)

    def read(self, timeout: float = 0.2) -> str:
        if self.sock:
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                return ""
            except OSError:
                return ""
            return data.decode("utf-8", "replace")
        assert self.vm.proc and self.vm.proc.stdout
        import select
        r, _, _ = select.select([self.vm.proc.stdout], [], [], timeout)
        if not r:
            return ""
        return os.read(self.vm.proc.stdout.fileno(), 65536).decode("utf-8", "replace")

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


# ================================================================ VM

@dataclass
class VM:
    name: str
    net: Net = field(default_factory=lambda: Net("none"))
    mac: str = ""
    mem: str = "512"
    cpus: int = 1
    iso: Path | None = None
    share: Path | None = None
    mode: str = "fg"                       # fg | bg
    extra: list[str] = field(default_factory=list)
    proc: subprocess.Popen | None = None
    console: Console | None = None

    @property
    def console_path(self) -> Path:
        return RUN / f"{self.name}.console"

    @property
    def log_path(self) -> Path:
        return RUN / f"{self.name}.log"

    # ------------------------------------------------------------ 命令行

    def qemu_args(self) -> list[str]:
        arch = host_arch()
        args = [
            qemu_binary(arch),
            "-M", machine(),
            "-accel", accel(),
            "-cpu", "host" if accel() in ("hvf", "kvm") else "max",
            "-m", self.mem,
            "-smp", str(self.cpus),
            "-no-reboot",
        ]

        iso = self.iso or find_iso()
        if iso is None:
            sys.exit("[vm] 找不到镜像。先跑：make image")
        args += ["-cdrom", str(iso), "-boot", "d"]

        if self.net.kind != "none":
            args += ["-netdev", self.net.netdev()]
            dev = "e1000,netdev=n0"
            if self.mac:
                dev += f",mac={self.mac}"
            args += ["-device", dev]
        else:
            args += ["-nic", "none"]

        if self.share:
            args += [
                "-virtfs",
                f"local,path={self.share},mount_tag=host,security_model=none",
            ]

        if self.mode == "bg":
            args += [
                "-display", "none",
                "-monitor", "none",
                "-serial", f"unix:{self.console_path},server=on,wait=off",
                "-name", f"{self.name}-netlab",
                "-pidfile", str(RUN / f"{self.name}.pid"),
                "-daemonize",
            ]
        else:
            args += ["-nographic"]

        args += self.extra
        return args

    # ------------------------------------------------------------ 生命周期

    def start(self, wait_boot: bool = True, timeout: float = 120.0) -> "VM":
        RUN.mkdir(exist_ok=True)
        self.console_path.unlink(missing_ok=True)
        args = self.qemu_args()
        (RUN / f"{self.name}.cmd").write_text(" ".join(args) + "\n")

        if self.mode == "bg":
            r = subprocess.run(args, capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError(f"[vm:{self.name}] 启动失败：{r.stderr}")
        else:
            self.proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
                start_new_session=True,
            )

        self.console = Console(self).open()
        if wait_boot:
            self.wait_boot(timeout)
        return self

    def _running(self) -> bool:
        if self.mode == "bg":
            pid = RUN / f"{self.name}.pid"
            return pid.exists()
        return self.proc is not None and self.proc.poll() is None

    def wait_boot(self, timeout: float = 120.0) -> str:
        return self.wait_for(list(Console.PROMPTS), timeout=timeout)

    def wait_for(self, patterns: list[str], timeout: float = 60.0) -> str:
        assert self.console
        buf = ""
        deadline = time.time() + timeout
        while time.time() < deadline:
            chunk = self.console.read(0.2)
            if chunk:
                buf += chunk
                if self.log_path.exists() or self.mode == "fg":
                    pass
                for p in patterns:
                    if p in buf:
                        return buf
        raise TimeoutError(
            f"[vm:{self.name}] 等待 {patterns[:1]} 超时（{timeout}s）。尾部输出：\n{buf[-1500:]}"
        )

    def stop(self, timeout: float = 6.0):
        assert self.console
        try:
            self.console.write(b"\npoweroff\n")
        except Exception:
            pass
        deadline = time.time() + timeout
        if self.mode == "bg":
            pid = RUN / f"{self.name}.pid"
            while time.time() < deadline and pid.exists():
                time.sleep(0.15)
            if pid.exists():
                self._kill_bg()
        else:
            if self.proc:
                while time.time() < deadline and self.proc.poll() is None:
                    time.sleep(0.15)
                if self.proc.poll() is None:
                    try:
                        os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        self.proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
        self.console.close()

    def _kill_bg(self):
        pid_file = RUN / f"{self.name}.pid"
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text().strip()), signal.SIGTERM)
            except (ProcessLookupError, ValueError):
                pass
        pid_file.unlink(missing_ok=True)

    # ------------------------------------------------------------ 执行

    def send(self, text: str):
        assert self.console
        self.console.write(text.encode())
        time.sleep(0.05)

    def run(self, cmd: str, timeout: float = 90.0) -> str:
        """执行一条命令，返回到下一个提示符为止的输出（已去掉回显）。"""
        self.send(cmd + "\n")
        out = self.wait_for(list(Console.PROMPTS), timeout=timeout)
        lines = out.splitlines()
        body = [l for l in lines if not l.rstrip().endswith("#")]
        if body and body[0].strip() == cmd.strip():
            body = body[1:]
        return "\n".join(body).strip()

    def script(self, lines: list[str], timeout: float = 180.0) -> list[str]:
        outs = []
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            outs.append(f"$ {line}\n{self.run(line, timeout=timeout)}")
        return outs

    # ------------------------------------------------------------ 便捷

    def setup_net(self, iface: str = "eth0", ip: str = "", mtu: int | None = None,
                  alias: str = "") -> str:
        cmds = [f"ip link set {iface} up"]
        if ip:
            cmds.append(f"ip addr add {ip} dev {iface}")
        if alias:
            cmds.append(f"ip link set {iface} alias {alias}")
        if mtu:
            cmds.append(f"ip link set {iface} mtu {mtu}")
        return "\n".join(self.script(cmds))

    def mount_host(self, at: str = "/mnt/host") -> str:
        cmds = [
            "modprobe 9pnet_virtio 2>/dev/null || true",
            f"mkdir -p {at}",
            f"mount -t 9p -o trans=virtio,version=9p2000.L host {at} 2>/dev/null || echo '9p 未挂载'",
            f"ls {at} 2>/dev/null | head -5",
        ]
        return "\n".join(self.script(cmds))

    def has_net(self) -> bool:
        return self.net.kind != "none"


# ================================================================ CLI

def _build(a) -> VM:
    return VM(
        name=a.name,
        net=Net.parse(getattr(a, "net", "none")),
        mac=getattr(a, "mac", "") or "",
        mem=getattr(a, "mem", "512"),
        iso=Path(a.iso) if getattr(a, "iso", None) else None,
        share=Path(a.share) if getattr(a, "share", None) else None,
        mode="bg" if getattr(a, "bg", False) else "fg",
        extra=getattr(a, "extra", None) or [],
    )


def cmd_up(a):
    vm = _build(a)
    vm.start(wait_boot=not a.no_wait)
    print(f"[vm:{vm.name}] 起来了 net={a.net} mode={vm.mode}")
    if a.ip:
        print(vm.setup_net(ip=a.ip, mtu=a.mtu))
    if a.share:
        print(vm.mount_host())
    if vm.mode == "fg" and not a.detach:
        print("[vm] 串口交互中，Ctrl-a x 退出")
        try:
            while vm.proc and vm.proc.poll() is None:
                data = os.read(sys.stdin.fileno(), 4096)
                if not data:
                    break
                vm.send(data.decode("utf-8", "replace"))
                print(vm.console.read(0.1), end="")
        except (KeyboardInterrupt, OSError):
            pass
        finally:
            vm.stop()
    elif vm.mode == "bg":
        print(f"[vm:{vm.name}] 后台运行（make down 收尾）")


def cmd_exec(a):
    vm = VM(name=a.name, mode="bg")
    vm.console = Console(vm).open()
    print(vm.run(a.cmd, timeout=a.timeout))


def cmd_script(a):
    vm = VM(name=a.name, mode="bg")
    vm.console = Console(vm).open()
    lines = Path(a.file).read_text().splitlines() if a.file else a.cmd or []
    for block in vm.script(lines, timeout=a.timeout):
        print(block)


def cmd_down(a):
    vm = VM(name=a.name, mode="bg")
    if not vm._running():
        print(f"[vm:{a.name}] 没在运行")
        return
    vm.console = Console(vm).open(timeout=5)
    vm.stop()
    print(f"[vm:{a.name}] 已停止")


def cmd_ls(a):
    if not RUN.exists():
        print("(没有运行中的 VM)")
        return
    for p in sorted(RUN.glob("*.console")):
        print(p.stem.replace(".console", ""))


def main():
    p = argparse.ArgumentParser(description="QEMU VM 编排")
    sub = p.add_subparsers(dest="cmd", required=True)

    up = sub.add_parser("up")
    up.add_argument("--name", required=True)
    up.add_argument("--net", default="none")
    up.add_argument("--mac", default="")
    up.add_argument("--mem", default="512")
    up.add_argument("--iso")
    up.add_argument("--share")
    up.add_argument("--ip", default="")
    up.add_argument("--mtu", type=int)
    up.add_argument("--extra", nargs="*")
    up.add_argument("--bg", action="store_true", help="后台 + unix socket 串口")
    up.add_argument("--detach", action="store_true", help="前台但不接管 stdio")
    up.add_argument("--no-wait", action="store_true")
    up.set_defaults(func=cmd_up)

    ex = sub.add_parser("exec")
    ex.add_argument("--name", required=True)
    ex.add_argument("--cmd", required=True)
    ex.add_argument("--timeout", type=float, default=90)
    ex.set_defaults(func=cmd_exec)

    sc = sub.add_parser("script")
    sc.add_argument("--name", required=True)
    sc.add_argument("--file")
    sc.add_argument("--cmd", nargs="*")
    sc.add_argument("--timeout", type=float, default=180)
    sc.set_defaults(func=cmd_script)

    dn = sub.add_parser("down")
    dn.add_argument("--name", required=True)
    dn.set_defaults(func=cmd_down)

    ls = sub.add_parser("ls")
    ls.set_defaults(func=cmd_ls)

    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
