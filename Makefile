PY ?= python3

.PHONY: help install test run selfcheck demo compose-up compose-down compose-logs

help:
	@echo "make install      安装运行/测试依赖（建议先建虚拟环境）"
	@echo "make test         运行 pytest 全量自测"
	@echo "make run          本地启动 uvicorn（FIN_DW_DB=./data/fin_dw.sqlite）"
	@echo "make selfcheck    对已启动的服务运行端到端断言自检"
	@echo "make demo         运行 curl 可试请求演示脚本"
	@echo "make compose-up   docker compose 构建并启动"
	@echo "make compose-down docker compose 停止并删除卷"

install:
	$(PY) -m pip install -r requirements-dev.txt

test:
	$(PY) -m pytest tests/ -q

run:
	FIN_DW_DB=./data/fin_dw.sqlite $(PY) -m uvicorn app.main:app --host 0.0.0.0 --port 8000

selfcheck:
	$(PY) scripts/selfcheck.py

demo:
	bash scripts/demo.sh

compose-up:
	docker compose up --build

compose-down:
	docker compose down -v

compose-logs:
	docker compose logs -f
