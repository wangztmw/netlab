# L1-2 裸帧手发

> 第一次**完全绕过内核网络栈**。发出去的帧内核不知道，但对面的内核会正常回应。

## 目标

在两台 QEMU 之间手动构造并发送一个 60 字节以太网 ARP 请求，用 `tcpdump` 在对端看到它，
**并且逐字节验证你的帧格式正确**。

## 为什么这是第一个实验

因为它是唯一一个能把"你的代码"和"内核的代码"切开的地方：

- 你按 `AF_PACKET` 发帧 → 内核收不到"我在发包"这件事
- 对端内核收到合法 ARP 请求 → **它会自动回一个 ARP reply**

这就是边界。此后再往上（IP、TCP）你写的每一行，都是在复现内核已经替你做的事。

## 前置

- 已 `make image`（约 60MB）
- 已 `make doctor` 全 PASS（QEMU + HVF）

## 步骤

```bash
# 1. 起两台 VM，一根虚拟网线
make up TOPO=p2p

# 2. 在 B 上开始抓（-e 显示链路层头，-xx 显示十六进制）
make -s sh B tcpdump -i eth0 -e -xx -n

# 3. 在 A 上关掉 L3，只留 L2
make -s sh A "ip addr flush dev eth0 && ip link set eth0 up"

# 4. 在 A 上手工发一个 ARP 请求（谁是 10.0.0.2？）
make -s sh A "python3 /mnt/host/tool/rawframe.py arp eth0 10.0.0.1 10.0.0.2"
```

## 验收

B 的 tcpdump 里应该出现**两个**帧：

```
02:00:00:00:00:01 > ff:ff:ff:ff:ff:ff, ethertype ARP (0x0806), length 60:
  Request who-has 10.0.0.2 tell 10.0.0.1
02:00:00:00:00:02 > 02:00:00:00:00:01, ethertype ARP (0x0806), length 60:
  Reply 10.0.0.2 is-at 02:00:00:00:00:02
```

第二个帧是你没写的 —— **那是 B 的内核自己的回应**。这就是验收。

```bash
make check LAB=l1-02-raw-frame
```

## 关键：帧的 64 字节从哪来

| 段 | 长度 | 说明 |
|---|---|---|
| 前导码 + SFD | 8 B | **QEMU 不建模**，你不需要写 |
| 目的 MAC | 6 B | `ff:ff:ff:ff:ff:ff` = 广播 |
| 源 MAC | 6 B | `02:00:...`，`02` 前缀是本地管理地址 |
| 类型 | 2 B | `0x0806` = ARP |
| 负载 | 28 B | ARP 请求 |
| 填充 | 18 B | 补到 60 B（不含 FCS） |
| FCS | 4 B | **QEMU 不检查**，你写错也没人发现 |

以太网最小帧 62 字节（不含 FCS）在早期有争议；实际标准是 **60 字节净长 + 4 字节 FCS = 64**。
小于 60 时有的驱动补零、有的丢弃，所以我们的 `rawframe.py` 主动补齐。

## 常见坑

**1. `ip addr flush` 之后内核不再回 ARP。**
ARPMTU 由内核根据地址决定；地址被清掉后，收到 "who-has 10.0.0.1" 时它认为
自己不是该地址，不回。所以 A 只发不答，B 要保留地址（B 只抓包，不需要 flush）。
反过来，如果你在 B 上也 flush 了，就永远等不到 reply。

**2. 帧长小于 60 被静默丢弃。**
e1000 驱动在某些配置下会丢掉 runts。表现是"B 的 tcpdump 什么都没抓到"，
而你以为是网线断了。先检查你发的字节数；`rawframe.py` 的 `frame()` 会补齐。

**3. 在 macOS 上跑 `rawframe.py` 会报 `AF_PACKET 不存在`。**
`AF_PACKET` 是 Linux 专属。所有 L1/L2 实验必须在 QEMU guest 里跑，
宿主机只负责编排。这也是这个项目用 VM 而不是本地进程的原因之一。

## 代码

完整实现见 [`tool/rawframe.py`](../../tool/rawframe.py)。核心 12 行：

```python
ETH_P_ALL = 3

def frame(dst, src, ethertype, payload, pad=True):
    f = dst + src + struct.pack(">H", ethertype) + payload
    if pad and len(f) < 60:
        f += b"\x00" * (60 - len(f))     # 补齐，否则可能被驱动丢弃
    return f

def arp_request(src_mac, src_ip, dst_ip):
    body = struct.pack(">HHBBH", 1, 0x0800, 6, 4, 1)   # htype ptype hlen plen op
    body += src_mac + socket.inet_aton(src_ip)
    body += b"\x00" * 6 + socket.inet_aton(dst_ip)
    return frame(b"\xff" * 6, src_mac, 0x0806, body)

s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
s.bind(("eth0", 0))
s.send(arp_request(mac("eth0"), "10.0.0.1", "10.0.0.2"))
```

## 延伸

- 改 `op=2` 自己造一个 ARP reply，看 B 的 ARP 表会不会被污染（L2-2 的起点）
- 把目的 MAC 换成 B 的物理地址而不是广播，观察 B 是否仍然回复
- 打开 `wire.py --flip 0.5`，看 A 发的帧有多少变成垃圾 —— **但 B 不会报错**，
  因为 QEMU 不验 FCS。这就是坑 2 的现场证明。
