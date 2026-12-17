# HANDOFF · 重启入口

> **窗口关了就看这一页。** 30 秒回到现场，三条命令开始干活。
>
> 上次会话结束：2026-12-13 · 仓库：https://github.com/wangztmw/netlab
> 本地路径：`~/Desktop/net` · 分支 `main`

---

## 1. 三十秒回到现场

```
netlab = 从以太网帧一路手搓到分布式系统的实验台
         8 层（L1–L7 + OX）/ 42 个主线实验 / 1 个可选附录
         每层都有：原理文档 + 可运行工具 + 硬验收脚本
         全部软件，不碰硬件设计
```

**现在做到哪了：** 文档与工具链已成型并推到 GitHub；2 个实验可跑通并通过验收
（`L3-1 IPv4 校验和`、`L1-2 裸帧手发` 的本地部分）；**还没下载 Alpine 镜像**，
所以 QEMU 双机实验（L1 起）一个都没跑过。

**下一步只有一件事：** 把镜像下下来，跑通 `L1-1`（两台 VM ping 通）。
命令在 §3。

---

## 2. 立刻恢复（三条命令）

```bash
cd ~/Desktop/net
git log --oneline -3          # 看最后三次提交
make doctor                   # 环境自检，应看到 镜像=WARN 其余 PASS
make check LAB=l3-01-ipv4-checksum   # 不需要 QEMU，立刻就过（12 项）
```

如果三条都对，说明环境没变，直接跳到 §3。

> 若 `make doctor` 报 QEMU/加速器 FAIL：`brew install qemu`，或查
> `sysctl -n kern.hv_support`（要为 1）。

---

## 3. 下一步：把镜像拿下来（唯一卡点）

上次 `make image` 失败两次：一次是 curl 断流（exit 56），
一次是**磁盘满导致写不进去**（ENOSPC，当时只剩 3GB）。所以先看磁盘：

```bash
df -h /System/Volumes/Data        # 至少留 1GB 空余（镜像约 60MB，解压运行还要些）
make image                        # 下载 Alpine virt ISO 到 .cache/
```

如果又断：手工兜底（脚本断点续传未实现）：

```bash
curl -L -C - -o .cache/alpine-virt-3.25.0-aarch64.iso \
  https://dl-cdn.alpinelinux.org/alpine/latest-stable/releases/aarch64/alpine-virt-3.25.0-aarch64.iso
```

> `-C -` 是断点续传。之前那次没加，断了就得重来。
> 版本号可能变了：先 `curl -s https://dl-cdn.alpinelinux.org/alpine/latest-stable/releases/aarch64/ | grep -o 'alpine-virt-[^"]*iso'`
> 确认一下；或直接 `make image`，脚本会自己找最新版。

镜像到位后：

```bash
make up TOPO=p2p              # 起 A(10.0.0.1) / B(10.0.0.2) 两台 VM，一根虚拟网线
make status                   # 应看到 2 台 VM
python3 tool/vm.py exec --name A --cmd "ping -c 2 10.0.0.2"   # ← L1-1 的验收
make down
```

ping 通了 = **L1-1 通过**，在 `PROGRESS.md` 里打勾，然后做 §4。

**如果 QEMU 这条路又出问题：** 先做纯软件的那几个，完全不依赖 VM：
`L3-2 ICMP echo` → `L4-1 UDP 校验和` → `OX-1 pcap 可视化`。
入口在 `ROADMAP.md` 的「路径 0 · 纯软件最短感受路」。

---

## 4. 接下来做什么（按优先级）

| 顺序 | 实验 | 为什么是它 | 依赖 |
|---|---|---|---|
| 1 | **L1-1 双机虚拟链路** | 先把仿真台跑通；后面所有 VM 实验都靠它 | 镜像 |
| 2 | **L1-2 裸帧手发（补第 3 项）** | 已有 lab 和 check，只差 VM 起来验证"B 的内核回了 ARP reply" | 镜像 |
| 3 | **L3-2 ICMP echo** | 用 L3-1 的 IPv4 头包一个 ICMP，第一次 `ping` 通自己的代码 | 无 |
| 4 | **L4-2 TCP 状态机** | 全项目最重的一段，也最值钱 | L3 两三个实验 |
| 5 | **OX-1 pcap → 时序图** | 工具已经写好，`tool/pcapviz.py` 能跑 | 无 |

`ROADMAP.md` 里有 5 条现成路径（0/A/B/C/D/E），挑一条走，别同时开一堆。

---

## 5. 定过的决策（别再重吵）

| 决策 | 结论 | 理由 |
|---|---|---|
| **物理层（原 L0）** | **踢出主线**，放 `docs/appendix-a-physical.md`，默认跳过 | 它属于通信原理不属于计算机网络；验收是"像不像理论曲线"而不是"通没通"；跳掉不影响主线任何实验 |
| **「L0 是不是硬件」** | 不是。原理是数学，只有实现才是电路 | 分层：①编码/调制理论→数学 ②电气实现→模拟 IC ③介质物理→电磁场。项目只碰 ①。详见 `docs/00-map.md` §2.2 |
| **「L1 以上全是软件」** | 不准确。L1 恰好是软硬件分界 | 64 字节最小帧由「电缆 2500m × 光速」推出；前导码是留给 PHY 做时钟恢复的；L2+ 是纯软件**语义**但硬件一直在做（交换 ASIC / TOE / DPU） |
| **不做的事** | 硬件设计、电气层仿真、理论证明、私有协议 | 见 README「明确不做的事」表 |
| **仿真后端** | QEMU `socket` 后端（listen/connect/mcast），不用 tap | macOS 无 netns/tc，socket 后端 rootless 跨平台 |
| **网卡模型** | `e1000`，**不用** virtio-net | virtio 的 GSO/TSO offload 会把 64KB 超级帧直接给对端，看不到 1500 字节分段，会毁掉 L1/L4 的实验 |
| **两条 QEMU 事实** | 不验 FCS；不做流量整形 | 所以校验和错了没人发现；所以拥塞必须靠 `wire.py --rate` 限速 |
| **验收哲学** | 只有 `make check` 退出码 0 才能打勾 | "我实现了"不算，"跑起来看着对"不算 |

