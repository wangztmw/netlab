# L5 · 拥塞层

> 拥塞层负责在同一条瓶颈链路上让 N 条互不知情的流稳定共存：
> 不把网络推入"排队 → 丢包 → 重传 → 更拥堵"的正反馈，且尽量不把链路闲在那里。
> 它不能省，因为可靠传输（L4）只保证"数据最终到达"，一旦所有发送方都以
> 链路速率的 10 倍发送，重传本身就是新的流量，网络会进入 congestion collapse
> （1986 年 NSFNET：链路 448 kbit/s，有效吞吐 20 kbit/s，塌了 20 倍）。

## 0. 这一层到底在解决什么

L4 给的是"每条流自己的正确性"。N 条流共享一条容量为 C 的链路时，
每条流都不知道 C、不知道别的流、也不知道当前排队有多深。它能观测到的
只有两个**二手信号**：丢包（队列溢出）和 RTT（队列变长）。
拥塞控制就是**只用这两个噪声信号，反推一个分布式资源分配**的控制器。

三件事同时要做，这是它比 L4 难的地方：

1. **利用率**：窗口要够大，否则链路空转（吞吐 = cwnd/RTT < C）。
2. **公平性**：N 条流应各得 C/N；不能有流饿死。
3. **时延**：排队时间 = 队列深度 / C；缓冲区越填越慢，交互式应用被拖死。

而这三个目标**数学上互相冲突**：想把链路填满就必须让队列非空，
队列非空慢下来就是 bufferbloat。所有算法（Reno/CUBIC/BBR）都只是
在不同象限做不同的取舍。

```
 瓶颈链路 10 Mbit/s，单流，MSS=1460，RTT=20ms
 BDP = 10e6 bit/s * 0.020 s / 8 = 25 kB = 17 个 MSS

 step  cwnd(MSS)  in-flight(kB)  queue(kB)  RTT(ms)  throughput
 ----  ---------  -------------  ---------  -------  ----------
   1        1           1.4          0.0       20       0.57 Mbit/s  (链路空转 6%)
   2        2           2.9          0.0       20       1.15 Mbit/s
   3        4           5.8          0.0       20       2.29 Mbit/s
   4        8          11.7          0.0       20       4.58 Mbit/s
   5       17          24.8          0.0       20       9.93 Mbit/s  (刚好填满 = 100%)
   6       34          49.7         24.9       40       9.93 Mbit/s  (多出来的全在队列里)
   7       64          93.4         68.6       75       9.93 Mbit/s  (时延 3.7 倍，吞吐不变)
```

第 6、7 行是关键事实：**超过 BDP 的窗口不增加吞吐，只增加时延**。
额外 68 kB 排队 = 55 ms 纯排队延迟，对 RTT 20 ms 的链路是 3.7 倍。
只要有足够的缓冲区（由下面缓冲区膨胀一节给出真实数字），**丢包这个信号
会在队列深处才出现**，于是所有基于丢包的算法都会把队列填满——这就是
bufferbloat 的成因，也是 BBR 出现的动机。

**核心前提：没有限速和队列，就没有拥塞控制。** 拥塞控制是"看到拥塞才减速"，
而"拥塞"必须由某个设备**真的制造出来**（队列满 → 丢包，或排队 → 时延涨）。
QEMU 的 `-netdev socket` 后端是**内存直传，不做流量整形、不建模队列**：
你往里灌 1 Gbit/s 它就吐 1 Gbit/s，没有队列也就没有 RTT 增长。
所以在纯 QEMU 里跑 L5 实验，你会看到 cwnd 一路涨到接收窗口上限，
永远不会锯齿——**不是你的算法对，而是环境没给你反馈**。
必须用 `tool/wire.py --rate` 限速，或 guest 内 `tc qdisc add dev eth0 root
netem delay 20ms` / `tbf rate`（仅 Linux guest）。这是本层唯一的硬性前置。

```
cwnd
MSS  |
  32 |          *                    *
     |         / \                  / \
  16 |--------/---\----------------/---\-------- ssthresh
     |       /     \              /     \
   8 |      /       \            /       \
     |     /         \          /         \
   2 |    *           \        /           \
     |   /             \      /             \
   0 +---+-------------+------+-------------+---> t
      slow start    |  congestion avoidance
      (每 RTT 翻倍)  |  (每 RTT +1 MSS，丢包时 x0.5)
```

## 1. 必须理解的机制

### 1.1 慢启动、拥塞避免、AIMD 的公式与曲线

- **慢启动**（RFC 5681）：`cwnd` 初值 = `min(4*MSS, max(2*MSS, 4380))`
  （RFC 6928 把 IW 从 1 MSS 提到 10 MSS，Linux 用 `initcwnd=10`）。
  每收到一个 ACK 就 `cwnd += 1 MSS`，即**每 RTT 翻倍**：
  `cwnd(n) = IW * 2^n`。10 → 20 → 40 → 80 → 160。
  在 RTT=20 ms 下，从 10 MSS 到 17 MSS（BDP）只需 **0.8 个 RTT**；
  跨大西洋 RTT=80 ms、BDP=1 GB/s，从 10 涨到 BDP 需要
  `log2(BDP/10/MSS*...)` ≈ 17 个 RTT ≈ **1.4 秒**（慢启动其实不慢）。
- **ssthresh**：初值任意大（Linux `0x7FFFFFFF`）；**发生丢包时**
  `ssthresh = max(FlightSize/2, 2*MSS)`。`cwnd < ssthresh` 走慢启动，
  `cwnd >= ssthresh` 走拥塞避免。
- **拥塞避免（AIMD）**：每 RTT `cwnd += 1 MSS`（实际是 `cwnd += MSS*MSS/cwnd`
  每个 ACK，等价于每个 RTT 加 1 个 MSS）。**加性增、乘性减**：
  丢包时 `cwnd = cwnd/2`（Reno 快速恢复），超时时 `cwnd = 1 MSS`（回到慢启动）。
- **锯齿周期**：从 `cwnd` 涨到 `2*cwnd` 再折半，一个周期内平均窗口
  `= 0.75 * cwnd_max`，周期长度 `cwnd_max/2` 个 RTT。
