.DEFAULT_GOAL := help
ENV_FILE := .env

.PHONY: help
help: ## 列出可用目标
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-12s %s\n", $$1, $$2}'

.PHONY: sync
sync: ## 安装依赖
	uv sync

.PHONY: lint
lint: ## 代码检查：ruff、mypy、sqlfluff、shellcheck、前端 tsc 与 oxlint
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	uv run sqlfluff lint db
	uvx --from shellcheck-py shellcheck scripts/*.sh
	cd web && npx tsc -b && npx oxlint

.PHONY: format
format: ## 自动格式化与可自动修复的检查项
	uv run ruff check --fix .
	uv run ruff format .

.PHONY: test
test: ## 运行测试
	uv run pytest

.PHONY: migrate
migrate: ## 对业务库执行迁移到最新版本
	uv run --env-file $(ENV_FILE) alembic upgrade head
	uv run --env-file $(ENV_FILE) python jobs/setup_checkpointer.py

.PHONY: run
run: ## 本地启动服务
	uv run --env-file $(ENV_FILE) uvicorn askdata.app.main:app --reload --port 8000

.PHONY: web
web: ## 本地启动前端（端口 5173，接口代理到 8000）
	cd web && npm install && npm run dev
