# L4 · 传输层

> 传输层负责在"会丢、会乱序、会重复、会重排、会在任意时刻断"的 IP 之上，
> 构造出两条精确的假象：字节流可靠有序、连接有明确的生死两端。
> 它不能省，因为上层（HTTP/SSH/BitTorrent）的任何语义都无法建立在
> "数据块可能永不到达且顺序随机"的前提上——而这两个假象必须由端点用
> 序列号 + 确认 + 重传 + 状态机自行合成，中间设备一概不参与。

## 0. 这一层到底在解决什么

IP 提供的是**不可靠数据报**：不保证送达、不保证顺序、可能重复、可能被分片重排。
若直接把 IP 交给应用，每个应用都要自己写"发出去没回音怎么办"——重传定时器、
去重、重排缓存、拥塞感知，全部重复一遍。传输层把这套机制抽成一次实现，
并且用**端口号**把"一台主机"细分到"主机上的一个进程"，于是
`(源IP, 源端口, 目的IP, 目的端口)` 四元组成为连接的唯一键。

核心机制只有两条，其余都是它们的推论：

- **序列号（SEQ）+ 累积确认（ACK）** 把"不可靠数据报"变成"可靠字节流"。
  ACK=1000 的语义是"我期望下一个字节是 1000"，即"999 及之前全部收到"。
- **滑动窗口（WND）** 把"停等（每次等一个 ACK）"变成"流水线"。
  窗口限制了"已发未确认的字节数"，这就是**流控**，也是 L5 拥塞控制的作用点。

```
            发送端                                    接收端
    +----------------------+                  +----------------------+
    | 已发已确认 | 已发未确认 | 未发但可发 | 不可发 |   接收缓冲 |
    +----------------------+                  +----------------------+
     ^          ^        ^                     ^
   SND.UNA   SND.NXT  SND.UNA+WND          RCV.NXT   RCV.NXT+RCV.WND
                           ^                              |
                           +-------- rwnd 通告 -----------+
              SND.WND = min(cwnd, rwnd)   <-- 关键：两个上限取小
```

若不实现这一层会怎样：用 UDP 传输 10 MB 文件，在 1% 丢包、40 ms RTT 下，
应用层需自行实现重传；若退化为"停等（发一个等一个）"，吞吐上限是
`MSS/RTT = 1460 B / 0.04 s = 36.5 kB/s ≈ 292 kbit/s`，与链路带宽无关——
这就是 1986 年 NSFNET 崩溃时的现象：链路从 32 kbit/s 升到 448 kbit/s，
实际吞吐只从 14 kbit/s 涨到 20 kbit/s。窗口是唯一能突破 `MSS/RTT` 的手段。

另一个必须由端点承担的假象是**连接的生死**：IP 层没有"连接"概念，
一个 RST 报文可能来自完全不相关的旧连接（TIME_WAIT 存在的全部理由），
因此"什么时候可以认为对端还活着"只能用状态机 + 定时器近似。

## 1. 必须理解的机制

### 1.1 TCP 11 状态迁移表（状态 × 事件 × 动作 × 新状态）

| 当前状态 | 收到事件 | 动作 | 新状态 |
|---|---|---|---|
| CLOSED | 被动 OPEN（`listen()`） | 建 TCB，进入监听 | LISTEN |
| CLOSED | 主动 OPEN（`connect()`） | 发 `SYN seq=x`，启动重传定时器 | SYN_SENT |
| LISTEN | 收到 `SYN seq=x` | 发 `SYN seq=y, ACK x+1` | SYN_RCVD |
| LISTEN | 收到 `SYN + 数据` | 同上（数据不入队，待握手完成；TFO 例外） | SYN_RCVD |
| LISTEN | 收到 `ACK` / 其他 | 发 RST，不改状态 | LISTEN |
| SYN_SENT | 收到 `SYN+ACK ack=x+1` | 发 `ACK y+1`，连接建立 | ESTABLISHED |
| SYN_SENT | 只收到 `SYN`（无 ACK） | 同时打开：发 `SYN+ACK` | SYN_RCVD |
| SYN_SENT | 收到 `RST` | 连接被拒（ECONNREFUSED） | CLOSED |
| SYN_SENT | 收到 `FIN`（无 ACK） | 发 `FIN`，稍后关闭 | CLOSED |
| SYN_SENT | 超时（重传 6 次，约 127s） | 放弃，ETIMEDOUT | CLOSED |
| SYN_RCVD | 收到 `ACK y+1` | 握手完成，数据可交付 | ESTABLISHED |
| SYN_RCVD | 收到 `RST` | 删除半开连接（防 SYN flood 靠这个 + syncookies） | LISTEN |
| SYN_RCVD | 重传 `SYN+ACK` 5 次均超时 | 删除半开连接 | CLOSED |
| SYN_RCVD | 应用 `close()` | 发 `FIN` | FIN_WAIT_1 |
| ESTABLISHED | 应用 `close()`（主动关） | 发 `FIN seq=n` | FIN_WAIT_1 |
| ESTABLISHED | 收到 `FIN seq=m`（被动关） | 发 `ACK m+1`，通知应用 EOF | CLOSE_WAIT |
| ESTABLISHED | 收到 `RST` | 立即销毁，ECONNRESET | CLOSED |
| FIN_WAIT_1 | 收到 `ACK`（只确认 FIN） | 无 | FIN_WAIT_2 |
| FIN_WAIT_1 | 收到 `FIN`（同时关，含 ACK） | 确认 FIN | CLOSING |
| FIN_WAIT_1 | 收到 `FIN+ACK`（不分别来） | 确认 FIN，启动 2MSL | TIME_WAIT |
| FIN_WAIT_2 | 收到 `FIN` | 确认 FIN，启动 2MSL | TIME_WAIT |
| FIN_WAIT_2 | 收到 `RST` | 销毁 | CLOSED |
| CLOSE_WAIT | 应用 `close()` | 发 `FIN` | LAST_ACK |
| CLOSING | 收到 `ACK`（确认我的 FIN） | 启动 2MSL | TIME_WAIT |
| LAST_ACK | 收到 `ACK`（确认我的 FIN） | 销毁 TCB | CLOSED |
| TIME_WAIT | 收到 `FIN`（对端重传） | 重发 ACK，**重置** 2MSL 定时器 | TIME_WAIT |
| TIME_WAIT | 收到 `RST` | 提前销毁（RFC 5961 允许） | CLOSED |
| 任意 | 2MSL 定时器到期（60s） | 销毁 TCB，释放四元组 | CLOSED |