- **吞吐公式（Mathis et al., 1997）**：
  `BW ≈ (1.22 * MSS) / (RTT * sqrt(p))`。代入 `MSS=1460, RTT=40ms`：

  | 丢包率 p | 单流吞吐 |
  |---|---|
  | 1e-4 | 35.6 Mbit/s |
  | 1e-3 | 11.3 Mbit/s |
  | 1e-2 | 3.56 Mbit/s |
  | 5e-2 | 1.59 Mbit/s |

  这个 `1/sqrt(p)` 是无情的：**丢包率翻 4 倍，吞吐减半**。
  它在数学上说明了为什么"丢包无线链路"上 Reno 注定低效，也说明了 BBR
  在高丢包下能做到 Reno 2 倍以上的原因（BBR 不把丢包当拥塞信号）。
- **RTO 超时的代价**：丢包靠 3 个 dup ACK 检测时只折半；靠 RTO 检测时
  `cwnd=1` 且要重走慢启动，恢复代价是 `O(log cwnd_max)` 个 RTT——所以
  **区分"丢包"与"超时"是算法质量的关键**（L4-3 的 RTO 估计直接影响 L5）。

### 1.2 Reno vs CUBIC vs BBR

**Reno**（RFC 5681，1990）：`cwnd` 是线性的，锯齿顶点 `cwnd_max` 与
RTT 成反比 → **RTT 不公平**：RTT=20 ms 的流抢到的带宽是 RTT=100 ms 的 5 倍
（同一丢包率下）。在 1 Gbit/s、RTT=100 ms 的链路上，要让 Reno 填满
需要 `cwnd = BDP = 8.4 MB ≈ 5700 MSS`，从 `cwnd/2` 涨回来要 2850 个 RTT
≈ **4.75 分钟**——这就是"长肥管道（LFN）"问题。

**CUBIC**（RFC 9438，Linux 默认）：窗口是**时间的三次函数**，与 RTT 无关：

```
W(t) = C * (t - K)^3 + W_max
K    = cbrt( W_max * (1 - beta) / C )        C = 0.4, beta = 0.7
```

`K` 是"回到丢包前窗口所需的时间"；`t=K` 时 `W = W_max`，之后凹性增长
（`W''>0`，先快后慢再快）、平台期（`|t-K|` 小的时候几乎平），
比 Reno 的线性增长快得多，且**同一 RTT 下与 RTT 无关**（公平性改善）：

| W_max (MSS) | K (秒，假设 t 以秒计) |
|---|---|
| 100 | 4.22 |
| 1000 | 9.09 |
| 10000 | 19.57 |

凹性部分的直观意义：刚丢包后窗口恢复很激进（因为离 W_max 远，
三次项增长快），接近 W_max 时变缓（谨慎探测），超过 W_max 后又变快
（继续抢）。`beta=0.7` 比 Reno 的 0.5 温和，高 BDP 下吞吐更高。

**BBR**（Google, 2016；RFC 未标准化，但已进 Linux 4.9+）：
完全不用丢包做信号，而是**测两个量**：

```
BtlBw  = max over 10 个 RTT 窗口的 delivery_rate   (瓶颈带宽估计)
RTprop = min over 10 秒窗口的 RTT                  (最小往返时延估计)
pacing_rate = pacing_gain * BtlBw
cwnd        = cwnd_gain  * BtlBw * RTprop
```

四个状态机：`STARTUP`（pacing_gain=2.89，指数上升直到带宽不再增长 3 轮）、
`DRAIN`（gain=1/2.89≈0.35，排空自己在队列里造成的积压）、
`PROBE_BW`（8 相位循环 gain = 1.25, 0.75, 1,1,1,1,1,1，周期性探测更多带宽）、
`PROBE_RTT`（每 10 s 把 cwnd 压到 4 MSS 维持 200 ms，重测 RTprop）。
`cwnd_gain = 2`，所以 BBR 的 inflight 上限是 2·BDP，**最多排 1 个 BDP 的队列**。

关键性质：BBR 的吞吐与丢包率**无关**（只要丢包不是由拥塞造成），
所以 1% 随机丢包下 CUBIC 掉到 3.5 Mbit/s 而 BBR 仍能跑满瓶颈——
这是 L5-2 验收"高丢包下 BBR ≥ Reno 的 2×"的机制来源。

### 1.3 缓冲区膨胀（bufferbloat）

队列存在的目的是吸收突发（burst absorption），但缓冲区过大时，
**排队时延 = 缓冲区 / 链路速率**：

| 链路 | 缓冲区 | 最大排队时延 |
|---|---|---|
| 40 Mbit/s | 2 MB（家用路由器典型） | 2e6*8/40e6 = **400 ms** |
| 100 Mbit/s | 8 MB | 640 ms |
| 10 Mbit/s | 512 kB | 410 ms |

400 ms 排队意味着：一次 `ping` 从 20 ms 变成 420 ms，VoIP 完全不可用，
DNS 查询要等 3 个往返才能出结果。而**吞吐一点没降**（链路是满的）。
这是"缓冲越大越好"这个直觉的直接反例：1988 年 Jacobson 建议缓冲区 = BDP
（1 个 RTT 的量），互联网实际做到了 10–100 倍 BDP。
规则性建议（RFC 9701 / IETF AQM 建议）：**RTT 相关缓冲区 > 100 ms 就必须上 AQM**。

### 1.4 RED 与 CoDel

**RED**（RFC 2309 推荐、RFC 8033 是 CoDel 的规范）用**平均队列长度**做概率丢弃：

```
avg = (1 - w_q) * avg + w_q * q          # w_q ≈ 0.002，时间常数 ~ 1 秒
if avg < min:        丢 0
if min <= avg < max: p = max_p * (avg - min) / (max - min)   # 线性上升
if avg >= max:       丢 1（强制）
```

典型参数：`min = 5 包, max = 15 包, max_p = 0.02`（Cisco 默认 `max_p = 0.02`，
权重 `w_q = 0.002`）。RED 的核心贡献是**提前随机丢**，让不同流在不同时刻
被"惩罚"，避免全局同步（global synchronization：所有流同时折半，
链路一下子空闲再一起涨，利用率在 50%~100% 之间振荡）。
RED 的问题：**丢包率与流数量相关**——N 条流时每条流看到同样的丢包概率，
吞吐按 `1/sqrt(p)` 一起掉，公平性依赖流数；而且 `max_p=0.02` 在高带宽下
太激进（每 50 个包丢 1 个，对 CUBIC 是灾难）。

