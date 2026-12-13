# L2 · 邻居层

> 把"我知道目的地是 10.0.0.2"翻译成"这一帧该发给哪个 MAC 地址"，并把一个物理广播域切成多个逻辑广播域——它填的坑是 L3 的一个结构性假设：IP 包不能直接上线，它外面必须套一层链路层帧。

## 0. 这一层到底在解决什么

L3 的 IP 包只有全局地址（IPv4 的 32 位），但 L1 的帧只认 48 位 MAC。两者之间没有任何换算关系：`10.0.0.2` 的二进制里不包含它网卡的 MAC。所以每发一个 IP 包之前，都必须先问一句"这个 IP 的 MAC 是什么"。**ARP（IPv4）和 NDP（IPv6）就是这个问题唯一的答案。**

这个"问"不能绕开，因为 L1 的地址是**扁平**的、没有拓扑语义：MAC 地址前 24 位只标识厂商，不含任何"这台机器在哪个网段"的信息。它也不可路由——路由器不会维护全球 2^48 个 MAC 的转发表，实际交换机的 MAC 表只有几万项且只覆盖本广播域。于是出现了一个非常反直觉的事实：**跨网段通信时，目的 MAC 从来不是最终目的地的 MAC，而是默认网关的 MAC。**

```
  主机 A: 10.0.0.1/24  ──── 网关 10.0.0.254 ────  外网 8.8.8.8
     │                        (MAC g0)
     │  ① 查路由：目的 8.8.8.8 不在 10.0.0.0/24 -> 下一跳 10.0.0.254
     │  ② 查 ARP 缓存："10.0.0.254 的 MAC？"
     ▼
  ┌──────────────────────────────────────────────────────┐
  │ 帧: [ dst=g0 | src=A | type=0x0800 | IP(dst=8.8.8.8) ]│
  │        ↑ L2 目的地址是网关，不是 8.8.8.8              │
  │                          ↑ L3 目的地址才是最终目的地   │
  └──────────────────────────────────────────────────────┘
```

**第二个问题：广播域太大就崩**。ARP request 是广播帧，一个 5000 台机器的扁平网络里，每台机器的 ARP 缓存过期（Linux 默认 `gc_stale_time` 60 s 后重新验证）都会产生一次广播，全网 5000 台都被软中断打断一次。这就是 **VLAN（802.1Q）** 存在的理由：把一台物理交换机的端口分成多个逻辑广播域，广播帧只在本 VLAN 内泛洪。

**如果不做这一层**：只能手工维护静态 ARP 表（`ip neigh add`），换一块网卡就全网失联；或者干脆把 IP 和 MAC 绑定写死，那这个网络无法容纳任何新设备。广播域不隔离的话，210 台以上机器的 ARP 广播就会让百兆链路的可用带宽掉到 70% 以下。

### 关键数值

- ARP 报文固定 **28 字节**（以太网/IPv4）：`HTYPE(2)+PTYPE(2)+HLEN(1)+PLEN(1)+OPER(2)+SHA(6)+SPA(4)+THA(6)+TPA(4)`。
- ARP 帧要补零到 **60 字节**（载荷 28 < 46），所以你抓到 ARP 帧永远是 60 字节，后 18 字节是 padding。
- Linux ARP 表项默认可达性超时 **30 s**（`base_reachable_time`，实际在 15–45 s 之间随机化），之后进 STALE，下次用时重新验证。
- 802.1Q tag **4 字节**：`TPID(0x8100, 2) + PCP/DEI/VID(2)`。VID 12 位，可用 **1–4094**（0 和 4095 保留）。
- 802.1Q 让以太网最大帧从 1518 涨到 **1522** 字节，这就是为什么 MTU 1500 的链路上跑 VLAN 需要交换机支持 1522 字节帧（"baby giant"）。

## 1. 必须理解的机制

### 1.1 ARP request/reply 的不对称性

ARP request 是**广播**（`dst=ff:ff:ff:ff:ff:ff`，`OPER=1`，`THA=00:00:00:00:00:00`），ARP reply 是**单播**（`OPER=2`，目的 MAC 直接就是请求者的 SHA）。这个不对称设计的意义：请求方可能还不知道对方的 MAC，但应对方已经知道了，所以不必再广播一次。这也意味着**任何能听到广播的主机都能看到谁在查谁**——ARP 欺骗的入口就在这里，见 L2-2。

