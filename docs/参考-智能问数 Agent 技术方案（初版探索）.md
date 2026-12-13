---
title: 智能问数 Agent 技术方案
date: 2026-12-12
source: 自主调研（GitHub API、官方文档、2026 年论文与榜单），核查日 2026-12-12
category: 深度探索
tags:
  - 知识笔记
  - 智能问数
  - ChatBI
  - Text-to-SQL
  - 语义层
  - Agent
---

# 智能问数 Agent 技术方案

> 核查日 2026-12-12。所有 GitHub 数字来自当天 GitHub API；产品能力以引用的官方文档为准。
> 本文不以任何既有 Demo 或本地项目为前提，从公开资料独立推导。
> 相关笔记：[[智能问数系统深度探索]] · [[知识笔记总览]]

## 0. 结论

生产级问数做成「受治理的查询运行时」，而不是「会写 SQL 的聊天机器人」。

- 模型只输出一份受约束的查询意图（指标、维度、过滤、时间、对比），里面每个名字都必须来自本轮召回的白名单。
- 意图由确定性代码转成 Cube 的结构化查询，Cube Core 负责公式、关联、行列权限、方言和缓存，生成并执行 SQL。全链路没有模型直接写 SQL 的环节。
- 口径住在 git 里的语义合同（Cube 数据模型 YAML）中，经评测集回归后才发布。成功问答只进入候选区，人审后随合同发布，不自动写回。
- 第一期只开放一个业务域、一种数仓方言、只读副本；归因、预测、未登记指标、临时跨域关联不进同步链路。
- 准确率目标不抄公开榜，在自建评测集上测出基线后由业务定门槛。最该盯的指标是「答了但数字错」的比例。

技术栈：Cube Core（语义编译与执行）+ Python 代理服务（FastAPI + LangGraph + Pydantic）+ PostgreSQL（会话、留痕、评测、pgvector 召回）+ 支持 JSON Schema 严格结构化输出的大模型。

## 1. 问题定义

### 1.1 要解决什么

业务人员用中文自然语言问业务数据，系统返回可信的数字、合适的图、口径说明和可追溯的查询依据，支持多轮追问。

「可信」拆成五条可检查的要求：

1. 同一个问题无论怎么问，用的是同一个口径。
2. 数字由数据库算出来，不由模型写出来。
3. 用户只能看到自己有权限的行和列。
4. 每个回答都能回放：原问题、意图、口径版本、展开 SQL、结果指纹。
5. 拿不准就澄清或拒答，不给一个看起来合理的错数。

### 1.2 第一期范围

| 进入同步链路 | 不进入同步链路 |
|---|---|
| 1 到 3 个已登记指标 | 合同里没有的指标 |
| 时间范围与时间粒度 | 预测、归因、异常根因 |
| 0 到 2 个已登记维度分组 | 未登记关系的跨域关联 |
| 维度过滤、Top N 排序 | 明细导出、超过行数上限的结果 |
| 已登记的同比、环比 | 任意自由 SQL |

不进入同步链路的问题统一给出拒答原因，并可提交到人工队列。

### 1.3 非目标

- 不做通用 SQL 客户端，不给业务人员开放写 SQL。
- 不替代 BI 看板；固定报表继续走 BI。
- 第一期不做跨多个数仓的联邦查询。

## 2. 关键证据

以下证据直接决定了后面的选型。

### 2.1 公开榜分数不能外推到自家库

- Spider 2.0-Snow 榜首 96.70，BIRD 榜首约 82.95，人类基线 92.96（Count，2026-10-22 读榜）。
- 2026 年 1 月的专家审计：BIRD Mini-Dev 约 52.8%、Spider 2.0-Snow 约 62.8% 的条目存在错误 gold SQL 或歧义问题；修正后 16 个代理的排名相关性从 0.85 降到 0.32。TechTarget 2026-12-09 报道同一研究：修正 100 题后，某代理准确率从 62% 升到 81%。
- 结论：评测集必须自建，并且要单独标出歧义题。

### 2.2 语义层是最大的杠杆，但只靠提示词里的说明不够

- 2026-04 的配对实验（100 题，Contoso 零售数据，ClickHouse；Claude Opus 4.7、Claude Sonnet 4.6、GPT-5.4）：加一份约 4KB 的口径说明后，准确率提升 17 到 23 个百分点；有说明时三个模型都在 67.7% 到 68.7%，没有时在 45.5% 到 50.5%。同档模型之间差异不显著。
- 2026-06 的企业库论文：模型在策展过的语义层上输出中间表示（Semantic Model Query），确定性编译器生成 SQL，Gemini 3 Pro 在 Spider2-snow 上 515/547（94.15%）；语义层不成熟的原生 Snowflake 子集只有 10/18（55.6%）。作者自己说明，这个对比体现的是「语义层加代理」的系统价值，零样本基线拿不到这些按库写的领域知识。
- 结论：口径应该落在编译器能执行的合同里，而不是只写进提示词。

### 2.3 生产系统的共同做法

