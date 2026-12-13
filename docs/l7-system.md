# L7 · 系统层

> 定位：L6 的每台机器都假设"对面就是它自称的那台"。L7 去掉这个假设——**地址会变、网络会裂、
> 进程会停、节点会撒谎**。这一层不能省，因为它是唯一一层你要为"多数派还活着时系统仍然正确"付账。

## 0. 这一层到底在解决什么

L1–L6 解决的是"一台机器的栈对不对"。L7 解决的是"**当没有全局真相时，一群机器如何仍然给出一致的答案**"。

这里出现了一个在 L1–L6 从未有过的困难：**没有任何节点能看到全貌**。你的 NAT 网关只知道自己
的映射表，不知道对面 NAT 的超时时间；你的 Raft follower 只知道自己多久没收到心跳，不知道
leader 是挂了还是网络断了——这两件事从 follower 的视角**完全等价**。这个"不可区分性"（indistinguishability）
是 L7 所有算法的根源：你不能"检测"故障，你只能**超时**，然后按多数派裁决。

```
             一个 NAT 后面的世界，和它看不见的另一半
   internal            NAT gateway              internet
 10.0.0.2:51820   +------------------+      +------------------+
 10.0.0.3:51820 --| conntrack table  |----->|  2.2.2.2:41000   |
                  |  (过期就断)      |      |  3.3.3.3:52000   |
                  +------------------+      +------------------+
                    ^                          ^
                    |  只有这里可见            |  只有这里可见
                    +---- 两边都看不到对方的超时 ----
```

L7 的三个子问题，按"痛苦的来源"排序：

| 子问题 | 痛苦来源 | 典型数值 |
|---|---|---|
| NAT 穿透 | 映射表由网关单方维护且会静默老化 | 无流量 30 s–120 s 老化；TCP 8800 s |
| Overlay | 双方都不可达，需要**第三方**交换地址 | STUN 成功率约 80–90%，其余必须中继 |
| 分布式一致 | 无全局时钟，故障不可区分 | 选举超时 150–300 ms，心跳 50–100 ms |

关键数值（本层的"物理常数"）：

| 量 | 数值 | 为什么重要 |
|---|---|---|
| NAPT 表项空闲老化 | UDP 30–120 s、TCP 保持 7440 s（Linux `nf_conntrack_udp_timeout`） | 保活间隔必须显著小于它 |
| WireGuard 默认保活 | 25 s | 正好卡在 30 s 最小值之下 |
| 端口空间 | 65535，其中 Linux 默认 `ip_local_port_range` 32768–60999（28232 个） | 单 IP 最多约 2.8 万并发 NAT 会话 |
| DPDK 单包开销 | ~80 ns（≈ 0.8 mpps/核 @ 2 GHz 满流水） | 10 Mpps 需要 ≥ 12 核纯转发 |
| AF_PACKET 单包开销 | ~1–2 µs（≈ 0.5–1 mpps/核） | 比 DPDK 慢 12–25 倍 |
| io_uring 单包开销 | ~0.5–1 µs，`IORING_OP_RECV_ZC` 可降到 ~300 ns | 无 root 的最低开销路径 |
| OSPF 默认 hello | 广播网络 10 s，dead = 4×hello = 40 s | 收敛下界被它锁死 |
| BGP 默认 hold | 180 s（keepalive 60 s），但收敛靠 MRAI 定时器 | MRAI 30 s 让收敛以分钟计 |
| Raft 心跳 | 100 ms（典型），选举超时 150–300 ms（10–20×心跳） | 超时比错误会引发无谓选举 |
| Raft 提交 | 多数派确认即提交，5 节点可容忍 2 节点失效 | 脑裂在数学上不可能 |

## 1. 必须理解的机制

### 机制 1 · NAPT 是一个五元组 → 五元组的改写表

- **防的失效**：内网地址不可路由 → 必须把 (私网 IP, 端口) 换成 (公网 IP, 端口) 唯一化。
- **关键点**：映射方向有两套判决标准，**出向（outbound）看目的地址是否影响复用**，
  入向（inbound）看是否允许外部先发起。
- **关键参数**：Linux `nf_conntrack` 对 UDP 默认 `timeout=30 s`、
  `udp_timeout_stream=180 s`；NAT 端口分配倾向于**保留原端口**（port preservation），
  已被占用才另选。

四种 NAT 的分类（判据是**出向映射是否随目的地变化** + **入向过滤宽严**）：

```
                 出向映射随目的变?         入向包从哪来能通?
  Full Cone        否（端口固定）          任意外部地址+任意端口
  Restricted       否（端口固定）          只有"你曾发过包的 IP"，任意端口
  Port-Restricted  否（端口固定）          只有"你曾发过包的 IP:端口"精确匹配
  Symmetric        是（每个目的一个端口）  只有匹配已有会话，等价严格于上一种
```

Full Cone 打洞成功率最高（只需一方是 Full/Restricted 即可），Symmetric + Symmetric 必失败。

### 机制 2 · 用户态收包：四种方式的开销量级差 25 倍

- **防的失效**：内核协议栈每包 ~1.5–2 µs 且要过 sk_buff 分配/释放 → 10 Mpps 需要 20 核。
- **对比**：