**常驻计数器**：FIN_WAIT_1 与 FIN_WAIT_2 各有超时（Linux `tcp_fin_timeout` 默认 60s），
否则一个不守规则的实现能让对端永远停在 FIN_WAIT_2（FIN 洪水攻击，RFC 1858 家族）。

### 1.2 序列号与确认号语义：SYN 占一个序号是最大的坑

- `SEQ` 是 32 位，初始值 ISN 由时钟（RFC 793）或哈希（Linux 用
  `\hash(src,dst,sport,dport) + 4µs 计数器`，RFC 6528）生成，**不可预测**，
  否则攻击者可伪造注入数据（TCP 序列号预测攻击，Morris 1985）。
- **SYN 占用一个序号**：`SYN seq=100` 意味着**第一个数据字节的序号是 101**。
  所以 `SYN+ACK` 的 `ack` 必须是 `x+1`，`FIN` 也占一个序号。
  `connect()` 之后你的 socket 的 `snd.nxt = 101`，应用层写 10 字节得到 `seq 101:111`，
  对端的 `ack` 是 111。
- **纯 ACK 不占序号**：连续发 1000 个 ACK，确认号不变，SEQ 也不推进。
- 32 位序号空间**回绕**：1 Gbit/s 下约 34 秒回绕一次（$2^{32}\times8/10^9$）。
  比较必须用序列号算术（RFC 1982）：`(int32_t)(a - b) > 0`，而不是 `a > b`。
- 每个方向独立：`SEQ/ACK` 双向各自维护 `SND.UNA`、`SND.NXT`、`RCV.NXT`。

```
  client                        server
 SND.UNA=101 (ISN=100)       RCV.NXT 等待 101
   IP: seq=100 SYN, len 1        ->  RCV.NXT=101, 回 ack=101
   <-  seq=200 SYN,ack=101, len 1     server 的 ISN=200，数据从 201 开始
   seq=101, ack=201  (纯 ACK)    ->  连接建立，SND.UNA=101
   seq=101, len 10 (101:111)     ->  ack=111
```

### 1.3 RTO 算法：Jacobson/Karels + Karn

RFC 6298 的算法（Linux 实现一致）：

```
初始（第一个 RTT 采样 R 之前）：RTO = 1 s（RFC 6298 规定；Linux 下限 HZ/5≈200ms）
第一个采样 R：
    SRTT   = R
    RTTVAR = R / 2
    RTO    = SRTT + max(G, 4·RTTVAR)           # G 为时钟粒度
后续采样 R：
    RTTVAR = (1 - 1/4)·RTTVAR + 1/4·|SRTT - R|
    SRTT   = (1 - 1/8)·SRTT   + 1/8·R
    RTO    = SRTT + 4·RTTVAR
钳位：最小 200ms（Linux：TCP_RTO_MIN），最大 60s（TCP_RTO_MAX）
```

数值例子：RTT 稳定在 100 ms 时，SRTT→100ms，RTTVAR→0，RTO→100ms 但被钳到 200 ms。
若 RTT 在 20/180 ms 之间振荡，|SRTT−R| 平均 80 ms → RTTVAR→80 ms → RTO = 100+320 = 420 ms。
**每个 RTO 超时后 RTO 翻倍（指数退避）**：

```
第 1 次重传前等 1s   累计 1s
第 2 次            2s        3s
第 3 次            4s        7s
第 4 次            8s       15s
第 5 次           16s       31s
第 6 次           32s       63s   <- Linux tcp_retries2=15；典型放弃点 63s~924s
```

**Karn 算法**：重传过的报文段**不能**用其 ACK 的到达时刻计算 RTT 采样——
你无法知道这个 ACK 确认的是第一次发送还是第二次（两者相差一个 RTO，会把
RTTVAR 算成几百毫秒，导致 RTO 永久偏高）。
同时 Karn 要求超时后**RTO 直接翻倍**而不是用采样更新，直到收到一个
"从未重传过的段"的 ACK 才恢复采样。Linux 用时间戳选项（RFC 7323）绕过
这个限制（`tcp_timestamps=1`）——因为 TSval 能唯一对应到某次发送。

### 1.4 窗口：`min(cwnd, rwnd)` 与零窗口探测

```
发送窗口 SND.WND = min(cwnd, rwnd)
可发送范围 = [SND.NXT, SND.UNA + SND.WND)
接收窗口 rwnd = RCV.WND - (已收未读字节)     # 通告的是"剩余缓冲"
```

rwnd 通告字段只有 16 位，最大 65535；窗口缩放选项（RFC 7323，`wscale` 14）
可放大到 65535×2^14 ≈ 1 GB。

**零窗口**：接收缓冲满时通告 `win=0`，发送端停止发送但**必须**继续探测
（zero window probe），否则双方永久僵死——接收端的窗口更新 ACK 一旦丢失
（而它不在发送端的重传队列里，纯 ACK 不重传！），双方就都等对方：
发送端等窗口开，接收端等数据。探测包是 1 字节（或 0 字节的纯 ACK）在
窗口外沿之后，接收端必须回 ACK 带上当前窗口。
Linux 探测间隔从 5 s 起翻倍到 120 s 上限（`TCP_PROBE0` 到 `TCP_PROBE1`），
最多 `tcp_retries2` 次后放弃连接。

**糊涂窗口综合征（SWS）**：两端同时犯傻就会退化成 41 字节载荷/40 字节头的链路。
两种诱因与两种免疫：

- **接收端 SWS**：应用每次只读 1 字节就立刻通告 `win=1`，对端发 40 字节头 + 1 字节载荷，
  有效载荷率 2.4%。免疫：不通告小于 `min(MSS, 缓冲/2)` 的窗口。
- **发送端 SWS**：应用每次 `write(1)` 就发一个 41 字节包。免疫：**Nagle 算法**——
  当已有"已发未确认的小段"时，把后续小数据攒起来，直到满 MSS 或收到 ACK 再发。
- **两者组合的经典 40 ms 卡顿**：Nagle + delayed ACK（Linux 最多延迟 40 ms，
  `TCP_DELACK_MAX`，通常 40 ms 且每第二个包 quickack）。发送端等 ACK 才发第二段，
  接收端等第二段才回 ACK → 每个 RTT 只能有 1 个未确认小包，交互式请求-响应
  应用（如 telnet、老式 HTTP/1.0）吞吐掉到 `MSS/(RTT+40ms)`。
  `TCP_NODELAY` 关 Nagle，`TCP_QUICKACK` 关延迟 ACK——**两端只需一端关即可解开**。