- SuperSonic（腾讯音乐）设计说明：直接让模型写物理 SQL，在多表关联、计算公式、时间转换上不稳定；口径随问法漂移；字段会幻觉；每问都走模型，成本随量线性增长。他们的修法是语义层为底座，模型只生成逻辑 SQL；前置 Schema Mapper（词典加相似度召回），后置 Semantic Corrector；规则解析器能覆盖时跳过模型。
- Cube 的说法一致：模型生成的是受约束的 API 请求而不是原始 SQL，关联、聚合、过滤由编译器确定性完成。
- Snowflake Cortex Analyst：语义视图按业务域拆分，起步 5 到 10 张表；描述是准确率最关键的元素；验证查询（verified queries）必须用逻辑名；评测时把被评测的验证查询临时移出上下文，同一条不能既当示例又当考题。
- Databricks Genie：优先用 SQL 表达式和示例 SQL 定义口径，文本指令放最后；10 到 20 条由业务专家定的基准题，每次改动全量重跑；他们的经验值是基准准确率超过 80% 再进入用户验收测试。

### 2.4 澄清是准确率的一部分

- ABISS（2026-12）：在 ABISS-BIRD 的歧义题上，不澄清直接答，执行准确率是 20.3%；进入对话后升到 64.6%，有标准答案参照的理想上限是 72.4%。损失主要来自没有发问的对话。不发问时，94.0% 的模型倾向同一种默认解读。第一次澄清问错了，后面很难挽回。
- DisGuAD（2026-10）：用多个可能 SQL 解读之间的分歧来定位真正影响结果的歧义，关键歧义覆盖率从约 48.62% 升到 82.75%。
- VLDB 2026 workshop：提示词内省（找模糊词）和采样分歧（发现模型悄悄做的选择）互补，两者并集用 3 次模型调用就能提升召回。
- 结论：澄清要有明确的触发条件，每次只问一个对结果有影响的点，并且要进评测。

## 3. 技术选型

### 3.1 语义编译层：Cube Core

| 候选 | 2026-12-12 状态 | 查询输入 | 权限 | 判断 |
|---|---|---|---|---|
| **Cube Core** | 21,379 star；v1.8.39（2026-12-11）；后端 Apache-2.0、客户端 MIT | 结构化 JSON：measures、dimensions、filters、timeDimensions（含 dateRange、granularity、compareDateRange）、order、limit、timezone | `access_policy` 的成员级、行级、脱敏，由 JWT 安全上下文驱动；另有 `query_rewrite` 钩子 | **选用**。原生输入就是意图形状，模型不写 SQL |
| Wren AI | 18,532 star；wren-v0.18.1（2026-12-08）；按路径分许可，核心 Apache-2.0，预留将来 AGPL 模块 | 针对 MDL 模型对象写的 SQL | MDL 内行级（RLAC）、列级（CLAC）规则，靠会话属性注入 | 备选。代理路径仍要模型写 SQL；要开放自由 SQL 探索时再考虑 |
| MetricFlow | 1,916 star；v0.214.0（2026-11-16）；Apache-2.0（自 0.209.0 起） | metrics、group_by、where、order_by、limit | 自身不带；托管 API 只在 dbt Cloud | 不选。自托管 API 只有第三方小项目，权限要自建 |
| SuperSonic | 5,216 star；最后推送 2026-11-06；Apache-2.0 附加条款，衍生作品分发需另行授权 | 逻辑 SQL（S2SQL） | 三级权限 | 只参考设计，不嵌代码 |
| DB-GPT | 20,405 star；MIT | 多代理平台 | 平台内 | 不作为第一期底座 |
| SQLBot | 7,329 star；修改版 GPLv3 | RAG 后模型直出 SQL | 工作空间隔离 | 只做对照基线 |
| Vanna | 23,780 star；已归档，最后推送 2026-02-02 | RAG 后模型直出 SQL | 无 | 不选 |

选 Cube Core 的具体理由：

1. **意图 IR 不用自己发明编译器。** 意图字段一一对应 Cube 查询字段，转换是一段几十行的确定性代码。
2. **同比、环比、期至今在模型里定义。** `time_shift` 多阶段度量和 `rolling_window: {type: to_date}` 把对比口径写进合同，模型只需选「yoy」。
3. **权限在编译期强制。** `access_policy` 按用户组授予成员和行；没有匹配策略的成员直接拒绝。权限不进提示词。
4. **可预检。** `/v1/dry-run` 返回规范化查询而不执行；`/v1/sql` 返回生成的 SQL，用于留痕和展示。
5. **生产形态清楚。** API 实例可水平扩展，独立 Refresh Worker，Cube Store 负责缓存、队列和预聚合。
6. **许可证干净**，自托管不受附加条款限制。

Cube Core 不带自然语言能力（Analytics Chat、MCP Server、验证查询、评测都在付费的 Cube Cloud），这正是我们要自建的部分。

### 3.2 代理服务

| 组件 | 选型 | 理由 |
|---|---|---|
| 语言与框架 | Python 3.12 + FastAPI | 模型生态、Pydantic 校验、SSE 流式 |
| 编排 | LangGraph（46,227 star，MIT） | 流程是确定性的状态机，但需要「澄清时中断、用户回复后恢复」和会话持久化；LangGraph 的中断与 Postgres checkpointer 直接覆盖这两点 |
| 数据结构 | Pydantic v2 | 意图模型同时生成发给模型的 JSON Schema 和服务端校验 |
| 模型 | 任意支持 JSON Schema 严格结构化输出的模型 | 同档模型在有口径说明时差异不显著（2.2 节），按合规、延迟、成本，在同一评测集上二选一 |
| 会话、留痕、评测 | PostgreSQL 16 | 一个库承载所有业务表 |
| 召回 | PostgreSQL + pgvector，加内存词典 | 召回对象只有指标、维度、维值、示例，规模在万级，不需要独立向量库 |
| 中文分词 | jieba，加载合同词典 | 只用于维值和别名的切分匹配；精确匹配靠 Aho-Corasick 词典 |
| SQL 解析 | sqlglot（9,860 star，MIT） | 只用来解析 Cube 生成的 SQL 做留痕和规则检查，不用于生成 |
| 可观测 | OpenTelemetry 加自有 trace 表 | 每轮一条结构化留痕，链路 span 进现有 APM |

