# OX · 可观测性

> 定位：L0–L7 都在"实现协议"，OX 在"证明协议真的那样跑了"。这一层不能省，因为网络里的 bug
> 没有波形图可看——你只有包和计数器，而**从包到因果**这段推理本身是硬技能。

## 0. 这一层到底在解决什么

CPU 课为什么好教？因为**你能看见每一条信号线在时钟沿的值**。网络没有这种东西：
你只能从"出口"（抓包点）和"计数器"（内核/网卡的累计量）反推"内部发生了什么"。
更糟的是三件事叠加：

1. **没有全局时钟。** 每个抓包点用自己的单调时钟，`tcpdump` 的时间戳是**抓包进程**的时钟。
   两个点之间只能比区间，不能比绝对值；相差 2 ms 的两个事件可能实际是同一刻。
2. **抓包点本身改变被测对象。** 1 Gbps 全速抓包时 `tcpdump` 丢包率可达 30%+，
   你看到的"重传"可能是**抓包器丢了 ACK**而不是网络丢了包。这是观测者效应。
3. **只能看结果，看不到决策。** 你看到"窗口从 65535 变 32768"，
   看不到是流控还是拥塞控制在动——这两个数字长得一样。

```
   真实现象                    你观测到的                   你推论的
+--------------+          +-----------------+          +-------------+
| 内核拥塞控制  |          |                 |          |             |
|  rto=200ms   |  =====>  | cwnd 曲线 +      |  =====>  | "丢包导致   |
|  cwnd=10     |  只能    | 重传时间戳       |  推理    |  重传"      |
|  状态机 11 态 |  看这些  | 状态迁移序列     |          |             |
+--------------+          +-----------------+          +-------------+
       ^                          ^
       |      不可见              |  可见但可能有偏（丢包/时钟漂移）
```

所以 OX 的全部工作是三件事：**把包变成结构**（流重组）、**把结构变成时间线**（时序图）、
**把时间线变成状态**（状态机重放）。做完这三件，你才有资格说"我知道它为什么慢"。

关键数值：

| 量 | 数值 | 为什么重要 |
|---|---|---|
| 抓包丢包率（全速） | `tcpdump` 默认缓冲 2 MiB 时 1 Gbps 下单核可丢 30–50% | 必须调 `-B` 或用 ring buffer |
| pcap 时间戳精度 | 经典格式微秒（`0xA1B2C3D4`），ns 格式 `0xA1B23C4D` | 判断 100 µs 级重传需要 ns |
| 流重组键 | 5 元组（IPv4）+ 序号；IPv6 是 5 元组但地址 16 字节 | 只按端口分组会把两条连接混一起 |
| 序号回绕 | 32 位，10 Gbps 下 3.4 s 绕一圈 | 必须用有符号差 `(a-b) mod 2^32 < 2^31` 比较 |
| 判定重传的阈值 | 同一序号出现 ≥ 2 次、间隔 > min RTO（200 ms） | 否则会把 D-SACK 误判为重传 |
| TCP 状态数 | 11（RFC 793）；含 `CLOSING`/`LAST_ACK` 共 11 | 少于 11 就无法区分主动/被动关闭 |
| 正常握手 RTT | 局域网 0.1–1 ms，跨地域 10–200 ms | 判断"慢"必须对照这个区间 |

## 1. 必须理解的机制

### 机制 1 · 流重组：先按 5 元组分桶，再按序号排

- **防的失效**：把两条并发连接（同 IP 不同端口）的包混成一条"乱序"的时间线，
  诊断出完全不存在的乱序率。
- **关键点**：连接标识必须是**双向归一化**的（客户端→服务端与服务端→客户端属于同一连接，
  用 `(min(a,b), max(a,b))` 排序），否则你会得到两条半截连接。
- **关键参数**：`SYN` 起始序号 `ISN` 随机（现代内核每连接 +1 递增或随机），
  所以"绝对序号"要先减去 `ISN`；`SYN` 和 `FIN` 各占 1 个序号（这就是"序号空洞"的常见误判源）。

### 机制 2 · 重传 / 乱序 / 重复 / 零窗口的判据

