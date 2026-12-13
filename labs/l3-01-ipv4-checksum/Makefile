PY := python3
ROOT := ../..

## run: 演示 —— 打印 20 字节头、校验和计算过程、篡改后的失效
run:
	@$(PY) ipv4.py demo

## check: 验收（退出码 0 = 通过）
check:
	@$(PY) check.py

## vec: 复现 RFC 1071 官方测试向量
vec:
	@$(PY) ipv4.py checksum 0001f203f4f5f6f7

.PHONY: run check vec
