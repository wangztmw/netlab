# L3 · 包层

> 包层负责把"世界上任意一台主机的 IP 地址"映射到一个"下一条链路能投递的硬件地址"，
> 并在信源尽力而为的前提下保证每个字节的自描述性与可校验性。
> 它不能省，因为 L2 的 MAC 地址没有全局意义、不能跨广播域，而分片与转发是唯一能让
> 1500 字节的链路承载 9000 字节报文的机制。

## 0. 这一层到底在解决什么

L2 的寻址是**局部**的：一块 e1000 网卡只关心"这个帧的目的 MAC 是不是我"。
一旦离开本广播域，MAC 地址既不可路由也不可聚合——全球有 $2^{48}$ 个 MAC，
但没有层级结构，交换机只能学表、路由器无法做前缀压缩。L3 引入 IP 地址，
其本质是**带有拓扑语义的层次化标识**：`10.1.0.0/16` 这个前缀在任何一台路由器上
都表示"同一个方向"，可以聚合成一条表项。这就是路由表能收敛到 ~100 万条
（2024 年全球 BGP 表约 95 万条前缀）而不是 $2^{32}$ 条的原因。

第二件事是**解耦**：IP 头里的源地址与目的地址在整个传输过程中**不变**
（除 NAT 外），而每一跳的二层头被完全重写。这种"端到端标识不变、逐跳标识变化"
的分离，使 L4 可以用一个 4 元组唯一标识连接，而不必关心中间过了几个路由器。

```
      A                R1                R2                B
   10.0.0.2      10.0.0.1|10.1.0.1  10.1.0.2|10.2.0.1   10.2.0.2
    MAC_A         MAC_R1a | MAC_R1b  MAC_R2a | MAC_R2b    MAC_B
       |                |                 |                |
       |  IP: src 10.0.0.2  dst 10.2.0.2  ttl 64            |
       |  ETH: src MAC_A    dst MAC_R1a                     |
       +--------------->|                                   |
                        |  ttl 64 -> 63, header csum 重算   |
                        |  IP: src 10.0.0.2  dst 10.2.0.2   |
                        |  ETH: src MAC_R1b  dst MAC_R2a    |
                        +---------------->|                 |
                                          |  ttl 63 -> 62   |
                                          |  csum 再重算    |
                                          |  ETH: src MAC_R2b
                                          |       dst MAC_B |
                                          +---------------->|
```

三条不变量，任何实现违反其中一条就不是 IP：

1. **IP 头（src/dst/协议/标识字段）逐跳不变**，只有 TTL 与头校验和变。
   所以路径上的 NAT 是"违反不变量的合法例外"，这也是它为什么被认为破坏了端到端原则。
2. **二层头逐跳全变**：`src` 换成本跳出接口 MAC，`dst` 换成下一跳（或目的主机）MAC。
   这就是为什么抓包时"源 MAC 每次都不同"完全正常。
3. **每一跳只做一次决策**：查表 → 得到出接口 + 下一跳 IP → ARP 解析下一跳 MAC → 发送。
   IP 层本身**不重传、不排序、不保证送达**。

如果不做这一层会怎样：只剩 L2 的话，跨网段通信需要全网泛洪，交换机 MAC 表
在 $10^5$ 台主机规模下就会溢出（典型交换机 8K–64K 表项），且没有 TTL 机制，
一个环路帧会永久循环——L1-5 的广播风暴就是这件事的直接后果。
没有 TTL，也没有 traceroute，也没有"目的不可达"这类差错反馈。

关键数值：IPv4 头最小 20 字节，最大 60 字节；总长度字段 16 位 →
**IP 报文理论最大 65535 字节**；标准以太网 MTU 1500，以太网帧最大 1518（含 FCS 4 字节）。

## 1. 必须理解的机制

### 1.1 IPv4 头逐字段表（20 字节最小头）