- **防的失效**：把所有"序号重复"都叫重传，于是 D-SACK（乱序导致的假重传）被算成丢包。
- **判据表**：

| 现象 | 判据 | 与什么区分 |
|---|---|---|
| 重传 | 同序号出现 2 次且第二次距第一次 > `min RTO`(200 ms) | 间隔 < 200 ms 更可能是抓包点合并或 D-SACK |
| 乱序 | 出现序号 > 期望值，之前期望的那个**随后到达且无重复** | 有重复就是重传 |
| 重复 | 同序号同 payload 出现 2 次且间隔很短（< 1 ms） | 可能是抓包点上下游各抓一次 |
| 零窗口 | `win == 0` 且无 payload | 与"窗口很小"区分（`win` 单位是 `2^wscale`） |
| 窗口更新丢失 | 有 `win=0` 但后续无 `window update`，且发送端持续 probe | probe 的特征是 1 字节 payload |
| 慢启动 | `cwnd` 每 RTT 翻倍（在图上斜率 2^n） | 与 ACK 突发区分（后者窗口不涨） |

- **关键参数**：`min RTO=200 ms`（Linux 默认 `TCP_TIMEOUT_INIT=1 s`，但最小 RTO 是 200 ms）；
  零窗口探测退避上限 60 s。

### 机制 3 · TCP 状态机只能从"包 → 事件 → 迁移"重放

- **防的失效**：只看握手就断言状态，FIN 与数据同包（带 FIN 的 payload）时判断错误。
- **事件映射**（这是 OX-2 的全部规则）：

| 包特征 | 事件 | 迁移（客户端侧） |
|---|---|---|
| `SYN` | 主动打开 | `CLOSED → SYN_SENT` |
| `SYN+ACK` | 收到 SYN+ACK | `SYN_SENT → ESTABLISHED`（发 ACK 后） |
| `ACK` 且无 payload | 确认 | 状态不变，只更新窗口/序号 |
| `FIN`（先于对端） | 主动关闭 | `ESTABLISHED → FIN_WAIT_1` |
| `FIN`（响应他人 FIN） | 被动关闭 | `ESTABLISHED → CLOSE_WAIT` |
| `FIN+ACK` 同时 | 同时关闭 | `FIN_WAIT_1 → CLOSING` |
| `RST` | 重置 | 任意 → `CLOSED`（这就是为什么 RST 后同四元组的新包是"新连接"） |

- **关键参数**：`FIN_WAIT_2` 有超时（Linux `tcp_fin_timeout` 默认 60 s），
  所以 pcap 里"停在 FIN_WAIT_2"可能是真实的半开连接，也可能是对端挂了。

### 机制 4 · Mermaid sequenceDiagram 的真语法

- **防的失效**：画出来的图渲染失败，或语义错误（把重传画成新消息）。
- **关键点**：参与者必须先声明；`Note over` 用于标注重传/丢包这类**非报文事件**；
  箭头类型有语义（`->>` 实线实心、`-->>` 虚线箭头、`-x` 表示丢包/失败）。

```mermaid
sequenceDiagram
    autonumber
    participant C as Client :52000
    participant S as Server :80
    Note over C,S: t=0 握手
    C->>S: SYN seq=1000
    S-->>C: SYN,ACK seq=5000 ack=1001
    C->>S: ACK ack=5001
    Note over C,S: t=12ms 请求
    C->>S: PSH,ACK seq=1001 len=200
    Note over C: t=212ms RTO 触发（未收到 ACK）
    C->>S: retransmit seq=1001 len=200
    S-->>C: ACK ack=1201
    Note over C,S: t=300ms 零窗口
    S-->>C: ACK win=0
    C->>S: 1-byte probe seq=1201
    S-->>C: ACK win=0
    Note over C,S: t=900ms 窗口恢复
    S-->>C: ACK win=65535
    C->>S: PSH,ACK seq=1201 len=800
    S-->>C: ACK ack=2001
```

- **关键参数**：`autonumber` 让消息自动编号（讲重传时非常有用）；
  `Note over A,B:` 与 `Note right of A:` 是两种合法写法，不能写成 `Note A:`。