| 方式 | 机制 | 单包开销 | 需要 root | 绕过内核栈 |
|---|---|---|---|---|
| `AF_PACKET` + `PACKET_MMAP` | 环形缓冲，仍是 sk_buff 路径的一部分 | 1–2 µs | 是（CAP_NET_RAW） | 部分 |
| `AF_XDP` | XDP 程序把包重定向到用户态 UMEM，零拷贝 | 300–600 ns | 是 | 是 |
| `DPDK` | `uio`/`vfio` 独占网卡，轮询收包，无中断 | ~80 ns | 是（+ Hugepages） | 完全 |
| `io_uring` | 提交/完成队列，批量 syscall | 500 ns–1 µs | 否（普通 socket 即可） | 否 |

- **关键参数**：轮询能到 80 ns 的代价是**一个核 100% 占用**。
  1 Gbps 线速下 64 B 小包只有 1.48 Mpps，DPDK 一核就够，AF_PACKET 需要 3 核。

### 机制 3 · STUN 打洞：三个人才能完成的双人握手

- **防的失效**：双方都不知道自己的公网映射（NAT 是单方维护的黑盒）。
- **三步**：`Binding Request` 到 STUN 服务器 → 拿到 `XOR-MAPPED-ADDRESS` → 通过信令
  （你的 signaling channel）把映射互相告诉 → **双方同时**向对方映射发包。
- **关键参数**：`Binding Request` 是 20 字节头 + `MAPPED-ADDRESS(0x0001)` /
  `XOR-MAPPED-ADDRESS(0x0020)`；`MAPPED-ADDRESS` 是明文（可被中间盒篡改，早期 ALG 问题来源），
  `XOR` 版本用 magic cookie `0x2112A442` 异或，用来穿透会改写 IP 的 ALG。
- **三种失败情况**：① 双方都是 Symmetric → 出向端口随目的地变，告诉对方的是错的；
  ② 一方 NAT 是"端点无关映射 + 端点相关过滤"且对方**从不回包**（需要 TURN 触发的假包）；
  ③ UDP 被完全封锁（企业网）→ 必须走 TCP/443 中继。

### 机制 4 · TURN 中继是兜底而非失败

- **防的失效**：打洞失败后连接彻底不可建立。
- **关键点**：中继的代价是**明文流量经过第三方** + 每包多一跳。
- **关键参数**：TURN `Allocate` 请求以 `LIFETIME` 默认 600 s 计；每次 `Refresh` 前必须续期；
  `CreatePermission` 绑定允许的 peer IP（默认 300 s）。

### 机制 5 · LSA / SPF 与 AS_PATH：两种完全不同的防环原理

- **OSPF 防环**：不是靠路径记录，而是靠**链路状态数据库全网同步 + Dijkstra 最短路径树**。
  所有路由器算出同一棵树 → 树无环。防的失效是"距离矢量在计数到无穷"。
- **BGP 防环**：靠 `AS_PATH` 显式记录，收到含本 AS 号的路由即丢弃（eBGP）。
  防的失效是 AS 间环路。iBGP 内靠 `ORIGINATOR_ID`/`CLUSTER_LIST` 防。
- **关键参数**：OSPF `LSRefreshTime=1800 s`、`MaxAge=3600 s`、SPF 触发后 `spf_delay=5 s`；
  BGP `MRAI=30 s`（同一前缀两次通告最小间隔）、`hold=180 s`、`ORIGIN` 优先级
  `IGP > EGP > INCOMPLETE`。

**为什么 BGP 收敛慢**（三个叠加的延迟源）：

```
 链路断开
   |
   | (1) 探测器发现：BFD 3×300ms=0.9s  /  无 BFD 则 hold 180s
   v
 撤销路由  --> (2) MRAI 30s：同一前缀的更新被攒批
   |
   v
 邻居收到  --> (3) best-path 计算 + RIB->FIB 下发（万级前缀时秒级）
   |
   v
 全网收敛：单前缀 30–60s；一次大规模抖动可达分钟级，因为要等 (2)+(3) 多轮
```

### 机制 6 · Raft 只能在多数派内产生真相

- **防的失效**：脑裂（两个 leader 同时提交）与已提交日志丢失。
- **关键点**：任期（term）是逻辑时钟；投票规则"term 更大 + 日志不比我旧（`(lastLogTerm, lastLogIndex)` 字典序）"；
  提交规则"多数派已复制**且**至少一条当前任期的日志被多数派确认"（后者是 Raft 论文 §5.4.2 的经典陷阱）。
- **关键参数**：选举超时 150–300 ms 随机（必须 ≫ 心跳 100 ms，避免分票）；
  5 节点容忍 2 节点失效；3 节点容忍 1 个。

**为什么脑裂不可能**：两个 leader 必须各自拿到 ⌈(n+1)/2⌉ 票，而 n 节点里两组多数派必然相交（抽屉原理）。
相交的那个节点在同一 term 只能投一次票，且会拒绝 term 更小的 `RequestVote`。

```
 n=5，两个"多数派"必然重叠至少 1 个节点：

   S1  S2  S3  S4  S5
   [---A---]         <- A 拿到 S1,S2,S3 = 3 票（多数派）
           [---B---]  <- B 想拿 S3,S4,S5，但 S3 已投给 A
   交集 = S3 --------^  -> B 最多 2 票，选举失败
```

### 机制 7 · 离散事件仿真的确定性 = 固定种子 + 稳定的事件排序

- **防的失效**：仿真结果不可复现 → 曲线对比毫无意义（同代码跑两次吞吐差 20%）。
- **关键点**：用 `heapq` 的 (time, seq) 二元组作优先级；`seq` 是单调递增计数器，
  保证同一时刻的事件按下标顺序处理，不依赖 Python 对象比较或字典顺序。