### 1.2 免费 ARP（Gratuitous ARP）

`OPER=1` 或 `2`，`SPA == TPA`，目的 MAC 是广播。用途有两个：(a) 宣告"这个 IP 现在归我"，让别人的缓存立即更新；(b) **ARP 探测（DAD）**——如果发出后收到回应，说明 IP 冲突。Linux 启动配 IP 时会发 1–3 个 gratuitous ARP，虚拟机迁移/网卡漂移依赖这个机制让交换机重新学习 MAC 位置。

### 1.3 缓存老化与重建

Linux 的邻居状态机是 5 态：`INCOMPLETE → REACHABLE → STALE → DELAY → PROBE`。要点：
- `REACHABLE` 期（默认 30 s 量级）内直接用，不发任何报文；
- 变 `STALE` 后仍然**可以用**，只是不确定，第一次用时进 `DELAY`（等 5 s）再进 `PROBE`（发 3 次单播 ARP 探测，间隔 1 s，共 3 s）；
- `PROBE` 无应答 → 删除表项，下次发送重新走 `INCOMPLETE`。

这个 5 s + 3 s 的设计是为了避免"表项一过期就把在途连接打断"。实践中大流量下的 ARP 抖动（flapping）就来自这里。

### 1.4 VLAN 的两种端口

- **Access 口**：只属于一个 VLAN，进出都**不带 tag**。接终端。
- **Trunk 口**：承载多个 VLAN，帧带 4 字节 802.1Q tag。接交换机或支持 VLAN 的服务器。
- **Native VLAN**：Trunk 上不带 tag 的那个 VLAN（默认 VLAN 1）。这是双标签 VLAN hopping 攻击的根源——攻击者发一个 `tag=1, tag=100` 的双标签帧，外层被交换机剥掉后内层被转发到 VLAN 100。

### 1.5 NDP：IPv6 把 ARP 重写了

IPv6 不用 ARP，用 **ICMPv6** 承载的 NDP，五个报文类型：

| 报文 | type | 作用 | 替代了 ARP 的什么 |
|---|---|---|---|
| RS (Router Solicitation) | 133 | 主机问"有路由器吗" | DHCP 发现 |
| RA (Router Advertisement) | 134 | 路由器宣告前缀/默认路由 | DHCP offer + 默认网关 |
| NS (Neighbor Solicitation) | 135 | "这个地址的 MAC？" | ARP request |
| NA (Neighbor Advertisement) | 136 | "是我，MAC 是…" | ARP reply |
| Redirect | 137 | "下一跳换成我" | ICMP redirect |

关键改进：NS/NA 用**组播**（solicited-node multicast `ff02::1:ffXX:XXXX`，取目标地址低 24 位）而不是广播，所以只有地址低 24 位相同的极少数主机会被打断——这解决了 ARP 广播风暴。SLAAC 则让主机凭 RA 里的前缀（通常 /64）+ 自己的接口标识（EUI-64 或隐私地址）直接算出地址，**不需要 DHCP 服务器**。

## 2. 实验清单

| ID | 实验 | 目标 | 硬验收 | 工时 | 难度 |
|---|---|---|---|---|---|
| L2-1 | ARP 实现 | request/reply、缓存、老化、免费 ARP | 缓存老化后**自动重建**；收到 gratuitous ARP 能更新表项 | 0.5d | ★ |
| L2-2 | ARP 欺骗与防御 | 实现欺骗 → 观察流量劫持 → 实现静态绑定 | 欺骗后对端 `ip neigh` 指向你；**防御开启后攻击失效** | 1d | ★★ |
| L2-3 | VLAN 802.1Q | 打标/剥离/trunk，两个广播域隔离 | 跨 VLAN `ping` 不通；trunk 口 `tcpdump` 可见 0x8100 | 1d | ★★ |
| L2-4 | IPv6 NDP/SLAAC | RS/RA/NS/NA + 地址自动配置 | 无 DHCP 获得地址；`ping6` 通；邻居不可达探测生效 | 2d | ★★★ |

## 3. 逐实验详解

### L2-1 ARP 实现

