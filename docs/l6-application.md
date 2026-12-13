# L6 · 应用层

> 定位：L1–L5 让**字节可靠地到达**，L6 决定**字节是什么意思**。这一层不能省，因为它是唯一一层
> 有"外部裁判"的——你的 TCP 栈再漂亮，浏览器打开你的页面出现一个 400，前面五层全部归零。

## 0. 这一层到底在解决什么

前面五层全部是**无歧义的**：校验和不对就是不对，序号缺一个就是缺一个。应用层不是。
同样是 26 个字节，放在 `Content-Length: 26` 后面是正文，放在 `1a\r\n` 后面也是正文，
放在 DNS 的 TC 位后面则是"请改用 TCP 重问"。**语义由上下文决定，上下文由格式约定。**

所以应用层的失效模式和下面五层完全不同：
下面五层失败于**物理世界**（噪声、拥塞、超时），应用层失败于**约定漂移**
（半包、粘包、编码不一致、单复数、缓存过期、密钥版本、能力协商失败）。

```
      your stack                             real world
+------------------------+           +---------------------------+
| HTTP/1.1 server        |<--------->| Chrome 128 / curl 8       |
| DNS iter. resolver     |<--------->| 13 roots / 1500+ anycast  |
| BitTorrent client      |<--------->| swarm: 10^2 .. 10^4 peers |
| WireGuard-lite         |<--------->| wg 1.0.2023 (in-kernel)   |
| SSH client             |<--------->| OpenSSH 9.7p1             |
+------------------------+           +---------------------------+
```

这五条箭头就是本层的验收：**每一条都指向一个不由你控制的实现**。
你要么符合规范，要么对方不认——没有第三种结果。这也是 L6 比 L4 更"硬"的地方：
L4 你只要跟一个内核栈对话，L6 你要跟五个独立演化了二十年的实现对话。

关键数值（本层的"物理常数"）：

| 量 | 数值 | 为什么重要 |
|---|---|---|
| HTTP 头总大小上限 | 8 KB（nginx `large_client_header_buffers 4 8k`） | 超过返回 431/400，压测时容易撞 |
| 持久连接空闲超时 | nginx 75 s、Apache 5 s | 客户端连接池必须短于此，否则撞半关连接 |
| 单连接最大请求数 | nginx `keepalive_requests` 1000 | 压测 1000 个请求正好卡在边界上 |
| 浏览器每源并发连接 | 6（HTTP/1.1 惯例） | 50 并发 = 至少 9 个连接，keep-alive 才有效 |
| DNS UDP 载荷 | 512 B 无 EDNS0 / 1232 B 有 EDNS0 | 超过即 TC=1，必须回落 TCP |
| 根服务器 | 13 个地址名 / 1700+ 个任播实例 | 单实例 RTT 决定冷启动查询延迟 |
| BitTorrent piece | 256 KiB – 4 MiB | piece 越大，校验粒度越粗、重传代价越高 |
| BitTorrent block | 16 KiB（`2^14`） | request 消息的固定单位 |
| WireGuard 握手 | 1 RTT（2 条消息：148 B + 92 B） | 1-RTT 是它相对 IPsec IKEv2 的核心优势 |
| WireGuard 重密钥 | 120 s 重协商 / 180 s 硬拒绝 | 决定长期连接的前向安全性 |
| SSH 初始通道窗口 | 2 MiB，单包上限 32 KiB | 窗口给小了，`scp` 吞吐直接掉一半 |

## 1. 必须理解的机制

### 机制 1 · 报文边界三选一：`Content-Length` / `Transfer-Encoding: chunked` / 连接关闭

- **防的失效**：响应边界不明 → 两个响应被拼成一个（HTTP response smuggling），
  或客户端解析器永远等不到结尾（半包死锁）。
- **关键点**：RFC 9112 §6 规定，若同时出现 `Content-Length` 与 `Transfer-Encoding`，
  **必须忽略 `Content-Length`**，且这类请求应视为攻击（400）。反向代理与源站判决不一致就是经典走私。
- **关键参数**：chunk 长度是**十六进制**（`1a` = 26）；结尾必须是 `0\r\n` 加可选 trailer 再加 `\r\n`。

```
 HTTP/1.1 200 OK\r\n
 Transfer-Encoding: chunked\r\n
 Trailer: X-Checksum\r\n
 \r\n
 1a\r\n                              <- 0x1A = 26 字节，小写十六进制
 0123456789abcdef0123456789\r\n      <- 26 字节负载 + CRLF
 0\r\n                               <- 结束块
 X-Checksum: 9f2c\r\n
 \r\n
```

### 机制 2 · 持久连接（Keep-Alive）

- **防的失效**：每请求一次三次握手（1 RTT）+ TLS 1.3 握手（1 RTT）→ 小对象场景下
  有效吞吐打对折。1000 次请求 × 2 RTT × 30 ms ≈ 60 s 纯握手开销。
- **关键参数**：HTTP/1.1 默认持久，靠 `Connection: close` 显式断开；HTTP/1.0 反之。
  服务端必须对齐 `keepalive_timeout`（75 s）与客户端连接池空闲时间（通常 60 s）。

### 机制 3 · Range 与条件请求

- **防的失效**：断点续传失败、下载一半全量重来、静态资源重复传输。
- **关键参数**：`Range: bytes=0-499` → `206` + `Content-Range: bytes 0-499/5123`；
  越界返回 `416`；`If-None-Match: "<etag>"` 命中返回 `304`（无正文，省 100% 负载字节）。