**CoDel**（RFC 8289，2012）换掉了"队列长度"这个错误信号，改用
**sojourn time（包在队列里待了多久）**：

```
target   = 5 ms      # 可接受的排队时延
interval = 100 ms    # 观察窗口（>= 5 * RTT_max 的经验值）
每 interval 开始：统计本周期最小 sojourn
if 最小 sojourn > target 持续一个 interval:
    进入 dropping 状态，丢包间隔 = interval / sqrt(count)，count 递增
else:
    退出 dropping 状态（空队列时重置计数）
```

关键洞察：**sojourn time 与链路速率、队列容量都无关**，所以 CoDel
不需要调参就能在 100 Mbit/s 和 1 Gbit/s 上给出同样的 5 ms 目标。
`interval/sqrt(count)` 让丢包率随拥塞持续而上升（1 秒后约每 100 ms 丢 1 个，
10 秒后约每 30 ms 丢 1 个），既能压住持续过载，又不会惩罚突发。
**FQ-CoDel**（Linux 默认 qdisc，`fq_codel`）把它和 1024 个流哈希队列结合：
每个流独立排队，再轮转调度，天然消除"大流欺负小流"。
L5-4 的验收"P99 排队时延 < 10 ms 且吞吐不降"就是 CoDel 的 `target=5ms +
interval=100ms` 的直接推论（5 ms 目标 + 抖动 → P99 < 10 ms）。

**ECN**（RFC 3168）：路由器**标记**而不是丢弃——IP 头 DSCP/ECN 字段
低 2 位 `01`/`10` = ECT(1)/ECT(0)，路由器把 `11` = CE 写进去，
接收端回 ACK 时带 ECE 标志，发送端折半但**不重传**。
好处：丢包率 0 而拥塞信号有效，避免"重传本身加剧拥塞"。
前提：路径上所有设备都支持 ECN，且要处理"ECN 协商失败回退"
（Linux `net.ipv4.tcp_ecn=1` 会回退，`=2` 强制）。

### 1.5 公平性度量：Jain 指数

```
J(x1..xn) = (Σxi)^2 / (n * Σxi^2)      取值 (1/n, 1]，1 = 完全公平
```

用 L5-5 的数字：5 条流各 10 Mbit/s → `J = 1.0`；
4 条 10 + 1 条 2 → `J = 0.873`；1 条 100 + 4 条 1 → `J = 0.216`。
验收要求 `J > 0.95`，对应"最差流不低于平均值的 75%"量级。

**RTT 不公平**是经典结论（Floyd & Fall, 1999）：AIMD 下 `cwnd ∝ 1/RTT`，
所以吞吐 `∝ 1/RTT^2`。RTT 差 5 倍 → 吞吐差 25 倍。CUBIC 把窗口增长
改成时间函数缓解了这一点；BBR 则是"各流独立估计瓶颈带宽，谁抢到算谁的"，
在浅缓冲下公平性尚可，在深缓冲 + 与 CUBIC 共存时会**系统性欺负 CUBIC**
（见 1.6）。

### 1.6 BBR 与 CUBIC 共存的不公平性

共存时（同一条瓶颈 + 深缓冲区）：

- **BBR 占 ~70%–90%，CUBIC 被压到 10%–30%**。机制：共用一个队列时，
  BBR 把 `RTprop` 估计为**队列最小时的 RTT**，因此认为"链路空闲、可以快"，
  持续以 `2·BtlBw` 注入；CUBIC 看到的是被 BBR 撑大的 RTT 和满队列，
  每次丢包折半到 0.7 倍，然后慢慢爬。BBR 的 `PROBE_BW` 周期性把 gain 拉到
  1.25，正好在 CUBIC 爬升时把队列打满。
- 实测数据（IETF/ICCRG 与多家复现）：BBR v1 vs CUBIC 在 100 Mbit/s /
  40 ms / 1 MB 缓冲下，BBR:CUBIC ≈ **4:1**；浅缓冲（< 0.2 BDP）时
  两者接近 1:1 或 CUBIC 反而赢。
- BBRv2/v3 加入 `loss_threshold=2%` 与 ECN 响应后，公平性改善到 1.5:1 量级，
  代价是高丢包优势缩小。
- 工程含义：**BBR 不能无脑全量部署在共享链路上**，否则"先部署者通吃"。
  这也是 L5-5 里必须专门测"混合流"而不是只测同类流的理由。

### 1.7 三种损伤下谁赢（判定表）

"损伤"指链路对流的干扰方式，不同算法对它的敏感度是**结构性不同**的：

| 损伤类型 | 典型成因 | 观测到的信号 | 谁赢 | 判定依据（数字） |
|---|---|---|---|---|
| **丢包型**（随机丢包，队列不深） | 无线误码、微波、跨洋链路误码 | 丢包率 0.1%–5%，RTT 稳定 | **BBR 完胜** | p=1% 时 CUBIC `1.22*1460/(0.04*√0.01)` = 3.56 Mbit/s；BBR 保持 ≈ 链路速率。L5-2 验收即 ≥2× |
| **时延型**（浅缓冲 + 大突发，排队为主） | 家用路由、蜂窝上行、AQM 开启 | RTT 抖动、sojourn 涨，丢包少 | **CUBIC/CoDel 输，BBR 中等**；有 AQM 时 **CoDel+CUBIC 最好** | BBR 把排队误判为"链路忙"而降速；CoDel 主动压队列到 5 ms，CUBIC 靠 AQM 的早期标记反而稳定 |
| **带宽型**（瓶颈速率变化 / 竞争流多） | 蜂窝速率跳变、Wi-Fi 速率自适应、多流竞争 | 交付速率 `delivery_rate` 波动 | **CUBIC 输，BBR 赢**（收敛快）；但**同类多流共存时 CUBIC 更公平** | 带宽从 20→2 Mbit/s 时 CUBIC 要 ~10 个丢包周期（数十秒）才降下来，BBR 一个 `PROBE_BW` 周期（≈1 RTT × 8 相位）即收敛 |
| **深缓冲 + 少流**（无 AQM） | 运营商 CPE、卫星 | 队列涨到 MB 级，丢包前 RTT 涨 10× | **只有 AQM 能赢**，任何端到端算法都输 | 2 MB 缓冲 @ 40 Mbit/s = 400 ms 排队；不加 AQM 时吞吐虽满但 P99 时延 > 300 ms |