**目标**：手写 ARP 请求/应答与带老化的缓存，让缓存过期后自动重建。

**前置**：L1-2（会用 `AF_PACKET` 发裸帧）、L1-1（链路已通）。用 `make up TOPO=p2p` 起两台。

**怎么做**：A 上跑实现，B 上跑 Linux 内核栈做对照组。先用 `ip neigh flush all` 清空 A 的缓存，再 `ping 10.0.0.2`，你的实现应当抓到广播的 ARP request 并发出 reply。把 `ARP_CACHE_TTL` 设成 10 s 便于观察。

验证顺序：(1) 缓存空 → 发 request → 收 reply → 表项建立；(2) 等 12 s → 表项过期 → 再发请求 → 重建；(3) B 主动发 gratuitous ARP → A 的表项立即更新到新 MAC。

**关键代码**：

```python
#!/usr/bin/env python3
"""最小 ARP：request / reply / 缓存 / 老化 / gratuitous 更新。"""
import socket, struct, time

ETH_P_ARP, ARP_HTYPE, ARP_HRD = 0x0806, 1, 0x0800
TTL = 10.0                                     # 秒，实验用短 TTL

def ip2b(s): return socket.inet_aton(s)
def mac2b(s): return bytes(int(x, 16) for x in s.split(":"))
def b2mac(b): return ":".join(f"{x:02x}" for x in b)

def arp_pkt(oper, sha, spa, tha, tpa):
    """28 字节 ARP 报文；HTYPE=1(以太网), PTYPE=0x0800(IPv4), HLEN=6, PLEN=4。"""
    return (struct.pack("!HHBBH", 1, ARP_HRD, 6, 4, oper)
            + mac2b(sha) + ip2b(spa) + mac2b(tha) + ip2b(tpa))

def eth(dst, src, payload, etype=ETH_P_ARP):
    f = mac2b(dst) + mac2b(src) + struct.pack("!H", etype) + payload
    return f + b"\x00" * max(0, 60 - len(f))    # ARP 载荷 28B < 46B，必须补零

class ArpCache:
    def __init__(self): self.t = {}              # ip -> (mac, expires_at)
    def put(self, ip, mac, ttl=TTL):
        self.t[ip] = (mac, time.monotonic() + ttl)
    def get(self, ip):
        e = self.t.get(ip)
        if e and e[1] > time.monotonic():
            return e[0]
        self.t.pop(ip, None)                     # 过期即删，下次触发重建
        return None

def parse_arp(p):
    """返回 (oper, sha, spa, tha, tpa)。"""
    _, _, _, _, oper = struct.unpack("!HHBBH", p[:8])
    return (oper, b2mac(p[8:14]), socket.inet_ntoa(p[14:18]),
            b2mac(p[18:24]), socket.inet_ntoa(p[24:28]))

s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
s.bind(("eth0", 0)); s.settimeout(2.0)
MY_IP, MY_MAC = "10.0.0.1", "02:00:00:00:00:01"
```

主循环逻辑：收到 `OPER=1` 且 `TPA==MY_IP` → 缓存 `SPA→SHA` 并回 `OPER=2` 单播；收到任意 ARP → 顺手缓存 `SPA→SHA`（这叫**被动学习**，能省一半广播）；收到 gratuitous（`SPA==TPA`）→ 无条件覆盖表项。

**验收**：

```bash
make check L2-1     # 断言：flush 后重建、超时后重建、gratuitous 覆盖
```

数字判据：`ip neigh show` 在 flush 后 1 s 内有条目；TTL 到期后条目消失，下一次发送触发新的 request（抓包计数 **+1**）；gratuitous 后 `ip neigh` 的 MAC 字段变为攻击者/新 MAC。

**常见坑**：
1. ARP 报文只发 28 字节 → 帧长 42 < 60，多数驱动补零，但你按 42 字节算偏移全部错位，`tcpdump` 报 `[|arp]`。
2. 用 `time.time()` 存过期时间：虚拟机挂起/校时（`ntpd` 步进）后表项瞬间全过期，表现为"每分钟 ARP 重建一次"。用 `time.monotonic()`。
3. 只处理 `TPA == MY_IP` 的请求，不被动学习 `SPA→SHA` → 广播域里每台机器都对你反复 ARP，请求量翻倍。
4. reply 也发成广播：能通，但 `tcpdump` 里看到 reply 目的地址是 `ff:ff:ff:ff:ff:ff`，L1 广播域被打扰，且 L2-2 的欺骗实验无法区分"正常"和"被劫持"。