### 1.5 快速重传与 SACK

**三个重复 ACK** 意味着"有一个段丢了，但后面的段到了"：

```
 发: 1000 2000 3000 4000 5000  (2000 丢失)
 收: ACK1000, ACK1000, ACK1000   <- 3 个 dup ACK，立即重传 2000，不等 RTO
```

为什么是 3 而不是 1：1~2 个是正常乱序（链路层多路径、LAG 哈希），
3 个使误判概率可接受（RFC 5681 规定。Linux `tcp_reordering` 默认 3）。

**SACK（RFC 2018）** 让接收端把"我还收到了哪些块"告诉发送端，格式是
`kind=5, len, left_edge(4)/right_edge(4) × n`，最多 4 块（40 字节选项空间里
`4×8+2=34`）。有 SACK 时一次丢多个包可以只重传丢失的：
无 SACK 时 Reno 每个 RTT 只能恢复 1 个丢包（一个窗口 8 个包 1% 丢包 →
8 个 RTT 恢复）；有 SACK 时可在 1~2 个 RTT 内补齐。L4-5 的验收要求
**SACK 后重传量下降 > 50%** 就是把这两个数字对比。

`D-SACK`（RFC 2883）额外报告"重复数据到达"，用来诊断"是不是我误重传了"。

### 1.6 TIME_WAIT：为什么 2MSL、为什么是主动关闭方

TIME_WAIT 存在的两个理由：

1. **让最后一个 ACK 有机会重传**。主动关闭方发完最后一个 ACK 后直接进入 CLOSED，
   如果这个 ACK 丢了，对端会重传 FIN；此时四元组已释放，新连接可能占用同一四元组
   并收到这个陌生 FIN → 误关。等待 2MSL（一来一回的最坏寿命）保证旧报文全部过期。
2. **让旧连接的残余报文在网络中死掉**。MSL 是一段报文在网络中的最长存活时间，
   RFC 793 建议 2 分钟，Linux 硬编码 `TCP_TIMEWAIT_LEN = 60 s`（即 MSL=30 s）。

为什么是**主动关闭方**：只有主动关闭方处于"发完 ACK 就没人再管它"的位置；
被动关闭方（CLOSE_WAIT → LAST_ACK → CLOSED）收到的是对端最后的 ACK，
若这个 ACK 丢了它自己会重传 FIN，它的状态机自然能收敛，不需要等待。

**内核参数与诊断**：

```bash
ss -tan state time-wait | wc -l          # 当前 TIME_WAIT 数
sysctl net.ipv4.tcp_max_tw_buckets       # 默认 32768（旧内核 180000），超了打日志并强杀
sysctl net.ipv4.tcp_tw_reuse             # 默认 0/2：仅对"出向连接"且时间戳递增才复用
```

**SO_REUSEADDR 到底放宽了什么**：只放宽一件事——`bind()` 时允许"存在处于
TIME_WAIT 的同名本地端口"。它**不**允许两个 ESTABLISHED/LISTEN 冲突绑定，
**不**允许 5 元组真正重叠的并发连接。真正的多进程监听复用是 `SO_REUSEPORT`
（Linux 3.9+，内核按哈希分派）。所以 `SO_REUSEADDR` 的作用是"重启服务器不用等 60 秒"，
而不是"可以接受重复连接"。L4-6 的验收就是区分这两者。

### 1.7 半开连接与 RST

对端崩溃（不发 FIN）后，本端仍认为连接 ESTABLISHED（**半开连接**）。
检测手段只有三条：keepalive（默认 2h 空闲后每 75 s 探测 9 次，`tcp_keepalive_*`）、
应用层心跳、写数据时的重传超时（63 s ~ 15 min）。收到不匹配任何 TCB 的报文时，
按 RFC 793 回 RST——除非它是 RST（RST 回 RST 会造成 RST 风暴）。
RFC 5961 收紧了这个规则：`ACK` 落在窗口外才回 RST，窗口内则回"挑战 ACK"，
防盲窗内注入。

## 2. 实验清单

| ID | 实验 | 目标 | 硬验收 | 工时 | 难度 |
|---|---|---|---|---|---|
| L4-1 | UDP + 伪首部校验和 | UDP 收发；含伪首部的校验和 | 与内核栈双向收发；错误伪首部的包被丢弃 | 0.5d | ★ |
| L4-2 | TCP 状态机 | 11 状态全覆盖；三次握手/四次挥手 | 状态迁移序列与 RFC 793 图**逐边比对**；半开连接能超时清理 | 3d | ★★★ |
| L4-3 | 超时重传 + RTT 估计 | Jacobson/Karels RTO；指数退避 | 丢包 5% 下吞吐 ≥ 内核栈的 70%；RTO 序列可画图 | 2d | ★★★ |
| L4-4 | 滑动窗口 + 流控 | 接收窗口通告、零窗口探测 | 接收端慢读 → 发送端**被窗口限住**而非丢包；零窗口后能恢复 | 2d | ★★★ |
| L4-5 | 乱序与 SACK | 乱序缓存、去重、SACK 块、快速重传 | 3% 乱序下无重复交付；SACK 后重传量下降 > 50% | 2d | ★★★ |
| L4-6 | TIME_WAIT / 2MSL | 理解并实现 2MSL 等待与端口复用 | 主动关闭端在 2MSL 内**拒绝同四元组新连接**；SO_REUSEADDR 行为对齐 | 1d | ★★ |
| L4-7 | 一致性测试 | 用 `packetdrill` 脚本逐场景验证 | `packetdrill` 全部脚本 PASS，输出测试报告 | 1d | ★★ |

## 3. 逐实验详解

### L4-1 UDP + 伪首部校验和

**目标**：实现带伪首部的 UDP 校验和，与内核栈双向收发；错误伪首部的包被丢弃。

**前置**：L3-1（`inet_csum`）、L3-2（`build_ipv4`/`parse_ipv4`）。

**怎么做**：

```bash
make up TOPO=p2p                                  # A=10.0.0.2  B=10.0.0.1
# B 侧起一个 UDP 回显（标准库，无依赖）
python3 -c "import socket;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);\
s.bind(('10.0.0.1',9999));\
[print(s.recvfrom(2048)[0]) or s.sendto(b'PONG',a) for a in [s.recvfrom(2048)[1]]]"
python tool/rawframe.py --udp-echo 10.0.0.1:9999 --payload "hello"
# 反向：内核 -> 你的栈
python3 -c "import socket;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);\
s.sendto(b'PING',('10.0.0.2',9999))"
```