- **关键参数**：虚拟时钟不 sleep；单机可跑到 10^6 事件/秒；
  丢包/时延用 `random.Random(seed)` 单实例串行抽取（**不能每条流一个 RNG**，顺序不可控）。

## 2. 实验清单

| ID | 实验 | 目标 | 硬验收 | 工时 | 难度 |
|---|---|---|---|---|---|
| L7-1 | 用户态 NAT | NAPT + 端口映射 + 状态表老化 | 内网两台机同时访问外网，**端口不冲突**；状态表满时报错而非崩溃 | 2d | ★★★ |
| L7-2 | 用户态转发器 | 多队列收包 + 转发 + ACL | 10 万 pps 下零丢包；ACL 规则 100 条时延迟增加 < 50µs | 2d | ★★★ |
| L7-3 | Overlay 网络 | NAT 打洞 + 中继回退 + 密钥轮换 | 两个 NAT 后主机直连成功；打洞失败**自动回退中继**且 < 3s | 3d | ★★★★ |
| L7-4 | 路由协议 | OSPF-lite 或 BGP-lite，多 AS | 断一条链路，**收敛 < 10s**，无环路 | 3d | ★★★★ |
| L7-5 | Raft + 分区注入 | 实现 Raft，然后用 wire.py 切网 | 分区后少数派不可提交；恢复后**日志收敛且无脑裂** | 3d | ★★★★ |
| L7-6 | 离散事件仿真器 | 事件调度 + 协议插件 + 拓扑 DSL | 用你自己的仿真器复现 L5-2 的曲线，与真实 QEMU 结果同趋势 | 3d | ★★★★ |

## 3. 逐实验详解

### L7-1 用户态 NAT

**目标**：一个能把内网两台机同时 NAT 出去的转发器，映射表有老化、有上限、满了报错不崩。

**前置**：L3-3（分片与 MTU）、L4-1（UDP 校验和必须重算）。

**怎么做**：
1. 用 `make up TOPO=router` 起三台：WAN 侧 `10.0.0.1`（外网）、NAT 主机 `10.0.0.254`+
   内网 `192.168.1.1`、内网两台 `192.168.1.2/.3`。
2. 收包走 `AF_PACKET`（`socket(AF_PACKET, SOCK_RAW, htons(ETH_P_ALL))`），只处理 `ETH_P_IP`。
3. 出向：设 `(src_ip, src_port, dst_ip, dst_port, proto)` 为 key，查表；
   没有则分配公网端口（优先保留原端口，冲突则线性探测 `1024..65535`），
   写入 `(key → (public_ip, public_port))` 与反向键。
4. 改写 IP 源地址 + 端口，**重算 IP 头校验和**（必须，否则对端丢弃）；UDP 必须重算伪首部校验和，
   TCP 可增量更新（RFC 1624 的 `~(~HC + ~m + m')`）。
5. 入向：用 `(dst_port, proto)` 反查，改写回内网地址。
6. 老化：每条表项记 `last_seen`，每 1 s 扫一遍，UDP 超 30 s、TCP 保持 7440 s 删除。
7. 表满：拒绝新映射并返回 ICMP `type=3 code=1`（host unreachable）或直接丢包 + 计数器，
   **绝不覆盖活跃表项**（那会让已建连接静默中断）。

**关键代码**（映射表 + 端口分配 + 校验和）：

```python
import struct, time

class NaptTable:
    def __init__(self, public_ip, lo=32768, hi=60999, cap=28232):
        self.pub = public_ip
        self.range = (lo, hi)
        self.cap = cap
        self.fwd = {}    # (sip,sport,dip,dport,proto) -> (pip,pport)
        self.rev = {}    # (pport,proto,dip,dport)    -> (sip,sport)
        self.seen = {}   # fwd key -> monotonic 时间戳
        self.next_port = lo
        self.stat = dict(hit=0, alloc=0, evict=0, full=0)

    def lookup_out(self, sip, sport, dip, dport, proto, now):
        key = (sip, sport, dip, dport, proto)
        if key in self.fwd:
            self.seen[key] = now
            self.stat["hit"] += 1
            return self.fwd[key]
        if len(self.fwd) >= self.cap:
            self.stat["full"] += 1
            return None                      # 调用方丢包 + 计数，不覆盖活跃项
        port = self._alloc_port(proto, dip, dport)   # 先试保留原端口
        if port is None:
            self.stat["full"] += 1
            return None
        self.fwd[key] = (self.pub, port)
        self.rev[(port, proto, dip, dport)] = (sip, sport)
        self.seen[key] = now
        self.stat["alloc"] += 1
        return self.pub, port

    def _alloc_port(self, proto, dip, dport):
        lo, hi = self.range
        for _ in range(hi - lo + 1):                # 线性探测，跳过已占用
            p = self.next_port
            self.next_port = lo if p >= hi else p + 1
            if (p, proto, dip, dport) not in self.rev:
                return p
        return None

    def expire(self, now, udp=30.0, tcp=7440.0):
        dead = [k for k, t in self.seen.items()
                if now - t > (udp if k[4] == 17 else tcp)]
        for k in dead:
            pport, proto = self.fwd.pop(k)[1], k[4]
            self.rev.pop((pport, proto, k[2], k[3]), None)
            self.seen.pop(k, None)
            self.stat["evict"] += 1
        return len(dead)

def inet_checksum(data: bytes) -> int:
    """RFC 1071：16 位反码求和再取反；奇数长度补 0"""
    if len(data) % 2:
        data += b"\x00"
    s = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return ~s & 0xFFFF
```