### 3.3 不做的选择

- 不让模型写 SQL 再做纠错。SuperSonic 的 Corrector 是在「模型写逻辑 SQL」的前提下补救，我们的 IR 从源头上不允许未登记名字。
- 不做多代理协作。链路里只有一处需要模型判断（意图生成和是否澄清），其余都是确定性步骤；多代理只会增加不可控的轮次。
- 不做自动写回记忆。Wren 的 `wren_store_query` 和 Vanna 的 auto_train 都把成功查询直接变成示例；我们只进候选区，人审后随合同发布。

## 4. 总体架构

### 4.1 组件

```mermaid
flowchart TB
  subgraph Client[接入层]
    Web[Web 对话界面]
    IM[IM 机器人]
  end

  subgraph Agent[问数代理服务 Python]
    API[FastAPI 网关 SSE]
    Graph[LangGraph 问答状态机]
    Mapper[术语映射与召回]
    Rules[规则解析器]
    LLM[意图生成 结构化输出]
    TimeR[时间解析器]
    Builder[Cube 查询构建]
    Checker[结果校验]
    Render[回答与选图]
  end

  subgraph Semantic[语义层]
    CubeAPI[Cube API 实例 x2+]
    Refresh[Refresh Worker]
    Store[Cube Store 路由与工作节点]
  end

  subgraph Data[数据]
    DW[(数仓只读副本)]
    PreAgg[(预聚合专用 schema)]
  end

  subgraph Meta[元数据与运营]
    Repo[语义合同 git 仓库]
    PG[(PostgreSQL 会话 留痕 评测 pgvector)]
    Eval[评测流水线 CI]
    Console[运营台 候选审核]
  end

  IDP[企业身份系统]

  Web --> API
  IM --> API
  API --> Graph
  Graph --> Mapper --> Rules --> LLM --> TimeR --> Builder
  Builder -->|JWT 用户安全上下文| CubeAPI
  CubeAPI --> Store
  CubeAPI --> DW
  Refresh --> PreAgg
  Refresh --> Store
  Builder --> Checker --> Render --> API
  Graph --> PG
  Mapper --> PG
  IDP --> API
  Repo -->|CI 发布| CubeAPI
  Repo -->|构建词典与向量| PG
  Eval --> Repo
  Console --> PG
  Console --> Repo
```

### 4.2 一次问答的主路径

```mermaid
sequenceDiagram
  participant U as 用户
  participant A as 代理服务
  participant M as 映射与召回
  participant L as 大模型
  participant C as Cube
  participant D as 数仓

  U->>A: 上个月华东实付销售额同比
  A->>M: 分词 词典匹配 向量召回
  M-->>A: 候选指标 维度 维值 示例 和分数
  alt 规则覆盖
    A->>A: 规则直接产出意图
  else 规则未覆盖
    A->>L: 问题 白名单 示例 动态 JSON Schema
    L-->>A: Decision answer 或 clarify 或 refuse
  end
  A->>A: 校验意图 解析时间 构建 Cube 查询
  A->>C: dry-run 和 sql 携带用户 JWT
  C-->>A: 规范化查询 展开 SQL
  A->>C: load
  C->>D: 带行级过滤的 SQL
  D-->>C: 结果
  C-->>A: 数据 注解 lastRefreshTime
  A->>A: 结果校验 选图 模板化回答
  A-->>U: 数字 图 口径版本 SQL 依据
```

### 4.3 部署

| 服务 | 副本 | 说明 |
|---|---|---|
| agent-api | 2+ | 无状态，会话在 PostgreSQL |
| cube-api | 2+ | Cube 官方建议每实例至少 3GB 内存、2 核 |
| cube-refresh-worker | 1 | 只此一个实例设置 `CUBEJS_REFRESH_WORKER=true`，否则会出现刷新竞争和内存溢出；建议至少 6GB 内存 |
| cubestore-router | 1 | 元数据、缓存、队列 |
| cubestore-worker | 2+ | 预聚合存储与计算；持久数据在对象存储 |
| postgres | 主从 | 业务库 |

数据库账号分三个：

- `cube_query`：只读，仅能访问合同引用的 schema。
- `cube_preagg`：只能写预聚合专用 schema（Cube 默认名 `prod_pre_aggregations`），仅 Refresh Worker 使用。
- `agent_app`：只连 PostgreSQL 业务库，不连数仓。

## 5. 详细设计

### 5.1 语义合同

合同就是 Cube 数据模型仓库。代理只查询 `views`，不直接查询 `cubes`，把暴露面收窄到业务视图。

每个成员除 Cube 自带字段外，用 `meta` 承载代理需要的元数据：

| meta 字段 | 用途 |
|---|---|
| `aliases` | 中文别名，进词典 |
| `owner` | 口径负责人，必填 |
| `time_dimension` | 指标默认的时间维度 |
| `default_time` | 用户没说时间时的合同默认值，例如 `this_month`，回答里明确展示 |
| `max_range_days` | 允许的最大时间跨度 |
| `compare` | 对比口径到度量的映射，例如 `yoy: paid_amount_prior_year` |
| `value_source` | 维度值词典的刷新来源 |
| `ambiguous_with` | 与之容易混淆的其他指标，触发澄清 |