伪首部 = `源IP(4) + 目的IP(4) + 0 + 协议(1)=17 + UDP长度(2)`，共 12 字节。
UDP 校验和覆盖**伪首部 + UDP 头 + 数据**。校验和结果为 0 时**必须填 0xFFFF**
（RFC 768：全零表示"未使用校验和"）。

**关键代码**：

```python
import struct
from l3_01 import inet_csum

def pseudo_header(src: str, dst: str, proto: int, length: int) -> bytes:
    a = lambda s: bytes(int(x) for x in s.split("."))
    return a(src) + a(dst) + struct.pack("!BBH", 0, proto, length)

def udp_send(src, dst, sport, dport, payload: bytes) -> bytes:
    length = 8 + len(payload)
    ph = pseudo_header(src, dst, 17, length)
    hdr = struct.pack("!HHHH", sport, dport, length, 0)
    c = inet_csum(ph + hdr + payload)
    if c == 0:
        c = 0xFFFF                       # 【坑】反码里 0 表示"没有校验和"
    return struct.pack("!HHHH", sport, dport, length, c) + payload

def udp_recv(src, dst, seg: bytes) -> bytes | None:
    sport, dport, length, c = struct.unpack("!HHHH", seg[:8])
    if length != len(seg):               # 长度字段必须自洽
        return None
    ph = pseudo_header(src, dst, 17, length)
    if inet_csum(ph + seg) != 0:
        return None                      # 【验收点】错伪首部 -> 丢弃
    return seg[8:]

def check_pseudo_mismatch():
    """把目的 IP 改成 10.9.9.9 算校验和，再按真实 dst 校验 -> 必须失配。"""
    seg = udp_send("10.0.0.2", "10.9.9.9", 1234, 9999, b"hello")
    assert udp_recv("10.0.0.2", "10.0.0.1", seg) is None
    print("pseudo-header mismatch dropped: PASS")
```

**验收**：`python labs/l4-01-udp/check.py` 输出 `echo PONG ok`、`pseudo-header mismatch
dropped: PASS`，双向收发各 3 个包全通过；`tcpdump -ni eth0 -vv udp` 显示
`UDP, length 13` 且无 `bad udp cksum`。

**常见坑**：

- 忘加伪首部：`tcpdump` 报 `bad udp checksum 0x1a2b should be 0x...`，
  但**本机回环**测试能通过（很多 OS 对出向 UDP 校验和不校验），
  一旦跨 VM 就被内核静默丢弃，表现为"发出去了但没人回"。
- 校验和算出 0 直接填 0：对端当作"无校验和"接受，但你的意图是"校验过"。
  只在 IPv4 允许 0（IPv6 禁止 0，必须用 0xFFFF）。
- UDP 长度字段写成 MTU 或缓冲大小：`tcpdump` 解析剩余数据为以太网填充，
  报 `UDP, bad length`。

### L4-2 TCP 状态机

**目标**：11 状态全覆盖，迁移序列与 RFC 793 图逐边一致；半开连接能超时清理。

**前置**：L3-1~L3-4（IP 收发与校验和）、L4-1（端口复用）。

**怎么做**：

```bash
make up TOPO=p2p
python labs/l4-02-tcp-state-machine/src/tcpd.py --listen 10.0.0.2:8080 --trace states.log
# B（Linux）侧
curl -v http://10.0.0.1:8080/          # 不行，服务在 A 上
curl -v http://10.0.0.2:8080/small     # 内核 connect -> 你的应答
ss -tan                                # 对照内核的状态
# 半开连接：在 B 上 kill -9 curl 触发不发 FIN 的崩溃
python labs/l4-02-tcp-state-machine/check.py --half-open   # 期望 63s 后清理
```

**关键代码**：

```python
import struct, time
from l3_02 import build_ipv4
from l3_04 import forward
from l3_01 import inet_csum

CLOSED, LISTEN, SYN_SENT, SYN_RCVD, ESTAB, FIN_W1, FIN_W2, \
    CLOSING, TIME_WAIT, CLOSE_WAIT, LAST_ACK = range(11)
NAME = {CLOSED: "CLOSED", LISTEN: "LISTEN", SYN_SENT: "SYN_SENT",
        SYN_RCVD: "SYN_RCVD", ESTAB: "ESTABLISHED", FIN_W1: "FIN_WAIT_1",
        FIN_W2: "FIN_WAIT_2", CLOSING: "CLOSING", TIME_WAIT: "TIME_WAIT",
        CLOSE_WAIT: "CLOSE_WAIT", LAST_ACK: "LAST_ACK"}

FIN, SYN, RST, PSH, ACK, URG = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20

class TCB:
    def __init__(self, laddr, raddr):
        self.laddr, self.raddr = laddr, raddr
        self.state = LISTEN
        self.snd_una = self.snd_nxt = self.iss = 0
        self.rcv_nxt = 0
        self.rwnd, self.cwnd = 65535, 1460 * 10
        self.rcv_buf, self.ooo = {}, {}       # seq -> bytes

    def rcv(self, seg: "Segment") -> bytes | None:
        """返回要回给对端的 TCP 段字节（None = 静默丢弃）。"""
        if seg.flags & RST:
            self.state = CLOSED                # 任何状态收到 RST 都直接死
            return None
        if self.state == LISTEN:
            if seg.flags & SYN:
                self.iss = seg.seq                   # 记住对端 ISN
                self.rcv_nxt = seg.seq + 1           # 【关键】SYN 占一个序号
                self.snd_nxt = 0x1234_5678
                self.state = SYN_RCVD
                return self.emit(seq=self.snd_nxt, ack=self.rcv_nxt,
                                 flags=SYN | ACK, data=b"")
            return self.emit(seq=0, ack=seg.seq + len(seg.data), flags=RST, data=b"")
        if self.state == SYN_RCVD:
            if seg.flags & ACK and seg.ack == self.snd_nxt + 1:
                self.snd_una = self.snd_nxt = self.snd_nxt + 1   # 我方 SYN 被确认
                self.state = ESTAB
            return None
        if self.state == ESTAB:
            if seg.flags & FIN:
                self.rcv_nxt = seg.seq + len(seg.data) + 1       # FIN 也占序号
                self.state = CLOSE_WAIT
                return self.emit(ack=self.rcv_nxt, flags=ACK, data=b"")
            if seg.seq == self.rcv_nxt and seg.data:
                self.rcv_buf[seg.seq] = seg.data
                self.rcv_nxt += len(seg.data)
                return self.emit(ack=self.rcv_nxt, flags=ACK, data=b"")
            return None

    def close(self):                            # 应用主动关闭
        if self.state == ESTAB:
            self.state = FIN_W1                 # 发 FIN，FIN 占 1 个序号
            self.snd_nxt += 1
            return self.emit(flags=FIN | ACK, data=b"")
        if self.state == CLOSE_WAIT:
            self.state = LAST_ACK
            self.snd_nxt += 1
            return self.emit(flags=FIN | ACK, data=b"")

    def emit(self, seq=None, ack=0, flags=ACK, data=b"") -> bytes:
        seq = self.snd_nxt if seq is None else seq
        hdr = struct.pack("!HHIIBBHHH", 8080, self.raddr[1], seq, ack,
                          5 << 4, flags, self.rwnd, 0, 0)
        c = inet_csum(pseudo_header(self.laddr[0], self.raddr[0], 6,
                                    len(hdr) + len(data)) + hdr + data)
        hdr = hdr[:16] + struct.pack("!H", c) + hdr[18:]
        return hdr + data
```

