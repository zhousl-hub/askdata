# AskData 智能问数

面向风控场景（汽车金融 + 汽车备件两条业务线）的企业级智能问数服务。核心原则：

- 模型只产出受白名单约束的 `QueryIntent`，不写 SQL，不产生数字。
- 数字一律来自数据库：进程内的窄编译器 `compile(intent, contract, security_context)` 把意图编译成只读 SQL 执行。
- 口径、权限、最小聚合粒度（k=5）、留痕都由代码和合同保证，不依赖模型自觉。

设计与任务拆解见 [spec/README.md](spec/README.md)。当前进度：第 1 轮「数据底座」（T01–T04）与备件稽核数据（T28、T29：外采外销、虚假工单、异常备件流向、关注件用量异常）已落地；第 2 轮「语义合同与执行」（T05–T09）已完成（合同检查命令 `uv run python -m askdata.contract [--warehouse]`）；第 3 轮「术语理解与规则解析」（T10–T13）已完成（`uv run --env-file .env python jobs/build_index.py`、`jobs/refresh_values.py`）。第 4 轮「动态 Schema 与模型调用、编排、澄清与拒答、多轮追问」（T14–T17）已完成；第 5 轮「权限与隐私」（T18–T20，权限策略、最小聚合粒度抑制、脱敏）已完成；第 6 轮「回答呈现与前端」（T21–T23，选图与结论、依据、对话界面与对外接口）已完成；第 7 轮「评测与运营闭环」（T24–T27，评测题库与判分、回归门禁、运营台）已落地并验收，评测命令见 `make help` 里的 `eval-*`。模型服务配置见 `.env.example` 的 `ASKDATA_LLM_*`。后续任务见 `spec/04-tasks.md`。

## 目录

| 路径 | 内容 |
|---|---|
| `spec/` | 需求、架构、共享合同、任务、各模块详细设计、审核与变更记录 |
| `src/askdata/app/` | FastAPI 服务骨架：配置、连接池、结构化日志、节点耗时埋点、健康检查 |
| `src/askdata/api/` | 对外接口：提问与澄清（SSE）、反馈、回放、清单；引擎装配 |
| `src/askdata/evaluation/` | 评测：题库加载、判分、报告、金标准与基线、回归门禁（`python -m askdata.evaluation`） |
| `semantic-contract/eval/` | 评测题库（`cases/`）、金标准指纹、基线通过集 |
| `.github/workflows/` | 回归门禁的 CI 配置（需要能访问局域网库的自托管 runner） |
| `web/` | 前端（React + TypeScript + Vite）：对话、图表、依据展开、澄清选项、反馈；带 `ops` 角色的用户多一个运营台视图（`web/src/ops/`） |
| `migrations/` | 业务库（`askdata_app`）的 Alembic 迁移 |
| `db/bootstrap/` | 在 mini 上建库、建角色、启用 pgvector 的一次性脚本 |
| `db/dw/` | 样例数仓（`askdata_dw`）的表结构与重置脚本 |
| `jobs/` | 批处理任务，目前是样例数据生成器 |
| `scripts/psql.sh` | 经 ssh 在 mini 上执行 psql 的封装，按角色取连接串 |
| `docs/` | 参考资料 |

## 部署形态

代码在开发机运行，数据库使用局域网内 Mac mini 上的 PostgreSQL 16，开发机不装数据库。

| 库 | 角色 | 权限 |
|---|---|---|
| `askdata_dw` | `askdata_dw_owner` | 只用于建表与造数 |
| `askdata_dw` | `askdata_dw_ro` | 运行时查询账号，只有 `SELECT`，连接上 `statement_timeout` 默认 30 秒 |
| `askdata_app` | `askdata_app` | 会话、留痕、反馈、候选示例；无权连接数仓 |

服务启动时两个库必须都能连通，连不上直接启动失败，不降级运行。

## 快速开始

环境要求：Python 3.12、[uv](https://docs.astral.sh/uv/)、能访问 mini 的网络与 ssh 配置。

```bash
cp .env.example .env      # 填入连接串与 ssh 信息，.env 不入版本库
make sync                 # 安装依赖
make migrate              # 业务库迁移到最新版本
make run                  # 启动服务，端口 8000
```

前端：`make web`（另一个终端），打开 http://localhost:5173 。演示身份来自 `identity/demo_users.yaml`，在页面右上角切换。

服务提供：

- `GET /livez`：进程存活。
- `GET /readyz`：两个数据库连通性，任一不通返回 503，响应里不包含账号与配置信息。
- `/v1/*`：问数接口，见 `spec/03-contracts.md` 4.1。请求头 `X-Askdata-User` 带用户 ID（演示实现）。

### 初始化数据库与样例数据（新环境执行一次）

```bash
# 1. 建库与角色（需要超级用户，密码经 psql 变量传入）
scripts/psql.sh admin -v dw_owner_pw=... -v dw_ro_pw=... -v app_pw=... -f db/bootstrap/01_roles_and_databases.sql
scripts/psql.sh admin_app -f db/bootstrap/02_app_extensions.sql

# 2. 数仓表结构
scripts/psql.sh dw_owner -f db/dw/01_schema.sql

# 3. 生成样例数据（固定随机种子，重复运行结果一致，约 80 秒）
uv run --env-file .env jobs/gen_sample_data.py
```

重建数仓时先执行 `db/dw/reset.sql` 再重复第 2、3 步。

## 开发规范

| 命令 | 作用 |
|---|---|
| `make lint` | ruff 检查与格式、mypy strict、sqlfluff、shellcheck |
| `make format` | 自动修复与格式化 |
| `make test` | 运行测试 |

提交前由 pre-commit 执行同一批检查。业务库结构变更只通过 `migrations/` 增加新版本，不直接改库。
