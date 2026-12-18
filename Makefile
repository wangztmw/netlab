SHELL := /bin/bash
ARCH  := $(shell uname -m | sed 's/arm64/aarch64/')
TOPO  ?= p2p
LAB   ?=
PY    := python3

.DEFAULT_GOAL := help

## help: 显示所有目标
help:
	@grep -E '^## ' $(MAKEFILE_LIST) | sed 's/## /  /'

## doctor: 检查环境（QEMU / 加速器 / 镜像 / 工具）
doctor:
	@$(PY) scripts/doctor.py

## image: 下载 Alpine virt 镜像（一次性，约 60MB）
image:
	@mkdir -p .cache && $(PY) scripts/fetch_image.py

## up: 按拓扑启动，如 make up TOPO=line
up:
	@$(PY) tool/topo.py up topologies/$(TOPO).yaml

## down: 停掉所有 VM 与线
down:
	@$(PY) tool/topo.py down

## status: 看当前拓扑状态
status:
	@$(PY) tool/topo.py status

## lab: 跑一个实验，如 make lab L1-2
lab:
	@test -n "$(LAB)" || (echo "用法: make lab L1-2"; exit 1)
	@$(MAKE) -C labs/$(LAB) run

## check: 跑一个实验的验收，如 make check L1-2
check:
	@test -n "$(LAB)" || (echo "用法: make check L1-2"; exit 1)
	@$(MAKE) -C labs/$(LAB) check

## wire: 起线路仿真器，如 make wire DELAY=20 LOSS=0.01 RATE=10000
wire:
	@$(PY) tool/wire.py --delay $(or $(DELAY),0) --loss $(or $(LOSS),0) \
	  --rate $(or $(RATE),0) --jitter $(or $(JITTER),0) --flip $(or $(FLIP),0) \
	  --seed $(or $(SEED),7) --pcap .run/wire.pcap --ctl 1299

## phys: 附录 A（可选）— 跑信道模型，出 BER–SNR 曲线。主线不需要它
phys:
	@mkdir -p .run && $(PY) tool/channel/ber_snr.py --out .run/phys-ber-snr.csv

## l0: phys 的别名（兼容旧习惯）
l0: phys

## learn: 在浏览器打开知识篇（讲解 HTML，见 learn/）
learn:
	@case "$$(uname)" in \
	  Darwin) open learn/index.html ;; \
	  *) xdg-open learn/index.html 2>/dev/null || echo "请手动打开 learn/index.html" ;; \
	esac

## clean: 清掉运行态（保留镜像）
clean:
	@rm -rf .run && echo "已清理 .run/"

## reset: 清理一切，含镜像
reset: clean
	@rm -rf .cache && echo "已清理 .cache/"

.PHONY: help doctor image up down status lab check wire phys l0 learn clean reset
