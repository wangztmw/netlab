# netlab — 手搓整条网络链路

> 计组让你**造出会计算的机器**，OS 让你**造出让机器被复用的抽象**，
> netlab 让你**造出在不可信世界里仍然正确的系统**。

一个从**位与符号层**一路手搓到**分布式系统**的实验台。每一层都有可运行的实验、
明确的验收标准（不接受"跑起来了"这种话）、以及必须踩的坑。

**设计原则：** 每一层的验收标准都必须是**一条命令 / 一个数字 / 一张图**，
而不是"我实现了"。

---

## 为什么是"分层仿真"而不是"读 RFC"

CPU 课的价值不在于你画出了 ALU，而在于**你能在波形图上看见时钟沿那一刻发生了什么**。
网络课的价值同理：不在于你背下了 TCP 十一个状态，而在于**你能把丢包率调到 1%，
然后看见你的重传在指数退避，而对照组 CUBIC 把窗口打回到 1**。

所以这个项目的每一层都配一个**可注入损伤的仿真环境**：

```
        ┌─ VM-A（你的实现）────┐
        │  e1000 / AF_PACKET   │
        └──────────┬───────────┘
                   │ unix socket (QEMU socket backend)
        ┌──────────▼───────────┐
        │  wire.py 线路仿真器   │  ← 时延 / 丢包 / 乱序 / 位翻 / 限速 / 录 pcap
        └──────────┬───────────┘
                   │
        ┌──────────▼───────────┐
        │  VM-B（Linux 内核栈） │  ← 永远存在的对照组
        └──────────────────────┘
```

**根因：真实网络不可复现，仿真网络可以。** 你能把同一个 pcap 回放一百次，
这就是 CPU 仿真器相对真芯片的优势，也是这个项目的立足点。

---

## 分层地图

| ID | 层 | 核心问题 | 你的产出 | 硬验收 |
|---|---|---|---|---|
| **L0** | 位 / 符号 | 0 和 1 如何在介质上活着到达 | 线路码 + 信道模型 + 眼图 | BER–SNR 曲线 + 眼图（`make l0`） |
| **L1** | 帧 | 帧边界、寻址、共享介质 | 软件 Hub / 交换机 / STP | 手发裸帧被对端看见；环路不死 |
| **L2** | 邻居 | 名字 → 硬件地址，广播域隔离 | ARP 实现 + VLAN trunk | ARP 缓存能超时重建；VLAN 隔离成立 |
| **L3** | 包 | 全局寻址、分片、转发 | IPv4/ICMP/路由表 | 自己算校验和；`ping` 通；MTU 黑洞可复现 |
| **L4** | 传输 | 不可靠 → 可靠有序 | TCP 状态机 + 重传 + 窗口 | 与 Linux 内核栈互通；`packetdrill` 通过 |
| **L5** | 拥塞 | 公平性、稳定性、时延 | Reno / CUBIC / BBR | 吞吐–时间曲线，同图对比内核 |
| **L6** | 应用 | 语义 | HTTP / DNS / Torrent / VPN | 真浏览器打开；真种子下载完 |
| **L7** | 系统 | 分布式正确性 | NAT / Overlay / Raft | 注入分区后仍一致 |
| **OX** | 可观测 | 看得见 | 状态机可视化 / 回放 | 一张逐包迁移图 |

详细实验清单见 **[ROADMAP.md](ROADMAP.md)**，共 **46 个实验**。

---

## 快速开始

```bash
# 0. 环境自检（QEMU / HVF / 工具链 / 镜像）
make doctor

# 1. 拉取基础镜像（一次性，约 60MB）
make image

# 2. 起两台 VM，一根虚拟网线
make up TOPO=p2p

# 3. 在 A 上发一个手搓的以太网帧，在 B 上抓
make lab L1-2
```

无 root、无 Docker、无 netns —— macOS 上直接跑（Linux 上同样跑，另加 `tc` 能力）。

---

## 目录

```
.
├── README.md            你在这里
├── ROADMAP.md           46 个实验的总表（目标 / 验收 / 工时 / 难度）
├── PROGRESS.md          进度勾选
├── docs/                每层一篇：原理 → 实验步骤 → 验收 → 坑
│   ├── 00-map.md        分层地图与"对应关系"
│   ├── l0-channel.md
│   ├── l1-frame.md
│   ├── l2-neighbor.md
│   ├── l3-packet.md
│   ├── l4-transport.md
│   ├── l5-congestion.md
│   ├── l6-application.md
│   ├── l7-system.md
│   └── ox-observability.md
├── tool/                可运行骨架
│   ├── vm.py            QEMU VM 编排（socket backend + 串口驱动）
│   ├── wire.py          线路仿真器（损伤注入 + pcap 录制/回放）
│   ├── topo.py          拓扑 YAML → 启停
│   ├── rawframe.py      裸以太网帧收发
│   ├── pcapviz.py       pcap → 时序图 / Mermaid
│   └── channel/         L0 纯软件信道模型
├── topologies/          p2p / hub / line / router / dumbbell
├── labs/                每个实验的可运行代码与数据
└── scripts/             bootstrap / doctor
```

---

## 三个反直觉的原则

1. **不要一上来设计"自己的协议"。** 互通性才是网络的含金量。对着 RFC 写，
   用 `scapy` / `packetdrill` 做一致性测试，让你的栈和 Linux 对话——这才是验收。

2. **可观测性比协议本身更值钱。** CPU 里你能看每一根信号线；网络里你只能看包和计数器。
   所以"会写可视化"本身是硬技能。

3. **分水岭是"对抗"。** CPU/OS 的 bug 是确定性的；网络的错误来自恶意、乱序、
   半开连接、MTU 黑洞、NAT 超时。最高形式是：**被 fuzz、被 chaos 注入、在不友好网络里还能活**。

---

## 环境

| 依赖 | 用途 | 安装 |
|---|---|---|
| QEMU ≥ 9 | 虚拟机 + 虚拟链路 | `brew install qemu` |
| Python ≥ 3.10 | 工具链（零第三方依赖优先） | 系统自带 |
| `scapy`（可选） | 包构造/解析对照 | `pip install scapy` |
| Linux 主机（可选） | netns / veth / `tc netem` 实验 | — |

macOS 限制：无 network namespace、无 `tc`。绕过方式见 [docs/00-map.md](docs/00-map.md#macos-的三条退路)。