- **注意**：`206` 必须带 `Content-Range`，且 `Content-Length` 是**片段长度**而不是总长——这是最高频的坑。

### 机制 4 · DNS 的层级委派：递归解析器帮你做迭代

- **防的失效**：单点解析服务被 10^9 客户端打爆；缓存穿透导致根查询放大。
- **关键区别**：客户端设 `RD=1` 请求**递归**；解析器之间用**迭代**（我告诉你下一跳是谁，你自己去问）。
- **关键参数**：根 → TLD → 权威共 3 跳起；每跳 1 RTT（含任播最近实例），冷查询 P50 ≈ 3 RTT。
  缓存命中时只剩 0 跳，这是 TTL 的意义。

### 机制 5 · 记录类型语义不可混用

- **防的失效**：`CNAME` 指向 IP、`MX` 忘了优先级、`NS` 用了相对名 → 解析器行为未定义。
- **关键参数**：`A`=1 / `NS`=2 / `CNAME`=5 / `SOA`=6 / `PTR`=12 / `MX`=15 / `TXT`=16 /
  `AAAA`=28 / `SRV`=33 / `NAPTR`=35 / `CAA`=257。CNAME 只能指向**名字**，且同一名字不能
  再有任何其他类型记录（顶点 CNAME 是非法配置）。

### 机制 6 · piece 校验与 choking：BitTorrent 的全部精髓

- **防的失效**：(a) 损坏数据被写盘 —— 靠 SHA1 逐 piece 校验；
  (b) 只下载不上传的搭便车（free-riding）—— 靠 choking 算法。
- **关键参数**：每 30 s 重新计算一次 unchoke 集合；同时最多 4 个 unchoked + 1 个 optimistic
  unchoke（每 30 s 轮换）；10 s 一次 re-choke 评估；连续 60 s 吞吐为 0 的 peer 视为 snubbed。
- **DHT**：Kademlia，160 位节点 ID，XOR 距离，k=8（每个 bucket 8 个节点），α=3 并发查询。

### 机制 7 · Noise IK：1 RTT 内同时完成认证与密钥协商

- **防的失效**：主动 MITM（IK 的 K 表示发起方**已知**响应方静态公钥，第一条消息就加密身份）；
  重放（单调计数器 + 64 位滑动窗口）。
- **两条消息**：
  - `msg1`（initiator → responder，**148 B**）：`type=1(4) | sender_index(4) | eph_pub(32) | enc_static(32+16) | enc_timestamp(12+16) | mac1(16) | mac2(16)`
  - `msg2`（responder → initiator，**92 B**）：`type=2(4) | sender_index(4) | receiver_index(4) | eph_pub(32) | enc_empty(0+16) | mac1(16) | mac2(16)`
- **关键参数**：`REKEY_AFTER_TIME=120 s`、`REJECT_AFTER_TIME=180 s`、
  `KEEPALIVE=25 s`、cookie secret 每 120 s 轮换、默认 MTU 1420。

### 机制 8 · SSH 的通道复用与 PTY 是两件独立的事

- **防的失效**：每个功能一条 TCP（ssh + scp + 端口转发 × N）→ 握手与鉴权成本 × N；
  以及把交互式程序塞进无 tty 环境导致的诡异行为。
- **关键参数**：一条 TCP 上复用任意多 channel；每个 channel 独立窗口（初始 2 MiB）；
  `pty-req` 申请伪终端并协商 `TERM` 与行列数；`window-change` 触发 `SIGWINCH`。

## 2. 实验清单

| ID | 实验 | 目标 | 硬验收 | 工时 | 难度 |
|---|---|---|---|---|---|
| L6-1 | HTTP/1.1 服务器 | keep-alive、chunked、Range、并发 | **真浏览器**打开你的页面；`ab -n 1000 -c 50` 无错误 | 2d | ★★★ |
| L6-2 | DNS 解析器 | 从根服务器迭代查询 + 缓存 TTL + 递归服务 | `dig @你的服务器 example.com` 返回正确 A 记录；TTL 生效 | 2d | ★★★ |
| L6-3 | BitTorrent 客户端 | 磁力链 + DHT 找 peer + 分片校验 | **下载完一个真实种子**且 SHA1 校验通过 | 3d | ★★★★ |
| L6-4 | WireGuard-lite | Noise IK 握手 + ChaCha20-Poly1305 + TUN | 手机/另一台机**通过你的 VPN 上网**；重放包被拒 | 3d | ★★★★ |
| L6-5 | SSH 客户端 | curve25519 密钥交换 + 通道复用 + PTY | 能登录真 sshd 并跑 `vim`（PTY 正常） | 3d | ★★★★ |
| L6-6 | 自选协议 | QUIC-lite / gRPC-lite / MQTT | 与官方实现互通 | 3d+ | ★★★★ |

## 3. 逐实验详解

### L6-1 HTTP/1.1 服务器

**目标**：一个能被真浏览器打开、能过 `ab -n 1000 -c 50` 的 HTTP/1.1 源站。四个能力缺一不可：
持久连接、chunked 编码、Range 断点续传、并发。

**前置**：L4-2（状态机）、L4-4（流控）。你可以在 L4 的栈上跑，也可以直接用 Python `socket`
——后者更推荐，因为本实验考的是协议语义而不是传输可靠性。

