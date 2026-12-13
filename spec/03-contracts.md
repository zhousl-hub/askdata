# 03 数据、接口与状态约定

版本：0.1。状态：草案。依据 `01-requirements.md` v0.3、`02-architecture.md` v0.1。

跨模块共享的约定只写在这里，`modules/` 下的文档引用本文件章节编号，不复制内容。

## 一、语义合同

### 1.1 成员元数据

合同是 git 仓库中的**类型化度量与维度定义**，不是任何外部语义层产品的模型。它由 Agent 进程内的编译器直接消费，不存在第二条查询入口。两条业务线各一组相互隔离的成员，首版禁止跨线。

每个成员除名字、标题、描述与类型定义外，用 `meta` 承载代理需要的元数据。**这张表是整个系统口径治理的唯一来源**，后面的召回、校验、编译、回答、评测都从它派生。

| meta 字段 | 适用于 | 必填 | 用途 |
|---|---|---|---|
| `line` | 全部 | 是 | 业务线：`auto_finance` / `parts_credit`。召回与校验都按它隔离 |
| `aliases` | 全部 | 是 | 中文别名，进精确匹配词典 |
| `owner` | 度量 | 是 | 口径负责人。没有负责人的指标不进合同 |
| `unit` | 度量 | 是 | 展示单位：`yuan` 金额、`count` 计数、`percent` 比率（存小数，展示为百分数）、`multiple` 倍数、`days` 天数。回答层据此格式化，不靠指标名猜 |
| `unit_label` | 计数类度量 | 计数类必填，其余不得写 | 计数的量词（笔、户、家、件、单） |
| `time_semantics` | 度量 | 是 | `point_in_time` 时点快照 / `period` 时期累计 / `cohort` 账龄。决定时间处理方式与校验规则 |
| `time_dimension` | 度量 | 是 | 该指标默认绑定的时间维度 |
| `time_grain` | 度量 | 是 | 时间列的最细粒度：`day` 或 `month`。月快照表的时间列只有月初一个值，不允许按日分组；时点类度量只能按这个粒度分组 |
| `default_time` | 度量 | 是 | 用户没说时间时的合同默认值，回答中必须明示 |
| `max_range_days` | 度量 | 是 | 允许的最大时间跨度 |
| `compare` | 度量 | 否 | 该指标支持的对比类型集合，如 `[yoy, mom]`。对比不另建度量，由时间解析器平移区间后执行同一条查询（见 1.2）。未登记时该指标不支持该对比；`cohort` 类一律留空 |
| `cohort_dimension` | `cohort` 类度量 | 是 | 队列维度（放款月份 / 发货月份）与账龄维度的名字对 |
| `subject_count_measure` | 度量 | 是 | 该指标对应的主体去重计数度量名，用于最小聚合粒度判定 |
| `cohort_variant` | 时点类度量 | 否 | 同口径的队列版本（`cohort` 类度量，同线）。问题里同时点名队列维度与账龄维度时，指标词按队列版本理解（映射层确定性替换，留痕来源 `axes:`）。不用 `ambiguous_with` 表达：那会让模型在没有歧义时也去澄清 |
| `ambiguous_with` | 度量 | 否 | 同线内易混指标，命中时触发澄清 |
| `cross_line_homonym` | 度量 | 否 | 跨线同名词（如「逾期率」）。命中时**强制澄清**，不允许默认选一条线 |
| `value_source` | 维度 | 否 | 维度值词典的刷新来源；高基数维度留空，只走向量召回 |
| `grain` | 维度 | 否 | 维度的最小可展示粒度，用于判断是否逼近个体 |

合同文件在 `semantic-contract/model/`：`manifest.yaml`（版本号）、`auto_finance.yaml`、`parts_credit.yaml`。成员以「名字 -> 定义」书写，`name` 与 `line` 由加载器按文件注入，所以文件里写不出别的业务线的成员。度量的 `owner` 首版是占位角色（如「备件稽核口径负责人」），待落到具体负责人（Q16）。主体计数度量不单独声明，由事实表的 `subject_column` 派生，名字为 `subject_count__<事实表名>`。度量与维度引用的表、列均用数仓真实名字。

### 1.2 封闭的度量类型

度量只能属于下表四类之一。**合同中不得出现任何 SQL 公式字符串**：口径由类型与分量声明表达，SQL 由编译器生成。表达不了的指标不进合同；能物化的先物化进事实表。

| 类型 | 计算位置 | 规则 |
|---|---|---|
| `sum` / `count` / `count_distinct` | 数仓 | 按本次分组聚合 |
| `ratio` | Python `Decimal` | 声明分子与分母两个分量，查询只取这两个分量。分组行按行相除；**合计行先把分量加总再除，禁止对比率取平均**。分母为 0 时结果为 `null`，展示上与 0% 区分 |
| `yoy` / `mom` / `pop` | Python `Decimal` | 由时间解析器把绝对区间平移后，编译执行**同一条查询**，增长率在代码里算。不在 SQL 里做时间偏移 |
| 具名函数 | Python 具名函数 | 合同只登记函数名与它需要的分量，不登记实现。函数在代码里注册，评测时与人工 SQL 对照。只有既不能物化进表、又无法用上面三类表达的指标才走这里 |

**分量可以带一条合同声明的固定过滤。** 例如「逾期余额」是在 `outstanding_balance` 上加 `overdue_stage_level >= 1`。过滤条件只能是「列 比较运算符 字面量」的形式，不是 SQL 片段，编译器按结构展开。没有这一条，`M3+ 逾期率`、`超期应收占比` 这类指标就只能靠 SQL 公式表达，1.2 的封闭约束会立刻破功。

**分子与分母的可加性不同时，按更严的那个登记时间语义。** 例如回收率的分子（当月回收额）可加、分母（月初不良余额）不可加，整体登记为 `point_in_time`，由 V04 强制收敛到单月或按月分组。否则「今年的回收率」会把 12 个月初的不良余额相加当分母。

**分量必须在查询的分组切片下仍然成立。** 任何「先在别处算好一个总量、再放到行上」的列都不能用聚合函数以外的方式取。典型反例是把队列放款总额算好复制到每一行再用 `max` 取：一旦用户按渠道切片，拿到的还是整个队列的总额，分母偏大、不良率偏小，而且数字看起来完全正常。正确做法是把**借据自身的放款额**物化成列，分母用 `sum`，切片时各自加总。封闭类型里因此没有 `max`。

### 1.3 关联与业务线隔离

维度要么是事实表上的列，要么是合同里声明的**唯一一条多对一关联**指向的维度表列。没有第二跳。编译器不做 join 规划，只按声明展开。两条业务线的成员互不可见，跨线组合在 V02 阶段即失败。

### 1.4 首版指标登记表

29 个指标（主线 A 14 个、主线 B 15 个），这是 T05 合同的内容清单，也是 T01 事实表列的推导依据和 T24 评测集的期望口径来源。状态：待口径负责人逐个确认（Q16）。

**主线 A 汽车金融（14 个）**

| 编号 | 指标 | 类型 | 分量（含声明过滤） | 时间语义 | 事实表 | 支持对比 |
|---|---|---|---|---|---|---|
| A01 | 申请件数 | `count` | 申请记录数 | `period`（`apply_date`） | application | yoy, mom, pop |
| A02 | 授信通过率 | `ratio` | 分子 `count(decision='approve')` ÷ 分母 `count(*)` | `period`（`apply_date`） | application | yoy, mom, pop |
| A03 | 件均放款额 | `ratio` | `sum(disburse_amount)` ÷ `count(*)` | `period`（`disburse_date`） | disbursement | yoy, mom, pop |
| A04 | 放款金额 | `sum` | `disburse_amount` | `period`（`disburse_date`） | disbursement | yoy, mom, pop |
| A05 | 放款笔数 | `count` | 放款记录数 | `period`（`disburse_date`） | disbursement | yoy, mom, pop |
| A06 | 在贷余额 | `sum` | `outstanding_balance` | `point_in_time`（`stat_month`） | loan_snapshot | yoy, mom |
| A07 | 在贷户数 | `count_distinct` | `customer_id`，过滤 `outstanding_balance > 0` | `point_in_time`（`stat_month`） | loan_snapshot | yoy, mom |
| A08 | FPD30 首逾率 | `ratio` | `sum(disburse_amount where fpd30_flag=1)` ÷ `sum(disburse_amount where fpd30_observable=1)` | `period`（`disburse_date`） | disbursement | yoy, mom, pop |
| A09 | M1+ 逾期率 | `ratio` | `sum(outstanding_balance where overdue_stage_level>=1)` ÷ `sum(outstanding_balance)` | `point_in_time`（`stat_month`） | loan_snapshot | yoy, mom |
| A10 | M3+ 逾期率 | `ratio` | `sum(outstanding_balance where overdue_stage_level>=3)` ÷ `sum(outstanding_balance)` | `point_in_time`（`stat_month`） | loan_snapshot | yoy, mom |
| A11 | M0→M1 迁徙率 | `ratio` | `sum(outstanding_balance where overdue_stage_level=1 and prev_stage_level=0)` ÷ `sum(prev_balance where prev_stage_level=0)` | `point_in_time`（`stat_month`） | loan_snapshot | yoy, mom |
| A12 | vintage M3+ 不良率 | `ratio` | `sum(cohort_origination_amount where ever_m3_flag=1)` ÷ `sum(cohort_origination_amount)` | `cohort`（`cohort_month` × `mob`） | loan_snapshot | 无 |
| A13 | 回收率 | `ratio` | `sum(recovered_amount)` ÷ `sum(prev_overdue_balance)` | `point_in_time`（`stat_month`） | loan_snapshot | yoy, mom |
| A14 | 90+ 不良率 | `ratio` | `sum(outstanding_balance where overdue_stage_level>=4)` ÷ `sum(outstanding_balance)` | `point_in_time`（`stat_month`） | loan_snapshot | yoy, mom |