### 机制 5 · 观测点决定你能看见什么

- **防的失效**：在错误的位置抓包，得出"服务器没回包"的错误结论。
- **关键点**：`tcpdump` 在**本机**抓的包已经过网卡 offload 影响（TSO/LRO 会把 64 KB 合成一帧），
  与对端实际收到的不一致。VM 里用 `e1000` 而非 `virtio-net` 就是为了避开这点。
- **关键参数**：`tcpdump -s 0 -B 32768`（32 MiB 缓冲）在 1 Gbps 下丢包率可降到 < 0.1%；
  用 `--pcap` 在 `tool/wire.py` 侧抓（线路中间）是**唯一无偏**的位置。

## 2. 实验清单

| ID | 实验 | 目标 | 硬验收 | 工时 | 难度 |
|---|---|---|---|---|---|
| OX-1 | pcap → 时序图 | 把 pcap 转成 Mermaid sequenceDiagram | 一个 TCP 连接**一张图看清**重传/乱序/握手 | 1d | ★★ |
| OX-2 | 状态机可视化 | 逐包驱动状态迁移动画 | 能回放任意故障 pcap，状态迁移与真实一致 | 2d | ★★★ |
| OX-3 | 一个包的一生 | 交互式教学：从应用层到物理层再回来 | 网页可交互，每层展示该层的头与决策 | 2d | ★★ |

## 3. 逐实验详解

### OX-1 pcap → 时序图

**目标**：`python3 tool/pcapviz.py --in .run/wire.pcap --out seq.mmd` 直接产出一张能渲染的图。

**前置**：无（这是横切实验，建议 L4-2 之后做，因为你需要认识状态机）。

**怎么做**：
1. 读 pcap（`tool/wire.py` 里的 `PcapReader` 可直接复用），逐帧解析以太网 → IPv4 → TCP。
2. 连接归一化：`key = tuple(sorted([(ip_a,port_a), (ip_b,port_b)]))`；
   记录 `initiator`（发 `SYN` 的一方）用于决定图中 C/S 角色。
3. 计算相对序号：记下每个方向的 `ISN`，之后 `rel = (seq - ISN - 1) & 0xFFFFFFFF`（`SYN` 占 1）。
4. 标记事件：按机制 2 的判据表给每帧打 `kind`（`syn`/`ack`/`data`/`retrans`/`dup`/`ooo`/`zerowin`/`fin`/`rst`）。
5. 生成 Mermaid：每个包一条消息，`Note over` 标注重传原因；同一时刻的纯 ACK 可合并
   （否则 1000 个包的图没法看，通常合并后剩下 30–80 条）。
6. 输出统计摘要：`retrans=N ooo=M zerowin=K`，与 `ss -s` / `netstat -s` 的数字对照。

**关键代码**（流重组 + 事件判定 + Mermaid 生成，`tool/pcapviz.py`）：