### L2-2 ARP 欺骗与防御

**目标**：先做攻击者（伪造 ARP 应答劫持流量），再做防御（静态绑定 + 校验），证明防御后攻击失效。

**前置**：L2-1。

**怎么做**：三台 VM——A（受害者 10.0.0.1）、B（真网关 10.0.0.254）、M（攻击者 10.0.0.66）。M 向 A 周期性发送 `OPER=2, SPA=10.0.0.254, SHA=<M 的 MAC>` 的单播 ARP reply（不需要 A 先请求，这就是"unsolicited reply"）。A 的邻居表随即把网关指向 M。此时 A 的所有外网流量都经过 M。

防御三档，从弱到强：
1. **静态绑定**：`ip neigh replace 10.0.0.254 lladdr <真网关MAC> nud permanent`。M 的伪造 reply 无法覆盖 `permanent` 表项。
2. **应答校验**：只接受**自己发过 request 才收到**的 reply（记录 pending 请求表），丢弃所有 unsolicited reply。
3. **DAI（动态 ARP 检测）**：交换机侧校验 `(IP, MAC)` 与 DHCP snooping 绑定表一致，不一致的 ARP 帧丢弃。

**关键代码**：

```python
#!/usr/bin/env python3
"""ARP 欺骗（教学用，仅在本项目虚拟链路内运行）+ 应答校验防御。"""
import socket, struct, time

def mac2b(s): return bytes(int(x, 16) for x in s.split(":"))
def ip2b(s):  return socket.inet_aton(s)

def spoof(iface, victim_ip, victim_mac, fake_ip, my_mac, times=5, interval=1.0):
    """每 interval 秒给受害者发一条 unsolicited reply，篡改 fake_ip 的映射。"""
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
    s.bind((iface, 0))
    pkt = (struct.pack("!HHBBH", 1, 0x0800, 6, 4, 2)      # OPER=2 reply
           + mac2b(my_mac) + ip2b(fake_ip)                 # SHA/SPA = 被冒充者
           + mac2b(victim_mac) + ip2b(victim_ip))          # THA/TPA = 受害者
    f = mac2b(victim_mac) + mac2b(my_mac) + b"\x08\x06" + pkt
    f += b"\x00" * max(0, 60 - len(f))
    for _ in range(times):
        s.send(f); time.sleep(interval)      # 必须周期发：受害者表项会老化回正

# ---------- 防御：只接受对 pending request 的 reply ----------
class StrictArp:
    def __init__(self): self.pending, self.cache = {}, {}
    def request(self, ip, now):
        self.pending[ip] = now               # 记录"我发过请求"
        return ip                            # 调用方去发广播 request
    def on_reply(self, spa, sha, now):
        if spa not in self.pending:           # unsolicited reply -> 一律丢弃
            return False
        if now - self.pending[spa] > 3.0:     # 超过 3s 的迟到应答也不信
            del self.pending[spa]; return False
        del self.pending[spa]                 # 一次性：用完即删，防重放
        self.cache[spa] = sha
        return True
```

**验收**：

```bash
make check L2-2     # 攻击前后 + 防御后各取一次 ip neigh
```

数字判据：攻击后 A 的 `ip neigh show 10.0.0.254` 的 `lladdr` 变为 M 的 MAC（且 `ip neigh` 状态显示 `REACHABLE`）；开启 `nud permanent` 静态绑定后，攻击者发 10 条伪造 reply，A 表项的 MAC **不变**（抓包显示 10 条伪造帧全部到达，但被拒）。DAI 档：交换机侧丢帧计数从 0 涨到 10。

**常见坑**：
1. 只发一条伪造 reply：受害者表项在 30 s 量级后老化回来，"攻击失效"其实是没持续注入。必须 `interval ≤ 30 s` 循环。
2. 静态绑定写成 `ip neigh add` 而不是 `replace`：已有条目时 `add` 报 `RTNETLINK answers: File exists`，你以为设上了，其实旧条目还在。
3. `nud permanent` 后测试端换了网卡忘了更新绑定 → 全网不通，误判为"防御太强"。这是静态绑定的真实运维代价。
4. 期望防御能挡广播型 ARP request 欺骗：Gratuitous ARP 走广播，某些内核版本会用它更新已有表项，`permanent` 表项也可能被覆盖——必须同时做校验层的过滤。