**验收**：`make check L7-1` —— 内网两台各开 500 条并发 UDP + 500 条 TCP 会话，
断言公网侧观察到的 `(源端口)` 全局唯一（`ss -n` 或对端 pcap 计数），
且把 `cap` 调到 100 后再次压测进程退出码仍为 0（`stat["full"] > 0` 但不崩）。

**常见坑**：
1. 只改 IP 不改端口 → 两台内网机都从 40000 端口发起时映射冲突，第二个连接被静默覆盖。
2. 忘重算 UDP 校验和 → 内网通、外网全丢（因为伪首部含源 IP，地址变了校验和必错）。
3. 用 wall clock 老化但在 pcap 回放（`wire.py --replay`）下回放时间被压缩，表项瞬间全过期。

### L7-2 用户态转发器

**目标**：多队列收包 + 转发 + ACL，10 万 pps 零丢包，100 条 ACL 只加 < 50 µs。

**前置**：L7-1。这一实验的唯一难点是**开销**，功能本身很简单。

**怎么做**：
1. 选路径：`io_uring`（无 root，跨平台可退化）或 `AF_XDP`（最快，要 root）。
2. 多队列：`SO_REUSEPORT` + 每核一个线程/进程，每线程绑一个 RX 队列（`SO_INCOMING_CPU`）。
3. 转发路径零分配：预分配 `bytearray` 缓冲池（如 8192 × 2048 B），收包直接读进池槽。
4. ACL 用前缀树而不是线性表：`(src_ip/prefix, dst_port)` → 动作。
   线性 100 条 × 每包 = 100 次比较；LPM trie 是 32 次（IPv4）/128 次（IPv6）位比较。
5. 用 `sendmmsg`（一次系统调用发多个包）把 syscall 次数摊薄。
6. 测延迟：在包上打 `CLOCK_MONOTONIC` 时间戳（自定一个 8 字节 trailer），
   对端回显，统计 P50/P99。

**关键代码**（缓冲池 + LPM trie + 计时）：

```python
import time, socket, struct

class BufPool:
    """预分配，零 GC 压力；每槽 2048 B 足够一个 1500 MTU 帧"""
    def __init__(self, n=8192, size=2048):
        self.free = [bytearray(size) for _ in range(n)]
        self.size = size
    def get(self):
        return self.free.pop() if self.free else None    # None = 池枯竭，必须丢包并计数
    def put(self, b):
        if len(self.free) < 8192:
            self.free.append(b)

class ACL:
    """最长前缀匹配，用 dict 存 (prefix_len, net) -> action，从 /32 往下试"""
    def __init__(self):
        self.rules = {}                 # (net_int, plen) -> "allow"/"deny"
        self.deny_default = True
    def add(self, cidr, action):
        net, _, plen = cidr.partition("/")
        plen = int(plen)
        self.rules[(struct.unpack("!I", socket.inet_aton(net))[0], plen)] = action
    def check(self, ip: str) -> bool:
        v = struct.unpack("!I", socket.inet_aton(ip))[0]
        for plen in range(32, -1, -1):  # LPM：先找最长
            act = self.rules.get((v & (0xFFFFFFFF << (32 - plen)) & 0xFFFFFFFF, plen))
            if act is not None:
                return act == "allow"
        return not self.deny_default

def stamp(frame: bytearray, off: int):
    struct.pack_into("!Q", frame, off, time.monotonic_ns())   # 8 字节纳秒时间戳

def pps_loop(sock, pool, acl, sendmmsg, dur=10.0):
    n0, drops, t_end = 0, 0, time.monotonic() + dur
    while time.monotonic() < t_end:
        b = pool.get()
        if b is None:
            drops += 1
            continue
        n = sock.recv_into(b)
        if n < 34 or not acl.check(".".join(map(str, b[26:30]))):
            pool.put(b)
            drops += 1
            continue
        sendmmsg([b[:n]])                 # 实际用 socket.sendmsg 一次一个，或批量
        pool.put(b)
        n0 += 1
    return n0 / dur, drops
```

**验收**：`make check L7-2` —— 用 `tool/wire.py --rate 800000`（约 100 kpps @ 100 B）打 10 s，
断言转发计数 ≥ 99.9% 且 `drops == 0`；ACL 从 0 条加到 100 条，
断言 P99 延迟增量 < 50 µs（用时间戳统计）。

**常见坑**：
1. 每包 `bytes()` 拷贝一次：10 万 pps 下 GC 每秒 10 万次 → 延迟 P99 抖动 10 倍。
2. `SO_REUSEPORT` 的哈希按四元组，单流永远落一个队列：多队列只对多流有效，单流仍单核。
3. ACL 用 `ipaddress.ip_network` 每次构造对象：单个 `obj in net` 约 1 µs，100 条就 100 µs，直接超预算。

### L7-3 Overlay 网络

**目标**：两个 NAT 后的主机直连成功；失败自动回退中继且 < 3 s。

**前置**：L7-1（你需要理解映射表才能调试打洞）、L6-4（WireGuard 式数据面）。

**怎么做**：
1. 起双侧 NAT 拓扑：用 `topologies/dumbbell.yaml` 改造，
   两侧各一台 `L7-1` 的 NAT，中间一台公网 VM 跑你的 STUN + 中继。