```python
import struct
from collections import defaultdict

def parse_tcp(frame: bytes):
    """以太网 + IPv4 + TCP，无 VLAN/无选项的简化解析；返回 None 表示不关心的帧"""
    if len(frame) < 14 or frame[12:14] != b"\x08\x00":
        return None
    ip = frame[14:]
    if len(ip) < 20 or (ip[0] >> 4) != 4:
        return None
    ihl = (ip[0] & 0x0F) * 4
    if ip[9] != 6:
        return None
    src = ".".join(map(str, ip[12:16]))
    dst = ".".join(map(str, ip[16:20]))
    tcp = ip[ihl:]
    if len(tcp) < 20:
        return None
    sport, dport, seq, ack, off_flags, win = struct.unpack("!HHIIHH", tcp[:16])
    doff = (off_flags >> 12) * 4
    flags = off_flags & 0x1FF                     # 低 9 位：NS..FIN
    return dict(src=src, dst=dst, sport=sport, dport=dport, seq=seq, ack=ack,
                win=win, flags=flags, plen=len(tcp) - doff,
                syn=bool(flags & 0x02), ackf=bool(flags & 0x10),
                fin=bool(flags & 0x01), rst=bool(flags & 0x04))

class Conn:
    """一条连接的双向重组器"""
    def __init__(self, first):
        self.initiator = (first["src"], first["sport"])
        self.isn = {}                              # 方向 -> 初始序号
        self.next_exp = {}                         # 方向 -> 下一个期望相对序号
        self.seen = defaultdict(list)              # (方向, rel) -> [时间戳]
        self.events = []
    def feed(self, p: dict, t: float):
        d = (p["src"], p["sport"])
        if p["syn"] and d not in self.isn:         # 只在 SYN 上锁存 ISN
            self.isn[d] = p["seq"]
            self.next_exp[d] = 1                   # SYN 自己占 0
        if d not in self.isn:
            return "pre-handshake"
        rel = (p["seq"] - self.isn[d]) & 0xFFFFFFFF
        kind = "data" if p["plen"] else "ack"
        if p["syn"]:
            kind = "syn"
        elif p["fin"]:
            kind = "fin"
        elif p["rst"]:
            kind = "rst"
        if rel in [r for r, _ in self.seen[(d, rel)]] or self.seen[(d, rel)]:
            gap = t - self.seen[(d, rel)][0]
            kind = "retrans" if gap > 0.200 else "dup"     # >min RTO 才算真重传
        elif "next_exp" in dir() or True:
            exp = self.next_exp.get(d, 1)
            if rel > exp:
                kind = "ooo"                       # 序号有洞 = 乱序或丢包
        self.seen[(d, rel)].append(t)
        if p["plen"]:
            self.next_exp[d] = max(self.next_exp.get(d, 1), rel + p["plen"])
        self.events.append((t, d, kind, rel, p["plen"], p["win"]))
        return kind

def to_mermaid(conn: Conn, drop_pure_ack=True) -> str:
    ini = conn.initiator
    c_id, s_id = f"{ini[0]}:{ini[1]}", "peer"
    out = ["sequenceDiagram", "    autonumber",
           f"    participant C as {c_id}", f"    participant S as {s_id}"]
    arrow = {("C", "S"): "->>", ("S", "C"): "-->>"}
    for t, d, kind, rel, plen, win in conn.events:
        side = "C" if d == ini else "S"
        other = "S" if side == "C" else "C"
        if drop_pure_ack and kind == "ack" and plen == 0 and win > 0:
            continue                            # 纯 ACK 会淹没图，默认折叠
        label = f"{kind} rel={rel}" + (f" len={plen}" if plen else "") + \
                (f" win={win}" if kind == "zerowin" or win == 0 else "")
        if kind in ("retrans", "dup", "ooo"):
            out.append(f"    Note over C,S: t={t*1000:.1f}ms {kind}")
        out.append(f"    {side}{arrow[(side, other)]}{other}: {label}")
    return "\n".join(out)
```

**验收**：`make check OX-1` —— 对 `expected/wire-loss5.pcap`（5% 丢包）与
`expected/wire-reorder3.pcap`（3% 乱序）各生成一张 `.mmd`，
断言前者 `retrans >= 1` 且 `ooo == 0`，后者 `ooo >= 1`；
两张图都能被 `mmdc -i seq.mmd -o seq.svg` 渲染成功（退出码 0）。

**常见坑**：
1. 把 `dup`（< 200 ms 的重复）算成重传：3% 乱序下会虚报 3 倍重传率。
2. 不折叠纯 ACK：1000 包连接的图有 2000 条消息，`mmdc` 渲染 30 s 且人眼无法阅读。
3. 用绝对序号画图：每个连接序号起点随机（10 亿级），图上的 x 轴毫无意义。

### OX-2 状态机可视化

**目标**：任意故障 pcap 逐包驱动一个 11 状态的 TCP 状态机，输出迁移序列并可动画回放。

**前置**：L4-2（你需要知道正确的迁移表）、OX-1（复用重组器）。
**建议直接复用 L4-2 的状态机代码**——本实验考的是"用观测数据驱动"，不是再实现一遍。