A10 与 A14 是**成对登记的同义歧义项**，互相写进对方的 `ambiguous_with`。两者的差别只在阈值：A10 是逾期 61 天及以上，A14 是 91 天及以上（与监管不良贷款口径对齐）。业内两种都有人叫「M3+」或「不良率」，所以首版把它们并列登记，由澄清环节问清楚，而不是替用户选一个。这是本项目要演示的核心机制，值得多占一个指标名额。

A09 的别名也含「逾期率」，所以 A09、A10、A14 三者共用该别名，`ambiguous_with` 登记为三者两两互指（而不只是 A10 与 A14）；「不良率」只在 A10 与 A14 之间共用。这是 T05 落合同时发现的：用户说「逾期率」时，三个口径都说得通，只让 A10 与 A14 互指会让 A09 被静默选中。

A12 vintage 只按 A10 的 M3+ 口径登记一个，不配对。vintage 的看点是队列间的横向对比，阈值换一个并不产生新信息，再配一个会白白占用名额。

A12 用的是**曾经逾期**口径（`ever_m3_flag`）而不是当期余额口径：vintage 要回答「这批放款里有多少最终坏掉」，已核销和已回收的借据都必须留在分子里。用当期 `outstanding_balance` 会让核销后的坏账从分子消失，曲线在 MOB 后段掉头向下。分子分母都用放款额而不是余额，所以曲线不受正常还款导致的余额自然下降影响。

**主线 B 汽车备件（15 个：信用风险 7 个，稽核 8 个）**

| 编号 | 指标 | 类型 | 分量（含声明过滤） | 时间语义 | 事实表 | 支持对比 |
|---|---|---|---|---|---|---|
| B01 | 授信额度总量 | `sum` | `credit_limit` | `point_in_time`（`stat_month`） | dealer_snapshot | yoy, mom |
| B02 | 额度占用率 | `ratio` | `sum(used_limit)` ÷ `sum(credit_limit)` | `point_in_time`（`stat_month`） | dealer_snapshot | yoy, mom |
| B03 | 应收账款余额 | `sum` | `ar_balance` | `point_in_time`（`stat_month`） | ar_snapshot | yoy, mom |
| B04 | 超期应收余额 | `sum` | `ar_balance`，过滤 `overdue_days > 0` | `point_in_time`（`stat_month`） | ar_snapshot | yoy, mom |
| B05 | 超期 90 天以上占比 | `ratio` | `sum(ar_balance where overdue_days>=90)` ÷ `sum(ar_balance)` | `point_in_time`（`stat_month`） | ar_snapshot | yoy, mom |
| B06 | 回款率 | `ratio` | `sum(settled_amount_in_month)` ÷ `sum(due_amount_in_month)` | `period`（`stat_month`） | ar_snapshot | yoy, mom, pop |
| B07 | DSO 平均回款天数 | 具名函数 `dso` | `sum(ar_balance)` 期末、`sum(shipped_amount_in_month)` 期间、区间天数（来自 ResolvedTime） | `point_in_time`（`stat_month`） | ar_snapshot | yoy, mom |
| B08 | 外采金额占比 | `ratio` | `sum(external_purchase_amount)` ÷ `sum(purchase_amount)` | `period`（`stat_month`） | part_stock_move | yoy, mom, pop |
| B09 | 外采外销疑似金额 | `sum` | `outside_sale_amount`，过滤 `outsource_resale_flag=1` | `period`（`stat_month`） | part_stock_move | yoy, mom, pop |
| B10 | 关注件用量偏离度 | `ratio` | `sum(repair_usage_qty where is_watchlist=1)` ÷ `sum(baseline_usage_qty where is_watchlist=1)` | `period`（`stat_month`） | part_stock_move | yoy, mom, pop |
| B11 | 关注件用量异常经销商数 | `count_distinct` | `dealer_id`，过滤 `is_watchlist=1` 且 `usage_anomaly_flag=1` | `period`（`stat_month`） | part_stock_move | yoy, mom, pop |
| B12 | 疑似虚假工单数 | `count` | 工单记录数，过滤 `suspected_fake_flag=1` | `period`（`create_date`） | work_order | yoy, mom, pop |
| B13 | 疑似虚假工单占比 | `ratio` | 分子 `count(suspected_fake_flag=1)` ÷ 分母 `count(*)` | `period`（`create_date`） | work_order | yoy, mom, pop |
| B14 | 异常流向发货金额 | `sum` | `ship_amount`，过滤 `abnormal_flow_flag=1` | `period`（`ship_date`） | shipment | yoy, mom, pop |
| B15 | 异常流向发货占比 | `ratio` | `sum(ship_amount where abnormal_flow_flag=1)` ÷ `sum(ship_amount)` | `period`（`ship_date`） | shipment | yoy, mom, pop |

B08–B15 是稽核类指标，**疑似与异常都是规则命中，不是核查结论**：标志列在数仓里按 1.7 节的规则物化，问数只引用，回答里必须带上规则说明。B13 与 B15 成对登记 `ambiguous_with`：用户只说「异常占比」「可疑比例」时无法判断是工单还是流向，必须澄清，不替用户选。B10 的基准用量来自数仓物化的 `baseline_usage_qty`（工单数乘以配件的每单标准用量），偏离度 1.0 表示与基准持平，大于 1 表示用量偏高；它在任何分组切片下都是分子分母各自加总再相除，不对经销商偏离度取平均。

稽核指标只在聚合层面回答。「哪几家经销商外采最多」属于经销商级名单，一律拒答；`count_distinct` 类的经销商数（B11）同样受最小聚合粒度约束，经销商数低于 5 的行被抑制。

B07 是唯一需要具名函数的指标，因为它的计算要用到区间天数，而天数来自 `ResolvedTime` 而不是任何一列。其余 28 个都能用 `sum` / `count` / `count_distinct` / `ratio` 表达。

B01 与 B02 在经销商月快照上，不在应收月快照上。额度是经销商级别的属性，而应收快照一个经销商一个月可能有多条（按发货批次），在应收表上 `sum(credit_limit)` 会按条数重复计算额度。这是 V03b「一次查询的指标必须同属一张事实表」的第一个真实用例：「授信额度总量和应收账款余额一起看」会被拒答。

**主体计数度量（内部，不计入 29 个）**

每张事实表一个，由 V09 自动补入查询，**不进白名单，模型选不到**：

| 事实表 | 主体计数 |
|---|---|
| application | `count_distinct(customer_id)` |
| disbursement | `count_distinct(customer_id)` |
| loan_snapshot | `count_distinct(customer_id)` |
| dealer_snapshot | `count_distinct(dealer_id)` |
| ar_snapshot | `count_distinct(dealer_id)` |
| part_stock_move | `count_distinct(dealer_id)` |
| work_order | `count_distinct(dealer_id)` |
| shipment | `count_distinct(dealer_id)` |

**跨线同名登记（`cross_line_homonym` 成对）**

| 词 | 主线 A | 主线 B |
|---|---|---|
| 逾期率 / 不良率 | A09 / A10 / A14 | B05 |
| 余额 | A06 在贷余额 | B03 应收账款余额 |
| 户数 / 客户数 | A07 在贷户数（自然人） | 经销商数（主体计数，维度视角） |
| 账龄 | `mob` 放款后月数 | `aging_bucket` 超期天数桶 |

### 1.5 事实表必需列（T01 的推导结果）

上表倒推出的列。**八张事实表**：line A 的申请、放款、借据月快照，line B 的经销商月快照、应收月快照，以及稽核类的进销存月快照、维修工单、发货流向。还款流水的信息（回收、核销）物化进借据月快照，发货与回款的月度汇总物化进应收月快照，流水表首版不建。