一句话判据：**丢包是"假信号"时（随机误码），BBR 赢；丢包是"真信号"时
（队列溢出），AQM + 丢包型算法赢；两者都不做时，受害者是时延。**

## 2. 实验清单

| ID | 实验 | 目标 | 硬验收 | 工时 | 难度 |
|---|---|---|---|---|---|
| L5-1 | 慢启动 / 拥塞避免 | cwnd 增长、ssthresh、丢包折半 | 画出**经典 cwnd 锯齿图**；指数增长段斜率符合 2^n | 1d | ★★ |
| L5-2 | Reno vs CUBIC vs BBR | 三种算法同一场景对比 | 同图三条曲线；高丢包下 BBR 吞吐 ≥ Reno 的 2× | 2d | ★★★ |
| L5-3 | 三种损伤 | 丢包型 / 时延型 / 带宽型 | 分别说明并实测每种损伤下谁赢；给出**判定规则表** | 1d | ★★ |
| L5-4 | AQM 与 ECN | RED / CoDel，ECN 标记而非丢弃 | CoDel 下**排队时延 P99 < 10ms**且吞吐不降 | 2d | ★★★ |
| L5-5 | 多流公平性 | Jain 公平性指数 | 5 条同类流 Jain 指数 > 0.95 | 1d | ★★ |

## 3. 逐实验详解

### L5-1 慢启动 / 拥塞避免

**目标**：画出经典 cwnd 锯齿图，指数增长段斜率符合 `2^n`。

**前置**：L4-3（RTO）、L4-4（窗口）；必须在**有限速**的环境里跑。

**怎么做**：

```bash
make up TOPO=dumbbell                     # A,B -- R1 == 10mbit 瓶颈 == R2 -- C,D
# 两个选择，二选一：
#  (a) macOS/Linux 通用：wire.py 限速（跨平台，无需 guest 权限）
python tool/wire.py --link R1-R2 --rate 10mbit --queue 64 --delay 20ms --seed 42 \
    --pcap /tmp/l51.pcap &
#  (b) Linux guest 内：tc（能精确控制队列与 AQM）
ssh guest-b 'tc qdisc add dev eth0 root handle 1: tbf rate 10mbit burst 32kb latency 400ms'
ssh guest-b 'tc qdisc add dev eth0 parent 1:1 handle 10: netem delay 20ms limit 64'
# 采集 cwnd：内核侧（对照组）
ssh guest-b 'ss -tin dst 10.0.0.2' | tee /tmp/kernel_cwnd.txt
# 你的栈侧：每收到一个 ACK 就记录 snd_cwnd
python labs/l5-01-slowstart/src/send.py --host 10.0.0.1 --port 9400 \
    --algo reno --trace /tmp/my_cwnd.csv
python labs/l5-01-slowstart/src/plot.py /tmp/my_cwnd.csv --out /tmp/sawtooth.png
```

**关键代码**：

```python
import math

MSS = 1460

class Reno:
    """RFC 5681 + RFC 6928(initcwnd=10)。所有窗口单位都是 MSS。"""
    IW = 10

    def __init__(self):
        self.cwnd = float(self.IW)
        self.ssthresh = float("inf")
        self.state = "slow-start"
        self.trace = []                     # [(t, cwnd, event)]

    def on_ack(self, newly_acked_mss: float, t: float):
        """每个 ACK 到达：根据当前阶段增长。"""
        if self.cwnd < self.ssthresh:
            self.cwnd += newly_acked_mss             # 每 ACK +1 -> 每 RTT 翻倍
        else:
            self.cwnd += newly_acked_mss * MSS / self.cwnd   # 每 RTT +1 MSS
        self.trace.append((t, self.cwnd, self.state))
        return self.cwnd

    def on_dupacks(self, flight_mss: float, t: float):
        """3 个 dup ACK -> 快速重传 + 快速恢复（乘性减，beta=0.5）。"""
        self.ssthresh = max(flight_mss / 2.0, 2.0)
        self.cwnd = self.ssthresh + 3                # 快速恢复的 inflation
        self.state = "fast-recovery"
        self.trace.append((t, self.cwnd, "fast-retx"))
        return self.cwnd

    def on_rto(self, t: float):
        """超时 -> cwnd 归 1，重走慢启动（惩罚比快速重传重得多）。"""
        self.ssthresh = max(self.cwnd / 2.0, 2.0)
        self.cwnd = 1.0
        self.state = "slow-start"
        self.trace.append((t, self.cwnd, "rto"))
        return self.cwnd

def check_exponential(trace, rtt=0.040):
    """验收：慢启动段应满足 cwnd(n) = IW * 2^n，拟合 log2(cwnd) 的斜率 ~ 1/RTT。"""
    pts = [(t, c) for t, c, s in trace if s == "slow-start" and c >= 1]
    import math
    # 每 RTT 采样一次（避免每个 ACK 一个点）
    samples, last_t = [], -1e9
    for t, c in pts:
        if t - last_t >= rtt * 0.9:
            samples.append((t, math.log2(c)))
            last_t = t
    if len(samples) < 4:
        return None, "not enough samples"
    slope = (samples[-1][1] - samples[0][1]) / (samples[-1][0] - samples[0][0])
    return slope * rtt, "slope per RTT (expect ~1.0)"
```

**验收**：`python labs/l5-01-slowstart/src/check.py /tmp/my_cwnd.csv` 输出
`slope_per_rtt=1.02 (expect 1.0±0.15) PASS`；`/tmp/sawtooth.png` 中
锯齿周期数 ≥ 3、每次折半点 `cwnd_new/cwnd_old ∈ [0.45, 0.55]`。

**常见坑**：

- 在无限速的 QEMU socket 链路上跑：cwnd 单调涨到接收窗口上限（例如 65535 字节
  ≈ 44 MSS）就平了，永远没有锯齿。**这时不是算法错，是环境没队列**。