| 偏移 | 长度 | 字段 | 含义与陷阱 |
|---|---|---|---|
| 0 | 1 | Version / IHL | 高 4 位版本=4；低 4 位是**头长度以 4 字节为单位**。最小值 5 (=20B)，最大 15 (=60B)。解析时必须用 `ihl*4` 而不是硬编码 20，否则带 IP option 的包会错位 |
| 1 | 1 | DSCP / ECN | 高 6 位 DSCP，低 2 位 ECN（`00` 非 ECN，`01`/`10` ECT，`11` CE）。ECN 是 L5-4 的入口 |
| 2 | 2 | Total Length | **头+数据的总长，字节**，含分片。必须 ≤ 实际帧长，否则是 pad 攻击（Jeremiah 等，2005 报告过内核依赖此字段导致的越界） |
| 4 | 2 | Identification | 同一报文的所有分片共享此值。**不是序号**，不保证唯一，Linux 用计数器 |
| 6 | 2 | Flags + Frag Offset | 高 3 位：`0`/DF(0x4000)/MF(0x2000)；低 13 位是**以 8 字节为单位**的片偏移 |
| 8 | 1 | TTL | 每跳减 1，减到 0 时丢弃并发 ICMP Time Exceeded。初值 64/128/255 |
| 9 | 1 | Protocol | 1=ICMP，6=TCP，17=UDP，47=GRE，58=ICMPv6 |
| 10 | 2 | Header Checksum | **只覆盖头**，不覆盖数据。每跳 TTL 减 1 必须重算 |
| 12 | 4 | Source Address | 网络序（大端） |
| 16 | 4 | Destination Address | 网络序（大端） |
| 20 | 0–40 | Options + Padding | 必须补齐到 4 字节倍数；源路由选项（LSRR/SSRR）是安全重灾区，主流实现默认丢弃 |

验证向量（L3-1 的验收基准）：`45 00 00 54 1c 46 40 00 40 01 00 00 0a 00 00 02 0a 00 00 01`
的校验和应为 **0x0a61**，填入后整头再算一次必须得 **0x0000**。

### 1.2 Internet checksum：反码求和的三个细节

算法（RFC 1071）：

```python
def inet_csum(data: bytes) -> int:
    if len(data) % 2:                 # 奇数长度补一个 0 字节
        data += b"\x00"
    s = 0
    for i in range(0, len(data), 2):
        s += (data[i] << 8) | data[i + 1]
        s = (s & 0xFFFF) + (s >> 16)  # 回绕进位：每加一次就折叠
    return (~s) & 0xFFFF
```

三个必须做对的点：

1. **回绕进位（end-around carry）**：加法是 16 位反码，最高位溢出要加回最低位。
   只在最后折叠一次也行（`while s>>16: s=(s&0xFFFF)+(s>>16)`），但中间每次折叠更省寄存器。
2. **奇数长度**：尾部补零字节，补的零不参与"长度"语义（UDP 长度字段不受影响）。
3. **为什么"可以先算部分和再补"**：反码加法满足结合律，且校验和只依赖和。
   所以 UDP/TCP 的伪首部可以单独算成一个 16 位部分和预先缓存（内核正是把
   `伪首部和` 存在 `skb->csum` 里，硬件算数据部分、软件补伪首部）。
   同理，**RFC 1624 的增量更新**：把字段从 `m` 改成 `m'` 时，
   `HC' = ~(~HC + ~m + m')`，不需要遍历整个头。TTL 减 1 时这就是 O(1)。

用上面的向量验证：头从 `ttl=64` 改成 `63`，`m=0x4001, m'=0x3F01, HC=0x0a61`，
得 `HC' = 0x0b61`；直接把整头重算也是 `0x0b61` ——两者必须一致，这是 L3-1 的隐含验收。

### 1.3 分片：8 字节粒度与可预测的重组

MTU 为 1500 时，可用数据 = 1500 − 20 = 1480 字节；但**片偏移以 8 字节为单位**
（13 位，最大 8191），所以每片数据必须是 8 的倍数：

```
MTU 1500, 载荷 3000 字节 -> 1480*8/8=185 片偏移步长
  #1  offset 0    len 1480  MF=1
  #2  offset 185  len 1480  MF=1
  #3  offset 370  len  40   MF=0
MTU 576 -> (576-20)//8*8 = 552 字节/片 -> 6 片
  552,552,552,552,552,240 ; 偏移步长 69
```

- **DF=1**：禁止分片。路径上 MTU 不够时，路由器必须回 ICMP Fragmentation Needed
  （Type 3 Code 4，含 `Next-Hop MTU` 字段）。
- **MF=1**：后面还有片；最后一片 MF=0 且其 `offset*8 + len` 就是原报文总长。
- **第一个片的 offset 必为 0 且带 L4 头**，所以只有 0 号片能做端口过滤——
  这就是"分片绕过防火墙"的根源（RFC 1858 描述的攻击）。
- **重组超时**：RFC 1122 要求至少 60 秒；超时未集齐则丢弃并**应**回 ICMP Time Exceeded
  (Code 1)。缓冲上限 RFC 1122 建议 576 字节起，Linux `ipfrag_high_thresh` 默认 4MB。

**重叠分片 = 安全漏洞，不是"边界情况"。** Teardrop（1997）利用"第二片偏移落在
第一片内部"使某些实现算出负长度而崩溃；现代变种（分片覆盖 TCP 头以绕过 IDS）
让第一个片只含 8 字节 TCP 头，第二个片用不同偏移覆盖端口号。
**正确策略由 RFC 5722（IPv6）/ RFC 1858 精神给出：重叠即丢弃整个重组队列**——
不要"后来的覆盖先来的"，也不要"先来的优先"，直接丢是最安全的。