2. 双方各发 `Binding Request`（20 B：`type=0x0001 | length | magic 0x2112A442 | tid 12B`）到 STUN，
   记录 `XOR-MAPPED-ADDRESS`。
3. 通过信令互换映射地址（最简单的信令就是"都往公网 VM 的 TCP 连接上报"）。
4. **同时**向对方映射发包（不要等对方，等待就输了：同时性是这个协议的全部）。
   每 200 ms 一次，最多 10 次。
5. 判据：收到对方的 `Binding Response` 或数据面第一个有效包 → 直连成立。
6. 3 s 未成立 → 切中继。中继路径下每包外面套一层（WireGuard 式的 `receiver_index` 改成中继会话 ID）。
7. 密钥轮换：每 120 s 重协商，两份密钥并存 30 s 重叠期（避免轮换瞬间丢包）。

**打洞成败对比图**（本层必须记住的一张图）：

```
 成功：至少一方是 Cone NAT（端点无关映射）
 ┌──────── NAT-A ────────┐                    ┌──────── NAT-B ────────┐
 │ 10.0.0.2:5000         │                    │ 10.0.0.3:6000         │
 │      │  == 202.1.1.1:40000 (固定)          │      │  == 203.2.2.2:41000
 └──────┼────────────────┘                    └──────┼────────────────┘
        │  (1) 双方都知道对方映射                   │
        │  (2) 同时向对方映射发包 = 在各自表里开洞  │
        ▼                                          ▼
   A 表: 入向允许 203.2.2.2:41000  ──────────►  B 表: 入向允许 202.1.1.1:40000
        │            UDP 直连成立                 │
        └──────────────  ≈ 1 个 RTT  ─────────────┘

 失败：双方都是 Symmetric NAT（端口随目的地变）
 ┌──────── NAT-A (Symmetric) ┐              ┌──────── NAT-B (Symmetric) ┐
 │ 出向到 STUN: 映射 40000   │              │ 出向到 STUN: 映射 41000   │
 │ 出向到 B  : 映射 40001 ← 不同！          │ 出向到 A  : 映射 41001 ←  │
 └───────────┬───────────────┘              └───────────┬───────────────┘
             │  A 往 B 的 41000 发包                    │
             │  B 的 NAT 只认 41001 ═══════ ✗ 丢弃      │
             ▼                                          ▼
  B 的表中入向允许的是 A 的 40001，而 A 实际从 40000 发出
                        ↓
             3 s 超时 -> 回退 TURN 中继（多一跳 ~20 ms）
```

**关键代码**（STUN 编解码 + 双侧同时打洞 + 回退计时）：

```python
import socket, struct, os, time

MAGIC = 0x2112A442
XOR_MAPPED = 0x0020
BIND_REQ, BIND_RESP = 0x0001, 0x0101

def stun_request(tid: bytes | None = None) -> bytes:
    return struct.pack("!HHI", BIND_REQ, 0, MAGIC) + (tid or os.urandom(12))

def parse_xor_mapped(pkt: bytes):
    """返回 (ip, port)；遍历 TLV，跳过不认识的属性"""
    i = 20
    while i + 4 <= len(pkt):
        atype, alen = struct.unpack("!HH", pkt[i:i + 4])
        if atype == XOR_MAPPED:
            fam = pkt[i + 5]
            port = struct.unpack("!H", pkt[i + 6:i + 8])[0] ^ (MAGIC >> 16)
            raw = bytes(b ^ ((MAGIC >> (24 - 8 * k)) & 0xFF)
                        for k, b in enumerate(pkt[i + 8:i + 12]))
            if fam == 0x01:
                return socket.inet_ntoa(raw), port
        i += 4 + alen + ((4 - alen % 4) % 4)   # 属性按 4 字节对齐，padding 不计入 alen
    return None

def punch(local: bytes, peer, deadline=3.0):
    """同时打洞：自己不断发，不等对方先发。返回 True=直连成立"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(local)
    s.settimeout(0.2)
    t_end = time.monotonic() + deadline
    while time.monotonic() < t_end:
        s.sendto(b"PUNCH" + os.urandom(8), peer)     # 触发对端 NAT 开洞
        try:
            data, src = s.recvfrom(2048)
            if src == peer or data.startswith(b"PUNCH"):
                return True                          # 直连成立，s 交给数据面
        except socket.timeout:
            continue
    return False                                     # 3 s 未通 -> 调用方切 TURN
```

**验收**：`make check L7-3` —— `topologies/dumbbell.yaml` 下两台内网机 `ping` 通对方 overlay IP
（延迟 ≈ 直连 RTT，比中继路径少一跳）；把两侧 NAT 都切 Symmetric 后重跑，
断言日志出现 `fallback=relay` 且从握手开始到中继可用的时长 < 3000 ms。

**常见坑**：
1. 等待策略写反（先等对方发）：双方都在等，3 s 后双双超时，成功率 0。
2. 只发一个包：NAT 过滤常需要"出向已开洞"才放行入向，单次发包可能丢；必须重复 ≤ 10 次。
3. 轮换密钥时立刻删旧密钥：轮换窗口内 arrive 的旧加密包全被丢，表现为周期性 100 ms 掉包。

### L7-4 路由协议

**目标**：OSPF-lite 或 BGP-lite，多 AS 拓扑，断链后收敛 < 10 s 且无环路。

**前置**：L3-4（最长前缀匹配与转发）。这一实验考的是**控制面**，转发面已经会了。