**怎么做**：
1. `make up TOPO=p2p`，VM-A 跑你的服务器绑 `10.0.0.1:8080`；VM-B 是 Linux 对照组。
2. 先用手工报文打通：`printf 'GET / HTTP/1.1\r\nHost: a\r\n\r\n' | nc -q1 10.0.0.1 8080`，
   `tcpdump -X` 确认你的响应逐字节符合 RFC 9112 的 `status-line CRLF *(field CRLF) CRLF`。
3. 打开 keep-alive：同一条连接连发两个请求，`tcpdump` 里必须只有一组三次握手。
4. 加 Range：`curl -r 0-499 -o p1 http://10.0.0.1:8080/big.bin`，
   必须拿到 `206` + `Content-Range: bytes 0-499/<total>`。
5. 加 chunked：把 `Content-Length` 换成 `Transfer-Encoding: chunked`，逐 chunk 刷出，
   `curl -N` 观察是否边收边显（不缓冲）。
6. `ab -n 1000 -c 50 http://10.0.0.1:8080/`，要求 `Failed requests: 0` 且
   `Keep-Alive requests` 接近 1000。

**关键代码**（Range 与响应构造，`labs/l6-01-http11-server/src/server.py`）：

```python
import re, os

def parse_range(h, size):
    """bytes=0-499 | bytes=500- | bytes=-100 -> (start, end)；非法返回 None"""
    m = re.match(r"bytes=(\d*)-(\d*)$", h.strip())
    if not m:
        return None
    a, b = m.groups()
    if a == "":                                  # 后缀式：最后 b 字节
        return max(0, size - int(b)), size - 1
    start = int(a)
    end = size - 1 if b == "" else min(int(b), size - 1)
    return (start, end) if start <= end else None   # start 越界 -> 调用方回 416

def build_response(headers, path):
    size = os.path.getsize(path)
    rng = parse_range(headers["range"], size) if "range" in headers else None
    if rng is None and "range" in headers and headers["range"].strip() != "":
        return b"HTTP/1.1 416 Range Not Satisfiable\r\nContent-Range: bytes */%d\r\n"\
               b"Content-Length: 0\r\n\r\n" % size
    n = (rng[1] - rng[0] + 1) if rng else size        # Content-Length 是片段长度
    out = ["HTTP/1.1 " + ("206 Partial Content" if rng else "200 OK"),
           "Server: l6lab", "Accept-Ranges: bytes", "Content-Length: %d" % n]
    if rng:
        out.append("Content-Range: bytes %d-%d/%d" % (rng[0], rng[1], size))
    if headers.get("connection", "").lower() == "close":
        out.append("Connection: close")               # HTTP/1.1 默认持久，这里显式声明
    return ("\r\n".join(out) + "\r\n\r\n").encode()
    # 正文由调用方 seek(rng[0]) 后分 64 KiB 块 sendall，不要一次读进内存
```

**验收**：`make check L6-1` —— 脚本断言两件事：`ab -n 1000 -c 50` 的 `Failed requests: 0`，
以及 `curl -sI -r 100-199` 返回码为 `206` 且 `Content-Length: 100`。

**常见坑**：
1. `Content-Length` 写了片段长度但忘了 `Content-Range`，浏览器把 500 字节当成完整文件，续传文件损坏。
2. 用 `f.read()` 一次读整个文件发 chunked：VM 只有 512 MB 内存，2 GB 镜像文件直接 OOM。
3. `ab -c 50` 时每请求新建线程且不设超时，TIME_WAIT 堆到 2 万个，端口耗尽 → 连接被拒。
   解法：`SO_REUSEADDR` + 线程池（上限 64）+ `keepalive_timeout` 与服务端一致。

### L6-2 DNS 解析器

**目标**：自己从根服务器出发做**迭代**查询，实现 TTL 缓存，并对内提供**递归**服务。

**前置**：L3-1（自己算每一个字节）。DNS 报文是纯手工二进制，没有 TLV，没有对齐，
压缩指针藏在 rdata 里。

**怎么做**：
1. 写报文构造：12 字节头（ID/flag/QDCOUNT/ANCOUNT/NSCOUNT/ARCOUNT）+ QNAME（长度前缀标签）+ QTYPE/QCLASS。
2. 从 `a.root-servers.net`（198.41.0.4）开始问 `example.com A`，预期拿到 `referral`：
   ANSWER=0，AUTHORITY 里是 `.com` 的 NS，ADDITIONAL 里是这些 NS 的 glue A 记录。
3. 沿 glue 去问 `.com` 的服务器 → 再拿 `example.com` 的 NS → 问权威 → 拿到 A。
4. 每跳记录 TTL，缓存 `min(TTL)`；TTL 归零重查。
5. 加 EDNS0：在 ADDITIONAL 里塞一条 OPT 伪记录（type=41，CLASS=UDP payload size=1232），
   观察大响应不再被截断（TC 位）。
6. 加 TCP 回落：`TC=1` 时用 2 字节长度前缀重问（RFC 7766）。
7. 对外开 `:53`，让 `dig @10.0.0.1 example.com` 打你的递归服务。

**关键代码**（含压缩指针解析，`labs/l6-02-dns-resolver/src/dnsmsg.py`）：