### L2-3 VLAN 802.1Q

**目标**：在 trunk 口上打/剥 4 字节 802.1Q tag，让两个 VLAN 的广播域互相隔离。

**前置**：L1-3（Hub 拓扑）、L2-1（ARP 用来验证隔离）。

**怎么做**：用 `topologies/hub.yaml` 起 3 台 VM，全部接 `mcast` Hub。A 划 VLAN 10，B 划 VLAN 20，C 做 trunk 观察点。在 A 和 B 上用 `ip link` 建 VLAN 子接口（Linux 会自动打 tag）：

```bash
# A: VLAN 10，IP 10.0.0.1
ip link add link eth0 name eth0.10 type vlan id 10
ip addr add 10.0.0.1/24 dev eth0.10 && ip link set eth0.10 up
# B: VLAN 20，IP 10.0.0.2 —— 与 A 同网段但不同 VLAN
ip link add link eth0 name eth0.20 type vlan id 20
ip addr add 10.0.0.2/24 dev eth0.20 && ip link set eth0.20 up
# C: 旁路抓包，看 0x8100
tcpdump -i eth0 -e -nn 'ether proto 0x8100'
```

注意：A 和 B 的 IP **故意配成同一网段**。这样"ping 不通"只可能来自 VLAN 隔离，而不能归咎于路由。

**关键代码**：

```python
#!/usr/bin/env python3
"""手搓 802.1Q：打 tag / 剥 tag / 简单的 trunk 端口表。"""
import struct

TPID = 0x8100            # 802.1Q EtherType

def tag_frame(frame, vid, pcp=0, dei=0):
    """在 dst+src 之后插入 4 字节 tag。frame 为完整以太网帧（不含 FCS）。"""
    tci = (pcp << 13) | (dei << 12) | (vid & 0x0FFF)     # 12 位 VID
    return (frame[0:12]                       # dst(6) + src(6)
            + struct.pack("!HH", TPID, tci)   # TPID + TCI = 4 字节
            + frame[12:])                     # 原 EtherType + 载荷

def is_tagged(frame):
    return len(frame) >= 16 and struct.unpack("!H", frame[12:14])[0] == TPID

def untag(frame):
    """剥掉 tag，还原成普通以太网帧。"""
    if not is_tagged(frame):
        return frame, None
    tci = struct.unpack("!H", frame[14:16])[0]
    vid = tci & 0x0FFF
    return frame[0:12] + frame[16:], vid

class TrunkPort:
    """trunk 口：按 VID 决定转给哪个 access 口；未知 VID 丢弃。"""
    def __init__(self, native=1, allowed=(10, 20)):
        self.native = native                 # 不带 tag 的流量归 native VLAN
        self.allowed = set(allowed)
    def ingress(self, frame):
        if is_tagged(frame):
            body, vid = untag(frame)
        else:
            body, vid = frame, self.native   # 无 tag -> native VLAN
        if vid not in self.allowed:          # 不在允许列表 -> 丢弃
            return None, vid
        return body, vid
```

**验收**：

```bash
make check L2-3     # 跨 VLAN ping 失败 + trunk 口抓到 0x8100
```

数字判据：`ping -c 10 10.0.0.2` 从 A 发（VLAN 10 → VLAN 20）丢包 **100%**，`ip neigh` 里 `10.0.0.2` 停在 `INCOMPLETE`；`tcpdump -i eth0 'ether proto 0x8100'` 计数 **> 0**（至少 10 个 ARP request 带 tag）；同一 VLAN 内（都划 VLAN 10）丢包 **0%**。

**常见坑**：
1. A/B 的 IP 配在不同网段 → `ping` 失败是因为没有路由，实验什么都没证明。**必须同网段**。
2. `ip link add` 忘了 `type vlan id`，建成普通 bridge 子接口，tag 从未出现。
3. 期望 VLAN 能隔离 IP 分片/组播：VLAN 只隔离广播域，不影响单播转发路径；跨 VLAN 的路由需要 L3 设备。
4. Native VLAN 不匹配（一端 1，一端 10）→ 无 tag 的帧被送进错误的 VLAN，表现为"某些流能通、某些不能"，且 `tcpdump` 看不到 tag。