- 用 `tc netem delay` 但没加 `tbf`：netem 只加时延不丢包也不限速，
  `delay 20ms` 下链路「容量」仍是主机内存速率，队列在 netem 里以 `limit`
  （默认 1000 包）堆积，等你发现 cwnd 涨到上千才丢。
- 把 `ssthresh` 初值设成 0：第一条 ACK 就判为"已过 ssthresh"，
  慢启动段完全消失，图上是纯线性（斜率 1/8）。

### L5-2 Reno vs CUBIC vs BBR

**目标**：同一场景三条曲线同图；高丢包下 BBR 吞吐 ≥ Reno 的 2×。

**前置**：L5-1；guest 内需可切换拥塞算法（`net.ipv4.tcp_available_congestion_control`
应含 `cubic reno`，BBR 需 `tcp_bbr` 模块）。

**怎么做**：

```bash
make up TOPO=dumbbell
# 场景 A：干净链路（1% 随机丢包模拟无线误码）
for algo in reno cubic bbr; do
  ssh guest-b "sysctl -w net.ipv4.tcp_congestion_control=$algo"
  python tool/wire.py --link R1-R2 --rate 10mbit --delay 20ms --queue 200 \
      --loss 1% --seed 42 --pcap /tmp/l52_$algo.pcap &
  ssh guest-b "iperf3 -c 10.0.0.2 -t 60 -J" > /tmp/iperf_$algo.json
done
# 你自己的栈：三种算法各跑一遍
for algo in reno cubic bbr; do
  python labs/l5-02-algos/src/send.py --algo $algo --host 10.0.0.1 --port 9500 \
      --seconds 60 --trace /tmp/my_$algo.csv
done
python labs/l5-02-algos/src/plot.py --in /tmp/my_reno.csv,/tmp/my_cubic.csv,/tmp/my_bbr.csv \
    --out /tmp/three.png
python labs/l5-02-algos/src/check.py --loss 1%   # 断言 bbr/reno >= 2.0
```

**关键代码**：

```python
import math

class Cubic:
    """RFC 9438。W(t) = C*(t-K)^3 + W_max，单位 MSS；t 单位秒。"""
    C, BETA = 0.4, 0.7

    def __init__(self):
        self.w_max = 0.0
        self.k = 0.0
        self.t0 = 0.0                     # 本轮起点（= 丢包时刻）
        self.cwnd = 10.0
        self.epoch_start = None

    def _cbrt_seconds(self):
        return ((self.w_max * (1 - self.BETA)) / self.C) ** (1.0 / 3.0)

    def on_loss(self, flight_mss: float, t: float):
        self.w_max = flight_mss
        self.cwnd *= self.BETA            # beta=0.7，比 Reno 的 0.5 温和
        self.k = self._cbrt_seconds()
        self.epoch_start = t
        return self.cwnd

    def target(self, t: float) -> float:
        """任意时刻的目标窗口（CUBIC 曲线值）。"""
        if self.epoch_start is None:
            return self.cwnd
        dt = t - self.epoch_start
        return self.C * (dt - self.k) ** 3 + self.w_max

    def on_ack(self, t: float, rtt: float, acked_mss: float = 1.0):
        # 实际 Linux 实现用 (目标 - cwnd) / cwnd 的比例增长，这里给等价骨架
        w_target = self.target(t)
        self.cwnd += (w_target - self.cwnd) / self.cwnd * acked_mss
        self.cwnd = max(self.cwnd, 2.0)   # 下限 2 MSS，避免 TCP friendliness 退化
        return self.cwnd

class BBR:
    """简化骨架：只保留 BtlBw × RTprop 与 PROBE_BW 的 8 相位。"""
    GAINS = [1.25, 0.75] + [1.0] * 6
    CWND_GAIN, STARTUP_GAIN = 2.0, 2.89

    def __init__(self):
        self.btlbw = 0.0                  # 字节/秒
        self.rtprop = None                # 秒
        self.phase = 0
        self.state = "STARTUP"

    def on_ack(self, delivery_rate: float, rtt: float, acked_bytes: int):
        # 10 轮窗口内的最大值 / 10s 内的最小值
        self.btlbw = max(self.btlbw, delivery_rate)
        self.rtprop = rtt if self.rtprop is None else min(self.rtprop, rtt)
        gain = self.GAINS[self.phase] if self.state == "PROBE_BW" else self.STARTUP_GAIN
        # 每 8 个 ACK 前进一个相位（真实实现按 RTprop 计时）
        self.phase = (self.phase + 1) % 8
        pacing_rate = gain * self.btlbw
        self.cwnd = self.CWND_GAIN * self.btlbw * (self.rtprop or 0.001) + acked_bytes
        return pacing_rate, self.cwnd

def mathis_throughput(mss=1460, rtt=0.040, p=0.01):
    """Mathis 1997: BW = 1.22*MSS/(RTT*sqrt(p))，返回 bit/s。"""
    return 1.22 * mss / (rtt * math.sqrt(p)) * 8
```

**验收**：`python labs/l5-02-algos/src/check.py --loss 1%` 输出
`reno=3.4Mbit/s cubic=5.1Mbit/s bbr=9.2Mbit/s  bbr/reno=2.7 PASS (>=2.0)`；
`/tmp/three.png` 三条曲线同一坐标轴，BBR 的曲线在 1% 丢包下**没有锯齿**
（因为它不看丢包），Reno/CUBIC 明显锯齿。

**常见坑**：

- 没装 BBR 模块：`sysctl -w net.ipv4.tcp_congestion_control=bbr` 报
  `setting key ... : No such file or directory`；先 `modprobe tcp_bbr`
  并检查 `sysctl net.ipv4.tcp_available_congestion_control`。
- 用 `tc netem loss 1%` 但队列设成 `limit 1000`：丢包是随机的，
  Reno 看到 1% 丢包会折半再折半——此时你测的是 Mathis 公式而不是队列动态。
  要分清"随机丢包"与"队列溢出丢包"：`tc -s qdisc show dev eth0` 里
  `dropped` 计数只有后者会涨。
- 把三种算法跑在不同 seed / 不同 background flow 上：曲线不可比。
  必须固定 `--seed 42`、同一拓扑、同一 `wire.py` 参数。

### L5-3 三种损伤

**目标**：分别构造丢包型 / 时延型 / 带宽型损伤，实测每种下谁赢，产出判定规则表。