```python
import struct, socket, random

def encode_name(name: str) -> bytes:
    out = b""
    for label in name.rstrip(".").split("."):
        out += bytes([len(label)]) + label.encode("ascii")   # 每个标签 <= 63 字节
    return out + b"\x00"

def query(server: str, qname: str, qtype: int = 1, rd: bool = False) -> bytes:
    tid = random.randint(0, 0xFFFF)
    hdr = struct.pack("!HHHHHH", tid, 0x0100 if rd else 0, 1, 0, 0, 0)
    pkt = hdr + encode_name(qname) + struct.pack("!HH", qtype, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(2.0)                                   # 2 s 无响应换下一个服务器
    try:
        s.sendto(pkt, (server, 53))
        return s.recvfrom(4096)[0]                      # 1232 就够，4096 留余量
    finally:
        s.close()

def read_name(d: bytes, o: int):
    """返回 (名字, 下一个字段偏移)。0xC0 压缩指针 = 2 字节，指向报文内任意位置"""
    labels, jumped, ret, hops = [], False, None, 0
    while True:
        if hops > 64:                                   # 防指针环（恶意报文必备）
            raise ValueError("compression loop")
        hops += 1
        n = d[o]
        if n & 0xC0 == 0xC0:
            if not jumped:
                ret = o + 2
            o = ((n & 0x3F) << 8) | d[o + 1]
            jumped = True
            continue
        if n == 0:
            return ".".join(labels) + ".", (ret if jumped else o + 1)
        labels.append(d[o + 1:o + 1 + n].decode("ascii", "replace"))
        o += 1 + n

def parse(d: bytes):
    """顺便验证 ID 匹配与 RCODE —— 忘记校验 ID 就是缓存投毒的入口"""
    tid, flags, qd, an, ns, ar = struct.unpack("!HHHHHH", d[:12])
    o = 12
    for _ in range(qd):
        _, o = read_name(d, o)
        o += 4                                          # QTYPE + QCLASS
    secs = []
    for cnt in (an, ns, ar):
        rrs = []
        for _ in range(cnt):
            name, o = read_name(d, o)
            rtype, rclass, ttl, rdlen = struct.unpack("!HHIH", d[o:o + 10])
            o += 10
            rrs.append((name, rtype, ttl, d[o:o + rdlen], o))   # 带上 rdata 起始偏移
            o += rdlen
        secs.append(rrs)
    return flags, secs          # rdata 里的 NS/CNAME 也可能是压缩指针，必须用偏移再 read_name
```

**验收**：`make check L6-2` —— `dig @10.0.0.1 example.com` 返回正确 A 记录，
且 `dig` 输出里 `;; ANSWER SECTION` 的 TTL 第二次查询严格小于第一次（证明缓存命中而非重查）；
脚本对同一名字连打两次并断言第二次网络层包数为 0（在 wire.py 侧 `--pcap` 数帧）。

**常见坑**：
1. rdata 里的 `NS`/`CNAME` 名字用**压缩指针**存，你直接当字符串解就是乱码；必须带偏移 `read_name`。
2. 忘记校验响应 ID 与源端口 → 攻击者盲猜 16 位 ID，配合 UDP 无状态即可投毒。
   现代缓解：源端口随机（16 位）+ 0x20 编码（查询名大小写随机化，额外约 7 位熵）。
3. TTL 直接照抄权威应答：权威给 86400 的 NS 记录会把粘滞的旧地址缓存一整天。
   解析器通常对 NS/glue 强制上限 3600 s。

### L6-3 BitTorrent 客户端

**目标**：一条 `magnet:` 链接 → DHT 找 peer → 下载 → SHA1 全部通过。

**前置**：L4（TCP）、L6-2（DHT 复用 UDP）。3 天里大概 1 天是 bencode 与 DHT，2 天是 peer wire。

**怎么做**：
1. bencode 编解码（`i42e` / `4:spam` / `l...e` / `d...e`），注意字典 key 必须**升序**，
   否则算出来的 `info_hash` 与全网不一致。
2. 磁力链只给 `btih`（`info_hash`），没有种子文件 → 先走 BEP 9 metadata 交换
   （`ut_metadata` 扩展，piece 号从 0 递增）拿到 info 字典，再算 `info_hash` 自校验。
3. DHT 引导：`bootstrap` 节点（`router.bittorrent.com:6881`）→ `find_node` 填满 routing table
   → `get_peers` 迭代查询（α=3 并发，k=8），拿到 peer 的 compact 6 字节 `ip:port` 列表。
4. TCP 连 peer，发 68 字节 handshake（`19 + "BitTorrent protocol" + 8 保留字节 + 20 info_hash + 20 peer_id`），
   收 bitfield，发 `interested(2)`。
5. 等 `unchoke(1)`，然后按 16 KiB block 发 `request(6)`（最长队列 5 个未完成请求，避免"贪心队列"）。
6. 每收满一个 piece 立刻 SHA1 校验；不通过就丢弃并标记该 peer 的坏块计数（BEP 6 有 `reject` 语义）。
7. 同时上传：实现 choking（见机制 6），否则 90% 的 peer 会直接 disconn 你。

**关键代码**（bencode 与 piece 校验，`labs/l6-03-bittorrent/src/bencode.py`）：

