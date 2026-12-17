# PROGRESS

> 重启项目先看 [HANDOFF.md](HANDOFF.md)（上次做到哪 / 下一步唯一命令）。

勾选规则：**只有 `make check LAB=xxx` 退出码 0 才能打勾。**
"我实现了"不算，"看起来跑起来了"不算。

图例：`[ ]` 未开始 · `[~]` 进行中 · `[x]` 通过验收

---

## 环境

- [x] `make doctor` 全 PASS（QEMU 11.0.1 / HVF / arm64）
- [x] `make phys` 出 BER–SNR 曲线（附录 A，不在主线）
- [x] `make check LAB=l3-01-ipv4-checksum` 12 项通过（RFC1071 向量 + RFC1624 增量更新）
- [x] `make check LAB=l1-02-raw-frame` 帧格式 10 项通过
- [ ] `make image` 完成下载（当前网络不稳，需重试）
- [ ] `make up TOPO=p2p` 两台 VM 起来并且 ping 通

---

## 附录 A · 物理与符号（选做，默认跳过，零硬件）

- [x] A-1 曼彻斯特编解码 — BER–SNR 曲线已出（`make phys`）
- [ ] A-2 眼图与采样判决
- [x] A-3 线路码对比 — NRZ/Manchester/4B5B 同图
- [ ] A-4 帧定界与比特填充

> **主线不需要这一层。** 它属于通信原理，不属于计算机网络。

## L1 · 帧

- [ ] L1-1 双机虚拟链路
- [x] L1-2 裸帧手发 — 帧格式验收通过（待 VM 起来补第 3 项）
- [ ] L1-3 软件 Hub
- [ ] L1-4 软件交换机
- [ ] L1-5 环路与 STP
- [ ] L1-6 CSMA/CD 退避

## L2 · 邻居

- [ ] L2-1 ARP 实现
- [ ] L2-2 ARP 欺骗与防御
- [ ] L2-3 VLAN 802.1Q
- [ ] L2-4 IPv6 NDP/SLAAC

## L3 · 包

- [x] L3-1 IPv4 头 + 校验和 — 12 项验收 PASS（含 200 轮 RFC1624 随机测试）
- [ ] L3-2 ICMP echo
- [ ] L3-3 分片与重组
- [ ] L3-4 路由表与转发
- [ ] L3-5 TTL / traceroute

## L4 · 传输

- [ ] L4-1 UDP + 伪首部校验和
- [ ] L4-2 TCP 状态机
- [ ] L4-3 超时重传 + RTT 估计
- [ ] L4-4 滑动窗口 + 流控
- [ ] L4-5 乱序与 SACK
- [ ] L4-6 TIME_WAIT / 2MSL
- [ ] L4-7 一致性测试（packetdrill）

## L5 · 拥塞

- [ ] L5-1 慢启动 / 拥塞避免
- [ ] L5-2 Reno vs CUBIC vs BBR
- [ ] L5-3 三种损伤
- [ ] L5-4 AQM 与 ECN
- [ ] L5-5 多流公平性

## L6 · 应用

- [ ] L6-1 HTTP/1.1 服务器
- [ ] L6-2 DNS 解析器
- [ ] L6-3 BitTorrent 客户端
- [ ] L6-4 WireGuard-lite
- [ ] L6-5 SSH 客户端
- [ ] L6-6 自选协议

## L7 · 系统

- [ ] L7-1 用户态 NAT
- [ ] L7-2 用户态转发器
- [ ] L7-3 Overlay 网络
- [ ] L7-4 路由协议
- [ ] L7-5 Raft + 分区注入
- [ ] L7-6 离散事件仿真器

## OX · 可观测性

- [x] OX-1 pcap → 时序图（`tool/pcapviz.py` timeline/mermaid/flows 已可用）
- [ ] OX-2 状态机可视化
- [ ] OX-3 一个包的一生

---

## 工具状态

| 工具 | 状态 | 说明 |
|---|---|---|
| `tool/vm.py` | 可用 | 前台/后台两种模式，后台走 unix socket 串口 |
| `tool/wire.py` | 可用 | 时延/丢包/乱序/位翻/限速/录放 + 控制口 |
| `tool/topo.py` | 可用 | YAML → 启停（listen/connect/mcast 顺序已处理） |
| `tool/rawframe.py` | 可用 | 在 Linux guest 内运行 |
| `tool/pcapviz.py` | 可用 | timeline / mermaid / flows |
| `tool/channel/ber_snr.py` | 可用（附录 A） | 三种线路码的 BER–SNR，**不在主线** |
| `scripts/doctor.py` | 可用 | 逐项 PASS/FAIL + 修复命令 |
| `scripts/fetch_image.py` | 可用 | 自动取 latest-stable 的 virt ISO |

## 已知问题

1. **镜像下载在弱网下会中断。** `fetch_image.py` 用 `.part` 临时文件，中断后重跑会从头开始
   （未实现断点续传）。手工兜底写法见脚本错误提示。
2. **`topo.py` 的 YAML 解析器只支持本项目用到的子集。** 多网口节点（`router.yaml`）
   目前只启一个网口；第二个需要手工 attach。见 `topologies/router.yaml` 注释。
3. **QEMU 不检查 FCS，也不做流量整形。** 前者的后果是"你算错校验和不会被发现"，
   后者的后果是"没有 wire.py 限速就没有拥塞"。
4. **L0-1 的曼彻斯特判决用了差分**（中点跳变方向），比单点判决抗噪，
   所以它的 BER 比理论 2-PSK 好 —— 这不是 bug，是"用两倍带宽换来的"。