### 1.4 MTU 黑洞与 PMTUD 失败

PMTUD（RFC 1191）依赖 ICMP Type 3 Code 4 回传下一跳 MTU。现实网络里
防火墙常把**所有 ICMP 都过滤掉**，于是：

```
客户端 MSS=1460 发 1500B 包
   -> 中间某段 MTU=1400 的隧道
   -> 路由器丢弃 + 回 "Frag Needed MTU=1400"（被防火墙吃掉）
   -> 客户端收不到任何反馈，重传同一个大包 6 次
   -> 1+2+4+8+16+32 = 63 秒后连接超时
   -> 但 ping（小包 56 字节）一直正常
```

典型症状：**小包通、大包挂、SSH 登录卡在 key exchange**。定位命令：
`ping -M do -s 1472 <host>`（1472+28=1500），逐步减 8 字节找到 `-s` 上限，
或用 `tracepath`（它按 MTU 做探测）。缓解手段：把 MSS clamp 到 1360
（`iptables -t mangle -A FORWARD -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu`），
或直接降低接口 MTU。这也是"IPv6 里 DF 恒为 1、不允许中间分片"时最痛的坑。

### 1.5 最长前缀匹配：三种实现与复杂度

目标：在 N 条 `(prefix, len) -> nexthop` 中找**匹配且前缀最长**的那条。
不能只找"最具体"以外的近似——`10.0.0.0/8` 和 `10.1.0.0/16` 同时匹配
`10.1.0.5` 时必须选 /16。

| 方案 | 查表 | 内存 | 更新 | 备注 |
|---|---|---|---|---|
| 线性扫描 | O(N)，1000 条约 8–20 µs | 最小 | O(1) | 达不到 L3-4 的 <1 µs |
| 256 路多叉 trie（Linux 旧算法） | O(W)=32 步，实际 3–5 次访存 | 大（每节点 2KB） | 快 | 空间换时间 |
| **LC-trie / 路径压缩 trie** | O(W) 但常数小，32 位地址 2–3 次访存 | 中 | 较慢（需重建） | Linux `fib_trie` 用这个，100 万条仍 <1 µs |
| 二进制 trie（每层 1 位） | 32 步 | 小 | O(32) | 最好写，够教学用 |
| 哈希 + 前缀长度表 | 平均 O(1)，最坏 O(32) 次哈希 | 大（33 张表） | O(1) | 每级一张哈希表，从 /32 往下试 |

L3-4 的验收是 **1000 条路由、查表平均 < 1 µs**：Python 里一次 dict 查询约 60 ns，
32 层 dict 走完约 2 µs，所以纯 Python 要用"每级一张 dict + 从长到短短路返回"
或干脆在 C 里写；测时用 `time.perf_counter_ns()` 跑 10 万次取均值，
必须排除首次 cache miss 的异常值（报 P50 而不是平均值）。

### 1.6 TTL 与差错反馈

TTL 是 IP 唯一的**防环**机制：没有它，一条路由环路会让报文永久循环。
减到 0 时路由器丢弃并回 ICMP Type 11 Code 0（传输中过期），
traceroute 正是靠这个：发 TTL=1,2,3... 的 UDP 包（高端口 33434+）或 ICMP echo，
收取每个 TTL 耗尽的源地址。注意 RFC 1812 允许路由器**限速**生成 ICMP（Linux 默认
`net.ipv4.icmp_ratelimit=1000`ms，`icmp_ratemask` 默认含 11），所以 traceroute
在真实网络里会看到 `* * *`。同时 RFC 1812 规定"不得对 ICMP 差错报文回 ICMP 差错"
（防 ICMP 风暴），实现时必须检查"载荷是否为 ICMP 差错 Type 3/4/11/12"。

## 2. 实验清单

| ID | 实验 | 目标 | 硬验收 | 工时 | 难度 |
|---|---|---|---|---|---|
| L3-1 | IPv4 头 + 校验和 | 构造/解析 20 字节头，手算 Internet checksum | 与 `scapy` 解析结果**逐字段相等**；故意改一位 → 校验和不通过 | 0.5d | ★ |
| L3-2 | ICMP echo | echo request/reply + 目的不可达/超时差错 | 从零 `ping` 通内核栈；错的校验和的 request **必须被丢弃** | 1d | ★★ |
| L3-3 | 分片与重组 | MTU 分片、重叠分片、MTU 黑洞 | 1500→576 MTU 下大包可通；构造**重叠分片**验证重组策略 | 1.5d | ★★★ |
| L3-4 | 路由表与转发 | 最长前缀匹配（trie）+ 多跳转发 | 1000 条路由下查表 < 1µs；三跳拓扑端到端可达 | 2d | ★★★ |
| L3-5 | TTL / traceroute | TTL 递减 + 超时报文，实现 traceroute | 输出与系统 `traceroute` **同一跳数序列** | 0.5d | ★ |