**前置**：L5-2。

**怎么做**：

```bash
make up TOPO=dumbbell
# 损伤 1：丢包型（随机误码，队列不深）
python tool/wire.py --link R1-R2 --rate 100mbit --queue 50 --delay 20ms --loss 2% &
# 损伤 2：时延型（深队列 + 周期性突发，几乎不丢包）
python tool/wire.py --link R1-R2 --rate 100mbit --queue 400 --delay 20ms --burst 20/200ms &
# 损伤 3：带宽型（瓶颈速率每 5s 在 100/20 Mbit/s 之间跳变）
python tool/wire.py --link R1-R2 --rate 100mbit:20mbit --rate-period 5s --delay 20ms &
# 每种损伤下跑 3 个算法 × 60s
python labs/l5-03-damage/src/matrix.py --out /tmp/damage_matrix.md
```

**关键代码**：

```python
import statistics

SCENARIOS = {
    "loss":   dict(rate="100mbit", queue=50,  loss="2%",  delay="20ms"),
    "delay":  dict(rate="100mbit", queue=400, loss="0",   delay="20ms", burst="20/200ms"),
    "bw":     dict(rate="100mbit:20mbit", rate_period="5s", queue=200, delay="20ms"),
}
ALGOS = ["reno", "cubic", "bbr"]

def run_all(runner) -> dict:
    """runner(scenario, algo) -> dict(tput_mbps, p50_ms, p99_ms, retx_ratio)"""
    out = {}
    for sc, params in SCENARIOS.items():
        for algo in ALGOS:
            r = runner(sc, algo, **params)
            out[(sc, algo)] = r
    return out

def winner(res: dict, sc: str) -> str:
    """按吞吐优先、时延次优的规则选赢家。"""
    cands = [(a, res[(sc, a)]) for a in ALGOS]
    cands.sort(key=lambda x: (-x[1]["tput_mbps"], x[1]["p99_ms"]))
    return cands[0][0]

def render_table(res: dict) -> str:
    lines = ["| 损伤 | reno | cubic | bbr | 赢家 | 判据 |",
             "|---|---|---|---|---|---|"]
    for sc in SCENARIOS:
        cells = [f'{res[(sc,a)]["tput_mbps"]:.1f}Mbps/'
                 f'{res[(sc,a)]["p99_ms"]:.0f}ms' for a in ALGOS]
        w = winner(res, sc)
        crit = {"loss": "丢包是假信号 -> BBR",
                "delay": "延迟是主信号 -> CoDel+CUBIC",
                "bw": "带宽跳变 -> BBR 收敛快"}[sc]
        lines.append(f"| {sc} | " + " | ".join(cells) + f" | {w} | {crit} |")
    return "\n".join(lines)

def jain(xs):
    return sum(xs) ** 2 / (len(xs) * sum(x * x for x in xs))

def summarize(pcap_rows):
    """从 pcap 里算吞吐/时延分布，用于上面 runner 的实现。"""
    tp = [r["bytes"] * 8 / 1e6 for r in pcap_rows if r["dir"] == "down"]
    rtts = sorted(r["rtt_ms"] for r in pcap_rows if "rtt_ms" in r)
    return dict(tput_mbps=statistics.mean(tp),
                p50_ms=rtts[len(rtts) // 2] if rtts else 0,
                p99_ms=rtts[int(len(rtts) * 0.99)] if rtts else 0,
                retx_ratio=sum(1 for r in pcap_rows if r.get("retx")) / max(1, len(pcap_rows)))
```

**验收**：`python labs/l5-03-damage/src/matrix.py` 生成
`/tmp/damage_matrix.md`，其中 `loss` 行满足 `bbr >= 2 * reno`
（2% 丢包、RTT 20 ms：Reno 理论 2.5 Mbit/s，实测应 < 4 Mbit/s）；
`delay` 行满足"无 AQM 时 p99 时延 > 300 ms"（queue=400 包 × 1500 B /
100 Mbit/s ≈ 48 ms，加 `burst` 后累积）；`bw` 行满足 BBR 的收敛时间
< 2 s，CUBIC > 10 s。

**常见坑**：

- 三种损伤用同一 `queue` 参数：`queue=50` 时深缓冲场景根本不存在，
  "时延型"实验测不出 bufferbloat。必须按 BDP 设置：
  `queue_bytes ≈ 0.1 BDP`（浅）/ `1–10 BDP`（深）。
- `wire.py --rate-period` 用固定相位，三条流看到同一跳变时刻：会被
  误判为"BBR 收敛快"其实是同步效应。必须给每条流不同相位（`--seed` 不同）。
- 忘了记录重传率：丢包型下 BBR 的 `retx_ratio` 可能不降（因为 BBR 不 重传
  未丢的包也可能因探测定丢包），只看吞吐会误判。

### L5-4 AQM 与 ECN

**目标**：实现 RED 与 CoDel，ECN 标记而非丢弃；CoDel 下排队时延 P99 < 10 ms 且吞吐不降。

**前置**：L5-1、L5-3。Linux guest（`tc` 需要），或 `wire.py --aqm codel`。

**怎么做**：

```bash
# 对照组：无 AQM 的 FIFO，深缓冲
ssh guest-b 'tc qdisc del dev eth0 root 2>/dev/null'
ssh guest-b 'tc qdisc add dev eth0 root handle 1: tbf rate 100mbit burst 32kb latency 500ms'
ssh guest-b 'tc qdisc add dev eth0 parent 1:1 handle 10: bfifo limit 8mb'   # 400ms 缓冲
ssh guest-b 'ping -c 100 -i 0.05 10.0.0.2 | tail -2'      # p99 ~ 400ms
# 实验组：FQ-CoDel
ssh guest-b 'tc qdisc replace dev eth0 root fq_codel target 5ms interval 100ms ecn'
ssh guest-b 'tc qdisc show dev eth0'
ssh guest-b 'iperf3 -c 10.0.0.2 -t 30 --json' > /tmp/codel_tput.json
ssh guest-b 'ping -c 200 -i 0.02 10.0.0.2' > /tmp/codel_ping.txt
python labs/l5-04-aqm/src/check.py --ping /tmp/codel_ping.txt --tput /tmp/codel_tput.json
# RED 对照
ssh guest-b 'tc qdisc replace dev eth0 root red limit 100kb min 5kb max 20kb avpkt 1000 \
    burst 5 probability 0.02 ecn'
```