```python
import hashlib

def bdecode(b: bytes, i: int = 0):
    c = b[i:i + 1]
    if c == b"i":                              # i<十进制>e，不接受前导零
        j = b.index(b"e", i)
        return int(b[i + 1:j]), j + 1
    if c == b"l":
        i, out = i + 1, []
        while b[i:i + 1] != b"e":
            v, i = bdecode(b, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i, out = i + 1, {}
        while b[i:i + 1] != b"e":
            k, i = bdecode(b, i)
            out[k], i = bdecode(b, i)
        return out, i + 1
    j = b.index(b":", i)                       # <长度>:<负载>
    n = int(b[i:j])
    return b[j + 1:j + 1 + n], j + 1 + n

def bencode(v) -> bytes:
    if isinstance(v, int):
        return b"i%de" % v
    if isinstance(v, bytes):
        return b"%d:%s" % (len(v), v)
    if isinstance(v, list):
        return b"l" + b"".join(bencode(x) for x in v) + b"e"
    if isinstance(v, dict):                    # key 必须字节序升序
        return b"d" + b"".join(bencode(k) + bencode(v[k])
                              for k in sorted(v, key=lambda x: x if isinstance(x, bytes) else x.encode())) + b"e"
    raise TypeError(type(v))

def info_hash(raw_torrent: bytes) -> bytes:
    """必须对 info 字典的**原始字节切片**做 SHA1。
    重新 bencode 会因 key 顺序/整数编码差异而变 —— 这是 90% 实现卡在 'metadata 校验失败' 的原因"""
    i = raw_torrent.index(b"4:infod") + len(b"4:info")
    _, end = bdecode(raw_torrent, i)           # 只借它求结束位置
    return hashlib.sha1(raw_torrent[i:end]).digest()

def verify_piece(piece: bytes, want: bytes) -> bool:
    return hashlib.sha1(piece).digest() == want   # 每 piece 20 字节，4 MiB piece 只需 1 次 SHA1
```

**验收**：`make check L6-3` —— 下载完成后 `sha1sum` 与 `.torrent` 的 piece 列表全等，
输出 `pieces_ok=<N> pieces_bad=0`；再对同一文件用官方客户端（`transmission-cli`）二次校验，
断言它也认为完整。

**常见坑**：
1. `info_hash` 用重编码的 info 字典 → 与全网差一个字节，DHT `get_peers` 永远返回空。
2. 只做下载不做上传 → 30 s 内被所有 peer choke 掉，速度归零。必须有 choking 实现。
3. piece 边界算错：最后一个 piece 通常**不足** piece_length，长度用
   `min(piece_length, total - idx*piece_length)`，否则 SHA1 必错且只错最后一块。

### L6-4 WireGuard-lite

**目标**：Noise IK 握手 + ChaCha20-Poly1305 数据面 + TUN 转发，让另一台机器真的能通过你上网。

**前置**：L3-3（IP 转发与 MTU）、L4-1（UDP）。加密建议只依赖标准库能做的
（`hashlib.blake2s`）+ 一个 X25519 实现；`cryptography` 可选。

**怎么做**：
1. 构造 `msg1`（148 B）：`type=1`、随机 `sender_index`、临时公钥 `eph`、
   用 `HKDF(ck, eph_eph)` 派生的密钥加密**静态公钥**（32+16 tag）与 **TAI64N 时间戳**（12+16 tag）。
2. `mac1 = BLAKE2s(key=HASH("mac1----"+responder_static_pub), msg[:mac1_offset])`，16 字节。
   没带 cookie 时 `mac2` 填 16 个零。
3. 服务端在负载下回 `msg3`（cookie reply，64 B）：要求你先证明源 IP 可达，
   否则它会被伪造源地址的握手打到 1 Gbps 打爆（这是**抗 DoS 的全部机制**，别跳过）。
4. 带 cookie 重发 `msg1`，`mac2 = BLAKE2s(key=cookie, msg[:mac2_offset])`，服务端验过后回 `msg2`（92 B）。
5. 双方派生出 `T_send`/`T_recv`，之后每个数据包：`type=4 | receiver_index(4) | counter(8) | AEAD(packet)`，
   头部 16 B + Poly1305 tag 16 B。
6. 收包时检查 `counter`：只接受 **counter > 已接收最大值** 或落在 64 位滑动窗口内的未见过位置。
7. 120 s 后主动重密钥；180 s 后旧密钥拒绝使用。25 s 无流量则发 keepalive（空载荷包）。
8. TUN 侧：`ip tuntap add dev wg0 mode tun`，写入路由 `ip route add 0.0.0.0/1 dev wg0` +
   `128.0.0.0/1`（拆半分更不容易被原默认路由压过），MTU 设 1420。

**关键代码**（报文布局 + MAC1/MAC2 + 反重放窗口，`labs/l6-04-wireguard-lite/src/handshake.py`）：

```python
import struct, hashlib

MSG_INIT, MSG_RESP, MSG_COOKIE, MSG_DATA = 1, 2, 3, 4
CONSTRUCTION = b"Noise_IKpsk2_25519_ChaChaPoly_BLAKE2s"
LABEL_MAC1   = b"mac1----"

def hmac_blake2s(key: bytes, data: bytes, n: int = 16) -> bytes:
    return hashlib.blake2s(data, key=key, digest_size=n).digest()

def mac1_key(responder_static_pub: bytes) -> bytes:
    return hashlib.blake2s(LABEL_MAC1 + responder_static_pub).digest()   # 32 字节

def mac1(responder_static_pub: bytes, body: bytes) -> bytes:
    """body = msg[0 : mac1_offset]，即 148 字节报文的第 0..115 字节"""
    return hmac_blake2s(mac1_key(responder_static_pub), body)

def mac2(cookie: bytes, body_with_mac1: bytes) -> bytes:
    return hmac_blake2s(cookie, body_with_mac1) if cookie else bytes(16)

def build_init(sender_idx: int, eph_pub: bytes, enc_static: bytes,
               enc_timestamp: bytes, peer_pub: bytes, cookie: bytes | None = None) -> bytes:
    # 4 + 4 + 32 + 48 + 28 = 116；再 + mac1(16) + mac2(16) = 148
    body = struct.pack("<II", MSG_INIT, sender_idx) + eph_pub + enc_static + enc_timestamp
    assert len(body) == 116, len(body)
    m1 = mac1(peer_pub, body)
    return body + m1 + mac2(cookie, body + m1)

class ReplayWindow:
    """64 位滑动窗口：与 IPsec 同构，允许乱序但拒绝重复"""
    def __init__(self):
        self.max = 0
        self.bits = 0
    def check_and_update(self, ctr: int) -> bool:
        if ctr > self.max:
            shift = ctr - self.max
            self.bits = ((self.bits << shift) | 1) & 0xFFFFFFFFFFFFFFFF if shift < 64 else 1
            self.max = ctr
            return True
        off = self.max - ctr
        if off >= 64 or (self.bits >> off) & 1:
            return False                      # 太旧，或者已经收过 -> 丢弃
        self.bits |= 1 << off
        return True
```