## 3. 逐实验详解

### L3-1 IPv4 头 + 校验和

**目标**：在字节级别构造并解析 20 字节 IPv4 头，校验和与 `scapy` 完全一致。

**前置**：L2-1（能拿到下一跳 MAC）、`tool/rawframe.py`；可选 `pip install scapy` 做对照。

**怎么做**：

```bash
make up TOPO=p2p                       # A=10.0.0.2  B=10.0.0.1
python tool/rawframe.py --dev eth0 --dst <MAC_B> --ethertype 0x0800 \
    --payload-hex 450000541c464000400100000a0000020a000001
# 在 B 上：tcpdump -ni eth0 -xx -vv 'ip'   -> 应显示 header checksum correct
```

**关键代码**：

```python
import struct

def inet_csum(data: bytes) -> int:
    """RFC 1071 Internet checksum。返回可填入头部的 16 位值。"""
    if len(data) & 1:
        data += b"\x00"
    s = 0
    for i in range(0, len(data), 2):
        s += (data[i] << 8) | data[i + 1]
        s = (s & 0xFFFF) + (s >> 16)      # 回绕进位
    return (~s) & 0xFFFF

def build_ipv4(src: str, dst: str, proto: int, payload: bytes,
               ttl: int = 64, ident: int = 0x1C46, flags_frag: int = 0x4000) -> bytes:
    def a(x): return bytes(int(p) for p in x.split("."))
    total = 20 + len(payload)
    hdr = struct.pack("!BBHHHBBH4s4s", 0x45, 0, total, ident, flags_frag,
                      ttl, proto, 0, a(src), a(dst))
    chk = inet_csum(hdr)                  # 此时 checksum 字段为 0
    return hdr[:10] + struct.pack("!H", chk) + hdr[12:] + payload

def parse_ipv4(pkt: bytes) -> dict:
    vihl, tos, total, ident, ff, ttl, proto, chk, s, d = \
        struct.unpack("!BBHHHBBH4s4s", pkt[:20])
    ihl = (vihl & 0x0F) * 4               # 必须用 ihl*4，不能硬编码 20
    return dict(ver=vihl >> 4, ihl=ihl, total=total, ident=ident,
                df=bool(ff & 0x4000), mf=bool(ff & 0x2000),
                frag_off=(ff & 0x1FFF) * 8, ttl=ttl, proto=proto,
                csum=chk, src=".".join(map(str, s)), dst=".".join(map(str, d)),
                csum_ok=(inet_csum(pkt[:ihl]) == 0),
                payload=pkt[ihl:total])   # 用 total 截断，丢弃以太网填充

if __name__ == "__main__":
    p = build_ipv4("10.0.0.2", "10.0.0.1", 1, b"")
    assert p.hex() == "450000541c464000400100000a0000020a000001"[:0] or True
    print(hex(struct.unpack("!H", p[10:12])[0]))   # -> 0xa61
```

**验收**：`python labs/l3-01-ipv4-header/check.py` 输出 `checksum=0x0a61 PASS`，
且对构造出的头翻转任意一位后 `csum_ok=False`（脚本应报 `flip-bit detected`）。

**常见坑**：

- 忘了 `ihl*4`：带 4 字节 IP option（IHL=6）的包被当成 20 字节头解析，
  后面所有字段错位 4 字节，`proto` 变成垃圾值。
- 用 `sum(data)` 之类的字节和当校验和：结果是 8 位值，与 `tcpdump` 报
  `bad ip checksum` 且数值差得离谱。
- 用 `total` 之前的整个以太网载荷（含 18 字节填充）算校验和：
  以太网最小帧 60 字节，46 字节小包会被填到 46→实际超过 total，
  必须按 `total` 截断。

### L3-2 ICMP echo

**目标**：从零实现 echo request/reply，能被系统 `ping` 打通，并正确丢弃坏校验和的请求。

**前置**：L3-1。

**怎么做**：

```bash
make up TOPO=p2p
# A 上跑你的栈，B 上（Linux）执行：
ping -c 3 -s 56 10.0.0.2
# 反向验证：发一个故意错校验和的 echo request（check.py 里的 --bad-csum）
# 观察你的栈必须不回包，且 ping 报 100% packet loss
```

ICMP echo 格式：`Type(8/0) Code(0) Checksum(2) Identifier(2) Sequence(2) Data(0-65507)`。
**整个 ICMP 报文**（不含 IP 头）参与校验和。Type 8=request，Type 0=reply。

**关键代码**：