**怎么做（OSPF-lite，更容易达标）**：
1. 组播 `224.0.0.5`（`AllSPFRouters`）发 `Hello`，`hello=10 s`、`dead=40 s`。
2. 邻接建立后交换 `DD`（数据库描述）→ `LS Request` → `LS Update`，达到 `Full`。
3. 每台维护 LSDB，变更时泛洪新 LSA（带 `seq` 递增；`MaxAge=3600 s` 表示撤销）。
4. 用 Dijkstra 算 SPF 树，只为树上的下一跳装路由。
5. 断链：`dead=40 s` 太长，加 BFD（3 × 300 ms = 0.9 s）或把 `hello` 调到 1 s / `dead` 4 s。

**怎么做（BGP-lite，更能说明"为什么慢"）**：
1. 对每个 eBGP 邻居发 `OPEN`（`my AS`、`hold=180 s`）→ `KEEPALIVE` 每 60 s。
2. `UPDATE`：`withdrawn routes` + `path attributes(AS_PATH, NEXT_HOP, ORIGIN)` + `NLRI`。
3. **防环**：收到 `AS_PATH` 中含本 AS 号 → 直接丢弃该路由。
4. `MRAI=30 s`：同一前缀的更新攒批。这就是 BGP 慢的主因——单前缀收敛 ≥ 30 s。

**关键代码**（OSPF-lite 的 LSA + Dijkstra；BGP 的 AS_PATH 防环）：

```python
import heapq

def spf(lsdb: dict, root: str):
    """lsdb: {router_id: {neighbor_id: cost}} -> ({下一跳}, {距离})"""
    dist, prev = {root: 0}, {}
    pq = [(0, root)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist.get(u, 1 << 62):
            continue
        for v, w in lsdb.get(u, {}).items():
            nd = d + w
            if nd < dist.get(v, 1 << 62):   # 严格小于：等代价时保持先到者，结果确定
                dist[v], prev[v] = nd, u
                heapq.heappush(pq, (nd, v))
    # 回溯出第一跳（不是整条路径，转发只需要下一跳）
    nhop = {}
    for dst in dist:
        if dst == root:
            continue
        cur = dst
        while prev.get(cur) != root and cur in prev:
            cur = prev[cur]
        nhop[dst] = prev.get(cur, None) if cur != dst else dst
    return nhop, dist

def bgp_accept(my_as: int, as_path: list[int]) -> bool:
    """eBGP 防环：AS_PATH 出现本 AS 号即拒绝（RFC 4271 §9.1.2）"""
    return my_as not in as_path

def bgp_best(cands: list[dict]) -> dict | None:
    """BGP 决策是**有序**的属性链，不是加权和 —— 顺序错了路由就选错"""
    if not cands:
        return None
    for key in (
        lambda c: -c["local_pref"],                       # 1. 最高的 LOCAL_PREF
        lambda c: len(c["as_path"]),                      # 2. 最短 AS_PATH
        lambda c: (c["origin"] != "IGP", c["origin"] != "EGP"),   # 3. IGP > EGP > INC
        lambda c: c["med"],                               # 4. 最小 MED
        lambda c: c["ebgp_vs_ibgp"],                      # 5. eBGP 优于 iBGP
    ):
        cands = sorted(cands, key=key)
        best = key(cands[0])
        cands = [c for c in cands if key(c) == best]
        if len(cands) == 1:
            break
    return cands[0]
```

**验收**：`make check L7-4` —— 4 台路由器菱形拓扑，`tool/wire.py --cut` 切断一条边，
断言从断链到备用路径生效 < 10 s（用 `traceroute` 的跳数序列变化计时），
且 60 s 内抓不到任何 TTL 归零的环路包（`traceroute` 不出现重复 IP）。

**常见坑**：
1. OSPF 用 `dead=40 s` 而不加 BFD：链路断了也要 40 s 才发现，直接超 10 s 验收线。
2. BGP 决策用加权和（`local_pref*1000 - len(path)`）而不是字典序：会被某属性压过导致选错路由。
3. 泛洪 LSA 不做 `seq` 单调检查：两台同时改同一条 LSA 时先发的反而胜出，LSDB 分叉。

### L7-5 Raft + 分区注入

**目标**：实现 Raft，然后注入网络分区，证明少数派不可提交、恢复后日志收敛。

**前置**：L4-2（状态机思维）、L6-2（会写二进制协议）。5 个进程，`wire.py --cut` 做分区。

**怎么做**：
1. 角色：`Follower` / `Candidate` / `Leader`，持久化 `currentTerm` 与 `votedFor`（**先落盘再回包**）。
2. 心跳：leader 每 50 ms 发 `AppendEntries`（空载荷即心跳）。
3. 选举：follower 在 `150–300 ms` 随机超时后自增 term → 投自己 → 广播 `RequestVote`。
4. 日志复制：`AppendEntries` 带 `prevLogIndex`/`prevLogTerm`，不匹配就回退（优化：一次回退 `conflictTerm` 整段）。
5. 提交：仅当 `matchIndex` 的中位数 ≥ N 且该条日志 term == currentTerm 时推进 `commitIndex`。
6. 分区注入：把 5 个节点分成 {3} 与 {2}。用 `printf 'cut\n' | nc 127.0.0.1 1299` 切边，
   或直接停掉某个 VM 的网卡（`ip link set eth0 down`）。