**验收**：`make check L6-4` —— 从 VM-B（`10.0.0.2`）经 VM-A 的 wg0 出去 `curl -s ifconfig.me`
拿到公网 IP；然后抓一个数据包原样重放，断言对端计数器统计里 `replayed=1` 且该包未被转发。

**常见坑**：
1. 忽略 cookie 机制：本地测没问题，一上公网就被伪造源 IP 的握手洪水打成 100% CPU。
2. MTU 仍用 1500：外层 IPv4(20)+UDP(8)+WG 头(16)+tag(16) = 60 字节开销，
   内层 TCP 会持续超时重传但小包能通 —— 典型 MTU 黑洞，必须设 1420。
3. 重放窗口用"严格递增"实现：1% 乱序下大量合法包被丢弃，表现为随机丢包但 pcap 里看不到丢包。

### L6-5 SSH 客户端

**目标**：自己实现 SSH 传输层与连接层的客户端，登录真 `sshd` 并跑起 `vim`。

**前置**：L4-2（状态机）、L6-4（你会想复用 X25519）。

**怎么做**：
1. 明文阶段先换版本号：服务端发 `SSH-2.0-OpenSSH_9.7`，你也发一行 `SSH-2.0-你的实现\r\n`。
2. 裸包（binary packet）阶段：`packet_length(4) | padding_length(1) | payload | padding`，
   要求 `4 + packet_length` 是块大小（AES-CTR 16，chacha20 8）的整数倍，padding 至少 4 字节、最多 255。
3. 交换 `KEXINIT`（消息 20）：两边各列算法表，按**客户端顺序**取第一个双方都支持的。
   指定 `curve25519-sha256`（RFC 8731）。
4. 发 `KEX_ECDH_INIT`（30）：`string Q_C`（32 字节）。收 `KEX_ECDH_REPLY`（31）：
   `string K_S | string Q_S | string signature`。
5. 算 `K = X25519(priv, Q_S)`，然后算交换哈希
   `H = SHA256(V_C ‖ V_S ‖ I_C ‖ I_S ‖ K_S ‖ Q_C ‖ Q_S ‖ K)`，
   用 `H` 派生 IV/key/MAC（RFC 4253 §7.2），发 `NEWKEYS`（21），之后全部加密。
6. 验证 `signature` 的签名对象是 `H` —— 这一步不做，你就是个完美的 MITM 客户端。
7. 用户认证：`service request "ssh-userauth"` → `publickey` 或 `password`。
8. 开通道：`channel open "session"(90)` → `channel request "pty-req"(98)` 带 `TERM=xterm-256color`、
   `col*row`（80×24）、像素尺寸、以及一串 opcode 编码的终端模式（如 `ECHO=53`、`TTY_OP_ISPEED=128`）。
9. 收到 `CHANNEL_SUCCESS` 后 `shell` 请求 → 进入交互循环：读 stdin 打 `CHANNEL_DATA`，
   收 `CHANNEL_DATA` 写 stdout；`window-change` 发给服务端让 `vim` 重画。
10. 流控：每个 channel 有自己的窗口（初始 2 MiB）。收发的数据量要从窗口里扣，
    快见底时发 `CHANNEL_WINDOW_ADJUST` 补回去 —— 忘了它，`scp` 传 2 MiB 就永久卡死。

**关键代码**（包层编解码与 PTY 请求，`labs/l6-05-ssh-client/src/packet.py`）：