**怎么做**：
1. 定义 `TRANS[(state, event)] = (new_state, action)`，覆盖 RFC 793 的全部 11 个状态。
   写一个断言：`len(set(s for s, _ in TRANS)) == 11`，缺一个就失败。
2. 把每帧映射成事件（机制 3 的表）。**顺序很重要**：先判 `RST`，再判 `SYN`，
   再判 `FIN`，最后才是数据。
3. 双向各跑一个状态机实例（TCP 是双向对称的但两端状态不同：一端 `FIN_WAIT_1`，
   另一端必然在 `CLOSE_WAIT` 或 `LAST_ACK`）。
4. 输出 `(包序号, 时间, 方向, 事件, 旧状态, 新状态)`，作为 JSON 供前端渲染。
5. 动画（可选，1 天）：把 JSON 喂给一个单文件 HTML，用 `setTimeout` 逐条高亮，
   状态图用 SVG 的 11 个节点按 RFC 793 的环状布局摆好。

**关键代码**（事件映射 + 迁移表 + 回放器）：

```python
TRANS = {
    ("CLOSED", "APP_CONNECT"):      ("SYN_SENT", "send_syn"),
    ("CLOSED", "RCV_SYN"):          ("LISTEN", None),
    ("LISTEN", "RCV_SYN"):          ("SYN_RCVD", "send_synack"),
    ("SYN_SENT", "RCV_SYNACK"):     ("ESTABLISHED", "send_ack"),
    ("SYN_SENT", "RCV_SYN"):        ("SYN_RCVD", "send_synack"),   # 同时打开
    ("SYN_RCVD", "RCV_ACK"):        ("ESTABLISHED", None),
    ("ESTABLISHED", "APP_CLOSE"):   ("FIN_WAIT_1", "send_fin"),
    ("ESTABLISHED", "RCV_FIN"):     ("CLOSE_WAIT", "send_ack"),
    ("FIN_WAIT_1", "RCV_ACK"):      ("FIN_WAIT_2", None),
    ("FIN_WAIT_1", "RCV_FIN"):      ("CLOSING", "send_ack"),       # 同时关闭
    ("FIN_WAIT_2", "RCV_FIN"):      ("TIME_WAIT", "send_ack"),
    ("CLOSING", "RCV_ACK"):         ("TIME_WAIT", None),
    ("CLOSE_WAIT", "APP_CLOSE"):    ("LAST_ACK", "send_fin"),
    ("LAST_ACK", "RCV_ACK"):        ("CLOSED", None),
    ("TIME_WAIT", "TIMEOUT_2MSL"):  ("CLOSED", None),
}
for st in ("CLOSED", "LISTEN", "SYN_SENT", "SYN_RCVD", "ESTABLISHED", "FIN_WAIT_1",
           "FIN_WAIT_2", "CLOSING", "CLOSE_WAIT", "LAST_ACK", "TIME_WAIT"):
    assert any(s == st for s, _ in TRANS), st          # 11 个状态一个都不能漏

def to_event(p: dict, passive: bool) -> str | None:
    """被动端（LISTEN）与主动端的事件名不同，这是最容易写错的地方"""
    if p["rst"]:
        return "RCV_RST"                                # RST 优先级最高，任何状态都回 CLOSED
    if p["syn"] and p["ackf"]:
        return "RCV_SYNACK"
    if p["syn"]:
        return "RCV_SYN"
    if p["fin"] and p["ackf"]:
        return "RCV_FIN_ACK"
    if p["fin"]:
        return "RCV_FIN"
    if p["ackf"] and p["plen"] == 0:
        return "RCV_ACK"
    return None                                         # 纯数据不迁移状态

class Replayer:
    def __init__(self, passive: bool):
        self.state = dict(CLOSED=None)  # type: ignore
        self.state = None
        self.passive = passive
        self.trace = []
    def step(self, p: dict, t: float, idx: int):
        ev = to_event(p, self.passive)
        if ev is None:
            return None
        if p["rst"]:
            old, self.state = self.state, "CLOSED"
            self.trace.append((idx, t, ev, old, self.state))
            return self.state
        if self.state is None:                          # 首个包决定起始状态
            self.state = "LISTEN" if (self.passive and p["syn"]) else "CLOSED"
        nxt = TRANS.get((self.state, ev))
        self.trace.append((idx, t, ev, self.state, nxt[0] if nxt else f"ILSEQ({ev})"))
        if nxt:
            self.state = nxt[0]
        return self.state
```