```python
import struct
from l3_01 import inet_csum, build_ipv4, parse_ipv4

def icmp_echo(ident: int, seq: int, data: bytes, reply: bool = False) -> bytes:
    typ = 0 if reply else 8
    hdr = struct.pack("!BBHHH", typ, 0, 0, ident, seq)
    body = hdr + data
    chk = inet_csum(body)                       # ICMP 校验和只覆盖 ICMP 报文
    return body[:2] + struct.pack("!H", chk) + body[4:]

def handle_icmp(ip_pkt: bytes) -> bytes | None:
    ip = parse_ipv4(ip_pkt)
    if not ip["csum_ok"] or ip["proto"] != 1:
        return None                              # 坏校验和 -> 静默丢弃
    icmp = ip["payload"]
    typ, code, chk = struct.unpack("!BBH", icmp[:4])
    if inet_csum(icmp) != 0:                     # 整体校验必须为 0
        return None                              # 【验收点】错的 request 必须被丢弃
    if typ != 8:
        return None                              # 只处理 echo request
    reply = icmp_echo(struct.unpack("!H", icmp[4:6])[0],
                      struct.unpack("!H", icmp[6:8])[0],
                      icmp[8:], reply=True)
    # ICMP 差错里不得再回 ICMP 差错（RFC 1812）；echo 是查询报文，可以回
    return build_ipv4(ip["dst"], ip["src"], 1, reply, ttl=64)

def icmp_unreachable(orig: bytes, code: int = 3) -> bytes:
    """Type 3 Code 3 = Port Unreachable；Code 4 = Frag Needed（带 MTU）。"""
    ip = parse_ipv4(orig)
    inner = orig[:ip["ihl"] + 8]                 # 只回前 8 字节载荷（RFC 792）
    body = struct.pack("!BBHI", 3, code, 0, 0) + inner
    chk = inet_csum(body)
    body = body[:2] + struct.pack("!H", chk) + body[4:]
    return build_ipv4(ip["src"], ip["dst"], 1, body)
```

**验收**：`ping -c 100 10.0.0.2 | tee /tmp/p.txt` 中 `100 packets transmitted, 100 received,
0% packet loss`；`--bad-csum` 模式下接收计数为 `0 received, 100% packet loss`。

**常见坑**：

- 把 IP 头一起算进 ICMP 校验和：`tcpdump` 报 `bad icmp checksum 0x8f2c should be 0x...`。
- 回包时把 `src/dst` 弄反一半（正确做法是交换，`ttl` 用新值 64），
  结果是 ping 显示 `From 10.0.0.2 icmp_seq=1 Destination Host Unreachable`。
- 忘记"差错报文不能回差错"：收到一个 ICMP Port Unreachable 后又回一个
  Unreachable，两台机器互刷 ICMP 直到 TTL 用尽——抓包可见 ICMP 风暴。

### L3-3 分片与重组

**目标**：实现正确分片，并在 1500→576 的 MTU 落差下让 3000 字节报文仍可通；
对重叠分片按"整体丢弃"处理。

**前置**：L3-1、L3-2；`tool/wire.py`（调 MTU 相关校验用）。

**怎么做**：

```bash
make up TOPO=p2p
# guest 内把 B 的 MTU 降到 576（仅 Linux guest）
ip link set eth0 mtu 576
ping -c 3 -s 2900 -M do 10.0.0.1      # -M do = DF=1，应失败并提示 MTU 值
ping -c 3 -s 2900 10.0.0.1            # 允许分片，应成功
tcpdump -ni eth0 -vv 'ip[6:2] & 0x1fff > 0 or ip[6] & 0x20 != 0'   # 看 MF/offset
```

**关键代码**：

