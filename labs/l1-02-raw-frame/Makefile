PY := python3
ROOT := ../..

## run: 执行这个实验（起拓扑 → 跑脚本）
run:
	@$(MAKE) -C $(ROOT) up TOPO=p2p
	@echo "--- 在 A 上发 ARP 请求 ---"
	@$(PY) $(ROOT)/tool/vm.py exec --name A --cmd "ip addr flush dev eth0; ip link set eth0 up"
	@$(PY) $(ROOT)/tool/vm.py exec --name A --cmd "ip addr add 10.0.0.1/24 dev eth0"
	@echo "现在在 B 上抓包，再重跑本实验的 send 目标"

## send: 只发帧（不重启拓扑）
send:
	@$(PY) $(ROOT)/tool/vm.py exec --name A \
	  --cmd "ip addr flush dev eth0; ip link set eth0 up; ip link show eth0"

## check: 验收（退出码 0 = 通过）
check:
	@$(PY) check.py

## clean: 停掉拓扑
clean:
	@$(MAKE) -C $(ROOT) down

.PHONY: run send check clean