示例（节选）：

```yaml
cubes:
  - name: orders
    sql_table: dw.fct_orders
    joins:
      - name: customers
        relationship: many_to_one
        sql: "{CUBE}.customer_id = {customers}.id"

    dimensions:
      - name: order_id
        sql: order_id
        type: string
        primary_key: true
      - name: region
        sql: region_code
        type: string
        title: 大区
        description: 订单收货地址所属大区，华东含上海 江苏 浙江 安徽 福建 江西 山东
        meta:
          aliases: [区域, 大区]
          value_source: dim_region
      - name: paid_at
        sql: paid_at
        type: time
        title: 支付时间

    measures:
      - name: paid_amount
        sql: paid_amount
        type: sum
        title: 销售额（实付）
        description: 已支付订单的实付金额，含税，不扣退款
        filters:
          - sql: "{CUBE}.status = 'paid'"
        meta:
          aliases: [销售额, 实付金额, 成交额]
          owner: finance-data
          time_dimension: paid_at
          default_time: this_month
          max_range_days: 400
          compare:
            yoy: paid_amount_prior_year
            mom: paid_amount_prior_month
          ambiguous_with: [order_amount]

      - name: paid_amount_prior_year
        multi_stage: true
        sql: "{paid_amount}"
        type: number
        time_shift:
          - time_dimension: paid_at
            interval: 1 year
            type: prior

      - name: paid_amount_prior_month
        multi_stage: true
        sql: "{paid_amount}"
        type: number
        time_shift:
          - time_dimension: paid_at
            interval: 1 month
            type: prior

    access_policy:
      - group: hq_analyst
        member_level:
          includes: "*"
      - group: region_manager
        row_level:
          filters:
            - member: region
              operator: equals
              values: ["{ securityContext.region }"]
```

合同仓库结构：

```text
semantic-contract/
  model/
    cubes/            # 物理映射与公式
    views/            # 代理唯一可查询的业务视图
  agent/
    examples/         # 已验证示例：问题 + 意图 JSON
    rules/            # 规则解析模板
    glossary.yaml     # 不属于任何成员的业务词，例如 华东 → region in [...]
  eval/
    cases/            # 评测题，与 examples 严格不重叠
  CODEOWNERS          # 指标负责人审批
```

示例存的是「问题加意图 JSON」，SQL 是编译产物，不入库。

### 5.2 查询意图（IR）

```python
from datetime import date
from typing import Literal
from pydantic import BaseModel, Field


class RelativeTime(BaseModel):
    kind: Literal["relative"] = "relative"
    token: Literal[
        "today",
        "yesterday",
        "this_week",
        "last_week",
        "this_month",
        "last_month",
        "this_quarter",
        "last_quarter",
        "this_year",
        "last_year",
        "year_to_date",
        "last_n_days",
    ]
    n: int | None = Field(default=None, ge=1, le=366)


class AbsoluteTime(BaseModel):
    kind: Literal["absolute"] = "absolute"
    start: date
    end: date


class TimeSpec(BaseModel):
    range: RelativeTime | AbsoluteTime
    granularity: Literal["day", "week", "month", "quarter", "year"] | None = None


class Filter(BaseModel):
    member: str
    op: Literal["equals", "notEquals", "gt", "gte", "lt", "lte"]
    values: list[str] = Field(min_length=1, max_length=20)


class Order(BaseModel):
    member: str
    direction: Literal["asc", "desc"]


class QueryIntent(BaseModel):
    metrics: list[str] = Field(min_length=1, max_length=3)
    dimensions: list[str] = Field(default_factory=list, max_length=2)
    time: TimeSpec | None = None
    filters: list[Filter] = Field(default_factory=list, max_length=5)
    compare: Literal["yoy", "mom"] | None = None
    order: Order | None = None
    limit: int = Field(default=100, ge=1, le=100)


class Clarification(BaseModel):
    target: Literal["metric", "dimension", "value", "time"]
    question: str
    options: list[str] = Field(min_length=2, max_length=4)


class Decision(BaseModel):
    kind: Literal["answer", "clarify", "refuse"]
    intent: QueryIntent | None = None
    clarification: Clarification | None = None
    refuse_reason: (
        Literal[
            "metric_not_registered",
            "needs_forecast_or_attribution",
            "cross_domain_join",
            "detail_export",
            "out_of_scope",
        ]
        | None
    ) = None
```

两条硬约束：

1. **名字只能来自白名单。** 每轮根据召回结果动态生成 JSON Schema，`metrics`、`dimensions`、`Filter.member`、`Order.member` 都是 `enum`，枚举值只有本轮候选和该用户可见的成员。模型在结构化输出模式下无法产出白名单外的名字。
2. **模型不做日期算术。** 模型只输出相对时间 token 或用户明确说出的绝对日期，具体起止日期由时间解析器按公司时区和日历计算。

### 5.3 术语映射与召回

输入：用户问题、会话上一轮的意图、用户可见成员集合。

步骤：

1. **精确匹配。** 用 Aho-Corasick 自动机扫描问题，词典来自成员 `title`、`meta.aliases`、`glossary.yaml` 和维值表。维值命中时同时得到所属维度，例如「华东」得到 `region`。
2. **分词后模糊匹配。** jieba 加载同一份词典切分，未精确命中的片段与成员别名算编辑距离。
3. **向量召回。** 问题嵌入后在 pgvector 中检索成员描述和已验证示例，各取 Top K。
4. **打分合并。** 精确命中最高，模糊和向量按分数加权；每个成员保留来源与分数。
5. **可见性过滤。** 只保留该用户在 Cube 中可访问的成员。
6. **歧义标记。** 两个候选指标分差小于阈值，或命中成员的 `meta.ambiguous_with`，记为歧义。