| 事实表 | 粒度 | 必需列 |
|---|---|---|
| `af_fct_application` | 申请 | `application_id`、`customer_id`、`apply_date`、`decision`、`reject_reason`、`approved_amount`，维度列：`channel_sp`、`product_type`、`score_band`、`org_region` |
| `af_fct_disbursement` | 借据 | `loan_id`、`application_id`（外键，仅用于追溯到申请，不进任何指标）、`customer_id`、`disburse_date`、`disburse_amount`、`term_months`、**`fpd30_flag`**、**`fpd30_observable`**，维度列：`channel_sp`、`product_type`、`brand_series`、`score_band`、`down_payment_band`、`org_region` |
| `af_fct_loan_snapshot` | 借据 × 账期月 | `loan_id`、`customer_id`、`stat_month`、**`cohort_month`**、**`mob`**、**`cohort_origination_amount`**、**`ever_m3_flag`**、`outstanding_balance`、`overdue_stage_level`、**`prev_stage_level`**、**`prev_balance`**、**`prev_overdue_balance`**、`recovered_amount`、`written_off_amount`，维度列同 disbursement |
| `pc_fct_dealer_snapshot` | 经销商 × 账期月 | `dealer_id`、`stat_month`、`credit_limit`、`used_limit` |
| `pc_fct_part_stock_move` | 经销商 × 配件 × 账期月（进销存月快照，来自经销商进销存上报） | `dealer_id`、`part_id`、`stat_month`、`opening_qty`、`factory_purchase_qty`、`external_purchase_qty`、`redirected_qty`、`repair_usage_qty`、`outside_sale_qty`、`closing_qty`、**`purchase_amount`**、**`external_purchase_amount`**、`repair_usage_amount`、`outside_sale_amount`、**`baseline_usage_qty`**、**`outsource_resale_flag`**、**`usage_anomaly_flag`**，维度列：`part_category`、`is_watchlist` |
| `pc_fct_work_order` | 维修工单 | `work_order_id`、`dealer_id`、`create_date`、`stat_month`、`create_hour`、`vehicle_id`（脱敏代号，不进任何度量或维度）、`parts_amount`、`labor_amount`、`total_amount`、**`dup_repair_flag`**、**`model_mismatch_flag`**、**`batch_create_flag`**、**`suspected_fake_flag`**，维度列：`repair_type`、`vehicle_model`、`part_category` |
| `pc_fct_shipment` | 发货流向（厂家向经销商名下的发货单，异常部分单列一行） | `ship_id`、`dealer_id`、`part_id`、`ship_date`、`stat_month`、`ship_qty`、`ship_amount`、**`cross_region_flag`**、**`abnormal_flow_flag`**，维度列：`dest_type`、`dest_region`、`part_category`、`is_watchlist` |
| `pc_fct_ar_snapshot` | 应收 × 账期月 | `ar_id`、`dealer_id`、`stat_month`、`ship_month`、`ar_balance`、`overdue_days`、`aging_bucket`、**`due_amount_in_month`**、**`settled_amount_in_month`**、**`shipped_amount_in_month`**，维度列：`part_category`、`term_type` |

维度表四张，都只经唯一一跳到达（见 1.3）：`af_dim_customer`（`customer_id` → `city`、`province`、`customer_type`、`age_band`）、`pc_dim_dealer`（`dealer_id` → `dealer_name`、`dealer_grade`、`org_region`、`province`）、`pc_dim_part_category`（`part_category` → `category_name`）、`pc_dim_part`（`part_id` → `part_name`、`part_category`、`is_watchlist`、`unit_price`）。line A 的渠道、产品、车系、评分段、首付段、组织都直接做事实表列，因为它们是**放款时点固定下来的属性**，跟着客户当前状态走反而是错的。

粗体是**为了让指标落进封闭类型而物化的列**。它们的存在是 1.2 那条「能物化的先物化进表」的直接结果：

- `prev_stage_level` / `prev_balance` / `prev_overdue_balance` 让迁徙率和回收率从需要跨月窗口函数的计算，退化成同一行上两个带过滤的 `sum` 相除。
- `fpd30_flag` / `fpd30_observable` 让首逾率不需要关联还款计划表。
- `cohort_origination_amount` 与 `ever_m3_flag` 让 vintage 的分子分母都是同一列的 `sum`，按任何维度切片都成立。
- `mob` / `aging_bucket` 让账龄查询没有日期差逻辑。

稽核三张表的自洽要求（T29 生成数据时必须满足）：进销存满足库存恒等式 `closing_qty = opening_qty + factory_purchase_qty + external_purchase_qty - redirected_qty - repair_usage_qty - outside_sale_qty` 且 `closing_qty >= 0`；发货流向按 `(dealer_id, part_id, stat_month)` 汇总的 `ship_qty` 等于进销存的 `factory_purchase_qty`，其中 `abnormal_flow_flag=1` 的部分等于 `redirected_qty`；`purchase_amount` 等于厂家采购金额加 `external_purchase_amount`；所有标志列都必须能由 1.7 节的规则从同表或关联列重新算出，不能凭空写入。

T02 生成数据时，这些列必须与主列自洽：`prev_*` 等于该借据上一个 `stat_month` 的对应值，首个 MOB 行为空；`cohort_origination_amount` 是该借据自身的放款额，在该借据的所有 MOB 行上恒定；`ever_m3_flag` 沿 MOB 单调不减；**已结清与已核销的借据必须继续产出快照行到观察窗口末尾**（余额为 0），否则 vintage 的分母会随 MOB 缩小。

### 1.6 公司日历与账期规则

时间解析器（`resolve()`）与编译器共用这一份配置，是 Q15 的确认结果。

| 项 | 取值 |
|---|---|
| 时区 | `Asia/Shanghai` |
| 财年 | 自然年，1 月 1 日起；季度按自然季 |
| 周 | 周一为一周首日 |
| 本周、本月、本季度、本年 | 包含今天的整个自然周期，不截断到今天 |
| 上周、上月、上季度、去年，以及上上周、上上月 | 对应的完整自然周期 |
| 年初至今 | 1 月 1 日到今天 |
| 近 N 天、近 N 个月 | 近 N 天为截至昨天的 N 个整日；近 N 个月为本月之前的 N 个整月。今天与本月的数据通常还没收齐，不放进滚动窗口 |
| 同比、环比、环期 | 整月、整季、整年按整月平移，结果仍是整月（3 月环比得 2 月 1 日至 28 日）；其他区间逐端点平移，日号超出目标月份时取月末；环期对非整月区间取紧邻的、等长的前一段 |
| 车贷宽限期 | 3 天。应还日后 3 天内还款不计逾期，逾期天数从第 4 天起算 |
| 车贷逾期阶段 | M1 = 逾期 1–30 天，M2 = 31–60 天，M3 = 61–90 天，M4+ = 91 天以上；核销为逾期满 180 天 |
| 两档不良阈值 | `M3+` = `overdue_stage_level >= 3`（61 天及以上），`90+ 不良` = `overdue_stage_level >= 4`（91 天及以上）。两档都登记为独立指标（A10 / A14），互为 `ambiguous_with` |
| 备件账期 | 30 / 60 / 90 三档，账期起算点为**发货日**，无宽限期 |
| 备件超期账龄桶 | 1–30、31–60、61–90、90 天以上 |

两档阈值并列登记而不是二选一：业内「M3+」既有人指 61 天以上、也有人指 90 天以上，替用户选一个等于把分歧藏进系统。并列之后，用户问「不良率多少」会触发澄清，拿到的数字带着明确的阈值标注。两条 `description` 都要由负责人签字。

### 1.7 稽核标志规则与阈值（全部待确认）

稽核类标志在数仓里物化，问数只引用标志列。下表是首版规则与默认阈值，**阈值是业务可调的，首版用自拟取值，由口径负责人确认后再定**。样例数据生成器按同一规则从原始字段重新计算标志，保证标志与规则一致。

| 标志 | 规则 | 首版阈值 |
|---|---|---|
| `dup_repair_flag` | 同一经销商、同一车辆、同一维修品类，与前一张工单间隔不超过 N 天，后一张标记 | N = 30 天 |
| `model_mismatch_flag` | 工单用料与车型适配表不符。这是上游适配校验的结果，数仓直接引用，问数侧不重算 | —— |
| `batch_create_flag` | 同一经销商同一天同一小时创建的工单数达到 M 张，该小时内的所有工单标记 | M = 8 |
| `suspected_fake_flag` | 上面三个标志任一命中 | —— |
| `outsource_resale_flag` | 当月外采数量不低于 A，且外销数量不低于外采数量的 R 倍 | A = 3 件，R = 0.5 |
| `baseline_usage_qty` | 当月工单数乘以该配件的每单标准用量（全网口径，数仓维护） | 每单标准用量按配件登记 |
| `usage_anomaly_flag` | 当月领用量不低于基准用量的 K 倍，且超出基准用量至少 D 件 | K = 2，D = 5 件 |
| `cross_region_flag` | 实际收货区域不等于经销商授权区域（`pc_dim_dealer.org_region`） | —— |
| `abnormal_flow_flag` | `cross_region_flag=1`，或收货方类型为未登记（`dest_type='unregistered'`） | —— |