```python
import struct, os

BLOCK = 16        # aes128-ctr；chacha20-poly1305@openssh.com 用 8

def padding_len(payload: int, block: int = BLOCK) -> int:
    """4+1+payload+pad 必须是 block 的整数倍，且 pad 属于 [4, 255]"""
    base = 4 + 1 + payload + 4          # length + padlen + payload + 最小 padding
    pad = (-base) % block + 4
    return pad if pad <= 255 else pad % block + 4

def encode(payload: bytes, encrypt=None) -> bytes:
    pad = padding_len(len(payload))
    body = bytes([pad]) + payload + os.urandom(pad)     # padding 必须随机（防已知明文）
    pkt = struct.pack("!I", len(body)) + body
    return encrypt(pkt) if encrypt else pkt

def decode(buf: bytes, decrypt=None):
    """流式：返回 (payload, 剩余缓冲区, 还需要多少字节)；None 表示等待更多数据"""
    head = decrypt(buf[:BLOCK]) if decrypt else buf
    if len(head) < BLOCK:
        return None, buf, BLOCK - len(head)
    n = struct.unpack("!I", head[:4])[0]
    total = 4 + n
    if len(buf) < total:
        return None, buf, total - len(buf)
    raw = decrypt(buf[:total]) if decrypt else buf[:total]
    pad = raw[4]
    return raw[5:total - pad], buf[total:], 0

def pty_req(chan: int, term="xterm-256color", cols=80, rows=24) -> bytes:
    """消息 98：string term | uint32 cols | uint32 rows | uint32 wpx | uint32 wpy | string modes"""
    modes = b""                                   # opcode 编码：TTY_OP_ISPEED=128
    for op, val in ((128, 38400), (129, 38400)):  # 只设输入/输出波特率，其余用默认
        modes += bytes([op]) + struct.pack("!I", val)
    body = (struct.pack("!I", len(term)) + term.encode() +
            struct.pack("!IIII", cols, rows, 0, 0) +
            struct.pack("!I", len(modes)) + modes)
    req = struct.pack("!BIB", 98, chan, 1) + b"pty-req"     # want_reply=1
    return req + struct.pack("!I", len("pty-req")) + body[:0] + struct.pack("!I", len(body)) + body
```

**验收**：`make check L6-5` —— `./ssh-client -p 22 10.0.0.2` 登录后执行 `stty size` 输出 `24 80`，
再运行 `vim` 能查看到完整全屏界面（脚本比对终端输出里出现 `~` 波浪行 ≥ 10 行），
`scp` 传 8 MiB 文件吞吐 > 5 MB/s。

**常见坑**：
1. padding 计算错一位：握手能过（明文阶段容忍），一进加密阶段全部解不开，表现为"服务器直接断连"。
2. 忘了 `CHANNEL_WINDOW_ADJUST`：小文件正常，大文件卡在 2 MiB 整——因为窗口不补就永远为零。
3. 不校验主机密钥：连接成功、功能全对，但中间人可完整劫持。`known_hosts` 是安全模型的一部分。

### L6-6 自选协议

**目标**：在 QUIC-lite 与 gRPC-lite 中选一条，与官方实现互通。**两条路线的对比**：

| 维度 | QUIC-lite（RFC 9000/9001/9114） | gRPC-lite over HTTP/2（RFC 9113 + proto3） |
|---|---|---|
| 传输承载 | UDP + 自建可靠层（ACK/丢包检测/流控都在用户态） | TCP 内核栈 + HTTP/2 帧层 |
| 复用粒度 | 流（stream），62 位 ID，低 2 位编码 4 种方向性 | 流，31 位 ID，客户端发起必须奇数 |
| 队头阻塞 | 仅在单流内（包丢失只阻塞包含该包数据的流） | 连接级：一个 TCP 段丢失阻塞所有流 |
| 握手成本 | 新连接 1-RTT；恢复 0-RTT（TLS 1.3 early data，有重放风险） | TCP 1-RTT + TLS 1.3 1-RTT = 2-RTT；无 0-RTT |
| 连接迁移 | 支持（Connection ID 最长 20 B，PATH_CHALLENGE/PATH_RESPONSE 验证） | 不支持（四元组变了就是新连接） |
| 头部压缩 | QPACK（RFC 9204，动态表可乱序，需流控） | HPACK（RFC 7541，静态表 61 项，严格有序依赖） |
| 加密覆盖 | 除少数帧外全部加密，含大部分头字段 | 仅 TLS 记录内 payload；HTTP/2 头加密但帧头明文 |
| 中间盒 | 与 UDP:443 同等遭遇（部分企业网封 UDP → 必须回退 TCP） | 天然穿过所有代理 |
| 实现难度 | ★★★★（丢包检测/拥塞/流控/迁移全自己写，最小可用 ≈ 5 k 行） | ★★★（帧层 ≈ 2 k 行，proto3 编解码 ≈ 1 k 行） |
| 互通验收 | `curl --http3` 或 `nghttp3` 客户端拿到你的响应 | `grpcurl` 打你的服务，反序列化结果逐字段对齐 |

**怎么做（选 gRPC-lite，2 天可通）**：
1. 起 TLS（ALPN 必须协商 `h2`），发 HTTP/2 连接前言 `PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n`。
2. 交换 `SETTINGS`（帧类型 4），至少设置 `INITIAL_WINDOW_SIZE`（默认 65535）。
3. 请求头：`:method POST`、`:path /pkg.Svc/Method`、`content-type: application/grpc`、`te: trailers`。
4. DATA 帧载荷内部再套 5 字节帧头：`compressed_flag(1) | length(4, 大端)` + protobuf 消息。
5. 响应结束用 **trailers**：`grpc-status: 0`、`grpc-message`。用 `:status 200` 表示 RPC 成功是错的
   —— 200 只代表 HTTP 层成功，RPC 失败也可能 200。

**关键代码**（gRPC 消息帧 + 最小 proto3 varint）：

```python
import struct

def grpc_frame(msg: bytes, compressed: bool = False) -> bytes:
    return struct.pack("!BI", 1 if compressed else 0, len(msg)) + msg

def grpc_unframe(buf: bytes):
    """一个 DATA 帧里可能有 N 条消息，也可能半条 —— 必须返回剩余缓冲"""
    out, i = [], 0
    while i + 5 <= len(buf):
        flag, n = struct.unpack("!BI", buf[i:i + 5])
        if i + 5 + n > len(buf):
            break                              # 半包，等下一个 DATA
        out.append((bool(flag), buf[i + 5:i + 5 + n]))
        i += 5 + n
    return out, buf[i:]

def varint(n: int) -> bytes:
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out
        # proto3 的 field number 与 wire type 打包：tag = (field << 3) | type
```