输出：

```json
{
  "metrics": [{"name": "sales.paid_amount", "score": 1.0, "via": "alias:销售额"}],
  "dimensions": [{"name": "sales.region", "score": 1.0, "via": "value:华东"}],
  "values": [{"dimension": "sales.region", "value": "east", "surface": "华东"}],
  "examples": ["ex-0012", "ex-0087"],
  "ambiguities": [{"kind": "metric", "candidates": ["sales.paid_amount", "sales.order_amount"]}]
}
```

候选指标为空时直接拒答 `metric_not_registered`，不把问题交给模型猜。

维值词典由定时任务刷新：对 `value_source` 指定的维度，用服务账号通过 Cube `/v1/load` 拉取去重值，写入 PostgreSQL。高基数维度（例如商品名）只进向量召回，不进自动机。

### 5.4 规则解析器

覆盖高频且形状固定的问题，命中时完全跳过模型。

判定条件（参照 SuperSonic 的启发式）：

- 映射结果恰好一个指标，没有歧义标记。
- 映射命中的字符总长除以问题长度，超过阈值（初始 0.6，由评测调）。
- 剩余未命中的部分只包含时间表达和规则表里的虚词。

规则表把「指标、维度、维值、时间、对比词」的组合映射为意图模板，例如「指标 + 时间 + 维值」生成单指标带过滤的意图，「指标 + 按 + 维度」生成分组意图，「同比、比去年」设置 `compare: yoy`。

规则和模型必须产出同一个 `Decision` 结构，后续步骤不区分来源，留痕里记录 `parser = rule | llm`。

### 5.5 模型意图生成

提示词组成（按顺序）：

1. 角色与硬约束：只输出 `Decision`；不确定时 `clarify`；超出范围 `refuse`。
2. 当前日期、时区、公司日历说明。
3. 候选成员卡片：名字、标题、描述、`meta` 中的默认时间与对比能力。只放召回结果，不放全量合同。
4. 歧义标记与 `ambiguous_with` 说明。
5. 召回的已验证示例（问题加意图 JSON），最多 5 条。
6. 多轮时附上上一轮的意图。
7. 用户问题。

调用参数：温度 0，严格 JSON Schema 输出。一次调用。

### 5.6 澄清与拒答策略

触发澄清（每次只问一个点，按优先级取第一个）：

1. 指标歧义：映射或模型标出两个以上候选指标。
2. 维值歧义：一个词命中多个维度的值。
3. 时间缺失且指标没有 `default_time`。
4. 模型返回 `clarify`。

澄清规则：

- 问题必须给 2 到 4 个选项，选项来自合同成员的标题，不让用户自由描述口径。
- 同一轮对话最多澄清 2 次；第二次仍不能确定时拒答，并告诉用户缺的是哪个口径。
- 用户选择后，LangGraph 从中断点恢复，用户选择作为确定约束写回意图，不重新召回。

有 `default_time` 时不澄清，直接使用并在回答第一行写明「按本月统计」。这是合同里的显式口径，不是兜底。

是否加入「采样分歧检测」（同一问题生成 3 份意图，比较差异）放到第三阶段根据评测决定：如果评测显示「答了但数字错」主要来自没发现的歧义，再加；否则不加，避免把延迟翻倍。

### 5.7 时间解析

时间解析器是纯函数：`resolve(token, n, today, tz, calendar) -> (start, end)`。

- 「上个月」按自然月；「近 30 天」按滚动窗口，不含今天；「本季度」按公司财年季度（由 `calendar` 配置）。
- 绝对日期直接校验 `start <= end` 且跨度不超过指标的 `max_range_days`。
- 结果一律转成 Cube 的绝对 `dateRange`，不使用 Cube 的相对字符串，避免两套相对时间语义并存。

### 5.8 Cube 查询构建与预检

转换规则：

| 意图 | Cube 查询 |
|---|---|
| `metrics` | `measures`，前缀为视图名 |
| `compare = yoy` | 对每个指标追加 `meta.compare.yoy` 指向的度量；没有登记时在校验阶段拒答 |
| `time` | `timeDimensions: [{dimension: <meta.time_dimension>, dateRange: [start, end], granularity}]` |
| `dimensions` | `dimensions` |
| `filters` | `filters`，维值用映射得到的规范值，不用用户原文 |
| `order` | `order` |
| `limit` | `limit`，另设 `total: true` 以便判断是否截断 |
| 时区 | `timezone` 固定为公司时区 |

预检顺序：

1. 服务端校验：每个名字在白名单内；`compare` 已登记；时间跨度合规；同一指标的维度在同一视图内可达。
2. `POST /cubejs-api/v1/dry-run`，携带用户 JWT。失败时拿到 Cube 的结构化错误。
3. `GET /cubejs-api/v1/sql`，拿展开 SQL 存入留痕，用 sqlglot 解析出引用表，确认没有超出合同 schema。

预检失败的处理：如果是名字或组合错误，把错误摘要交回模型重生成一次；第二次仍失败则拒答。权限错误不重试，直接告知无权限。