关注件是业务维护的重点配件清单，登记在 `pc_dim_part.is_watchlist`。样例数据取 18 个高价值、易转售的配件（发动机、电气、轮胎、空调、制动、车身类中单价最高的一批）。

**口径限制，回答里要写明：**

- 外采与外销来自经销商进销存的**自行申报**。外采金额占比反映的是已申报的外采，隐瞒不报的部分看不到，所以它是下限，不是真实外采比例。
- 「疑似」是规则命中，不是核查结论。规则命中后是否违规要靠人工稽核。

### 1.8 权限策略 policy.yaml

权限策略是合同的一部分（`semantic-contract/model/policy.yaml`，计入合同内容摘要与版本），只声明，不执行；执行点只有 `compile_query`。

| 字段 | 说明 |
|---|---|
| `groups.<名>.title` | 权限组中文名 |
| `lines` | 可访问的业务线，至少一条 |
| `deny_measures` | 列级拒绝的度量名，必须属于可访问的业务线 |
| `deny_dimensions` | 列级拒绝的维度，写成 `业务线.维度名` |
| `row_scope` | 行级范围：`{line, dimension, attribute}`。该组用户在该业务线的该维度上只能看到身份系统给出的属性 `attribute` 的取值 |

可见成员 = 可访问业务线的全部成员减去列级拒绝项。一个用户恰好属于一个权限组（首版不做多组并集）；组声明了行级范围时，用户的该属性必须非空，缺失或为空时构造安全上下文失败，不退化成不限制。离线检查 C10 校验：引用的成员存在，行级维度不能是个体粒度，行级维度必须落在该组每个可见度量的事实表上（落不上的度量必须显式列入 `deny_measures`）。

用户到权限组与属性的映射来自身份系统（`IdentityDirectory` 接口）。仓库里的 `identity/demo_users.yaml` 只是开发与验收用的演示实现。安全上下文不进 LangGraph 状态与 checkpoint，需要它的节点按用户现算，澄清恢复时用的是当时的最新策略。

## 二、数据对象

### 2.1 查询意图 QueryIntent

模型唯一允许产出的查询表达。所有名字字段在运行时被收窄为 enum。

| 字段 | 类型 | 约束 |
|---|---|---|
| `line` | `auto_finance` / `parts_credit` | 必填。本轮所有成员必须同属这条线 |
| `metrics` | string[] | 1 到 3 个，enum 为本轮候选度量 |
| `dimensions` | string[] | 0 到 2 个，enum 为本轮候选维度 |
| `time` | TimeSpec \| null | 为空时由代码填入指标的 `default_time` |
| `filters` | Filter[] | 0 到 5 条 |
| `compare` | `yoy` / `mom` / `pop` / null | 必须在该指标的 `compare` 中已登记 |
| `order` | Order \| null | 成员必须出现在 metrics 或 dimensions 中 |
| `limit` | int | 1 到 100，默认 100 |

```python
# src/askdata/intent/models.py
BusinessLine = Literal["auto_finance", "parts_credit"]


class RelativeRange(BaseModel):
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
        "last_n_months",
    ]
    # last_n_days 不超过 366，last_n_months 不超过 36
    n: int | None = Field(default=None, ge=1, le=366)


class AbsoluteRange(BaseModel):
    kind: Literal["absolute"] = "absolute"
    start: date
    end: date


class TimeSpec(BaseModel):
    range: RelativeRange | AbsoluteRange
    granularity: Literal["day", "week", "month", "quarter", "year"] | None = None


class Filter(BaseModel):
    member: str
    op: Literal["equals", "notEquals", "gt", "gte", "lt", "lte", "inDateRange"]
    values: list[str] = Field(min_length=1, max_length=20)


class Order(BaseModel):
    member: str
    direction: Literal["asc", "desc"]


class QueryIntent(BaseModel):
    line: BusinessLine
    metrics: list[str] = Field(min_length=1, max_length=3)
    dimensions: list[str] = Field(default_factory=list, max_length=2)
    time: TimeSpec | None = None
    filters: list[Filter] = Field(default_factory=list, max_length=5)  # 输入允许 null，等同空列表
    compare: Literal["yoy", "mom", "pop"] | None = None
    order: Order | None = None
    limit: int = Field(default=100, ge=1, le=100)
```

**意图里的成员一律写合同里的短名**（如 `fpd30_rate`），业务线由 `line` 给出：度量名全局唯一，维度名在业务线内唯一，两者合起来足以定位成员。相对时间的词表与 `n` 的约束复用合同的 `DefaultTime`，不另建一份；词表在原有基础上补入 `week_before_last`（上上周）与 `month_before_last`（上上月），因为「上上周」靠模型自己推算绝对日期并不可靠。

**账龄（vintage）不在意图里单设字段。** 队列月份与账龄都是合同里登记的普通维度，vintage 查询就是 `dimensions: [loan_cohort_month, mob]`。意图结构不为它增加分支，校验规则 V04 负责保证它被正确使用。

### 2.2 决定 Decision

模型的唯一输出契约。规则解析器产出同一结构，下游不区分来源。

```python
class Clarification(BaseModel):
    target: Literal["business_line", "metric", "dimension", "value", "time"]
    question: str
    options: list[str] = Field(min_length=2, max_length=4)  # 选项文本来自合同成员标题
    option_members: list[str] = Field(min_length=2, max_length=4)  # 与 options 一一对应的成员名


class Decision(BaseModel):
    kind: Literal["answer", "clarify", "refuse"]
    intent: QueryIntent | None = None
    clarification: Clarification | None = None
    refuse_reason: (
        Literal[
            "metric_not_registered",  # 指标未登记
            "cross_line_merge",  # 要求跨业务线合并，分母不可加
            "needs_attribution",  # 归因、根因
            "needs_forecast",  # 预测
            "model_performance_eval",  # 评分卡/策略效果评估
            "detail_export",  # 客户级/借据级/经销商级明细或名单
            "out_of_scope",  # 其他超出范围
            "metrics_not_combinable",  # 指标不在同一张事实表或时间语义不同（V03b）
            "compare_not_supported",  # 指标没有登记该对比（V05）
            "range_too_long",  # 超过指标登记的最大时间跨度（V06）
            "clarify_exhausted",  # 澄清两次后仍不能确定（编排层产生）
            "no_permission",  # 点名了无权使用的成员或取值（映射与编译层产生，不开放给模型）
        ]
        | None
    ) = None
```

澄清选项必须来自合同成员，不让用户自由描述口径。跨线澄清（优先级 1）的 `option_members` 取 `{业务线}__{成员名}` 的形式，因为同名成员（如省份）可能同时出现在两条线上。`option_members` 让用户的选择能被代码直接写回意图，无需二次解析。

### 2.3 追问补丁 IntentPatch

多轮追问时模型输出的是对上一轮意图的补丁，而不是重新生成整句。

| 字段 | 说明 |
|---|---|
| `base_turn_id` | 基于哪一轮的已解析意图。由代码取会话的上一轮填入，不让模型生成 |
| `ops` | 操作列表（最多 6 个）：`replace` / `add` / `remove`，`path` 指向意图字段 |

追问时模型的输出是 `FollowUp`：`kind` 为 `patch`、`new_question`、`clarify`、`refuse` 之一。只有 `patch` 带 `ops`，`clarify` 带澄清，`refuse` 带原因，`new_question` 什么都不带。

`PatchOp` 是扁平结构：`op`、`path`，加上各路径对应的可空载荷字段。载荷只能放在与 `path` 对应的字段里，放错字段的补丁会悄悄丢掉用户的要求，一律打回重生成。

| path | replace | add | remove |
|---|---|---|---|
| `metrics`、`dimensions` | `member`，整体换成该成员 | `member`，已有则不变 | `member`，不存在则报错 |
| `filters` | `filter`，同一维度上的旧过滤整体换掉 | `filter` | `member`（维度名），删除该维度上的全部过滤 |
| `time`、`compare`、`order` | 同名字段 | 不用 | 无载荷，置空 |
| `limit` | `limit` | 不用 | 不允许 |
| `line` | 不应用，见下 | | |

「去年同期」「环比」是对比，用 `compare`，时间沿用上一轮。补丁试图修改 `line`，或模型选 `new_question`，都视为全新问题：丢弃上一轮基线，回到映射重新开始，已经用掉的模型调用次数不清零。补丁无法应用（删除不存在的成员、载荷放错字段、应用后违反形状约束、应用后与上一轮意图完全相同）时，把原因交回模型重生成一次，仍不行则拒答 `out_of_scope`。补丁应用后的意图走同一套校验与预检，不走捷径。