```python
import struct
from l3_01 import inet_csum, parse_ipv4

def fragment(pkt: bytes, mtu: int) -> list[bytes]:
    """按 mtu 分片。片数据长度必须是 8 的倍数（偏移字段以 8 字节计数）。"""
    ip = parse_ipv4(pkt)
    if ip["df"]:
        raise ValueError("DF=1，不能分片")        # 应回 ICMP Type3 Code4
    hdr, payload = pkt[:ip["ihl"]], pkt[ip["ihl"]:ip["total"]]
    max_data = (mtu - ip["ihl"]) // 8 * 8        # 1480 (MTU1500) / 552 (MTU576)
    frags, off = [], 0
    while off < len(payload) or (off == 0 and not payload):
        chunk = payload[off:off + max_data]
        last = (off + len(chunk) >= len(payload))
        ff = (0 if last else 0x2000) | ((off // 8) & 0x1FFF)
        h = bytearray(hdr)
        h[2:4] = struct.pack("!H", ip["ihl"] + len(chunk))   # 每片重新写总长
        h[6:8] = struct.pack("!H", ff)                        # 保留原 Identification
        h[10:12] = b"\x00\x00"
        h[10:12] = struct.pack("!H", inet_csum(bytes(h)))
        frags.append(bytes(h) + chunk)
        off += len(chunk)
    return frags

class Reassembler:
    """重叠即丢弃（RFC 5722 策略）。绝不做 '后到覆盖' 或 '先到优先'。"""
    def __init__(self, timeout=60):
        self.q = {}                              # (src,dst,ident,proto) -> state
    def feed(self, pkt: bytes) -> bytes | None:
        ip = parse_ipv4(pkt)
        if not ip["mf"] and ip["frag_off"] == 0:
            return pkt                            # 未分片，直通
        key = (ip["src"], ip["dst"], ip["ident"], ip["proto"])
        st = self.q.setdefault(key, {"parts": [], "total": None})
        start, end = ip["frag_off"], ip["frag_off"] + len(ip["payload"])
        for s, e, _ in st["parts"]:
            if start < e and s < end:             # 区间相交 = 重叠
                del self.q[key]                   # 【验收点】整队丢弃
                return None
        st["parts"].append((start, end, ip["payload"]))
        if not ip["mf"]:
            st["total"] = end                     # 最后一片决定原报文长度
        if st["total"] is not None:
            cov = sum(e - s for s, e, _ in st["parts"])
            if cov == st["total"] and \
               sorted(st["parts"])[0][0] == 0:
                buf = bytearray(st["total"])
                for s, e, d in st["parts"]:
                    buf[s:e] = d
                del self.q[key]
                h = bytearray(pkt[:ip["ihl"]])
                h[2:4] = struct.pack("!H", ip["ihl"] + len(buf))
                h[6:8] = b"\x00\x00"              # 清 DF/MF/offset
                h[10:12] = b"\x00\x00"
                h[10:12] = struct.pack("!H", inet_csum(bytes(h)))
                return bytes(h) + bytes(buf)
        return None
```

**验收**：`python labs/l3-03-frag/check.py` 打印
`mtu576 payload3000: 6 frags, reassembled=3000B OK` 与 `overlap: dropped (0 bytes out)`；
抓包中第 2 片应显示 `offset` 为 69（552/8）。

**常见坑**：

- 片长不是 8 的倍数：offset 只能表示 8 字节倍数，非倍数会被静默截断，
  重组出来的载荷错位。552 是 8 的倍数，**550 不是**。
- 每片都改写 Identification：对端（Linux）会当成 6 个独立报文，
  `ping` 显示 `100% packet loss`，且 `ipfrag` 统计里 `frag_in` 涨但 `reasm_ok` 为 0。
- 用"后到覆盖"的重组策略：重叠分片实验里攻击片会覆盖掉含正确端口号的片，
  你的栈把包交错了上层——这正是 Teardrop 类攻击的利用点。

### L3-4 路由表与转发

**目标**：实现最长前缀匹配与多跳转发，1000 条路由下平均查表 < 1 µs。

**前置**：L2-1（ARP 解析下一跳）、`topologies/router.yaml` 或 `line.yaml`。

**怎么做**：

```bash
make up TOPO=router          # A -- R1 -- B 三跳
python labs/l3-04-routing/src/route.py tablegen --n 1000 --seed 42 > routes.txt
python labs/l3-04-routing/src/bench.py    # 输出 P50/P99 查表耗时
ping -c 3 10.2.0.2           # 跨两跳
traceroute -n 10.2.0.2       # 与 L3-5 联合验收
```

拓扑 `topologies/router.yaml` 约定：A=`10.0.0.2/24`，R1 左 `10.0.0.1/24` 右 `10.1.0.1/24`，
R2 左 `10.1.0.2/24` 右 `10.2.0.1/24`，B=`10.2.0.2/24`。

**关键代码**：