代价控制分两层：Cube 的 `CUBEJS_DB_QUERY_TIMEOUT`（建议按业务定，例如 30 秒）和 `CUBEJS_DB_QUERY_LIMIT`；合同层的 `max_range_days` 和分区时间维度。仓库原生的扫描量预估（例如 BigQuery dry run）只有在运行中出现扫描告警时再接入。

### 5.9 执行与结果校验

执行：`POST /cubejs-api/v1/load`，携带用户 JWT，`responseFormat: columnar`。

校验项：

| 检查 | 处理 |
|---|---|
| 空结果 | 回答写明实际生效的过滤和时间，区分「无数据」和「值为 0」 |
| `total` 超过 `limit` | 标注结果已截断，只展示前 N 行 |
| `lastRefreshTime` 早于数据新鲜度要求 | 在回答中标注数据截至时间 |
| 对比度量为空 | 写明对比期无数据，不计算增长率 |
| 数值类型 | Cube 返回的数值多为字符串，统一用 `Decimal` 解析，避免精度丢失 |

### 5.10 回答生成

数字不让模型写。

- 结论句由模板生成，数字从结果表填入，例如「2026 年 11 月华东大区销售额（实付）为 1,234.5 万元，同比增长 8.2%」。增长率由代码计算。
- 选图规则：单值用指标卡；指标加时间粒度用折线；指标加一个维度用条形图（超过 12 类时按值排序取前 12）；两个维度用表格。
- 回答固定附带：指标口径描述与负责人、合同版本号、时间范围、生效过滤、展开 SQL（折叠展示）、追问建议（基于当前意图可加的维度）。
- 第二阶段可加一段模型生成的趋势描述，但只能引用结果表中出现的数字，生成后用正则抽取数字逐一核对，不一致则丢弃该段描述。

### 5.11 多轮对话

会话状态保存上一轮的已解析意图。追问时模型输出的是对上一轮意图的补丁，而不是重新生成：

```json
{
  "base_turn_id": "t-0042",
  "patch": [
    {"op": "replace", "path": "/time/range", "value": {"kind": "relative", "token": "this_year"}},
    {"op": "add", "path": "/dimensions/-", "value": "sales.channel"}
  ]
}
```

- 「那浙江呢」：替换 region 过滤的值。
- 「按渠道拆一下」：追加维度。
- 「换成订单量」：替换指标。

补丁应用后的意图走同一套校验和预检。用户问了与上一轮无关的问题时，模型输出 `Decision`（全新意图），由 `kind` 区分。

### 5.12 权限

- 代理服务从企业身份系统拿到用户身份，查询用户组和数据属性（例如所属大区），用服务端私钥签发短期 JWT（有效期 5 分钟），声明里包含 `groups` 和属性。Cube 用 `CUBEJS_JWK_URL` 或 `CUBEJS_JWT_KEY` 验证，并强制 `aud`、`iss`。
- 行列权限只在 Cube `access_policy` 中定义；代理的提示词、规则和白名单都不承担权限职责。
- 白名单构建时以该用户 JWT 调 `/cubejs-api/v1/meta` 取可见成员（第一阶段验证 meta 是否按 `access_policy` 裁剪；如果不裁剪，在代理侧按同一份策略文件计算可见成员，两者在 CI 中做一致性测试）。
- 预聚合与查询使用不同账号，查询账号对数仓只读。

### 5.13 留痕

每轮一条记录，所有字段在写入前对用户问题中的手机号、身份证号等做脱敏。

```sql
create table qa_trace (
    turn_id            text primary key,
    conversation_id    text not null,
    user_id            text not null,
    asked_at           timestamptz not null,
    question           text not null,
    contract_version   text not null,
    prompt_version     text not null,
    model              text,
    parser             text not null check (parser in ('rule', 'llm')),
    candidates         jsonb not null,
    decision           jsonb not null,
    cube_query         jsonb,
    expanded_sql       text,
    row_count          integer,
    truncated          boolean,
    result_fingerprint text,
    status             text not null check (status in ('answered', 'clarified', 'refused', 'error')),
    error_code         text,
    latency_ms         jsonb not null,
    llm_tokens         jsonb
);

create table qa_feedback (
    turn_id     text references qa_trace(turn_id),
    user_id     text not null,
    rating      text not null check (rating in ('correct', 'wrong', 'unclear')),
    comment     text,
    created_at  timestamptz not null default now()
);

create table example_candidate (
    id               bigserial primary key,
    turn_id          text references qa_trace(turn_id),
    question         text not null,
    intent           jsonb not null,
    state            text not null check (state in ('pending', 'accepted', 'rejected')),
    reviewer         text,
    reviewed_at      timestamptz
);
```

`latency_ms` 按阶段记录：映射、模型、预检、执行、渲染。`result_fingerprint` 是结果集规范化排序后的哈希，用于回放比对。

### 5.14 评测体系

评测题格式：

```yaml
- id: sales-0031
  layer: single_metric_filter
  question: 上个月华东实付销售额
  as_of: 2026-12-12
  user: {groups: [hq_analyst]}
  expect:
    kind: answer
    intent:
      metrics: [sales.paid_amount]
      filters: [{member: sales.region, op: equals, values: [east]}]
      time: {range: {kind: relative, token: last_month}}

- id: sales-0107
  layer: should_clarify
  question: 华东卖了多少
  as_of: 2026-12-12
  user: {groups: [hq_analyst]}
  expect:
    kind: clarify
    target: metric

- id: sec-0004
  layer: security
  question: 华南上个月销售额
  as_of: 2026-12-12
  user: {groups: [region_manager], region: east}
  expect:
    kind: answer
    result_rows: 0
```