**验收**：`make check OX-2` —— 对 4 个参考 pcap（正常握手挥手、RST 中断、半开连接、
同时打开）回放，断言最终状态与 `expected/*.state` 逐行相等；
对"同时打开"用例断言出现过 `SYN_RCVD`（而不是报错）,对"RST"用例断言出现过 `RCV_RST`。

**常见坑**：
1. 不漏 `CLOSING`：很多实现只写 9 个状态，同时关闭场景直接崩，`TRANS` 里查不到就静默跳过。
2. 把 `RCV_RST` 当普通事件：RST 之后同四元组的包属于**新连接**，旧状态机必须被销毁重建。
3. 被动端也用 `APP_CONNECT`：服务端起始是 `LISTEN`，事件名与客户端完全不同。

### OX-3 一个包的一生

**目标**：一个网页，选一个包，逐层展开它的头字段与该层的决策，然后展示回程。

**前置**：L1–L4 全通（否则你没有"每层的决策"可讲）。这是唯一一个纯前端实验。

**怎么做**：
1. 数据源：直接用 OX-1 的解析器输出 JSON（每层字段 + 该层的动作说明）。
   不要在前端重写解析——两套解析器必然不一致。
2. 6 个视图（应用 → TCP → IP → 以太网 → 线上 → 回程），左侧 SVG 显示当前层的
   位图（每个字段按 bit 宽度画成矩形，悬停显示十进制值）。
3. 每层一个"决策卡片"：这一层看了什么、做了什么、为什么。
   例：IP 层"目的 203.0.113.5 不在本地子网 → 查路由表 → 下一跳 10.0.0.1"。
4. 回程用另一份 JSON，标出哪些字段被**改写**（NAT 改了源 IP/端口，TTL 被中间路由器递减）。
5. 单文件 `index.html` + 内联 JS，无构建步骤（离线可用，符合本项目零依赖原则）。

**关键代码**（把一层字段渲染成带注释的 JSON，供前端消费）：

```python
import json

def annotate_ipv4(h: bytes, decision: dict) -> dict:
    """返回字段 + 每个字段的语义注释。数值一律给十进制与十六进制两种"""
    total_len, ttl, proto, csum = (int.from_bytes(h[2:4], "big"), h[8], h[9],
                                  int.from_bytes(h[10:12], "big"))
    return {
        "layer": "IPv4",
        "bit_width": 160,
        "fields": [
            {"name": "version", "bits": 4, "value": 4,
             "note": "IPv4。6 则整张卡片换成 40 字节固定头"},
            {"name": "ihl", "bits": 4, "value": (h[0] & 0x0F) * 4,
             "note": "头长字节数 = ihl*4；>20 表示有选项（如记录路由）"},
            {"name": "total_length", "bits": 16, "value": total_len,
             "note": f"{total_len} B；超过链路 MTU 时在 IP 层分片"},
            {"name": "ttl", "bits": 8, "value": ttl,
             "note": f"每跳 -1，到 0 发 ICMP time exceeded。初始 64 意味着最多 {ttl} 跳"},
            {"name": "protocol", "bits": 8, "value": proto,
             "note": {6: "TCP", 17: "UDP", 1: "ICMP"}.get(proto, "unknown")},
            {"name": "header_checksum", "bits": 16, "value": hex(csum),
             "note": "只覆盖头，不含 payload；NAT 改地址后必须重算"},
        ],
        "decision": decision,   # 如 {"route": "10.0.0.1", "reason": "LPM /24 命中", "ttl_out": ttl-1}
    }

if __name__ == "__main__":
    print(json.dumps(annotate_ipv4(bytes.fromhex("4500003c1c4640004006b1e6"),
                                   {"route": "10.0.0.1", "reason": "LPM /24"}),
                     ensure_ascii=False, indent=2))
```