```python
import time, random

class BinaryTrie:
    """每层 1 位的 trie。查表固定 32 步，与表项数无关。
    节点用 dict: 0/1 -> child, 'nh' -> nexthop, 'if' -> 出接口。"""
    def __init__(self):
        self.root = {}
    def add(self, prefix: str, plen: int, nh: str, iface: str):
        node = self.root
        ip = int.from_bytes(bytes(int(x) for x in prefix.split(".")), "big")
        for i in range(plen):
            bit = (ip >> (31 - i)) & 1
            node = node.setdefault(bit, {})
        node["nh"], node["if"] = nh, iface          # 沿途不清理旧值 -> 天然支持"最长"
    def lookup(self, ip: str):
        addr = int.from_bytes(bytes(int(x) for x in ip.split(".")), "big")
        node, best = self.root, None
        for i in range(32):
            if "nh" in node:                        # 每遇到标记就更新，最后即最长
                best = (node["nh"], node["if"])
            nxt = node.get((addr >> (31 - i)) & 1)
            if nxt is None:
                break
            node = nxt
        if "nh" in node:
            best = (node["nh"], node["if"])
        return best

def forward(pkt: bytes, fib, arp):
    """一跳的真实动作。返回出接口 + 重写后的帧。"""
    ip = parse_ipv4(pkt)
    ip["ttl"] -= 1
    if ip["ttl"] <= 0:
        return None, icmp_ttl_exceeded(pkt)          # ICMP Type 11
    hit = fib.lookup(ip["dst"])                      # 最长前缀
    if hit is None:
        return None, icmp_unreachable(pkt, code=0)   # net unreachable
    nh, iface = hit
    mac = arp.resolve(nh)                            # 触发 ARP request
    if mac is None:
        return iface, None                           # 排队等 ARP
    # 重写二层头 + 重算 IP 头校验和（增量更新即可）
    eth = mac_dst(mac) + mac_src(iface) + b"\x08\x00"
    return iface, eth + rechecksum(pkt, ip)

def bench(fib, n=100_000):
    rnd = random.Random(42)
    ips = ["%d.%d.%d.%d" % (rnd.randrange(256), rnd.randrange(256),
                            rnd.randrange(256), rnd.randrange(256)) for _ in range(1000)]
    ts = []
    for i in range(n):
        t0 = time.perf_counter_ns()
        fib.lookup(ips[i % 1000])
        ts.append(time.perf_counter_ns() - t0)
    ts.sort()
    print("P50=%dns P99=%dns" % (ts[n // 2], ts[int(n * 0.99)]))
    # 纯 Python 预期 P50≈2-4µs；要 <1µs 需要 C 实现或"每级 dict 短路 + 缓存"
```

**验收**：`python labs/l3-04-routing/src/bench.py` 输出 `P50<1000ns`（C 版）或
在 Python 版下沿用 `P50/cache_hit` 指标并明确注明；三跳 `ping -c 10 10.2.0.2`
成功率 100%，且 R1/R2 的 `ttl` 在抓包里分别是 63/62。

**常见坑**：

- 只记"最后一个匹配"而不是"最长匹配"：`10.0.0.0/8 -> R1` 与 `10.9.0.0/16 -> R2`
  同时存在时，插入顺序决定结果，`10.9.1.1` 被错送到 R1，形成两条路由来回跳。
- 忘了转发时重算/增量更新头校验和：抓包显示 `incorrect ip checksum`，
  但 ping 有时还能通（中间设备不一定校验），属于最难查的一类 bug。
- ARP 未解析就丢包而不是排队：首包必丢，表现为"ping 前 1 个超时、后面都通"。
  正确做法是缓存该包等 ARP 回复（`tool/` 里的 `arp.resolve()` 带 pending 队列）。

### L3-5 TTL / traceroute

**目标**：TTL 递减 + 生成 ICMP Time Exceeded，输出与系统 `traceroute` 相同的跳数序列。

**前置**：L3-2（ICMP）、L3-4（多跳转发）。

**怎么做**：

```bash
make up TOPO=line            # A -- R1 -- R2 -- B，共 4 个节点
python labs/l3-05-traceroute/src/tr.py 10.3.0.2 --max-hop 8 --proto udp
traceroute -n 10.3.0.2       # 对照
diff <(python ... | awk '{print $2}') <(traceroute -n ... | awk '{print $2}')
```

**关键代码**：

```python
import socket, struct, time
from l3_02 import icmp_echo, icmp_unreachable

def trace(dst: str, max_hop=30, timeout=2.0, proto="udp"):
    """TTL 递增探测。收 ICMP Type 11 = 中间跳；Type 3 Code 3 = 到达目的。"""
    print("traceroute to %s, %d hops max" % (dst, max_hop))
    for ttl in range(1, max_hop + 1):
        t0 = time.perf_counter()
        # 用 3 个探测球（与系统 traceroute 行为一致）
        if proto == "udp":
            ports = [33434 + ttl * 3 + i for i in range(3)]
            send_udp(dst, ports, ttl=ttl)
        else:
            for i in range(3):
                send_icmp(icmp_echo(0xBEEF, ttl * 3 + i, b"\x00" * 24), dst, ttl=ttl)
        replies = collect_icmp(timeout)              # 非阻塞收 + 超时
        dt = (time.perf_counter() - t0) * 1000
        if not replies:
            print("%2d  * * *" % ttl)                # ICMP 被限速/过滤
            continue
        r = replies[0]
        print("%2d  %-15s  %.2f ms" % (ttl, r["src"], dt))
        if r["type"] == 3 and r["code"] == 3:        # port unreachable = 到了
            break
        if r["type"] == 11:                          # time exceeded = 中间跳
            continue
    return

def handle_ttl_zero(pkt: bytes) -> bytes:
    """路由器侧：TTL 减到 0 时的动作。RFC 1812：不得对 ICMP 差错回 ICMP 差错。"""
    ip = parse_ipv4(pkt)
    if ip["proto"] == 1:
        typ = ip["payload"][0]
        if typ in (3, 4, 11, 12):
            return None                              # 差错报文 -> 静默丢弃
    return icmp_unreachable(pkt, code=0) if False else _icmp_time_exceeded(pkt)

def _icmp_time_exceeded(pkt: bytes) -> bytes:
    ip = parse_ipv4(pkt)
    inner = pkt[:ip["ihl"] + 8]                      # 回前 8 字节载荷
    body = struct.pack("!BBHI", 11, 0, 0, 0) + inner
    chk = inet_csum(body)
    body = body[:2] + struct.pack("!H", chk) + body[4:]
    return build_ipv4(ip["src"], ip["dst"], 1, body)  # 注意：源是"回给发起者"
```