### L2-4 IPv6 NDP / SLAAC

**目标**：手写 RS/RA/NS/NA，让一台机器不发 DHCP 就拿到地址并 `ping6` 通。

**前置**：L2-1（NDP 是 ARP 的 IPv6 版本，结构直接复用）、L1-2。

**怎么做**：A 做主机（只发 RS，等 RA），B 做路由器（发 RA，带前缀 `2001:db8:1::/64`）。先在 B 上 `sysctl -w net.ipv6.conf.all.forwarding=1`。A 上关掉内核自动配置以免干扰观察：`sysctl -w net.ipv6.conf.eth0.accept_ra=0`，然后用自己的实现收 RA 并算地址。

地址计算：RA 里的前缀（64 位）+ 接口标识。EUI-64 是从 MAC 生成：MAC 中间插 `ff:fe`，并把第一个字节的 U/L 位（第 7 位）取反。例如 `02:00:00:00:00:01` → `0000:00ff:fe00:0001`，取反 U/L 后首字节 `02^02=00`，得到 `2001:db8:1::ff:fe00:1`。用隐私地址（RFC 8981）则随机生成，`stable-privacy` 是多数发行版默认。

**关键代码**：

```python
#!/usr/bin/env python3
"""IPv6 NDP：构造 RS / 解析 RA / 组播 NS / 组播 NA / EUI-64 地址生成。"""
import socket, struct

ICMPV6_RS, ICMPV6_RA, ICMPV6_NS, ICMPV6_NA = 133, 134, 135, 136

def cksum(pseudo, data):
    """RFC 4443 校验和：IPv6 伪首部 + ICMPv6 报文，按 16 位反码和。"""
    s = 0
    buf = pseudo + data + (b"\x00" if len(data) % 2 else b"")
    for i in range(0, len(buf), 2):
        s += (buf[i] << 8) | buf[i + 1]
        s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF

def eui64(mac: bytes) -> bytes:
    """MAC(48) -> EUI-64(64)：中间插 ff:fe，首字节 U/L 位取反。"""
    return bytes([mac[0] ^ 0x02]) + mac[1:3] + b"\xff\xfe" + mac[3:6]

def solicited_node(addr: bytes) -> bytes:
    """ff02::1:ffXX:XXXX —— 取目标地址低 24 位，组播打断面积极小。"""
    return b"\xff\x02" + b"\x00" * 11 + b"\x01\xff" + addr[13:16]

def ndp_ns(target: bytes, src: bytes, nonce=0x1234) -> bytes:
    """邻居请求：type=135, code=0, 带 Source Link-Layer Address 选项。"""
    body = target + b"\x01" + b"\x01" + src[0:6]      # 选项: type=1,len=1,MAC
    hdr = struct.pack("!BBH", ICMPV6_NS, 0, 0) + body
    return hdr

def parse_ra(pkt: bytes):
    """从 RA 里取前缀和前缀长度（选项 type=3 = Prefix Information）。"""
    typ, code, _, hlim, flags, rlifetime, reach, retrans = struct.unpack(
        "!BBHBBII", pkt[:16])
    opts, i, out = pkt[16:], 0, []
    while i + 8 <= len(opts):
        t, l = opts[i], opts[i + 1] * 8               # 长度单位是 8 字节
        if t == 3:                                     # Prefix Information
            plen = opts[i + 2]
            prefix = opts[i + 16:i + 32]
            out.append((prefix, plen))
        i += l
    return dict(hlim=hlim, lifetime=rlifetime, prefixes=out)
```

**验收**：

```bash
make check L2-4     # A 上用你自己的实现配置地址，然后 ping6
```

数字判据：A 上 `ip -6 addr show eth0` 出现 `2001:db8:1::ff:fe00:1/64`（由 RA 前缀 + EUI-64 算出，无 DHCP）且 `scope global`；`ping6 -c 10 2001:db8:1::2` 丢包 **0%**；把 B 的 RA 停掉后，A 的邻居项在 3 次 NS 探测（间隔 1 s）内变为 `INCOMPLETE`，`ip -6 neigh` 可见状态翻转。