追问的 Schema 名字枚举是「上一轮用过的成员」加「本轮候选」，业务线固定为上一轮的业务线；`PatchOp.line` 可取两条线，仅为让模型能表达换线，代码一律当作新问题处理。

### 2.4 召回候选 CandidateSet

```json
{
  "lines": [{"line": "auto_finance", "score": 0.9}, {"line": "parts_credit", "score": 0.85}],
  "metrics": [{"name": "auto_finance.fpd30_rate", "line": "auto_finance", "score": 1.0, "via": "alias:首逾率"}],
  "dimensions": [{"name": "auto_finance.sp_channel", "line": "auto_finance", "score": 1.0, "via": "value:A渠道"}],
  "values": [{"dimension": "auto_finance.sp_channel", "value": "SP001", "surface": "A渠道"}],
  "examples": ["ex-0012", "ex-0087"],
  "ambiguities": [
    {"kind": "cross_line", "term": "逾期率", "candidates": ["auto_finance.overdue_rate", "parts_credit.overdue_ar_rate"]}
  ]
}
```

候选度量为空的新问题一定拒答，不会产生澄清：模型仍被调用一次，但 Schema 只允许 `kind=refuse`（`intent` 与 `clarification` 只能为空），由它按问题性质在七类里选原因；问的是未登记指标时为 `metric_not_registered`，要求归因或预测时为对应原因。候选跨越两条业务线且用户没有明示业务线时，`ambiguities` 中产生 `cross_line` 项，**此项优先级最高，必须澄清**。

### 2.5 解析后的时间 ResolvedTime

时间解析器是纯函数：`resolve(spec, semantics, as_of, tz, calendar) -> ResolvedTime`。

| 字段 | 说明 |
|---|---|
| `start` / `end` | 绝对日期，闭区间 |
| `granularity` | 分组粒度，可为空 |
| `semantics` | 来自指标的 `time_semantics`，透传给编译与回答 |
| `source` | `user_explicit` / `contract_default`，回答中据此决定是否提示「按默认口径」 |

一律转成绝对区间。**时间算术只存在于时间解析器这一个地方**，编译器与 SQL 都只接受已经算好的绝对日期，不存在第二套相对时间语义。`yoy` / `mom` / `pop` 也走这里：由解析器把区间整体平移，再编译执行同一条查询。

### 2.6 执行结果 QueryResult

| 字段 | 说明 |
|---|---|
| `rows` | 结果行，数值统一按 `Decimal` 解析。主体数低于阈值的行已被剔除 |
| `total_row` | 合计行。分量不可加、结果被截断或被抑制规则隐藏时为空 |
| `total` | 命中总行数（抑制前），用于判断截断 |
| `truncated` | 是否被 limit 截断 |
| `suppressed_rows` | 因最小聚合粒度被抑制的行数。规则：每行 `subject_count` 在 0 到 4 之间的行抑制（等于 0 是没有数据，不是小样本）；有行被抑制时合计行标注「含 N 行被抑制」；恰好 1 行被抑制，或各行主体数之和仍不足 5 时合计行隐藏 |
| `data_as_of` | 数据截至时间。取本次查询的事实表**在行级权限过滤后**的最大业务时间 |
| `fingerprint` | 结果集规范化排序后的哈希，用于回放比对 |

### 2.7 回答 Answer

由 `answer/compose.py` 在结果校验之后组装，模型不参与。结论句由片段拼成，片段分三种：`text` 模板固定文字（不含数字）、`label` 合同或数据里的名称（维度取值、时间范围、指标标题）、`figure` 数字。每个 `figure` 记录来源：

| 来源 | 含义 |
|---|---|
| `cell` | 结果表某个单元格的原值，记录行号与列键（合计行行号为 -1） |
| `count_rows` / `count_distinct` | 结果行数、某一列的不同取值个数 |
| `relative_change` / `difference` | 代码从两个单元格算出的相对变化与差值，记录两个输入单元格 |

所以结论里的每个数字都能回到结果表，或由结果表的单元格重算。

结果形状由数据判定，再由形状决定图与句式：

| 形状 | 判定 | 图 | 句式 |
|---|---|---|---|
| `single` | 无分组 | 无，指标卡 | 「{时间}，{指标}为 {值}」，多指标逐个列出 |
| `category` | 一个维度、无时间分组 | 柱状图 | 个数、最高与最低、合计（多于一行才写） |
| `trend` | 时间分组（可带一个维度作系列），至少两个时间点 | 折线图 | 首尾两点与相对变化、最高点；带系列时写条数与最高点 |
| `compare` | 做了同比、环比或环期 | 有分组为对比柱状图，按时间分组为双线，无分组只有指标卡 | 无分组：本期、对比期、变化。比率类写百分点差值，其余写相对变化；有分组：变化最高与最低的行 |
| `matrix` | 两个维度、无时间分组 | 热力图 | 两个维度各自的取值个数、最高与最低的组合 |
| `table` | 两个维度加时间分组 | 无 | 只写行数 |
| `empty` | 没有可展示的行，或唯一一行的主体数为 0 | 无 | 说明是没有业务记录还是全部被抑制，不给数字 |

图只画第一个指标，不同单位的指标不能共用一根轴，其余指标在表里。金额在结论里按量级写成万元、亿元，表里写完整数值；比率在结果里是小数，展示时乘 100。表格单元格同时带展示文字与供作图的原值。

### 2.8 依据 Evidence

回答 R04 要求的全部内容，组装后整份写进留痕（`qa_trace.evidence`）：

| 字段 | 说明 |
|---|---|
| `line`、`line_title` | 业务线 |
| `contract_version`、`contract_hash` | 本轮使用的合同版本与内容摘要 |
| `measures` | 每个指标的编码、标题、口径描述、口径负责人、单位、时间语义 |
| `dimensions` | 分组与过滤用到的维度及其描述 |
| `time` | 起止、中文说法、时间语义、粒度、来源（用户明说或取合同默认口径） |
| `compare` | 对比类型与对比期区间 |
| `user_filters`、`security_filters`、`permission_group` | 生效的过滤；用户的过滤与权限强加的行级条件分开列出 |
| `sql`、`compare_sql` | 展开 SQL，与执行的完全一致 |
| `data_as_of` | 数据截至时间 |
| `intent` | 本轮最终使用的意图，运营台复核与候选示例用 |

留痕里的这一份就是回放时看到的口径：回放不读最新合同，所以合同升版后旧轮次仍显示当时的口径描述与负责人。留痕不存结果行。

## 三、校验规则

意图生成后、编译前执行，全部由代码完成。任一条不通过则不执行查询。

| 编号 | 规则 | 不通过时 |
|---|---|---|
| V01 | 每个名字在本轮白名单内 | 交回模型重生成一次，仍失败则拒答 |
| V02 | 所有成员同属 `intent.line` | 同上 |
| V03 | 维度在指标所属的事实表上，或经合同声明的唯一一跳多对一关联可达（见 1.3） | 同上 |
| V03b | 本次查询的全部指标属于同一张事实表，且时间语义一致 | 拒答，说明这几个指标不能放在一次查询里看，并给出各自所属的主题与时间语义。时间语义不同的指标（如时点类与 vintage）放在一起，时间处理没有同时成立的解 |
| V04 | 时间语义匹配（见下） | 按子规则分别处理 |
| V05 | `compare` 在该指标的 `meta.compare` 中已登记 | 拒答，说明该指标不支持此对比 |
| V06 | 时间跨度不超过 `max_range_days` | 拒答，说明上限 |
| V07 | 过滤值是映射得到的规范值，不是用户原文 | 代码替换为规范值（队列维度只写到月的「2026-04」补成月初「2026-04-01」）；映射不到则澄清。维度的取值是合同登记的有限集合（`value_labels`）时，不澄清，把可选值写进错误交回模型重生成一次，仍不行则拒答 `out_of_scope` |
| V08 | `order.member` 出现在 metrics 或 dimensions 中 | 代码剔除该排序 |
| V09 | 查询包含该指标的 `subject_count_measure`（类型为 `count_distinct`） | 由编译器自动补进查询，不依赖模型 |
| V10 | 维度的 `grain` 不是 `individual`（按个体粒度分组或过滤等同于明细名单） | 拒答 `detail_export`，不返回被最小聚合粒度抑制后的空表 |

**V04 时间语义匹配**是风控域特有的。先检查一条通用规则：分组粒度不得细于度量的 `time_grain`（月快照上的指标不能按日或周分组），违反时澄清。再按时间语义分三条：