7. 少数派提交请求必须被阻塞（永不返回成功）；恢复后用 `heal` 打通，检查 3 秒内日志全等。

**关键代码**（选举 + 提交安全性）：

```python
import random, time

class Raft:
    def __init__(self, n: int, me: int):
        self.n, self.me = n, me
        self.term, self.voted = 0, None
        self.role = "follower"
        self.log = [{"term": 0, "cmd": None}]     # 1-based，index 0 是哨兵
        self.commit = 0
        self.election_deadline = self._new_deadline()

    def _new_deadline(self):
        # 150–300 ms 随机化：不加随机就会出现"同时超时->分票->再超时"的活锁
        return time.monotonic() + random.uniform(0.150, 0.300)

    def tick(self, now):
        if self.role != "leader" and now > self.election_deadline:
            self.role = "candidate"
            self.term += 1
            self.voted = self.me                   # 先持久化再发 RequestVote
            self.election_deadline = self._new_deadline()

    def last_log(self):
        return len(self.log) - 1, self.log[-1]["term"]

    def on_request_vote(self, term, cand_id, last_idx, last_term):
        if term > self.term:
            self.term, self.voted, self.role = term, None, "follower"
        if term < self.term or self.voted not in (None, cand_id):
            return self.term, False
        mi, mt = self.last_log()
        # "日志不比我旧" = 字典序 (term, index) 比较：term 优先，同 term 比长度
        ok = (last_term, last_idx) >= (mt, mi)
        if ok:
            self.voted = cand_id
            self.election_deadline = self._new_deadline()   # 投了票就重置，避免频繁选举
        return self.term, ok

    def advance_commit(self, match_index: list[int]):
        idx = sorted(match_index)[self.n // 2]     # 中位数 = 多数派已复制的最大 index
        # 关键：只能提交"当前任期"的日志（Raft 论文 §5.4.2）
        # 否则会把前任 leader 的日志间接提交，破坏 Figure 8 的安全性
        if idx > self.commit and self.log[idx]["term"] == self.term:
            self.commit = idx
        return self.commit
```

**验收**：`make check L7-5` —— 分区后向少数派（2 节点）发 100 条写请求，
断言返回成功数为 `0`；向多数派（3 节点）发 100 条，断言成功数 `100`；
`heal` 后 3 s 内 5 个节点的 `(term, log_len, commit)` 三元组全等，且**无两个不同 term 的 leader 并存**。

**常见坑**：
1. 用 `<` 而不是 `>=` 比较日志新旧：落后节点也能当选，已提交日志被覆盖。
2. 提交条件漏了 `log[idx].term == currentTerm`：Figure 8 场景下已提交日志被回滚。
3. 选举超时用固定值：5 节点同时超时 → 分票 → 无限选举，永远选不出 leader。

### L7-6 离散事件仿真器

**目标**：自己的仿真器复现 L5-2 的 cwnd 曲线，与 QEMU 结果同趋势。

**前置**：L5-2。仿真器不是"再实现一遍"，而是"用更快的时钟换更粗的保真度"。

**怎么做**：
1. 事件队列：`heapq`，元素 `(time, seq, callback, args)`。`seq` 单调递增，保证同时刻稳定排序。
2. 虚拟时钟：不 sleep，直接跳到下一个事件的 `time`。
3. 实体：`Host`（发送/接收队列、cwnd）、`Link`（时延 + 队列容量 + 带宽）。
4. 插件协议：`class Protocol: def on_ack(self, ev) ...`，拥塞算法作为可替换策略。
5. 拓扑 DSL：`topologies/line.yaml` 风格，`{nodes: [...], links: [{a, b, delay_ms, rate_kbps}]}`。
6. 确定性：所有随机性来自单个 `random.Random(seed)`，按事件处理顺序串行抽取。

**关键代码**（事件核心 + 确定性保证）：

```python
import heapq, itertools, random

class Sim:
    def __init__(self, seed: int = 42):
        self.now = 0.0
        self.q = []
        self.cnt = itertools.count()      # 单调序号：同时刻事件按入队顺序处理
        self.rng = random.Random(seed)    # 单实例！绝不每条流一个
        self.done = 0

    def at(self, t: float, fn, *a):
        heapq.heappush(self.q, (t, next(self.cnt), fn, a))

    def after(self, dt: float, fn, *a):
        self.at(self.now + dt, fn, *a)

    def run(self, until: float = float("inf"), max_events: int = 10_000_000):
        while self.q and self.now <= until and self.done < max_events:
            t, _, fn, a = heapq.heappop(self.q)
            assert t >= self.now, f"时间倒流 {self.now} -> {t}"   # 早发现负时延 bug
            self.now = t
            fn(*a)
            self.done += 1
        if self.done >= max_events:
            raise RuntimeError("事件数超限：可能死循环（如 ACK 自激）")
        return self.now

    def sample(self) -> float:
        """所有随机性唯一出口 —— 这样固定 seed 就能逐字节复现整条曲线"""
        return self.rng.random()

class Link:
    def __init__(self, sim, delay_ms, rate_kbps):
        self.s, self.d = sim, delay_ms / 1000.0
        self.q_bytes, self.q_cap = 0, 64 * 1500     # 64 个包的缓冲：够造排队时延
        self.rate = rate_kbps * 1000 / 8            # B/s

    def send(self, pkt, dst):
        if self.q_bytes + len(pkt) > self.q_cap:
            return False                            # 队满 = 丢尾，这就是拥塞信号
        self.q_bytes += len(pkt)
        ser = len(pkt) / self.rate                  # 串行化时延 = 大小/带宽
        def arrive():
            self.q_bytes -= len(pkt)
            self.s.at(self.s.now + self.d, dst, pkt)
        self.s.after(ser, arrive)                   # 先排队再传输再传播
        return True
```