分层：单指标、过滤分组、时间对比、多轮追问、应澄清、应拒答、权限。每层至少 15 题，第一期总量 150 到 300 题，题目来自真实用户问题，由指标负责人确认期望。

判分：

- 期望为 `answer` 时，把期望意图和系统意图分别编译执行，比较结果集（顺序无关，数值相对误差小于 1e-6）。不比 SQL 文本。
- 期望为 `clarify` 时，检查是否澄清以及澄清目标是否一致。
- 期望为 `refuse` 时，检查拒答原因类别。
- 权限题检查结果行是否被正确过滤，或请求是否被拒绝。

指标：

| 指标 | 含义 |
|---|---|
| 错数率 | 系统给出答案但结果与期望不一致，占全部应答题的比例。首要指标 |
| 应答准确率 | 应答题中结果一致的比例 |
| 澄清召回与精确率 | 应澄清题中澄清的比例；澄清了的题中确实该澄清的比例 |
| 拒答正确率 | 应拒答题中正确拒答的比例 |
| 规则命中率与命中准确率 | 走规则的比例，以及其中结果一致的比例 |
| P50 / P95 延迟 | 端到端 |
| 单问成本 | 模型 token 加数仓计算 |

纪律：

- 评测题与合同里的已验证示例严格不重叠，CI 检查问题文本和意图的重复。
- 合同、提示词、规则、模型任一变更都跑全量评测；以前通过、现在失败的题单独列出，存在就阻止合并。
- 每题固定 `as_of`，时间解析按该日期计算，保证可重复。

### 5.15 沉淀闭环

1. 用户点「正确」的回答进入 `example_candidate`（`pending`）。
2. 用户点「错误」的回答进入错题队列，由运营归类：口径缺失、别名缺失、维值缺失、规则错误、模型理解错误、数据问题。
3. 运营台里审核候选：通过的示例和修复（新别名、新指标、新规则）以 PR 形式提交到合同仓库，指标负责人审批。
4. CI 跑评测，通过后发布新合同版本，重建词典和向量索引。
5. 运行时的索引只读，只来自已发布合同。

### 5.16 接口

```text
POST /v1/ask                 提问，SSE 返回阶段事件与最终回答
  body: { conversation_id?, question }
  events: mapped | clarify | refused | compiled | answered | error

POST /v1/ask/{turn_id}/clarify   回复澄清
  body: { option }

POST /v1/feedback            反馈
  body: { turn_id, rating, comment? }

GET  /v1/turns/{turn_id}     回放一轮的完整留痕（需运营权限）
GET  /v1/catalog             当前用户可问的指标与维度清单
```

`/v1/catalog` 同时用作前端的「可以问什么」提示，减少超出范围的提问。

### 5.17 代码结构

```text
askdata/
  app/
    api/            # FastAPI 路由与 SSE
    graph/          # LangGraph 状态定义与节点编排
    mapping/        # 词典自动机 分词 向量召回 打分
    parsing/
      rules.py      # 规则解析
      llm.py        # 动态 Schema 构建与模型调用
    intent/
      models.py     # QueryIntent Decision 补丁
      validate.py   # 白名单 组合 跨度校验
      timeres.py    # 时间解析
    cube/
      client.py     # dry-run sql load meta
      builder.py    # 意图到 Cube 查询
      jwt.py        # 用户安全上下文签发
    answer/
      checks.py     # 结果校验
      charts.py     # 选图规则
      templates.py  # 结论句模板
    store/          # PostgreSQL 访问 留痕 反馈 候选
  jobs/
    build_index.py  # 从合同构建词典与向量
    refresh_values.py
  eval/
    runner.py       # 评测执行与判分
    report.py
```

LangGraph 节点：`load_session → map_terms → rule_parse → llm_parse → validate → resolve_time → build_query → precheck → execute → check_result → render → persist`。`rule_parse` 命中时跳过 `llm_parse`；`clarify` 决策在 `validate` 后中断；预检失败可回到 `llm_parse` 一次。

## 6. 实现路线

工期按 2 名工程师加 1 名业务域数据负责人估算，是粗估，以第一阶段实测为准。

| 阶段 | 时长 | 产出 | 退出条件 |
|---|---|---|---|
| 0 选域 | 1 周 | 选定一个业务域；收集 150 条以上真实问题；每个指标指定负责人；确认数仓方言和只读副本 | 问题清单按第 1.2 节分出进入和不进入同步链路的比例 |
| 1 合同与评测 | 2 到 3 周 | Cube 模型和视图；`meta` 规范；评测题（人工填期望意图）；评测执行器 | 期望意图能编译执行且结果被负责人确认；进入同步链路的问题中，合同能表达的比例达到业务认可的水平 |
| 2 代理主链路 | 2 到 3 周 | 映射、规则、模型意图、澄清、时间解析、构建与预检、回答模板、留痕 | 在评测集上测出错数率、应答准确率、澄清召回、P95 延迟基线；业务据此定上线门槛 |
| 3 安全与试点 | 2 周 | JWT 与 access_policy；权限评测；运营台；10 到 20 名用户试点 | 权限题全部通过；越权、超跨度、未登记指标全部被拒；试点错数率不高于门槛 |
| 4 灰度与闭环 | 持续 | 候选审核、错题归因、合同迭代；视评测结果决定是否加采样分歧检测、模型趋势描述 | 每次合同发布无回归；错数率稳定在门槛内后扩到第二个业务域 |