| 指标的 `time_semantics` | 必须满足 | 否则 |
|---|---|---|
| `point_in_time` 时点快照 | 时间范围落在单个粒度点内（月快照即同一个自然月），**或**按 `time_grain` 本身分组。按更粗的粒度分组（如按季度）同样会把多个时点相加，视为违反 | 拒绝执行。「今年的在贷余额」若直接求和会把 12 个月末余额相加，是错数。此时澄清：要的是哪个月末，还是按月看趋势 |
| `period` 时期累计 | 任意连续区间均合法 | —— |
| `cohort` 账龄 | `dimensions` 或 `filters` 中同时出现 `cohort_dimension` 指定的队列维度与账龄维度 | 缺哪个补哪个（账龄是观察轴，没说就逐期展示，回答里注明；两个轴必须出现在 `dimensions` 里，即使过滤成了单点也保留为结果列，结果表的形状不随模型是否多写一条过滤而变）；补入后分组维度超过 2 个则拒答 `out_of_scope`，说明 vintage 类指标不能再叠加其他分组。补入之前先处理一种常见写法：同一个维度既在 `filters` 里又被写进 `dimensions`（「除快易车以外渠道的 vintage」），分组轴固定为队列与账龄，所以这个维度只作过滤，分组去掉（FIXED，留痕）；没有过滤条件的额外分组仍然拒答。原先写的「账龄缺失时澄清要看哪个账龄」没有可枚举的选项（账龄是无值字典的数值维度），T16 落地时改为此处理 |

## 四、接口

### 4.1 对外接口

| 接口 | 输入 → 输出 | 必须检查 |
|---|---|---|
| `POST /v1/ask` | `{conversation_id?, question}` → SSE 事件流 | 用户身份有效；已有会话只能由它的主人续问；问题脱敏后入留痕 |
| `POST /v1/ask/{ticket}/clarify` | `{option_member}` → SSE 事件流（从中断点恢复） | 该提问正在等待澄清且属于当前用户；选项属于给出的 `option_members`。路径用 `ticket`（一次提问含其澄清往返的编号，`clarify` 事件里给出），不是 `turn_id`：澄清后继续的那一段是新的一轮 |
| `POST /v1/feedback` | `{turn_id, rating, comment?}` → `{ok}` | 该轮属于当前用户；rating 枚举合法；comment 脱敏后入库；`correct` 且该轮 answered 时写入候选示例（pending，每轮至多一条） |
| `GET /v1/turns/{turn_id}` | → 该轮的问题、状态、合同版本与当时的依据 | 只返回当前用户自己的轮次；运营人员回放别人的轮次用 `/v1/ops/turns/{turn_id}` |
| `GET /v1/catalog` | → 当前用户可问的业务线、指标与维度清单 | 按用户安全上下文裁剪 |
| `GET /v1/demo/users` | → 身份目录里的演示用户 | 仅当身份目录是文件实现时存在，真实环境不提供 |
| `GET /v1/ops/candidates?state=` | → 候选示例清单（默认 pending） | 需 `ops` 角色，否则 403 |
| `POST /v1/ops/candidates/{id}/review` | `{decision: accept\|reject}` → `{id, state}` | 需 `ops` 角色；只能审核 pending；采纳时与评测题库比对，问句或意图重叠则 409 `eval_overlap`；审核人取自身份，不取请求体 |
| `GET /v1/ops/errors?state=` | → 用户标记「错误」的轮次，state 取 open（未归类）、classified、fix_submitted、closed | 需 `ops` 角色 |
| `POST /v1/ops/errors/{turn_id}/classify` | `{category, note?}` → `{turn_id, state}` | 类别取固定枚举（9.5）；一轮只能归类一次；`not_a_bug` 直接关闭 |
| `POST /v1/ops/errors/{turn_id}/fix` | `{change_ref, eval_case_id}` → `{turn_id, state}` | 只有 classified 且需要修复的错题；评测题必须存在于题库，否则 422 |
| `POST /v1/ops/errors/{turn_id}/close` | → `{turn_id, state, closed_version}` | 只有 fix_submitted；该评测题的全部判分项都在基线通过集里才允许，否则 409 `eval_not_passing` |
| `GET /v1/ops/turns/{turn_id}` | → 一轮的完整留痕 | 需 `ops` 角色；返回决定、候选、意图、展开 SQL、结果指纹、依据、反馈与归类，不含任何结果行或数值，角色不绕过行级权限 |

身份：请求头 `X-Askdata-User` 带用户 ID，由身份目录校验，查不到一律 401。身份目录条目除权限组与数据属性外可带 `roles`（平台功能角色，目前只有 `ops`）；角色决定能不能用运营台，不改变可见成员与行级范围，缺少角色的运营接口一律 403。这是演示实现，真实环境由企业单点登录在网关处换成用户 ID。

SSE 事件：`mapped`（候选已产出：业务线、指标与维度的标题）、`clarify`（需澄清，附选项）、`compiled`（查询已通过预检，附展开 SQL）、`answered`（最终回答，含结论、图、表与依据）、`refused`（拒答类别与说明）、`error`。每轮以 `answered`、`clarify`、`refused`、`error` 之一结束。前端据此显示阶段进度。轮次在服务端独立任务里跑完，客户端中途断开不会让留痕写一半。

错误表示统一为 `{code, message}`，`code` 取自固定枚举，不把异常堆栈外发。HTTP 错误：401 身份无效、403 会话不属于当前用户或缺少运营角色、404 不存在或不属于当前用户、422 澄清选项无效。轮次内的错误以 `error` 事件给出，`message` 取自固定文案表，不外发异常内容或数仓细节。

### 4.2 编译与执行

编译是 Agent 进程内的纯函数，**不连数据库**：

```python
# src/askdata/compile/__init__.py（函数名为 compile_query，避免遮蔽内建 compile）
def compile_query(
    intent: QueryIntent,
    index: ContractIndex,  # 已发布合同的只读索引
    security: SecurityContext,
    resolved: ResolvedTime,  # 时间解析器对该意图的输出
) -> CompiledQuery | CompileError: ...
```

**这次函数调用就是预检**，不存在 dry-run、取 SQL、执行三跳。编译成功即说明名字、归属、可达性、可见性、时间语义全部成立，剩下的只有数据库执行可能失败。

`CompiledQuery` 的内容。对比时它还带着一份平移区间后编译出的同形查询（`compare_query`），两条 SQL 只有日期字面量不同：

| 字段 | 说明 |
|---|---|
| `fact_table` | 本次查询的唯一事实表 |
| `joins` | 按合同声明展开的多对一关联，至多一跳 |
| `select` | 分组维度列与聚合分量（`ratio` 展开为分子、分母两个分量；自动补入的 `subject_count_measure`） |
| `where` | 三段：时间解析器给出的绝对区间、用户过滤、安全上下文的行级条件 |
| `group_by` / `order_by` / `limit` | 由意图映射而来 |
| `sql` | sqlglot 渲染出的 PostgreSQL 语句 |
| `post_compute` | 在 Python 中完成的计算：`ratio` 相除、`yoy`/`mom`/`pop` 的增长率、具名函数 |

编译规则：

1. **ratio 展开为分量。** 同一次查询的分子与分母必须在同一张事实表上，否则编译失败。
2. **关联至多一跳。** 维度是事实表列，或合同声明的唯一一条多对一关联所指向的列（见 1.3）。
3. **WHERE 由三段组成**，缺一不可：绝对时间区间、用户过滤、安全上下文的行级条件。**行级条件由编译器写入，意图无法去掉它**。
4. **成员不在该用户可见集中时编译失败，返回无权限。** 这与过滤后零行是两种结果，不得混同。
5. **越界检查。** sqlglot 渲染出 SQL 后，再解析该 SQL 取引用表集合，必须恰好等于「这张事实表 + 声明过的维度表」。越界则不执行。
6. **执行**使用数仓只读账号，连接上设 `statement_timeout = 30s`。
7. **权限策略只在 Agent 内实现一次。** 可见成员由合同加策略直接算出，编译器是唯一执行点，不存在第二份策略实现需要对齐。
8. **截断判断。** 数据查询带 `LIMIT`；返回行数等于 `limit` 时，再发一条同条件、不带 `LIMIT` 的分组计数得到 `total`。不把比率写进 SQL 来换 total。
9. **时间区间落到时间列上。** 月粒度的时间列（`time_grain: month`）只有月初一个值，区间取覆盖到的每一个整月（下界取起始日所在月的月初）；日粒度的列直接取闭区间。`cohort` 类的区间约束的是队列月份。
10. **SQL 只有一种形状**：分组维度、时间分组、各分量的聚合、自动补入的主体计数。分量上的固定过滤用 `FILTER (WHERE ...)` 表达。时间分组等于时间列粒度时直接用该列，否则 `DATE_TRUNC`。
11. **排序。** 维度与 `sum` / `count` 类度量在 SQL 里排序并截断；按比率或具名函数排序时 SQL 不能做除法，改为按分组键排序取回至多 1000 个分组，由 Python 排序后截断到 `limit`。没有指定排序时按分组键排序，保证截断与重放的确定性。
12. **合计行**只在分量可加时给出：全部分量是 `sum` / `count`，且不是「时点类按时间分组」，且结果未被截断。含 `count_distinct` 的度量不出合计行，各分组的去重计数不能相加。
13. **带分组的对比只支持整月区间**，两期的时间桶按平移的月数对齐；无数据的桶增长率为空，不当作 0。
14. **时间偏移不进 SQL。** `yoy` / `mom` / `pop` 由时间解析器平移绝对区间后编译执行同一条查询，增长率在 Python 中用 `Decimal` 计算。