**验收**：`make check L7-6` —— 用同一套参数（`--loss 0.01 --delay 40`）跑仿真器与 QEMU，
输出两条 cwnd–time 曲线到同一张 PNG；断言关键特征一致：
（a）丢包时刻的窗口砍半比例误差 < 15%；（b）慢启动指数段斜率同为 2^n；
（c）固定 seed 连跑两次，事件序列的哈希完全相同。

**常见坑**：
1. 每流一个 `random.Random`：抽取顺序随线程调度变化，结果不可复现。
2. 用浮点累加时延：`0.1+0.2 != 0.3`，同刻事件被拆成两刻；用整数微秒或 `Fraction`。
3. 忘了排队时延只算串行化 + 传播，把队列等待和传播混在一起算 → 曲线在高负载下形状完全错。

## 4. 这一层最容易搞错的 6 件事

1. **"NAT 是个路由器"** —— 它是**有状态的改写器**，状态会过期且不受你控制。
   任何超过 NAT 老化时间的空闲连接都必须保活（WireGuard 选 25 s 正是因为它 < 30 s 下限）。

2. **"打洞是发一个包就好了"** —— 需要双方**同时**、**重复**发。任何"我先等你"的握手设计
   在双侧 NAT 下成功率 0。同时性是协议要求，不是优化。

3. **"Overlay 只是加密隧道"** —— 它真正的价值是**把"有公网地址"这件事解耦**。
   所以它必须有 discovery + 打洞 + 中继三段，缺任一段就只是 VPN。

4. **"OSPF 和 BGP 都是路由协议，可以互换"** —— 防环机制根本不同：OSPF 靠全局 LSDB + SPF
   （前提是域内同步），BGP 靠 AS_PATH（前提是不可信邻居）。把 SPF 用于 AS 间会因策略路由而震荡；
   把 AS_PATH 用于域内会因缺少全局视图而慢且次优。

5. **"Raft 保证一致性所以能防脑裂"** —— 准确说法是：**多数派裁决使得两个 leader 不可能同时
   获得多数派**。这不是一致性的推论，而是投票规则（一 term 一票）的直接结果。
   你可以在一个 term 内投两票，就立刻能构造出脑裂。

6. **"仿真器只是测试工具"** —— 它是**唯一能跑到 10^7 事件规模的实验手段**。
   QEMU 里一次 10 分钟的拥塞实验，仿真器 10 秒跑完，且可以扫 100 组参数。
   没有它，L5 的参数空间你只能瞎猜。

## 5. 参考

**NAT / 打洞 / Overlay**
- RFC 3022（NAT/NAPT 传统定义）、RFC 4787（UDP NAT 的行为要求，`REQ-x` 分类的权威依据）、
  RFC 5382（TCP NAT 行为）、RFC 5508（NAT 对 ICMP 的行为）
- RFC 8489（STUN）、RFC 8656（TURN）、RFC 8445（ICE）
- Ford, Srisuresh, Kegel, "Peer-to-Peer Communication Across Network Address Translators", USENIX ATC 2005
  —— NAT 四分类与打洞判据的原始论文
- 参考实现：`coturn/coturn`、`pion/webrtc`、`tailscale/tailscale`（`wgengine/magicsock` 的 DERP 回退）

**用户态转发**
- RFC 1071（Internet checksum）、RFC 1624（增量更新校验和）
- `DPDK` 编程指南（`doc/guides/prog_guide/poll_mode_drv.rst`）、`Intel AF_XDP`（`kernel/Documentation/networking/af_xdp.rst`）
- `io_uring`：`IORING_OP_RECV_ZC` / `io_uring_register(IOU_PBUF_RING)`；`axboe/liburing`（`examples/io_uring-net.c`）

**路由**
- RFC 2328（OSPFv2）、RFC 5340（OSPFv3）、RFC 4271（BGP-4）、RFC 5880（BFD）
- Labovitz et al., "Delayed Internet Routing Convergence", SIGCOMM 2000 —— BGP 慢的定量分析（MRAI 的代价）
- 参考实现：`FRRouting/frr`、`BIRD`（`proto/ospf/ospf.c`、`proto/bgp/attrs.c`）、`openbgpd-portable`

**Raft / 一致**
- Ongaro & Ousterhout, "In Search of an Understandable Consensus Algorithm", USENIX ATC 2014
- Ongaro 博士论文《Consensus: Bridging Theory and Practice》（§5.4.2 提交陷阱、Figure 8）
- Raft 官网 `raft.github.io` 的可视化；参考实现 `etcd-io/raft`、`hashicorp/raft`、`tikv/raft-rs`
- Lamport, "Time, Clocks, and the Ordering of Events in a Distributed System", CACM 1978 —— 无全局时钟的根源

**离散事件仿真**
- Law & Kelton,《Simulation Modeling and Analysis》（事件调度与确定性章节）
- `ns-3` 的 `EventId`/`Scheduler` 设计、`OMNeT++` 的 FES；`simpy` 的 `Environment`（可作对照阅读）
- Floyd & Paxson, "Difficulties in Simulating the Internet", IEEE/ACM ToN 2001 —— 为什么仿真与真实总有差距