---

## 6. 踩过的坑（记住，少走弯路）

1. **磁盘差点被撑爆。** 上次 `.cache/` 里放了个半截 ISO（curl 断流留下 5.7MB 后变 1.6MB），
   同时系统只剩 3GB，写文件直接 `ENOSPC`（连 `mkdir` 都失败）。已删掉半截文件，
   现在剩 ~9GB。**下载前先 `df -h`，下载用 `-C -` 断点续传。**
2. **`.cache/` 里现在是空的**（镜像被删了）。这是预期状态，`make image` 会重新下。
3. **`tool/topo.py` 的 YAML 解析器只支持本项目用到的子集。** `router.yaml` /
   `dumbbell.yaml` 里多网口节点目前只启第一个网口，第二个得手工 attach（文件里有注释）。
4. **`tool/vm.py` 的 `--bg` 模式**：QEMU `-daemonize` + 串口挂 unix socket
   （`.run/<name>.console`）。用完 `make down` 收尾，否则会留僵尸 QEMU。
5. **`AF_PACKET` 在 macOS 上不存在。** `tool/rawframe.py` 必须在 QEMU guest 里跑，
   宿主机只负责编排。
6. **`wire.py` 的 `--flip` 和 pcapviz 的重传识别**：上次会话结束时修好了两处
   （见 §7 未提交改动说明），现在 `flip` 会计数、重传不再标成 REORDER。

---

## 7. 仓库地图（找东西看这里）

```
~/Desktop/net
├── HANDOFF.md           ← 你正在看的这页（重启入口）
├── README.md            项目总览 + 「明确不做的事」
├── ROADMAP.md           42 个主线实验总表 + 5 条推荐路径
├── PROGRESS.md          进度勾选（只有 check 通过才打勾）
├── Makefile             doctor / image / up / down / status / lab / check / wire / phys
├── docs/                每层一篇：原理 → 实验步骤 → 验收 → 坑
│   ├── 00-map.md        分层地图 + 学科归属 vs 实现媒介（§2.2 是 L0 争论的结论）
│   ├── appendix-a-physical.md   附录 A，默认跳过
│   ├── l1-frame.md …… ox-observability.md
├── tool/
│   ├── vm.py            QEMU 编排（前台/后台两种模式）
│   ├── wire.py          ★ 线路仿真器：时延/抖动/丢包/重复/位翻/乱序/限速/pcap 录放 + 控制口
│   ├── topo.py          YAML → 启停（listen→connect→mcast 顺序）
│   ├── rawframe.py      裸以太网帧收发（AF_PACKET，guest 内）
│   ├── pcapviz.py       pcap → 时序图/Mermaid/流统计（含重传/乱序识别）
│   └── channel/ber_snr.py       附录 A 的纯软件信道模型
├── topologies/          p2p / line / hub / router / dumbbell
├── labs/
│   ├── l1-02-raw-frame/ 裸帧手发（check 10 项通过，第 3 项待 VM）
│   └── l3-01-ipv4-checksum/  IPv4 头 + 校验和（12 项通过）
├── scripts/             doctor.py / fetch_image.py
└── .cache/              镜像放这里（当前为空）    .run/  运行态（gitignore）
```

**跑过的验证（可以放心的东西）：**

| 命令 | 结果 |
|---|---|
| `make phys` | BER–SNR 曲线，SNR=2dB 时 Manchester 6.2e-3 vs NRZ 3.8e-2（附录 A） |
| `make check LAB=l3-01-ipv4-checksum` | 12 PASS / 0 FAIL / 1 SKIP（scapy 未装） |
| `make check LAB=l1-02-raw-frame` | 10 PASS（本地帧格式）；第 3 项要 VM |
| `tool/wire.py` 冒烟 | 60B 帧、delay 21.8ms、flip 翻转 1 字节、cut 后丢包、控制口 stats 正确 |
| `tool/pcapviz.py` | timeline / flows / mermaid 正常 |

---

## 8. 最后三次提交

```
04713e1  docs: 新增「学科归属 vs 实现媒介」——澄清 L0 是数学不是电路，L2+ 是软件语义但不排斥硬件实现
25767ca  refactor: 物理层移出主线 → 附录 A；新增 L3-1 纯软件入口实验
3b625ba  netlab: 手搓整条网络链路 —— 46 个分层实验 + QEMU 仿真台
```

> 本页写完后又修了两个小 bug（`wire.py` 的 flip 计数、`pcapviz.py` 的重传识别），
> 对应一次新提交：`fix: wire.py flip 计数 + pcapviz 重传/乱序判别`。