错误分类与处理：

| 错误 | 处理 |
|---|---|
| 名字或组合错误（V01-V03、V05-V08） | 把结构化错误摘要交回模型重生成一次；第二次仍失败则拒答 |
| 时间语义不匹配（V04） | 返回澄清请求，不重试 |
| 权限错误（规则 4） | **不重试**，直接告知无权限 |
| 越界（规则 5） | 不执行，按 error 终止并告警 |
| 执行超时或数据库不可用 | **不重试**，直接 error |

## 五、模型的输入与输出契约

模型没有自由的工具调用空间，整条链路上只有一次（追问补丁场景下也只有一次）模型调用。

| 方向 | 内容 |
|---|---|
| 输入 | 角色与硬约束；当前日期、时区、公司财年日历；**候选成员卡片**（业务线、名字、标题、口径描述、时间语义、默认时间、对比能力、易混指标）；歧义标记（其中分差类 `metric_gap` 只是提示，模型可据措辞直接选定，真拿不准才澄清）；召回的已验证示例最多 5 条；多轮时附上一轮意图；用户问题 |
| 输出 | 严格 JSON Schema 约束的 `Decision`。名字字段的 enum 在本轮动态生成，只含候选且该用户可见的成员 |
| 不发送 | 查询结果行、客户与经销商的任何个体数据、权限策略细节 |

调用参数：温度 0，严格结构化输出（OpenAI 兼容的 `json_schema` strict），关闭思考。白名单枚举超过 40 项时按分数截断，并在留痕中记录截断事实与截断前数量。

Schema 的结构取自 `Decision` 的 pydantic 定义，只做两处加工：所有属性必填（可空字段用 null），名字字段换成本轮枚举。没有候选的位置不留自由文本出口（没有维度候选时 `dimensions` 与 `filters` 的 `maxItems` 为 0）。`dimensions` 与 `filters` 在 Schema 里明确允许 null，解析时统一成空列表：模型表达「没有」时常填 null，服务端并不严格执行 strict，不允许就会因此报 `llm_output_invalid`。澄清选项文本的枚举取自候选成员的合同标题，选项与成员的对应关系 Schema 无法表达，由解析后检查。模型只能给出七类拒答原因，`metrics_not_combinable`、`compare_not_supported`、`range_too_long` 由 V03b、V05、V06 产生。

## 六、依据与口径溯源

对应一般 AI 应用中的「引用」约定。这里被引用的不是原文片段，而是**口径定义与执行痕迹**。

| 规则 | 说明 |
|---|---|
| 数字可追溯 | 回答中展示的每个数字都必须能映射到 `QueryResult.rows` 的某个单元格，或由代码从结果单元格计算得出（增长率、占比、迁徙率）。模型不产出数字 |
| 口径快照 | 回答附带的口径描述与负责人取自**本轮使用的合同版本**，组装后整份存进留痕。回放历史轮次时读留痕里的这一份，不读最新合同 |
| SQL 留痕 | 展开 SQL 原样存入留痕并可在前端折叠展示 |
| 合法不等于正确 | 展开 SQL 通过越界检查，只说明它没有查不该查的表，不说明口径选对了。口径是否选对由评测判定，两者分开记录 |

## 七、运行状态与副作用

### 7.1 轮次状态流转

```
created → mapping → deciding ──┬─→ compiling → executing → rendering → answered
                               ├─→ clarifying ──(用户回复)──→ deciding
                               └─→ refused
任一节点异常 → error
```

| 终态 | 含义 |
|---|---|
| `answered` | 查询执行成功并返回了回答。**不代表数字正确**，正确性由评测与用户反馈判定 |
| `clarified` | 本轮以澄清问题结束，等待用户回复；超过澄清有效期未回复则转 `error` 并记录原因 |
| `refused` | 明确拒答，带 `refuse_reason` |
| `error` | 系统性失败（超时、依赖不可用、模型输出不合约） |

「流程走完」和「数字正确」分开记录：`status` 记录流程终态，`feedback.rating` 与评测结果记录质量。

### 7.2 副作用与门禁

| 副作用 | 门禁 |
|---|---|
| 留痕写入 | 每轮必写，**包括 refused 和 error**。写入前脱敏。留痕是唯一的真实执行证据来源 |
| 候选示例入库 | 仅当用户 rating 为 `correct` 且该轮 status 为 `answered`。入库状态为 `pending`，不自动生效 |
| 合同发布 | 指标负责人审批 **且** CI 全量评测无回归，两者都满足。发布后重建词典与向量索引；索引重建失败则回滚到上一版本 |
| 澄清恢复 | 用户选择写回意图后成为硬约束，不重新召回。同一轮对话最多澄清 2 次 |
| 取消与晚到 | 用户取消或端到端超时后，晚到的查询结果不展示；但已经发生的数仓查询照实记入留痕 |
| 重试幂等 | 预检失败的重生成复用同一个 `turn_id`，留痕中记为同一轮的第二次尝试，不产生新轮次 |

### 7.3 留痕结构

```sql
-- 会话只保存上一轮已解析意图，供多轮追问生成补丁；澄清中断点由 LangGraph checkpointer 保存
create table qa_conversation (
    conversation_id text primary key,
    user_id         text not null,
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now(),
    business_line   text,
    last_intent     jsonb,
    last_turn_id    text          -- 不设外键：与 qa_trace 互相引用会形成环
);

create table qa_trace (
    turn_id            text primary key,
    conversation_id    text not null references qa_conversation(conversation_id),
    user_id            text not null,
    asked_at           timestamptz not null,
    question           text not null,              -- 已脱敏
    business_line      text,
    contract_version   text not null,
    prompt_version     text not null,
    model              text,
    parser             text not null check (parser in ('rule', 'llm')),
    candidates         jsonb not null,
    decision           jsonb not null,
    resolved_time      jsonb,
    compiled_query     jsonb,                      -- 结构化编译计划
    expanded_sql       text,                       -- sqlglot 渲染出的实际执行语句
    row_count          integer,
    truncated          boolean,
    suppressed_rows    integer,
    result_fingerprint text,
    status             text not null check (status in ('answered','clarified','refused','error')),
    refuse_reason      text,
    error_code         text,
    latency_ms         jsonb not null,             -- 按节点记录
    llm_tokens         jsonb,                      -- 模型调用次数与 token 合计 {calls, prompt, completion}，缺用量为 null
    evidence           jsonb,                      -- answered 才有，见 2.8；不含结果行
    ticket             text,                       -- 一次提问（含澄清往返）的编号，见 07 第一章
    resumed_from       text,                       -- 澄清后继续的轮次指向被澄清的那一轮
    detail             text,                       -- refused 与 error 的失败说明
    steps              jsonb not null default '[]' -- 外部调用步骤，结构见 07 的 2.3；不含结果行
);
create index ix_qa_trace_ticket on qa_trace (ticket);

-- 合同发布记录：每次构建索引一条，见 07 的 3.2
create table contract_release (
    id              bigserial primary key,
    contract_version text not null,
    content_hash    text not null,
    released_at     timestamptz not null default now(),
    member_digests  jsonb not null,               -- 线.类别.成员名 到定义摘要
    changes         jsonb not null,               -- 相对上一条发布的 added、removed、changed
    term_count      integer not null,
    vector_count    integer not null,
    embedding_model text not null,
    build_ms        integer not null
);

create table qa_feedback (
    turn_id     text primary key references qa_trace(turn_id),
    user_id     text not null,
    rating      text not null check (rating in ('correct', 'wrong', 'unclear')),
    comment     text,
    created_at  timestamptz not null default now()
);

create table example_candidate (
    id          bigserial primary key,
    turn_id     text references qa_trace(turn_id),
    question    text not null,
    intent      jsonb not null,
    state       text not null check (state in ('pending', 'accepted', 'rejected')),
    reviewer    text,
    reviewed_at timestamptz,
    -- 审核过的必须留下审核人与时间，未审核的不得带
    check ((state = 'pending' and reviewer is null and reviewed_at is null)
        or (state <> 'pending' and reviewer is not null and reviewed_at is not null))
);
```