**验收**：`make check L4-2` 比较 `states.log` 与 `labs/l4-02-tcp-state-machine/expected/rfc793.edges`，
输出 `edges matched: 11/11 states, 24/24 transitions`；`--half-open` 模式打印
`half-open cleaned after 63.2s`（±2 s）。

**常见坑**：

- SYN 不占序号：对端（Linux）回 `ACK 1` 后你把数据序号算错一位，
  表现为 `curl` 报 `connection reset by peer`，抓包看到一个 1 字节的偏移。
- 在 SYN_RCVD 收到 RST 后仍保留状态：`ss -tan` 出现大量 `SYN-RECV`，
  每 60 s 涨一批——SYN flood 的雏形，必须删 TCB 或启用 syncookies。
- FIN_WAIT_2 无超时：对端永不发 FIN 时 TCB 泄漏，1000 次连接后内存耗尽。
  Linux 用 `tcp_fin_timeout=60`。

### L4-3 超时重传 + RTT 估计

**目标**：Jacobson/Karels RTO、Karn 算法、指数退避；5% 丢包下吞吐 ≥ 内核的 70%。

**前置**：L4-2（能建立连接并收发）。

**怎么做**：

```bash
make up TOPO=p2p
python tool/wire.py --loss 5% --delay 20ms --seed 42 --pcap /tmp/l43.pcap &
python labs/l4-03-rto/src/send.py --host 10.0.0.1 --port 9000 --bytes 2000000 \
    > /tmp/mine.json
# 对照组：B 上用内核栈
ssh guest-b "python3 -m http.server 9001"   # 或 nc
python tool/wire.py --loss 5% --delay 20ms --seed 42     # 相同损伤分布
python labs/l4-03-rto/src/compare.py /tmp/mine.json      # 计算 my/BW / kernel/BW
```

**关键代码**：

```python
import time

class RttEstimator:
    """RFC 6298 + Karn。所有量以秒为单位。"""
    RTO_MIN, RTO_MAX, RTO_INIT = 0.200, 60.0, 1.0

    def __init__(self):
        self.srtt = None
        self.rttvar = None
        self.rto = self.RTO_INIT
        self.backoff = 0

    def sample(self, rtt: float, retransmitted: bool):
        if retransmitted:                     # 【Karn】重传样本不能用
            return
        if self.srtt is None:
            self.srtt, self.rttvar = rtt, rtt / 2.0
        else:
            self.rttvar = 0.75 * self.rttvar + 0.25 * abs(self.srtt - rtt)
            self.srtt = 0.875 * self.srtt + 0.125 * rtt
        self.rto = min(self.RTO_MAX,
                       max(self.RTO_MIN, self.srtt + 4 * self.rttvar))
        self.backoff = 0                      # 有有效采样 -> 退避归零

    def on_timeout(self):
        self.backoff += 1
        self.rto = min(self.RTO_MAX, self.rto * 2)   # 指数退避
        return self.rto

class RetxQueue:
    """按段记录发送时间与重传次数；只在第一次发送时打时间戳。"""
    def __init__(self):
        self.segs = []                        # [start, end, first_tx, retx_count]
    def push(self, start, end):
        self.segs.append([start, end, time.monotonic(), 0])
    def ack(self, ack_no, est):
        while self.segs and self.segs[0][1] <= ack_no:
            s = self.segs.pop(0)
            # 只有"从未重传"的段才产生 RTT 采样
            est.sample(time.monotonic() - s[2], retransmitted=(s[3] > 0))
    def due(self, now):
        return [s for s in self.segs if now - s[2] >= self_rto]

def self_rto(est, seg):
    return est.rto
```

**验收**：`python labs/l4-03-rto/src/compare.py /tmp/mine.json` 输出
`mine=1.21MB/s kernel=1.58MB/s ratio=0.77 PASS (>0.70)`；
`expected/rto_trace.png` 里 RTO 序列应为单调阶梯 `0.2, 0.4, 0.8, 1.6, 3.2 …`
（纯超时期间），恢复后回落到 `SRTT+4·RTTVAR ≈ 0.22s`。

**常见坑**：

- 用重传段的 ACK 采样：RTT 被算成 `RTT+超时`，RTTVAR 暴涨，RTO 长期卡在 2~3 s，
  吞吐掉到内核的 30%（Karn 算法存在的全部理由）。
- 没有 RTO 下限：链路 RTT 稳定在 0.2 ms（本机 socket 后端），RTO 算出 0.4 ms，
  与定时器粒度（Linux `HZ=250` → 4 ms）冲突，触发无意义的重传风暴。
  必须钳到 200 ms。
- 超时后不重置 SND.NXT（回到 SND.UNA 重发）：只有新数据被重传，
  丢失的旧数据永远不重发，应用看到"连接卡住"。

### L4-4 滑动窗口 + 流控

**目标**：接收窗口通告、零窗口探测；接收端慢读时发送端被窗口限住而非丢包。

**前置**：L4-3。

**怎么做**：