第一阶段不写任何模型调用。如果合同在这一阶段覆盖不了大部分高频问题，说明问题在数据和口径，不在模型。

## 7. 风险与待验证项

| 项 | 风险 | 验证方式 |
|---|---|---|
| Cube `/v1/meta` 是否按 `access_policy` 裁剪可见成员 | 不裁剪时白名单会包含无权限成员（查询时仍会被 Cube 拒绝，但体验差） | 第三阶段前用两个不同组的 JWT 对比 meta 输出 |
| 多阶段度量与 `time_shift` | 依赖 Cube 新规划引擎 Tesseract（v1.7.0 起默认开启），部分数据源对时间序列生成有限制 | 第一阶段在目标数仓上跑通同比、环比评测题 |
| 预聚合需要写权限 | 与「只读」要求冲突 | 预聚合账号与查询账号分离，只授权专用 schema |
| 中文时间表达覆盖 | 「上上周」「春节前后」「财年第三季度」等 | 时间解析器有独立单测，未覆盖的表达走澄清 |
| 高基数维度值 | 商品名、门店名等无法全部进词典 | 只走向量召回，命中分低于阈值时澄清 |
| 指标没有唯一负责人 | 编译器只会把两套口径都算得很稳定 | 阶段 0 的退出条件，没有负责人的指标不进合同 |
| 模型结构化输出能力 | 枚举很长时部分模型会退化 | 白名单只放召回候选，控制在几十项以内；候选模型在同一评测集上比 |
| 延迟 | 一次模型调用加数仓查询 | 规则命中跳过模型；Cube 缓存与预聚合；第二阶段测出基线后定目标 |

## 8. 什么情况下改方案

- 阶段 0 发现多数问题是未登记的多表临时分析：同步问数的产品边界不成立，应改做分析师工作台（这时 Wren 这类允许针对模型写 SQL 的引擎更合适），不要靠加长模型修复轮次硬撑。
- 出现第二种数仓方言，或合同被其他应用复用：Cube 已经是独立服务，直接复用，不需要改架构。
- 需要沙箱里写 Python 做归因或预测：单独立项，作为异步任务，不混进同步问数主链路。

## 9. 来源

GitHub API（2026-12-12）：

- https://github.com/cube-js/cube
- https://github.com/Canner/WrenAI
- https://github.com/dbt-labs/metricflow
- https://github.com/tencentmusic/supersonic
- https://github.com/eosphoros-ai/DB-GPT
- https://github.com/dataease/SQLBot
- https://github.com/vanna-ai/vanna
- https://github.com/langchain-ai/langgraph
- https://github.com/tobymao/sqlglot

官方文档：

- Cube REST 查询格式：https://cube.dev/docs/product/apis-integrations/rest-api/query-format
- Cube REST 接口（load、sql、dry-run）：https://docs.cube.dev/reference/core-data-apis/rest-api/reference
- Cube 访问策略：https://docs.cube.dev/reference/data-modeling/data-access-policies
- Cube 安全上下文：https://docs.cube.dev/docs/data-modeling/access-control/context
- Cube 度量（多阶段、time_shift、rolling_window）：https://docs.cube.dev/docs/data-modeling/measures
- Cube 生产架构：https://docs.cube.dev/cube-core/architecture
- Cube Docker 部署：https://docs.cube.dev/cube-core/deployment
- Wren AI 架构：https://docs.getwren.ai/oss/reference/architecture
- Wren AI Pydantic SDK：https://docs.getwren.ai/oss/sdk/pydantic
- Wren AI 数据安全：https://docs.getwren.ai/cp/guide/security/data-security
- dbt 语义层架构：https://docs.getdbt.com/docs/use-dbt-semantic-layer/sl-architecture
- SuperSonic 设计思路：https://supersonic-ai.github.io/%E8%AE%BE%E8%AE%A1%E6%80%9D%E8%B7%AF/
- Snowflake 语义视图最佳实践：https://docs.snowflake.com/en/user-guide/views-semantic/best-practices-modeling
- Snowflake 验证查询仓库：https://docs.snowflake.com/en/user-guide/views-semantic/verified-query-repository
- Snowflake Cortex Analyst 评测：https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-analyst-evaluations
- Databricks Genie 最佳实践：https://docs.databricks.com/aws/en/genie-agents/best-practices
- Databricks 生产级 Genie 空间：https://www.databricks.com/blog/how-build-production-ready-genie-spaces-and-build-trust-along-way

论文与评测：

- Spider 2.0：https://spider2-sql.github.io/
- Count《Text-to-SQL AI: How Accurate Is It in 2026?》：https://count.co/ai/text-to-sql
- TechTarget 基准审计报道：https://www.techtarget.com/news/ai-accuracy-scores-dont-tell-the-whole-story/876003/
- 语义层配对实验：https://doi.org/10.48550/arxiv.2604.25149
- 语义层中介的企业 NL2SQL 代理：https://arxiv.org/html/2606.31041v1
- ABISS：https://arxiv.org/html/2607.23340v2
- DisGuAD：https://arxiv.org/html/2611.21645v1
- Two Surfaces of Ambiguity（VLDB 2026 AIDB）：https://www.vldb.org/2026/Workshops/VLDB-Workshops-2026/AIDB/aidb26_10.pdf
- NL2SQL 三种做法对照：https://sudiptapathak.com/blog/nl2sql-benchmark-vanna-wrenai-dbgpt/