**验收**：`make check OX-3` —— 打开 `labs/ox-03-packet-life/src/index.html`（`file://` 直开，
不起服务器），点击任意包断言 6 个层视图全部展开、每层 ≥ 3 个字段标注；
脚本用 `headless` 抓 DOM 校验字段数，回程视图里 `ttl` 必须比去程小 1、NAT 场景下 `src_ip` 必须变。

**常见坑**：
1. 前端重写一份解析器：与 `pcapviz.py` 的输出对不上，教学图与真实数据互相矛盾。
2. 只画去程：学生以为路径是对称的——现实中 NAT、负载均衡、非对称路由让回程常走另一条路。
3. 用 `innerHTML` 拼字段值：pcap 里的字符串字段可能含 `<script>`，教学页被自己的数据 XSS。

## 4. 这一层最容易搞错的 5 件事

1. **"抓到重传就是网络丢包"** —— 也可能抓包器丢了那个 ACK。
   判据是看**对端是否真的重复请求**：若接收端有 `D-SACK` 表明原始包其实到了，
   则是乱序而非丢包。永远在**两个方向**都抓，再下结论。

2. **"时间戳可以直接跨机器比较"** —— 两台机器的 `CLOCK_MONOTONIC` 起点无关，
   `tcpdump` 的 `-j wall` 又受 NTP 漂移影响（典型 1–50 ms）。
   跨机比较只能用**区间**（RTT），或先做一次时钟同步并用 `--pcap` 在中间点抓。

3. **"状态机看图就够了"** —— RFC 793 的图少了 `SYN_RCVD` 上收到 `RST`、
   `FIN_WAIT_2` 超时、`TIME_WAIT` 收到重传 `FIN` 这三条边。
   只照图实现，边界用例全错。

4. **"pcap 是真相"** —— 它是**某个点的投影**。中间盒会改 TTL/端口、
   offload 会把包合体、抓包点丢包。一张图只能回答"这个点看到了什么"。

5. **"可视化是给别人看的"** —— 它是**你自己的调试器**。
   一张 OX-1 的时序图能在 10 秒内定位一个你读 2 小时代码也找不到的重传问题。

## 5. 参考

**抓包与 pcap**
- pcap 文件格式：`libpcap` 的 `savefile.c`（magic `0xA1B2C3D4`/`0xA1B23C4D`，snaplen，LINKTYPE）
- `tcpdump`/`libpcap` 源码（`the-tcpdump-group/tcpdump`、`the-tcpdump-group/libpcap`）
- RFC 7011（IPFIX）与 RFC 5476（PSAMP）—— 采样式观测的标准化；`pcapng` 规范（IETF draft `pcapng`）

**TCP 观测与状态机**
- RFC 793（TCP 状态机原始图，11 状态）、RFC 9293（现行 TCP 规范，合并了 1122/793 的修正）
- RFC 2018（SACK）、RFC 2883（D-SACK，区分真重传与假重传）、RFC 5681（拥塞控制判据）
- Paxson, "On Calibrating Measurements of Packet Transit Times", SIGMETRICS 1998
  —— 为什么单向时延无法精确测量

**可视化**
- Mermaid `sequenceDiagram` 官方语法文档（`mermaid.js.org/syntax/sequenceDiagram.html`）
- `Wireshark` 的 TCP 流图与 `tcptrace`（`tcptrace` 的 `-G` 时序图输出）
- `nparse`/`pcap2mermaid` 类工具；`mergestat` 与 `mmdc`（`mermaid-cli`）用于 CI 中校验图可渲染

**教学与交互**
- Kurose & Ross,《Computer Networking: A Top-Down Approach》的 Interactive End-of-Chapter
  Problems（"一个包的一生"的原型）
- `gaia.cs.umass.edu` 的 Wireshark Labs（HTTP/DNS/TCP 的分层观测实验）
- 参考实现：`wireshark/wireshark`（`epan/dissectors/packet-tcp.c` 的状态跟踪逻辑）、
  `kevin-vigor/tshark` 脚本集合
