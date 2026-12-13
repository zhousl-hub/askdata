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

.PHONY: eval-check
eval-check: ## 评测题库自检：期望可执行、金标准指纹、与示例不重叠（不调用模型）
	uv run --env-file $(ENV_FILE) python -m askdata.evaluation check

.PHONY: eval
eval: ## 全量评测并输出报告
	uv run --env-file $(ENV_FILE) python -m askdata.evaluation run

.PHONY: eval-gate
eval-gate: ## 回归门禁：题库自检加全量评测，对照基线，有回归即失败
	uv run --env-file $(ENV_FILE) python -m askdata.evaluation gate

.PHONY: eval-bless
eval-bless: ## 重写金标准指纹（口径有意变更后执行，指纹差异进评审）
	uv run --env-file $(ENV_FILE) python -m askdata.evaluation bless

.PHONY: eval-baseline
eval-baseline: ## 连续评测 3 次，稳定通过的判分项写入基线
	uv run --env-file $(ENV_FILE) python -m askdata.evaluation baseline

.PHONY: eval-serial
eval-serial: ## 开发集串行评测（度量真实时延与用量；并发运行的耗时含排队）
	uv run --env-file $(ENV_FILE) python -m askdata.evaluation run --concurrency 1

.PHONY: eval-calibrate
eval-calibrate: ## 评价器校准：已知对错的样本检验判分器（不调用模型）
	uv run --env-file $(ENV_FILE) python -m askdata.evaluation calibrate

.PHONY: eval-holdout-check
eval-holdout-check: ## 留出集自检：期望可执行、金标准、情境覆盖、不与开发集和示例重叠（不调用模型）
	uv run --env-file $(ENV_FILE) python -m askdata.evaluation check --set holdout

.PHONY: eval-holdout
eval-holdout: ## 留出集串行评测。每次运行都算一次曝光，先读 spec/08-evaluation.md 第四章
	uv run --env-file $(ENV_FILE) python -m askdata.evaluation run --set holdout --concurrency 1

.PHONY: eval-holdout2-check
eval-holdout2-check: ## 留出集二自检（第 10 轮新增，同时不与留出集一重叠）
	uv run --env-file $(ENV_FILE) python -m askdata.evaluation check --set holdout2

.PHONY: eval-holdout2
eval-holdout2: ## 留出集二串行评测，曝光规则同留出集一，见 spec/09-optimization.md
	uv run --env-file $(ENV_FILE) python -m askdata.evaluation run --set holdout2 --concurrency 1

.PHONY: run
run: ## 本地启动服务
	uv run --env-file $(ENV_FILE) uvicorn askdata.app.main:app --reload --port 8000

.PHONY: web
web: ## 本地启动前端（端口 5173，接口代理到 8000）
	cd web && npm install && npm run dev