**关键代码**：

```python
import math, time
from collections import deque

class CoDel:
    """RFC 8289。sojourn = 出队时刻 - 入队时刻。target=5ms, interval=100ms。"""
    def __init__(self, target=0.005, interval=0.100):
        self.target = target
        self.interval = min(interval, 5 * target) if False else interval
        self.q = deque()                       # (enqueue_ts, pkt)
        self.first_above = None                # 本周期内第一次 sojourn > target 的时刻
        self.next_drop = 0.0
        self.count = 1

    def enqueue(self, pkt, now=None):
        self.q.append(((now or time.monotonic()), pkt))

    def dequeue(self, now=None):
        now = now or time.monotonic()
        if not self.q:
            self.first_above = None            # 空队列 -> 重置（避免惩罚空闲后的突发）
            self.count = 1
            return None, "empty"
        ts, pkt = self.q.popleft()
        sojourn = now - ts
        if sojourn < self.target or len(self.q) <= 1:
            self.first_above = None
            return pkt, "ok"
        if self.first_above is None:
            self.first_above = now             # 开始计时
        if now - self.first_above < self.interval:
            return pkt, "ok"                   # 还在观察窗口内，先放过
        # 进入 dropping 状态：间隔 = interval / sqrt(count)
        if now >= self.next_drop:
            self.count += 1
            self.next_drop = now + self.interval / math.sqrt(self.count)
            return pkt, "drop"                 # ECN 模式下改为 "mark"
        return pkt, "ok"

class RED:
    """RFC 8033 的 RED：EWMA 平均队列 + 线性概率。"""
    def __init__(self, min_pkts=5, max_pkts=15, max_p=0.02, w_q=0.002, limit=64):
        self.min_, self.max_, self.max_p, self.w_q, self.limit = \
            min_pkts, max_pkts, max_p, w_q, limit
        self.avg = 0.0
        self.q = deque()

    def enqueue(self, pkt, now=None):
        import random
        self.avg = (1 - self.w_q) * self.avg + self.w_q * len(self.q)
        if len(self.q) >= self.limit:
            return "drop"                      # 硬上限：尾丢弃
        if self.avg < self.min_:
            self.q.append(pkt); return "ok"
        if self.avg >= self.max_:
            return "drop"                      # 强制丢弃（或 ECN 标记）
        p = self.max_p * (self.avg - self.min_) / (self.max_ - self.min_)
        if random.random() < p:
            return "drop"
        self.q.append(pkt)
        return "ok"

def ecn_mark(ip_hdr: bytearray) -> bytearray:
    """把 DSCP/ECN 字段的低 2 位设为 11 (CE)。前提：入口处是 ECT(0)=0b10 或 ECT(1)=0b01。"""
    tos = ip_hdr[1]
    ecn = tos & 0x03
    if ecn in (0x01, 0x02):                    # ECT -> CE
        ip_hdr[1] = (tos & 0xFC) | 0x03
    return ip_hdr

def p99(values):
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * 0.99))] if values else 0.0
```

**验收**：`python labs/l5-04-aqm/src/check.py` 输出
`fifo: p99=412ms tput=98.1Mbit/s` → `codel: p99=7.8ms tput=97.4Mbit/s PASS`
（时延降 52 倍、吞吐降 0.7%）；`tc -s qdisc show dev eth0` 中
`maxpacket`/`drop_next` 显示 CoDel 进入过 dropping 状态；
ECN 测试里 `tcpdump 'ip[1] & 3 == 3'` 能抓到 CE 标记的包且
`netstat -s | grep -i ecn` 的 `ECN` 计数 > 0。

**常见坑**：

- `tc qdisc add ... fq_codel` 报 `RTNETLINK answers: File exists`：
  已有 root qdisc，必须用 `replace` 而不是 `add`。
- RED 的 `min/max` 单位是**字节**（`min 5kb max 20kb`）还是包（`min 5 max 15`）？
  `tc` 的 `red` 用字节，Cisco 用包。填错量级（5 包 vs 5 KB）会让 RED 永不触发。
- CoDel 的目标设成 `target 50ms`：P99 必然 > 10 ms，验收失败。
  CoDel 的 `target` 应小于你愿意接受的最大排队时延，5 ms 是 RFC 8289 的建议起点。

### L5-5 多流公平性

**目标**：5 条同类流 Jain 指数 > 0.95；并测混合流（RTT 不同、算法不同）。

**前置**：L5-2、L5-4。

**怎么做**：

```bash
make up TOPO=dumbbell
python tool/wire.py --link R1-R2 --rate 50mbit --delay 20ms --queue 200 --seed 42 &
# 5 条同类流，错开 200ms 启动
for i in 0 1 2 3 4; do
  ssh guest-b "iperf3 -c 10.0.0.$((i+2)) -t 60 -p 960$i --json" > /tmp/f$i.json &
  sleep 0.2
done
wait
python labs/l5-05-fairness/src/jain.py --in /tmp/f0.json,/tmp/f1.json,/tmp/f2.json,/tmp/f3.json,/tmp/f4.json
# 混合流：2 条 RTT=20ms + 2 条 RTT=100ms + 1 条 BBR
python labs/l5-05-fairness/src/mixed.py --out /tmp/fair_mixed.md
```

**关键代码**：

```python
import json, sys

def jain(xs):
    """Jain 公平性指数。1 = 完全公平，1/n = 一条流吃掉全部。"""
    if not xs or any(x < 0 for x in xs):
        raise ValueError("需要非负吞吐数组")
    s = sum(xs)
    return (s * s) / (len(xs) * sum(x * x for x in xs))

def load_iperf(path):
    with open(path) as f:
        d = json.load(f)
    return d["end"]["sum_received"]["bits_per_second"] / 1e6      # Mbit/s

def main(paths):
    tp = [load_iperf(p) for p in paths]
    j = jain(tp)
    print("throughput(Mbit/s): " + ", ".join(f"{x:.2f}" for x in tp))
    print(f"total={sum(tp):.2f} jain={j:.4f} "
          f"{'PASS' if j > 0.95 else 'FAIL'} (threshold 0.95)")
    print(f"max/min ratio={max(tp)/min(tp):.2f}")
    return 0 if j > 0.95 else 1

def check_rtt_unfairness(tp_by_rtt: dict) -> str:
    """RTT 不公平的定量结论：AIMD 下 tput ~ 1/RTT^2。"""
    rows = []
    for rtt, tp in sorted(tp_by_rtt.items()):
        rows.append(f"RTT={rtt}ms tput={tp:.2f}Mbit/s")
    return " | ".join(rows)

if __name__ == "__main__":
    paths = sys.argv[sys.argv.index("--in") + 1].split(",")
    sys.exit(main(paths))
```