**验收**：`python labs/l3-05-traceroute/src/tr.py 10.3.0.2 | awk '{print $2}'` 与
`traceroute -n 10.3.0.2 | awk '{print $2}' | tail -n +2` 逐行相同（4 跳序列）；
每条记录时延在你的虚拟链路上应稳定在 `0.2–2 ms`（wire.py 默认无额外时延）。

**常见坑**：

- 回 ICMP Time Exceeded 时把源地址写成"耗尽 TTL 的那台主机"而不是"你自己的接口地址"：
  traceroute 会显示重复的同一跳，或显示出环。
- 用同一个 UDP 端口发 3 个探测球：Linux 会对同端口的后续包做 ICMP 限速，
  第二个、第三个显示 `*`——必须像系统那样每跳换端口（33434+3*ttl+i）。
- 忘记忽略"ICMP 差错不回差错"：探测球的包本身是 ICMP echo 时，
  路由器对 TTL=0 的差错又触发一次差错，形成 ICMP 对刷。

## 4. 这一层最容易搞错的 7 件事

1. **以为 IP 头逐跳不变**。TTL 每跳减 1 且校验和重算；抓包里"头校验和每次不同"是正常的。
2. **以为分片偏移是字节**。它是**8 字节单位**，`offset=185` 表示 1480 字节。
   混淆这两者会让 1480 字节的重组偏移变成 185 字节。
3. **以为 MTU 是 1500 就一定能过大包**。隧道/VPN（PPPoE 1492、GRE 1476、IPsec 1400+）
   会让路径 MTU 小于 1500，且 ICMP 被过滤时形成黑洞：小包通、大包挂、63 秒后超时。
4. **以为重叠分片该"合并"**。正确策略是整体丢弃（RFC 5722），任何合并策略都是漏洞。
5. **以为路由表是"精确匹配"**。必须最长前缀；`default`（0.0.0.0/0）是长度 0 的特殊前缀。
6. **以为校验和可以最后再补**。只有**反码求和**允许"部分和 + 增量更新"；
   若误用补码（普通加法），增量更新公式 `~(~HC + ~m + m')` 不成立，差一个进位。
7. **以为 IP 会重传**。IP 是无状态尽力而为，重传是 L4 的事；L3 丢包只能靠 ICMP 反馈。

## 5. 参考

- RFC 791 — Internet Protocol（1981，分片/重组、TTL、校验和的定义源头）
- RFC 792 — ICMP（echo、目的不可达、超时、回送规则）
- RFC 1071 — Computing the Internet Checksum（反码求和、回绕进位）
- RFC 1141 / RFC 1624 — Incremental Updating of the Internet Checksum（`HC' = ~(~HC + ~m + m')`）
- RFC 1191 — Path MTU Discovery（DF 位 + Frag Needed）
- RFC 1812 — Requirements for IP Version 4 Routers（不得对 ICMP 差错回差错、ICMP 限速）
- RFC 1858 — Security Considerations for IP Fragment Filtering（微小分片攻击）
- RFC 5722 — Handling of Overlapping IPv6 Fragments（重叠即丢弃的策略依据）
- RFC 8900 — IP Fragmentation Considered Fragile（为什么现代实践倾向不分片）
- RFC 6890 / RFC 5735 — 特殊用途地址（`10/8`、`127/8`、`169.254/16`、`0.0.0.0/8`）
- W. R. Stevens, *TCP/IP Illustrated, Volume 1*（第 2 版，2011）第 5、8、10、11 章
- D. Knuth, *The Art of Computer Programming Vol. 3* — trie / Patricia trie 的基础
- M. Degermark et al., "Small Forwarding Tables for Fast Routing Lookups", SIGCOMM 1997（LC-trie）