```bash
make up TOPO=p2p
# 接收端故意慢读：每秒只 read 4096 字节
python labs/l4-04-window/src/sink.py --host 10.0.0.2 --port 9100 --read-rate 4096 \
    --rcvbuf 8192 --trace wnd.log
python labs/l4-04-window/src/blast.py --host 10.0.0.1 --port 9100 --bytes 50000000
# 观察：发送端 snd_wnd 从 8192 掉到 0，随后每 5s 一次零窗口探测
python labs/l4-04-window/src/plot.py wnd.log --out /tmp/wnd.png
```

**关键代码**：

```python
MIN_WND = 1460            # 不通告小于 MSS 的窗口（防接收端 SWS）
ZWP_MIN, ZWP_MAX = 5.0, 120.0

class Sender:
    def __init__(self):
        self.una = self.nxt = 0
        self.rwnd = 65535
        self.cwnd = 1460
        self.zwp_timer = None
        self.zwp_interval = ZWP_MIN
    @property
    def wnd(self):
        return min(self.cwnd, self.rwnd)          # 【核心】两个上限取小
    def can_send(self):
        return self.nxt < self.una + self.wnd
    def on_ack(self, ack, win):
        self.una = ack
        self.rwnd = win
        if win == 0:
            if self.zwp_timer is None:            # 【核心】零窗口必须探测
                self.zwp_timer = ZWP_MIN
        else:
            self.zwp_timer = None
            self.zwp_interval = ZWP_MIN
    def tick(self, dt):
        if self.zwp_timer is None:
            return None
        self.zwp_timer -= dt
        if self.zwp_timer > 0:
            return None
        # 探测：发 1 字节在 una+wnd 之后（窗口外），对端必须回 ACK 带新窗口
        self.zwp_interval = min(ZWP_MAX, self.zwp_interval * 2)
        self.zwp_timer = self.zwp_interval
        return ("probe", self.una + self.wnd, self.una + self.wnd + 1)

class Receiver:
    def __init__(self, rcvbuf=8192):
        self.buf = {}
        self.rcv_nxt = 0
        self.unread = 0
        self.cap = rcvbuf
    def advertise(self):
        win = self.cap - self.unread
        if win < MIN_WND and win < self.cap:
            win = 0                               # 有数据但要读走 -> 先通告 0，别挤牙膏
        return win
    def app_read(self, n):
        self.unread = max(0, self.unread - n)      # 读走后窗口变大，需要窗口更新 ACK
        return self.advertise()
```

**验收**：`python labs/l4-04-window/src/check.py wnd.log` 输出
`zero-window at t=3.1s, probes at 5s/10s/20s/40s, resumed at t=71s, retrans=0`——
**retrans 必须为 0**（说明是被窗口限住而不是被丢包限住）；`/tmp/wnd.png` 中
`min(cwnd,rwnd)` 曲线在零窗口区段压平到 0。

**常见坑**：

- 把窗口当"包数"：TCP 窗口单位是**字节**，8000 表示 8000 字节而不是 8000 个包。
- 通告 1~10 字节的小窗口：对端发 40 字节头 + 1 字节载荷，链路上千个小包，
  有效利用率 2.4%。必须 `min(MSS, cap/2)` 门限。
- 零窗口后不发探测（只等窗口更新 ACK）：一旦那个 ACK 丢了就永久僵死。
  抓包特征是发送端静默 30 分钟以上、双方都没有重传。

### L4-5 乱序与 SACK

**目标**：3% 乱序下无重复交付；SACK 使重传量下降 > 50%。

**前置**：L4-3、L4-4。

**怎么做**：

```bash
make up TOPO=p2p
python tool/wire.py --reorder 3% --reorder-delay 3 --pcap /tmp/reorder.pcap &
python labs/l4-05-sack/src/send.py --host 10.0.0.1 --port 9200 --sack on  --bytes 5000000
python labs/l4-05-sack/src/send.py --host 10.0.0.1 --port 9200 --sack off --bytes 5000000
python labs/l4-05-sack/src/check.py --pcap /tmp/reorder.pcap
```

**关键代码**：

```python
DUP_THRESH = 3

class SackReceiver:
    def __init__(self):
        self.rcv_nxt = 0
        self.blocks = []                     # [(left,right)] 升序、不重叠，最多 4 个
    def on_data(self, seq, data):
        end = seq + len(data)
        if seq == self.rcv_nxt:
            self.rcv_nxt = end
            # 合并紧邻的乱序块
            for i, (l, r) in enumerate(self.blocks):
                if l == self.rcv_nxt:
                    self.rcv_nxt = r
                    self.blocks.pop(i)
                    break
            return "in-order"
        if seq < self.rcv_nxt:
            return "dup"                      # D-SACK：报告重复，不交付
        self._add_block(seq, end)
        return "ooo"
    def _add_block(self, l, r):
        for i, (bl, br) in enumerate(self.blocks):
            if bl <= l and r <= br:
                return                        # 已覆盖
        self.blocks.append((l, r))
        self.blocks.sort()
        merged = []
        for l, r in self.blocks:
            if merged and l <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], r))
            else:
                merged.append((l, r))
        self.blocks = merged[-4:]             # 选项空间只放 4 块
    def sack_option(self):
        out = struct.pack("!BB", 5, 2 + 8 * len(self.blocks))
        for l, r in self.blocks:
            out += struct.pack("!II", l, r)
        out += b"\x01" * ((4 - len(out) % 4) % 4)     # NOP 对齐到 4 字节
        return out

class Sender:
    def __init__(self):
        self.dupacks = 0
        self.sacked = []
    def on_ack(self, ack, sack_blocks):
        if ack > self.una:
            self.una, self.dupacks = ack, 0
            self.sacked = [b for b in self.sacked if b[1] > ack]
            return None
        self.dupacks += 1
        if sack_blocks:
            self.sacked = sack_blocks          # 知道哪些已经收到，不必重传
        if self.dupacks == DUP_THRESH:         # 快速重传：不等 RTO
            return ("fast-retx", self.una)     # 重传 una 处的空洞
        if self.dupacks > DUP_THRESH:
            return ("retx-next-hole", self.sacked)   # 有 SACK 时继续补洞
        return None
```

**验收**：`python labs/l4-05-sack/src/check.py --pcap /tmp/reorder.pcap` 输出
`delivered=5000000B dup_delivered=0B`，以及 `retrans_bytes: sack_on=210KB
sack_off=520KB reduction=59.6% PASS (>50%)`。乱序场景下 fast-retx 计数应 > 0
且 RTO 超时计数 = 0。

**常见坑**：