**验收**：`python labs/l5-05-fairness/src/jain.py --in ...` 输出
`total=48.6 jain=0.9723 PASS` 且 `max/min ratio=1.14`；
混合流实验里，同类 5 流（同 RTT、同算法）J > 0.95，
而"2 条 RTT=20ms + 2 条 RTT=100ms 的 CUBIC"应给出 J ≈ 0.6–0.75，
**并且报告里必须明确写出这个数字**——它是 RTT 不公平的实测证据。

**常见坑**：

- 5 条流在同一台 guest 上跑：它们共享同一个内核栈的 `cwnd` 与 CPU，
  `iperf3` 互相抢 CPU 而不是抢带宽，J 会虚高。必须 1 流 1 VM
  （`topologies/dumbbell.yaml` 提供 4 个 leaf，需要时可扩到 6 个）。
- 流启动时刻不同（相差 30 s）：稳态观测窗口不足，早启动的流已经收敛，
  J 虚高。必须等到所有流都进入稳态（≥ 5 个 RTT 且持续 30 s）再取 20 s 平均。
- 只测同类流就宣布"公平"：BBR vs CUBIC 的混合场景 J 会掉到 0.6 以下，
  这是 L5 最重要的结论之一，必须测（见 1.6）。

## 4. 这一层最容易搞错的 7 件事

1. **以为 QEMU 会自动提供拥塞反馈**。`-netdev socket` 是内存直传，
   不限速、不建队列、不丢包。没有 `wire.py --rate` 或 `tc`，你测的是
   "内存拷贝速度"，cwnd 只会涨到 rwnd 上限。
2. **混淆"随机丢包"与"队列溢出丢包"**。前者对 Reno/CUBIC 是灾难（Mathis 公式
   `1/sqrt(p)`），对 BBR 无影响；后者才是它们要响应的真信号。
   `tc -s qdisc` 的 `dropped` 只统计后者。
3. **以为窗口越大吞吐越高**。超过 BDP 的部分只增加排队时延
   （10 Mbit/s × 20 ms 的 BDP 只有 25 kB ≈ 17 MSS）。
4. **以为缓冲区越大越好**。2 MB 缓冲 @ 40 Mbit/s = 400 ms 排队时延，
   吞吐不变而交互性崩溃。超过 100 ms 就必须上 AQM。
5. **以为 CUBIC 的 `K` 与 RTT 无关就"完全公平"**。它缓解了 RTT 不公平
   （`cwnd ∝ 1/RTT` 变成时间函数），但混合 BBR 时仍会被系统性压制。
6. **以为 RED 的 `max_p=0.02` 是"2% 丢包"**。它是**概率上限**，
   只在平均队列接近 `max` 时达到；实际丢包率取决于流的到达率与 `w_q`。
7. **以为 ECN 能"零丢包"**。ECN 只替代**AQM 的主动丢弃**；
   硬上限（队列真满）依然要丢。而且路径上任一设备清掉 ECE
   就会让协商失败（Linux `tcp_ecn=1` 自动回退到丢包）。

## 5. 参考

- RFC 5681 — TCP Congestion Control（慢启动/拥塞避免/快速重传/快速恢复的规范定义）
- RFC 6928 — Increasing TCP's Initial Window（`initcwnd = 10 MSS`）
- RFC 9438 — CUBIC for Fast and Long-Distance Networks（`W(t)=C(t-K)^3+W_max`）
- RFC 8289 — Controlled Delay Active Queue Management（CoDel，`target=5ms` / `interval=100ms`）
- RFC 8033 — Proportional Integral Controller Enhanced (PI2) AQM（含与 RED/CoDel 的对比）
- RFC 8290 — Flow Queue CoDel (FQ-CoDel)（1024 流哈希 + 轮转）
- RFC 3168 — The Addition of ECN to IP（ECT/CE 标记与 ECE/CWR 协商）
- RFC 2309 — Recommendations on Queue Management and Congestion Avoidance（RED 的推荐背景）
- RFC 9701 — Framework and Requirements for AQM（缓冲 > 100 ms 需 AQM 的规则依据）
- RFC 8899 — Packetization Layer Path MTU Discovery（与 L5 的 MSS/窗口衔接）
- V. Jacobson, "Congestion Avoidance and Control", SIGCOMM 1988（AIMD 与自时钟的奠基论文）
- V. Jacobson, K. Nichols, K. Poduri, "RED in a Different Light"（未正式发表，RED 的动机）
- S. Floyd, K. Fall, "Promoting the Use of End-to-End Congestion Control in the Internet", IEEE/ACM ToN 1999（RTT 不公平 `∝1/RTT^2`）
- M. Mathis, J. Semke, J. Mahdavi, T. Ott, "The Macroscopic Behavior of the TCP Congestion Avoidance Algorithm", CCR 1997（`1.22*MSS/(RTT*sqrt(p))`）
- N. Cardwell, Y. Cheng, C. S. Gunn, S. H. Yeganeh, V. Jacobson, "BBR: Congestion-Based Congestion Control", ACM Queue 2016 / CACM 2017（`BtlBw × RTprop`）
- J. Gettys, K. Nichols, "Bufferbloat: Dark Buffers in the Internet", CACM 2012（400 ms 排队现象）
- D. Wischik et al., "CUBIC vs BBR" 相关 ICCRG 讨论与 BBR 部署测量（共存公平性 4:1 的观测来源）
- R. Jain, D. Chiu, W. Hawe, "A Quantitative Measure of Fairness...", DEC TR-301, 1984（Jain 指数）
- W. R. Stevens, *TCP/IP Illustrated, Volume 1*（2011，第 2 版）§16（拥塞控制全景）
