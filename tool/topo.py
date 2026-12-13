#!/usr/bin/env python3
"""topo.py — 拓扑 YAML → 启停

把 topologies/*.yaml 变成一个可运行的实验台。YAML 只用极小子集解析
（不引第三方依赖）：name/description/nodes/links + 每个节点的 net/ip/mac/sysctl。

  python3 tool/topo.py up   topologies/p2p.yaml
  python3 tool/topo.py up   topologies/line.yaml
  python3 tool/topo.py status
  python3 tool/topo.py down

启动顺序很重要：
  1. 先起所有 listen 端（它们会阻塞等对端）
  2. 再起所有 connect 端
  3. 最后起中间盒（wire.py）
顺序反了会 connect 失败（连接拒绝），QEMU 不会重试。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUN = ROOT / ".run"
STATE = RUN / "topo.json"
sys.path.insert(0, str(ROOT / "tool"))

from vm import VM, Net  # noqa: E402


# ---------------------------------------------------------------- 迷你 YAML

def parse_yaml(text: str) -> dict:
    """只支持本项目 topology 用到的子集：映射、列表、标量、行内 {a: b}。"""
    lines = [l.rstrip() for l in text.splitlines()]
    lines = [l for l in lines if l.strip() and not l.lstrip().startswith("#")]

    def scalar(s: str):
        s = s.strip()
        if s in ("", "~", "null"):
            return None
        if re.fullmatch(r"-?\d+", s):
            return int(s)
        if re.fullmatch(r"-?\d*\.\d+", s):
            return float(s)
        if s.lower() in ("true", "false"):
            return s.lower() == "true"
        if s.startswith('"') and s.endswith('"'):
            return s[1:-1]
        if s.startswith("{") and s.endswith("}"):
            out = {}
            for part in s[1:-1].split(","):
                k, _, v = part.partition(":")
                out[k.strip()] = scalar(v)
            return out
        if s.startswith("[") and s.endswith("]"):
            return [scalar(x) for x in s[1:-1].split(",")]
        return s

    def parse(i: int, indent: int):
        if i >= len(lines):
            return None, i
        if lines[i].strip().startswith("- "):
            out = []
            while i < len(lines):
                cur = lines[i]
                ind = len(cur) - len(cur.lstrip())
                if ind < indent or not cur.strip().startswith("- "):
                    break
                body = cur.strip()[2:]
                if ":" in body:
                    item, i = parse(i, ind + 2) if False else ({}, i)
                    item = {}
                    k, _, v = body.partition(":")
                    item[k.strip()] = scalar(v)
                    i += 1
                    while i < len(lines):
                        c2 = lines[i]
                        i2 = len(c2) - len(c2.lstrip())
                        if i2 <= ind or c2.strip().startswith("- ") and i2 <= ind:
                            break
                        if i2 <= ind:
                            break
                        k2, _, v2 = c2.strip().partition(":")
                        if v2.strip() == "":
                            sub, i = parse(i + 1, i2 + 2)
                            item[k2.strip()] = sub
                        else:
                            item[k2.strip()] = scalar(v2)
                            i += 1
                    out.append(item)
                else:
                    out.append(scalar(body))
                    i += 1
            return out, i
        out = {}
        while i < len(lines):
            cur = lines[i]
            ind = len(cur) - len(cur.lstrip())
            if ind != indent:
                break
            k, _, v = cur.strip().partition(":")
            k = k.strip()
            if v.strip() == "":
                sub, i = parse(i + 1, None)
                out[k] = sub
            else:
                out[k] = scalar(v)
                i += 1
        return out, i

    # 顶层：逐键解析（处理嵌套 indent=None 的情况）
    result = {}
    i = 0
    while i < len(lines):
        cur = lines[i]
        ind = len(cur) - len(cur.lstrip())
        if ind != 0:
            i += 1
            continue
        k, _, v = cur.strip().partition(":")
        k = k.strip()
        if v.strip() == "":
            sub, i = parse(i + 1, None)
            result[k] = sub
        else:
            result[k] = scalar(v)
            i += 1
    return result


def parse(i, indent):
    return {}, i


# ---------------------------------------------------------------- 编排

def start_net(topo: dict, manifest: dict):
    nodes = topo.get("nodes") or []
    RUN.mkdir(exist_ok=True)

    # 按 listen → connect → mcast 排序，避免连接拒绝
    order = {"listen": 0, "mcast": 1, "connect": 2, "none": 3}
    nodes = sorted(nodes, key=lambda n: order.get(Net.parse(n.get("net")).kind, 3))

    for n in nodes:
        spec = n.get("net") or "none"
        net = Net.parse(spec)
        vm = VM(
            name=n["name"],
            net=net,
            mac=str(n.get("mac") or ""),
            mem=str(n.get("mem") or "512"),
            mode="bg",
        )
        print(f"[topo] 起 {vm.name}  net={spec}")
        vm.start(wait_boot=True, timeout=150)
        if n.get("ip"):
            vm.setup_net(ip=n["ip"])
        for k, v in (n.get("sysctl") or {}).items():
            vm.run(f"sysctl -w {k}={v} 2>/dev/null || true")
        if n.get("gateway"):
            vm.setup_net(ip=f"0.0.0.0/0 via {n['gateway']}") if False else None
            vm.run(f"ip route add default via {n['gateway']} dev eth0 2>/dev/null || true")
        vm.console.close()
        manifest["vms"].append(dict(name=vm.name, net=spec, ip=n.get("ip"), role=n.get("role")))

    for link in topo.get("links") or []:
        if link.get("tool") != "wire.py":
            continue
        ports = link.get("ports") or [1234, 1235]
        imp = link.get("impair") or {}
        cmd = [
            sys.executable, str(ROOT / "tool" / "wire.py"),
            "--a", str(ports[0]), "--b", str(ports[1]),
            "--delay", str(imp.get("delay_ms", 0)),
            "--jitter", str(imp.get("jitter_ms", 0)),
            "--loss", str(imp.get("loss", 0)),
            "--rate", str(imp.get("rate_kbps", 0)),
            "--seed", str(imp.get("seed", 7)),
        ]
        if link.get("pcap"):
            cmd += ["--pcap", link["pcap"]]
        if link.get("control_port"):
            cmd += ["--ctl", str(link["control_port"])]
        log = open(RUN / f"{link['name']}.log", "wb")
        p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True)
        manifest["links"].append(dict(name=link["name"], pid=p.pid, ports=ports))
        print(f"[topo] 起 {link['name']}  pid={p.pid}  ports={ports}")


def cmd_up(a):
    topo = parse_yaml(Path(a.file).read_text())
    RUN.mkdir(exist_ok=True)
    manifest = dict(file=a.file, vms=[], links=[])
    print(f"[topo] {topo.get('name')} — {topo.get('description','')}")
    start_net(topo, manifest)
    STATE.write_text(json.dumps(manifest, indent=2))
    print(f"[topo] 起来 {len(manifest['vms'])} 台 VM / {len(manifest['links'])} 条线")
    print("[topo] 用 tool/vm.py exec --name <n> --cmd '...' 进去操作，make down 收尾")


def cmd_down(a):
    if not STATE.exists():
        print("[topo] 没有运行中的拓扑")
        return
    m = json.loads(STATE.read_text())
    for link in m.get("links", []):
        try:
            os.kill(link["pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass
    for v in m.get("vms", []):
        subprocess.run([sys.executable, str(ROOT / "tool" / "vm.py"),
                        "down", "--name", v["name"]], check=False)
    STATE.unlink(missing_ok=True)
    print("[topo] 已全部停止")


def cmd_status(a):
    if not STATE.exists():
        print("(未启动)")
        return
    m = json.loads(STATE.read_text())
    print(f"拓扑: {m.get('file')}")
    for v in m.get("vms", []):
        print(f"  VM   {v['name']:<6} role={v.get('role','?'):<10} ip={v.get('ip','-'):<18} net={v['net']}")
    for l in m.get("links", []):
        print(f"  LINE {l['name']:<10} ports={l['ports']} pid={l['pid']}")


def main():
    p = argparse.ArgumentParser(description="拓扑编排")
    sub = p.add_subparsers(dest="cmd", required=True)
    up = sub.add_parser("up"); up.add_argument("file"); up.set_defaults(func=cmd_up)
    sub.add_parser("down").set_defaults(func=cmd_down)
    sub.add_parser("status").set_defaults(func=cmd_status)
    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