- 用 `seq > rcv_nxt` 判断乱序（未做序列号算术）：回绕后（1 Gbit/s 下 34 秒）
  整个流被判为"乱序"，接收端开始疯狂缓存。必须 `(int32_t)(seq - rcv_nxt) > 0`。
- SACK 块左边界写成 `left+1`（把 left_edge 当成"最后一个已收字节"）：
  Linux 会回 D-SACK 把你的重传判为"多余"，重传率不降反升。
- 3 个 dup ACK 就重传但**不重置 dupacks**：每多一个 dup ACK 重传一次，
  形成重传风暴（1% 丢包下重传量涨 10 倍）。

### L4-6 TIME_WAIT / 2MSL

**目标**：实现 2MSL 等待；证明主动关闭方在 2MSL 内拒绝同四元组新连接；
区分 `SO_REUSEADDR` 与 `SO_REUSEPORT`。

**前置**：L4-2。

**怎么做**：

```bash
make up TOPO=p2p
python labs/l4-06-timewait/src/server.py --port 9300 --trace tw.log
# A 侧（你的栈，主动关闭者）
python labs/l4-06-timewait/src/client.py --connect 10.0.0.1:9300 --then-close
ss -tan | grep 9300        # 观察内核侧：你会发现 TIME-WAIT 在客户端一侧
# 立刻用同一源端口重连（不带 SO_REUSEADDR）
python labs/l4-06-timewait/src/client.py --connect 10.0.0.1:9300 \
    --sport 40000 --then-close        # 第二次必须报 EADDRNOTAVAIL/EADDRINUSE
# 带 SO_REUSEADDR
python labs/l4-06-timewait/src/client.py --connect 10.0.0.1:9300 \
    --sport 40000 --reuseaddr --then-close   # 允许 bind，但新 SYN 会被丢弃/收到？
```

注意实测细节：Linux 上 `SO_REUSEADDR` 允许 `bind()` 成功，但同时刻的旧四元组
若仍在 TIME_WAIT，`connect()` 出去的 SYN 会因四元组重复被内核网络栈视为
"旧连接的重复包"而被拒（RST 或静默）。这就是"`SO_REUSEADDR` 只放宽 bind，
不放宽'接受重复连接'"的分界线。

**关键代码**：

```python
import time
MSL = 30.0                    # Linux 内核 MSL 硬编码 30s，2MSL = 60s
TW_LEN = 2 * MSL

class TimeWaitBox:
    """保存 TIME_WAIT 四元组 -> 过期时刻。任何入向报文都要先查这里。"""
    def __init__(self):
        self.table = {}                     # (sip,sport,dip,dport) -> expire_ts
    def enter(self, key, now=None):
        self.table[key] = (now or time.monotonic()) + TW_LEN
    def check(self, key, now=None):
        exp = self.table.get(key)
        if exp is None:
            return "ok"
        if (now or time.monotonic()) < exp:
            return "in-timewait"             # 新 SYN -> 丢弃（或按 RFC 1122 回 RST）
        del self.table[key]
        return "ok"
    def on_retransmit_fin(self, key, now=None):
        """TIME_WAIT 中收到重传 FIN -> 重发 ACK 并【重置】2MSL 定时器。"""
        if key in self.table:
            self.table[key] = (now or time.monotonic()) + TW_LEN
            return "re-ack"
        return None
    def gc(self, now=None):
        now = now or time.monotonic()
        for k in [k for k, v in self.table.items() if v <= now]:
            del self.table[k]

def close_active(tcb, box):
    """主动关闭方：发 FIN -> FIN_WAIT_1 -> ... -> TIME_WAIT -> 2MSL -> CLOSED"""
    tcb.state = FIN_W1
    return None

def on_final_ack(tcb, box):
    key = (tcb.laddr[0], tcb.laddr[1], tcb.raddr[0], tcb.raddr[1])
    box.enter(key)                          # 【核心】只有主动关闭方进 TIME_WAIT
    tcb.state = TIME_WAIT
    return TW_LEN                           # 60s

def bind_with_reuse(port, reuseaddr=False, reuseport=False):
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if reuseaddr:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # 只放宽 bind
    if reuseport:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)   # 多进程分派
    s.bind(("0.0.0.0", port))
    return s
```

**验收**：`make check L4-6` 输出 `tw_entered_active_side=PASS`、
`reconnect_within_60s=REFUSED (t=1.2s)`、`reconnect_after_62s=OK`、
`reuseaddr_bind=OK but connect=RST (expected)`；`ss -tan | grep -c TIME-WAIT`
在测试结束后应为 1（你的栈），60 s 后归零。

**常见坑**：

- 被动关闭方也进 TIME_WAIT：内核侧 `ss` 显示 TIME_WAIT 数量翻倍，
  端口耗尽（`tcp_max_tw_buckets=32768` 打满后内核开始强杀并打 dmesg 警告）。
- 把 MSL 当成 RTT 或者用 2 s 代替 60 s：旧连接的重复 FIN 能击中新连接，
  表现为"新建的连接莫名其妙立刻 shutdown"，抓包看到 1 秒内 FIN。
- 以为 `SO_REUSEADDR` 能接受重复连接：在 L4-6 的第二个客户端里它 bind 成功，
  但 SYN 被丢弃，`connect()` 超时 63 s，误判为"网络不通"。

### L4-7 一致性测试（packetdrill）

**目标**：用 `packetdrill` 脚本逐场景验证状态机与重传行为，全部 PASS。

**前置**：L4-2、L4-3、L4-5；`packetdrill`（Linux：`apt install packetdrill`，
macOS 需在 Linux guest 内跑，见 [docs/00-map.md](00-map.md) 的嵌套退路）。

**怎么做**：

```bash
# 装 packetdrill（在 Linux 侧，或 Alpine guest 内）
sudo apt-get install -y packetdrill || (git clone https://github.com/google/packetdrill && cd packetdrill/gtests/net/packetdrill && ./configure && make)
# 脚本放在 labs/l4-07-packetdrill/scripts/
packetdrill --verbose --strict --tolerance_usecs=10000 ./basic_handshake.pd
packetdrill --verbose ./zero_window_probe.pd
packetdrill --verbose ./loss_rto.pd
packetdrill --verbose ./sack_recovery.pd
packetdrill ./run_all.sh   # 一键跑全部并生成 report.txt
```

**关键代码**（`basic_handshake.pd`，真实 packetdrill 语法）：