**验收**：`make check L6-6` —— `grpcurl -plaintext -d '{"name":"netlab"}' 10.0.0.1:50051 pkg.Greeter/SayHello`
返回 JSON 且字段与官方 server 逐字段相等；同时用 `tcpdump` 证明单条 TCP 连接承载了 ≥ 2 个并发 RPC。

**常见坑**：
1. 把 `grpc-status` 放在 response headers 里：gRPC 客户端读 trailers，永远认为 RPC 未完成直到超时。
2. 只处理完整 DATA 帧里的完整消息：跨帧的消息（> 16 KiB 时必然出现）被丢弃，大 payload 全挂。
3. 忘记发 `WINDOW_UPDATE`：连接级窗口 65535 打满后，服务端停止发送，表现为"握手成功但无数据"。

## 4. 这一层最容易搞错的 6 件事

1. **"HTTP/1.1 默认 keep-alive，所以不用管"** —— 默认持久不等于服务端不会关。
   nginx 75 s、Apache 5 s 后静默关闭，客户端复用一个已关闭的连接会撞
   `Connection reset by peer`。正确做法是重试一次（幂等请求）或让池空闲时间小于服务端超时。

2. **管线化（pipelining）不是"批量发请求"** —— RFC 9112 §9.3.2 明确不推荐。
   原因：响应必须严格按请求顺序返回（TCP 内 HOL 阻塞一点没解决）、
   中间盒实现普遍有 bug、以及它与 request smuggling 在语义上难以区分。
   浏览器从未默认启用；换成 6 条并行持久连接，收益已经接近理论上限的 90%。

3. **`Content-Length` 与 `Transfer-Encoding` 同时存在时，规范只认后者**。
   任何"取较短的"或"取第一个"的宽松实现都是走私漏洞。

4. **DNS 的 TTL 不是"我请求时剩余的时间"** —— 解析器返回的是**记录下来那一刻**的 TTL，
   缓存命中时已递减。想看真实剩余必须自己记录首次收包时间戳。

5. **`magnet` 里的 `btih` 有两种长度**：40 位十六进制（v1，SHA1）和 32 位 base32，
   v2（BEP 52，SHA-256）用 64 位十六进制并带 `urn:btmh:`。只认 40 位实现会漏掉一半新种子。

6. **`no-pty` 不是安全选项，而是提权防线的一部分**。分配 PTY 意味着攻击者能跑 `vim`/`less`
   并在其中执行 shell（`:!sh`），也能让需要 tty 的 `sudo` 生效。所以强制命令场景
   （`command="backup.sh"`）必须同时写 `no-pty,no-agent-forwarding,no-port-forwarding`。

## 5. 参考

**HTTP**
- RFC 9110《HTTP Semantics》、RFC 9112《HTTP/1.1》（取代 7230/7231/7232/7233）
- RFC 9111《HTTP Caching》、RFC 7233《Range Requests》（已被 9110 合并）
- Mogul, "The Case for Persistent-Connection HTTP", SIGCOMM 1995 —— keep-alive 的原始论证

**DNS**
- RFC 1034 / 1035（核心）、RFC 2181（澄清与 TTL 语义）、RFC 6891（EDNS0）
- RFC 7766（DNS over TCP）、RFC 7873（DNS Cookies）
- Bernstein, "DNS Cache Poisoning" 与 Kaminsky 2008 攻击的公开分析；`unbound` 源码（`iterator/iter_resptype.c`）

**BitTorrent**
- BEP 3（协议）、BEP 5（DHT）、BEP 9（metadata 交换）、BEP 10（扩展协议）、BEP 23（compact peer）、BEP 52（v2）
- Maymounkov & Mazières, "Kademlia: A Peer-to-peer Information System Based on the XOR Metric", IPTPS 2002
- 参考实现：`arvidn/libtorrent`、`transmission/transmission`（`libtransmission/peer-mgr.c` 的 choking 逻辑）

**WireGuard**
- Donenfeld, "WireGuard: Next Generation Kernel Network Tunnel", NDSS 2017
- `WireGuard` 协议白皮书（`wireguard.com/protocol`）；参考实现 `WireGuard/wireguard-linux`、`WireGuard/wireguard-go`
- Perrin, "The Noise Protocol Framework", 修订 34（IK 模式定义在 §8.3）

**SSH**
- RFC 4251（体系结构）、4252（认证）、4253（传输层）、4254（连接层）、5656（密钥文件格式）
- RFC 8731（`curve25519-sha256` 密钥交换）、RFC 4344（加密算法）
- 参考实现：`openssh/openssh-portable`（`sshconnect2.c`、`channels.c`）

**QUIC / gRPC**
- RFC 9000（QUIC 传输）、9001（TLS 映射）、9002（丢包恢复）、9114（HTTP/3）、9204（QPACK）
- RFC 9113（HTTP/2）、7541（HPACK）；Google `protocolbuffers/protobuf` 的 proto3 语言指南
- 参考实现：`google/quiche`、`cloudflare/quiche`、`nghttp2/nghttp2`、`grpc/grpc`（`src/core/ext/transport/chttp2`）