```sql
-- 错题归类：一轮至多一条；类别是固定枚举，不允许自由文本分类
create table error_triage (
    turn_id        text primary key references qa_trace(turn_id),
    category       text not null check (category in
                   ('definition','alias_missing','parse','data','capability','not_a_bug')),
    note           text,                          -- 已脱敏
    state          text not null check (state in ('classified','fix_submitted','closed')),
    classified_by  text not null,
    classified_at  timestamptz not null default now(),
    change_ref     text,                          -- 修复所在的提交或 PR
    eval_case_id   text,                          -- 复现该错题的评测题
    closed_version text,                          -- 关闭时的合同版本
    closed_at      timestamptz,
    -- 需要修复的类别，进入 fix_submitted 之后必须同时有变更引用与评测题
    check (state = 'classified' or category = 'not_a_bug'
           or (change_ref is not null and eval_case_id is not null)),
    check ((state = 'closed') = (closed_version is not null and closed_at is not null))
);
```

`latency_ms` 按节点记录：映射、规则、模型、校验、时间解析、预检、执行、渲染。没有这一层拆分，第 8 步定位「慢在哪」只能靠猜。

## 八、脱敏规则

问题文本在进入编排的第一步脱敏**一次**，之后的映射、向量化、模型载荷、留痕、checkpoint 里全部使用这个脱敏后的字符串，没有「两处各自脱敏」的可能。规则表是 `store/masking.py` 里的一张有序表，可注入。

| 类型 | 处理 |
|---|---|
| 手机号、身份证号、银行卡号 | 保留前 3 后 4，中间掩码 |
| 车牌号、车架号 VIN | 整体替换为类型标记 |
| 经销商名称 | 替换为类型标记；名单取自数仓经销商维表，精确匹配 |
| 姓名 | 只处理带明示提示词的写法（「姓名：张三」「名叫张三」），替换为类型标记 |

两条补充规则：

- **命中即拒答。** 脱敏命中任何一类，说明问题指向个体，而首版一律不做个体查询：该轮以 `detail_export` 拒答，不调用模型，留痕记命中的类型与次数。否则模型看到被掩码的片段后很可能忽略它、回答一个范围更大的问题，用户拿到的是错数。
- **失败即中止。** 脱敏抛错时该轮中止（`error_code=masking_failed`），不进编排、不发模型；留痕只写占位文本，原文不入库。

已知局限：数仓里没有客户姓名，无法可靠识别任意中文姓名，只能依赖提示词；脱敏规则不覆盖所有可能的个人信息写法。

## 九、评测与运营闭环

### 9.1 题库

`semantic-contract/eval/cases/<层>.yaml`，每层一个文件，层固定九个：`single_metric`、`filter_group`、`time_semantics`、`vintage`、`parts_audit`、`cross_line_clarify`、`refuse`、`multi_turn`、`permission`，每层至少 15 题。题库与合同同仓库、同评审，但不进合同快照。

一题是一段对话：单轮题只有一个 turn，多轮题是一串 turn，系统在同一会话里依次回答，每个 turn 都判分。每个 turn 的期望三选一：

| 期望 | 写法 | 含义 |
|---|---|---|
| 回答 | `answer:` 紧凑意图 | 期望意图；判分时与系统走同一条后半段（时间解析、V01-V10、编译、执行、抑制），比结果集 |
| 澄清 | `clarify: {target, options?}` | 期望澄清的目标；`options` 列出必须包含的选项成员 |
| 拒答 | `refuse: <原因>` | 期望的拒答原因，取 2.2 节枚举 |

澄清之后可带 `choose: <选项成员>` 与 `then: {answer|refuse}`，模拟用户选择后再判最终结果。每题可指定 `user`（默认 `u_analyst`），权限层用它切换身份。

紧凑意图：`time` 写 `last_month`、`last_n_months:6` 或 `2026-10-01..2026-10-31`；`granularity` 与 `time` 同级；`filters` 的 `op` 缺省 `equals`。加载时转成 2.1 节的 `QueryIntent`，字段拼错、成员名不存在在加载阶段失败。期望省略 `time` 表示取合同默认时间。

判分项编号：单轮题是题号本身；多轮题是 `题号#第几个 turn`；澄清后的期望再加 `.after`。门禁、基线、金标准都以判分项编号为键。

评测的「当前时间」固定为 `2026-12-13 14:35 Asia/Shanghai`，相对时间词在任何一天跑都解析成同一区间。评测流量的会话编号以 `eval-` 开头。

与已验证示例不重叠：已验证示例会进入提示词，评测题与它重合就退化成背题。重叠有两种：问句相同（忽略空白与标点）、期望意图相同。`check` 对已采纳（accepted）的候选示例做这个检查；运营台采纳候选示例时同样检查，重叠则拒绝采纳。

### 9.2 判分

| 期望 | 判分结果 | 条件 |
|---|---|---|
| 回答 | `correct` | 系统回答，且结果集的内容指纹等于期望意图执行后的内容指纹 |
| | `wrong_number` | 系统回答了，结果集不一致 |
| | `unexpected_clarify` / `unexpected_refuse` / `error` | 系统没有回答 |
| | `golden_drift` | 期望意图现在算出的指纹与金标准不一致（口径或数据变了，见 9.4） |
| 澄清 | `clarify_ok` | 系统澄清，目标一致，且包含全部必含选项 |
| | `missed_clarify` / `wrong_clarify_target` / `wrong_clarify_options` | 未澄清、目标不对、选项缺 |
| 拒答 | `refuse_ok` | 系统拒答，原因一致 |
| | `missed_refuse` / `wrong_refuse_reason` | 未拒答、原因不对 |
| 任一 | `authoring_error` | 期望意图自己通不过校验或编译，是题库的错 |
| 任一 | `skipped` | `choose` 之前没有产生澄清，后续无法判 |

内容指纹：结果行按列取值、行序无关地取哈希，去掉不携带信息的 `time_bucket` 列（只有单个取值，或与队列月份重复）。模型常给「去年全年」加一个年粒度，数字完全一样、只多一列，这不算答错。其余差异（多一个指标、多一个维度、过滤不同、对比期不同）都算答错。

### 9.3 报告指标

分母都是判分项，不是题目。

| 指标 | 定义 |
|---|---|
| 应答准确率 | 期望回答的项里，`correct` 的比例 |
| 错数率 | 期望回答的项里，`wrong_number` 的比例（最危险的一类） |
| 误拒率、误澄清率 | 期望回答的项里，系统拒答、澄清的比例 |
| 澄清召回 | 期望澄清的项里，系统确实澄清了的比例；另报目标与选项也命中的比例 |
| 澄清精确率 | 系统发出澄清的全部项里，期望也是澄清的比例 |
| 拒答正确率 | 期望拒答的项里，拒答且原因一致的比例 |
| 规则命中率 | 系统有结果的项里，由规则解析器直接处理、没有调用模型的比例 |
| P50、P95 | 判分项端到端耗时；评测并发运行，含排队，只用于相对比较 |

### 9.4 金标准、基线与门禁

- **金标准** `semantic-contract/eval/golden.json`：每个回答类判分项的期望内容指纹。口径或数据变了，指纹变，对应项判 `golden_drift`。口径有意修改时由修改者 `bless` 重写，指纹差异出现在评审里。`check` 不调用模型，只重算指纹并对比，几十秒即可发现口径漂移。
- **基线** `semantic-contract/eval/baseline.json`：上次认可的、**连续 3 次**全量评测都通过的判分项。模型输出有随机性，只通过一次的不进基线。
- **门禁**：`check` 加一次全量评测。基线里的项现在失败即为回归；回归项所在的题复跑一次，两次都失败才算回归并拦截。基线里的项在题库中消失也拦截（删题要重新 baseline，不能借删题掩盖回归）。输出回归题清单、新通过清单。
- 触发：合同、身份目录、提示词与规则（`parsing`）、校验、映射、编译、编排、安全、评测自身任一变更，见 `.github/workflows/eval-gate.yml`。评测要连局域网的数仓、业务库与模型服务，只能跑在自托管 runner 上。

### 9.5 错题闭环

错题 = 用户对某一轮标记 `wrong`（回答、拒答都可标）。队列里的状态：

```
（未归类）-- classify --> classified -- fix --> fix_submitted -- close --> closed
                 -- category = not_a_bug --> closed
```

类别固定六个：`definition` 口径定义有误、`alias_missing` 别名或取值说法缺失、`parse` 解析错误（提示词、规则、示例）、`data` 数据质量或时效、`capability` 超出当前能力、`not_a_bug` 回答无误。修复入口：`definition`、`alias_missing` 改合同；`parse` 改提示词、规则、示例；`data` 找数据侧；`capability` 进需求池。

关闭的前提是「复现该错题的评测题已在基线里通过」，由代码核对基线文件，不是人声明。完整闭环：用户标记错误 → 运营归类 → 修复（合同、提示词或规则）与新增评测题一起提交 → 门禁通过 → 发布（合同升版、索引重建）→ 重新 baseline → 关闭。