```
// 说明：服务端在内核栈上，脚本扮演客户端；时间单位秒，`+0` 表示"相对上一条再过 0s"
// 语法：`<` = 从对端收到，`>` = 从内核发出，无前缀 = 系统调用
0.000   socket(AF_INET, SOCK_STREAM, IPPROTO_TCP) = 3
+0      setsockopt(3, SOL_SOCKET, SO_REUSEADDR, [1], 4) = 0
+0      bind(3, {sin_family=AF_INET, sin_port=htons(8080),
                 sin_addr=inet_addr("10.0.0.1")}, 16) = 0
+0      listen(3, 1) = 0
// 客户端发 SYN，seq=0，无数据，窗口 65535，带 MSS 与 SACK 选项
+0.100  < S 0:0(0) win 65535 <mss 1460, sackOK, nop, wscale 7>
// 服务端必须回 SYN+ACK，且 ack 必须是 1（SYN 占一个序号）
+0      > S. 0:0(0) ack 1 win 65535 <mss 1460, sackOK, nop, wscale 7>
// 客户端确认，握手完成
+0.010  < . 1:1(0) ack 1 win 65535
0.020   accept(3, ..., ...) = 4
// 客户端发 10 字节数据
+0.010  < P. 1:11(10) ack 1 win 65535
// 内核必须回 ACK=11
+0      > . 1:1(0) ack 11 win 65535
// 内核回显那 10 字节（应用层 echo），seq 从 1 开始
+0.005  > P. 1:11(10) ack 11 win 65535
// 客户端确认并关闭
+0.020  < . 11:11(0) ack 11 win 65535
+0.010  < F. 11:11(0) ack 11 win 65535
+0      > . 1:1(0) ack 12 win 65535
+0      > F. 11:11(0) ack 12 win 65535
+0.010  < . 12:12(0) ack 12 win 65535
```

**零窗口脚本**（`zero_window_probe.pd`）关键片段：

```
+0   < P. 1:11(10) ack 1 win 0        // 通告零窗口
+0   > . 1:1(0) ack 11 win 0
// 内核必须继续发零窗口探测，间隔约 5s 起翻倍
+5.0 > . 1:1(0) ack 11 win 0
+5.0 > . 1:1(0) ack 11 win 0
+10.0 > . 1:1(0) ack 11 win 0
```

**验收**：`labs/l4-07-packetdrill/run_all.sh` 输出
`PASS basic_handshake 12 asserts / PASS zero_window_probe 7 / PASS loss_rto 9 /
PASS sack_recovery 11`，`report.txt` 里 `failed=0`，且脚本里
`--tolerance_usecs=10000` 的容差被记录（10 ms 容差对应虚拟链路抖动 < 1 ms）。

**常见坑**：

- 脚本里 `ack 1` 写成 `ack 0`：packetdrill 立刻报
  `Assertion failed at line N: expected ACK 1, got ack 0`——SYN 占序号就体现在这。
- 时间写成绝对时间（`5.0 < ...`）而不是相对（`+5.0`）：脚本会在第 5 秒
  才第一次动作，前面全空，超时 `not enough traffic`。
- 在 macOS 上直接跑（无内核栈可控）：packetdrill 必须跑在**它要测试的那台
  Linux**上，因为它注入的是该机内核的 socket 调用序列。

## 4. 这一层最容易搞错的 7 件事

1. **SYN 和 FIN 各占一个序号**。`SYN seq=100` → 数据从 101 开始；`FIN` 之后
   `rcv_nxt` 再 +1。少算一个 1 会导致整条流错位。
2. **窗口单位是字节不是包**，且 `SND.WND = min(cwnd, rwnd)`。只实现 rwnd 会在
   L5 里表现成"链路上永远不丢包但吞吐只有内核的 20%"。
3. **重传样本不能算 RTT**（Karn）。违反它 RTO 会永久偏高，5% 丢包下吞吐掉到 30%。
4. **纯 ACK 不重传，所以零窗口必须探测**。依赖"对端会重发窗口更新 ACK"是错的。
5. **TIME_WAIT 只在主动关闭方，时长 2MSL=60s（Linux）**。且收到重传 FIN 要
   重置定时器、重发 ACK。
6. **`SO_REUSEADDR` 只放宽 bind，不放宽"接受重复四元组"**；多进程负载需要
   `SO_REUSEPORT`。
7. **Nagle 与 delayed ACK 叠加 = 每 RTT 一个包（含 40 ms 延迟）**。交互式应用
   必须至少一端 `TCP_NODELAY`，否则 `MSS/(RTT+40ms)` 就是吞吐天花板。

## 5. 参考

- RFC 9293 — Transmission Control Protocol（TCP）(2022，取代 RFC 793，规范现状)
- RFC 793 — Transmission Control Protocol（原始状态机图，L4-2 的比对基准）
- RFC 6298 — Computing TCP's Retransmission Timer（SRTT/RTTVAR/RTO 与指数退避）
- RFC 1122 — Requirements for Internet Hosts, §4.2.2/4.2.3（零窗口探测、RST 规则）
- RFC 5681 — TCP Congestion Control（慢启动/cwnd 的规范定义，与 L5 衔接）
- RFC 2018 — TCP Selective Acknowledgment Options（SACK 块格式）
- RFC 2883 — An Extension to SACK: D-SACK（重复数据报告）
- RFC 7323 — TCP Extensions for High Performance（窗口缩放、时间戳、PAWS）
- RFC 5961 — Improving TCP's Robustness to Blind In-Window Attacks（RST 挑战 ACK）
- RFC 6528 — Defending against Sequence Number Attacks（ISN 生成）
- RFC 1982 — Serial Number Arithmetic（序号回绕比较，`(int32)(a-b)>0`）
- RFC 4787 — Network Address Translation Behavioral Requirements（UDP 超时与映射，L7 衔接）
- V. Jacobson, "Congestion Avoidance and Control", SIGCOMM 1988（RTT 估计与 Karn 算法的出处）
- P. Karn, C. Partridge, "Improving Round-Trip Time Estimates in Reliable Transport Protocols", SIGCOMM 1987
- J. Nagle, "Congestion Control in IP/TCP Internetworks", RFC 896（1984）
- J. Postel, "The TCP Maximum Segment Size and Related Topics", RFC 879
- W. R. Stevens, *TCP/IP Illustrated, Volume 1*（2011，第 2 版）§12–§15
- G. Wright, W. R. Stevens, *TCP/IP Illustrated, Volume 2: The Implementation*（BSD 实现细节）
- packetdrill 源码与用例：<https://github.com/google/packetdrill>（`gtests/net/packetdrill`）