**常见坑**：
1. 忘关 `accept_ra` → 内核抢先配置地址，你以为是自己的代码生效了。`sysctl net.ipv6.conf.eth0.accept_ra=0`。
2. ICMPv6 校验和必须包含 IPv6 伪首部（源/目的地址 + 长度 + 下一头部 58），漏了它内核直接静默丢弃，`ping6` 无回应也不报错。
3. NS 发成广播而不是 solicited-node 组播 → 能通（内核也接受），但失去了 NDP 相对 ARP 的全部优势，且 `tcpdump` 里看到 `33:33:ff:xx:xx:xx` 应为目的 MAC。
4. RA 的选项长度字段单位是 **8 字节**而不是字节，写错后前缀解析出垃圾值，配出来的地址不在链路上。

## 4. 这一层最容易搞错的 5 件事

1. **"跨网段时目的 MAC 是最终目的地"** → 是**网关**的 MAC。IP 头里的目的地址始终是最终目的地（`8.8.8.8`），但每一跳重写的帧头里的目的 MAC 是下一跳（网关）的。这也解释了为什么"改了网关 MAC 就能劫持流量"——L2-2 的整个攻击面都建立在这个事实上。
2. **"ARP 缓存过期就断网"** → Linux 的 `STALE` 状态仍然可用，只有 `INCOMPLETE` 才不通。表项过期后第一次使用会进 `DELAY`（5 s）→ `PROBE`（3 次，1 s 间隔），期间流量照发。所以"ARP 抖动"造成的是**偶发丢包**（约 3 s 窗口内的少量丢包），不是断链。
3. **"VLAN 是安全边界"** → 只是**广播域**边界。VLAN hopping（双标签、交换机欺骗）能跨过去；同一交换机上不同 VLAN 之间的单播如果配置了 `ip forwarding` 就能到达。VLAN 的价值是减少广播和简化管理，不是隔离敌对流量——那要靠 ACL 和 802.1X。
4. **"IPv6 的 NDP 就是 ARP 换个名字"** → NDP 跑在 ICMPv6 上（不是独立 EtherType）、用组播而非广播、带校验和（ARP 没有）、地址解析与路由器发现与重复地址检测共用一套机制。IPv4 里这三件事由 ARP + DHCP + 手工配置三套东西凑起来，IPv6 合成了一套。这也意味着 IPv6 的邻居表可以被 ICMPv6 攻击（RA Guard 的存在理由）。
5. **"静态 ARP 绑定是可靠的防御"** → 只能防**单播** unsolicited reply。Gratuitous ARP 走广播，部分内核会用它覆盖表项；而且绑定表本身在 5000 台机器的网络里无法维护（每次换代都要人工改）。工业界的答案是交换机侧的 DAI + DHCP snooping，不是主机侧静态表。

## 5. 参考

- RFC 826 — An Ethernet Address Resolution Protocol（ARP 的原始规范，28 字节格式）
- RFC 5227 — IPv4 Address Conflict Detection（免费 ARP 与 ARP 探测的规范定义）
- RFC 4861 — Neighbor Discovery for IP version 6 (IPv6)（RS/RA/NS/NA/Redirect 全部语义）
- RFC 4862 — IPv6 Stateless Address Autoconfiguration (SLAAC)
- RFC 8981 — Temporary Address Extensions for Stateless Address Autoconfiguration（隐私地址）
- IEEE 802.1Q-2022 — Bridges and Bridged Networks（VLAN tag 格式、access/trunk/native VLAN）
- IEEE 802.1X / RFC 4761 相关 — DHCP snooping 与 Dynamic ARP Inspection 的部署模型
- W. R. Stevens, *TCP/IP Illustrated, Vol. 1*, Ch. 4 (ARP) & Ch. 3 (链路层)
- S. Cheshire, "IPv4 Address Conflict Detection", Apple 技术报告 — ARP 探测的工程实践

上一层：[l1-frame.md](l1-frame.md)。下一层：[l3-packet.md](l3-packet.md) — 全局寻址、分片与转发：从这一层开始每一个字节都要自己算。
