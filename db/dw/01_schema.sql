-- T01 样例数仓建模
-- 依据 03-contracts.md 第 1.4（指标登记表）、1.5（事实表必需列）、1.6（日历与账期规则）
-- 以 askdata_dw_owner 连 askdata_dw 库执行：scripts/psql.sh dw_owner -f db/dw/01_schema.sql
-- 只建表，表已存在时会报错。需要推倒重来时先执行 db/dw/reset.sql
-- 样例数仓是造数脚本的产物，不属于应用库，因此不走 Alembic 迁移

-- ============================================================
-- 主线 A 汽车金融
-- ============================================================

-- 唯一一跳关联的目标表。客户当前属性，不随借据固化
CREATE TABLE af_dim_customer (
    customer_id text PRIMARY KEY,
    city text NOT NULL,
    province text NOT NULL,
    customer_type text NOT NULL,  -- individual / soho
    age_band text NOT NULL   -- 18-25 / 26-35 / 36-45 / 46-55 / 56+
);
COMMENT ON TABLE af_dim_customer IS '汽车金融客户维度，经 customer_id 一跳可达';

-- 申请：时期累计。支撑 A01 申请件数、A02 授信通过率
CREATE TABLE af_fct_application (
    application_id text PRIMARY KEY,
    customer_id text NOT NULL REFERENCES af_dim_customer (customer_id),
    apply_date date NOT NULL,
    decision text NOT NULL,  -- approve / reject
    reject_reason text,                  -- decision = reject 时非空
    approved_amount numeric(14, 2),         -- decision = approve 时非空
    -- 维度列：申请时点固化的属性
    channel_sp text NOT NULL,
    product_type text NOT NULL,
    score_band text NOT NULL,
    org_region text NOT NULL,
    CONSTRAINT af_app_decision_ck CHECK (decision IN ('approve', 'reject')),
    CONSTRAINT af_app_reason_ck CHECK ((decision = 'reject') = (reject_reason IS NOT NULL)),
    CONSTRAINT af_app_amount_ck CHECK ((decision = 'approve') = (approved_amount IS NOT NULL))
);
COMMENT ON TABLE af_fct_application IS '汽车金融申请事实表，粒度：一次申请';

-- 放款：时期累计。支撑 A03 件均放款额、A04 放款金额、A05 放款笔数、A08 FPD30
CREATE TABLE af_fct_disbursement (
    loan_id text PRIMARY KEY,
    application_id text NOT NULL REFERENCES af_fct_application (application_id),
    customer_id text NOT NULL REFERENCES af_dim_customer (customer_id),
    disburse_date date NOT NULL,
    disburse_amount numeric(14, 2) NOT NULL,
    term_months smallint NOT NULL,
    -- 物化列：让 FPD30 不必关联还款计划表
    fpd30_flag smallint NOT NULL DEFAULT 0,  -- 首期逾期超 30 天
    fpd30_observable smallint NOT NULL DEFAULT 0,  -- 首期是否已过观察期，未过则不进分母
    -- 维度列：放款时点固化的属性
    channel_sp text NOT NULL,
    product_type text NOT NULL,
    brand_series text NOT NULL,
    score_band text NOT NULL,
    down_payment_band text NOT NULL,
    org_region text NOT NULL,
    CONSTRAINT af_dsb_amount_ck CHECK (disburse_amount > 0),
    CONSTRAINT af_dsb_fpd_ck CHECK (fpd30_flag IN (0, 1) AND fpd30_observable IN (0, 1)),
    -- 未过观察期不可能已标记首逾
    CONSTRAINT af_dsb_fpd_obs_ck CHECK (fpd30_observable = 1 OR fpd30_flag = 0)
);
COMMENT ON TABLE af_fct_disbursement IS '汽车金融放款事实表，粒度：一笔借据';

-- 借据月快照：时点 + 账龄。支撑 A06、A07、A09-A14
CREATE TABLE af_fct_loan_snapshot (
    loan_id text NOT NULL REFERENCES af_fct_disbursement (loan_id),
    stat_month date NOT NULL,   -- 账期月，取当月 1 日
    customer_id text NOT NULL REFERENCES af_dim_customer (customer_id),
    -- 账龄物化列
    cohort_month date NOT NULL,   -- 放款月，取当月 1 日
    mob smallint NOT NULL,   -- stat_month 与 cohort_month 的月差
    cohort_origination_amount numeric(14, 2) NOT NULL,   -- 该借据自身放款额，沿 MOB 恒定
    ever_m3_flag smallint NOT NULL DEFAULT 0,  -- 曾达 M3+，沿 MOB 单调不减
    -- 当期状态
    outstanding_balance numeric(14, 2) NOT NULL,
    overdue_stage_level smallint NOT NULL,   -- 0 正常 1 M1 2 M2 3 M3 4 M4+ 9 已核销
    -- 上月状态物化列：让迁徙率与回收率不必用跨月窗口函数
    prev_stage_level smallint,
    prev_balance numeric(14, 2),
    prev_overdue_balance numeric(14, 2),
    -- 当月发生额
    recovered_amount numeric(14, 2) NOT NULL DEFAULT 0,
    written_off_amount numeric(14, 2) NOT NULL DEFAULT 0,
    -- 维度列：与放款表一致，便于单表切片
    channel_sp text NOT NULL,
    product_type text NOT NULL,
    brand_series text NOT NULL,
    score_band text NOT NULL,
    down_payment_band text NOT NULL,
    org_region text NOT NULL,
    PRIMARY KEY (loan_id, stat_month),
    CONSTRAINT af_snp_mob_ck CHECK (mob >= 0),
    CONSTRAINT af_snp_stage_ck CHECK (overdue_stage_level IN (0, 1, 2, 3, 4, 9)),
    CONSTRAINT af_snp_ever_ck CHECK (ever_m3_flag IN (0, 1)),
    CONSTRAINT af_snp_bal_ck CHECK (outstanding_balance >= 0),
    CONSTRAINT af_snp_orig_ck CHECK (cohort_origination_amount > 0),
    -- 首个 MOB 行无上月，三列必须同时为空或同时非空
    CONSTRAINT af_snp_prev_ck CHECK (
        (prev_stage_level IS NULL AND prev_balance IS NULL AND prev_overdue_balance IS NULL)
        OR
        (prev_stage_level IS NOT NULL AND prev_balance IS NOT NULL AND prev_overdue_balance IS NOT NULL)
    ),
    CONSTRAINT af_snp_first_ck CHECK ((mob = 0) = (prev_stage_level IS NULL))
);
COMMENT ON TABLE af_fct_loan_snapshot IS '汽车金融借据月快照，粒度：借据 × 账期月。已结清与已核销的借据继续出行到观察窗口末尾';

CREATE INDEX af_snp_stat_month_idx ON af_fct_loan_snapshot (stat_month);
CREATE INDEX af_snp_cohort_mob_idx ON af_fct_loan_snapshot (cohort_month, mob);
CREATE INDEX af_app_apply_date_idx ON af_fct_application (apply_date);
CREATE INDEX af_dsb_disburse_date_idx ON af_fct_disbursement (disburse_date);

-- ============================================================
-- 主线 B 汽车备件渠道赊销
-- ============================================================

CREATE TABLE pc_dim_dealer (
    dealer_id text PRIMARY KEY,
    dealer_name text NOT NULL,
    dealer_grade text NOT NULL,  -- A / B / C / D
    org_region text NOT NULL,
    province text NOT NULL
);
COMMENT ON TABLE pc_dim_dealer IS '经销商维度，经 dealer_id 一跳可达';

CREATE TABLE pc_dim_part_category (
    part_category text PRIMARY KEY,
    category_name text NOT NULL
);

-- 经销商月快照：额度是经销商级属性，必须与应收分开，否则 sum(credit_limit) 按应收条数重复计数
CREATE TABLE pc_fct_dealer_snapshot (
    dealer_id text NOT NULL REFERENCES pc_dim_dealer (dealer_id),
    stat_month date NOT NULL,
    credit_limit numeric(14, 2) NOT NULL,
    used_limit numeric(14, 2) NOT NULL,
    PRIMARY KEY (dealer_id, stat_month),
    CONSTRAINT pc_dsnp_limit_ck CHECK (credit_limit >= 0 AND used_limit >= 0)
);
COMMENT ON TABLE pc_fct_dealer_snapshot IS '经销商授信月快照，粒度：经销商 × 账期月。支撑 B01、B02';

-- 应收月快照：支撑 B03-B07
CREATE TABLE pc_fct_ar_snapshot (
    ar_id text NOT NULL,
    stat_month date NOT NULL,
    dealer_id text NOT NULL REFERENCES pc_dim_dealer (dealer_id),
    ship_month date NOT NULL,
    ar_balance numeric(14, 2) NOT NULL,
    overdue_days integer NOT NULL DEFAULT 0,  -- 账期到期日起算，无宽限期
    aging_bucket text NOT NULL,            -- not_overdue / 1-30 / 31-60 / 61-90 / 90+
    -- 当月发生额物化列：让回款率与 DSO 不必建流水表
    due_amount_in_month numeric(14, 2) NOT NULL DEFAULT 0,
    settled_amount_in_month numeric(14, 2) NOT NULL DEFAULT 0,
    shipped_amount_in_month numeric(14, 2) NOT NULL DEFAULT 0,
    -- 维度列
    part_category text NOT NULL REFERENCES pc_dim_part_category (part_category),
    term_type text NOT NULL,            -- 30 / 60 / 90
    PRIMARY KEY (ar_id, stat_month),
    CONSTRAINT pc_ar_bal_ck CHECK (ar_balance >= 0),
    CONSTRAINT pc_ar_days_ck CHECK (overdue_days >= 0),
    CONSTRAINT pc_ar_term_ck CHECK (term_type IN ('30', '60', '90')),
    CONSTRAINT pc_ar_bucket_ck CHECK (aging_bucket IN ('not_overdue', '1-30', '31-60', '61-90', '90+')),
    -- 账龄桶必须与超期天数一致，不允许两者打架
    CONSTRAINT pc_ar_bucket_sync_ck CHECK (
        aging_bucket = CASE
            WHEN overdue_days = 0 THEN 'not_overdue'
            WHEN overdue_days <= 30 THEN '1-30'
            WHEN overdue_days <= 60 THEN '31-60'
            WHEN overdue_days <= 90 THEN '61-90'
            ELSE '90+'
        END
    )
);
COMMENT ON TABLE pc_fct_ar_snapshot IS '备件应收月快照，粒度：应收 × 账期月';

CREATE INDEX pc_ar_stat_month_idx ON pc_fct_ar_snapshot (stat_month);
CREATE INDEX pc_dsnp_stat_month_idx ON pc_fct_dealer_snapshot (stat_month);

-- ============================================================
-- 主线 B 稽核：外采外销、虚假工单、异常备件流向、关注件用量异常
-- 依据 03-contracts.md 第 1.5、1.7 节。疑似与异常的判定规则在数仓物化成标志列，
-- 问数只引用标志列。标志是规则命中，不是核查结论
-- ============================================================

-- 配件维度：一跳关联目标。is_watchlist 为业务维护的关注件清单
CREATE TABLE pc_dim_part (
    part_id text PRIMARY KEY,
    part_name text NOT NULL,
    part_category text NOT NULL REFERENCES pc_dim_part_category (part_category),
    is_watchlist smallint NOT NULL,   -- 1 = 关注件（高价值、易转售的重点配件）
    unit_price numeric(12, 2) NOT NULL,
    CONSTRAINT pc_part_watch_ck CHECK (is_watchlist IN (0, 1)),
    CONSTRAINT pc_part_price_ck CHECK (unit_price > 0)
);
COMMENT ON TABLE pc_dim_part IS '备件配件维度，经 part_id 一跳可达';

-- 进销存月快照：来自经销商进销存上报，外采与外销是经销商自行申报，存在漏报，外采占比是下限
-- 支撑 B08 外采金额占比、B09 外采外销疑似金额、B10 关注件用量偏离度、B11 关注件用量异常经销商数
CREATE TABLE pc_fct_part_stock_move (
    dealer_id text NOT NULL REFERENCES pc_dim_dealer (dealer_id),
    part_id text NOT NULL REFERENCES pc_dim_part (part_id),
    stat_month date NOT NULL,   -- 账期月，取当月 1 日
    opening_qty integer NOT NULL,
    factory_purchase_qty integer NOT NULL,   -- 厂家发货数量，含流向他处的部分
    external_purchase_qty integer NOT NULL,   -- 经销商申报的非厂家渠道采购数量
    redirected_qty integer NOT NULL,   -- 厂家发货中未入本店体系的数量，等于异常流向的发货数量
    repair_usage_qty integer NOT NULL,   -- 工单领用数量
    outside_sale_qty integer NOT NULL,   -- 对外销售数量（不是用于本店维修）
    closing_qty integer NOT NULL,
    -- 金额物化列：让外采占比成为同一张表上两个 sum 相除
    purchase_amount numeric(14, 2) NOT NULL,   -- 厂家采购金额 + external_purchase_amount
    external_purchase_amount numeric(14, 2) NOT NULL,
    repair_usage_amount numeric(14, 2) NOT NULL,
    outside_sale_amount numeric(14, 2) NOT NULL,
    -- 基准用量：当月工单数 × 该配件每单标准用量。让用量偏离度成为两个 sum 相除
    baseline_usage_qty numeric(12, 2) NOT NULL,
    outsource_resale_flag smallint NOT NULL,   -- 规则见 03 的 1.7 节
    usage_anomaly_flag smallint NOT NULL,   -- 规则见 03 的 1.7 节
    -- 维度列
    part_category text NOT NULL REFERENCES pc_dim_part_category (part_category),
    is_watchlist smallint NOT NULL,
    PRIMARY KEY (dealer_id, part_id, stat_month),
    CONSTRAINT pc_sm_qty_ck CHECK (
        opening_qty >= 0 AND factory_purchase_qty >= 0 AND external_purchase_qty >= 0
        AND redirected_qty >= 0 AND repair_usage_qty >= 0 AND outside_sale_qty >= 0
        AND closing_qty >= 0
    ),
    CONSTRAINT pc_sm_redirect_ck CHECK (redirected_qty <= factory_purchase_qty),
    -- 库存恒等式：数量必须守恒
    CONSTRAINT pc_sm_identity_ck CHECK (
        closing_qty = opening_qty + factory_purchase_qty + external_purchase_qty
        - redirected_qty - repair_usage_qty - outside_sale_qty
    ),
    CONSTRAINT pc_sm_amount_ck CHECK (
        external_purchase_amount >= 0 AND external_purchase_amount <= purchase_amount
        AND repair_usage_amount >= 0 AND outside_sale_amount >= 0
    ),
    CONSTRAINT pc_sm_base_ck CHECK (baseline_usage_qty >= 0),
    CONSTRAINT pc_sm_flag_ck CHECK (
        outsource_resale_flag IN (0, 1) AND usage_anomaly_flag IN (0, 1) AND is_watchlist IN (0, 1)
    )
);
COMMENT ON TABLE pc_fct_part_stock_move IS '备件进销存月快照，粒度：经销商 × 配件 × 账期月';

-- 维修工单：支撑 B12 疑似虚假工单数、B13 疑似虚假工单占比
CREATE TABLE pc_fct_work_order (
    work_order_id text PRIMARY KEY,
    dealer_id text NOT NULL REFERENCES pc_dim_dealer (dealer_id),
    create_date date NOT NULL,
    stat_month date NOT NULL,   -- create_date 所在账期月，取当月 1 日
    create_hour smallint NOT NULL,   -- 创建时刻的小时，用于识别集中批量创建
    vehicle_id text NOT NULL,   -- 脱敏代号，不进任何度量或维度
    parts_amount numeric(12, 2) NOT NULL,
    labor_amount numeric(12, 2) NOT NULL,
    total_amount numeric(12, 2) NOT NULL,
    -- 疑似标志：规则见 03 的 1.7 节
    dup_repair_flag smallint NOT NULL,   -- 同车同品类短期内重复维修
    model_mismatch_flag smallint NOT NULL,   -- 工单用料与车型适配表不符（上游校验结果）
    batch_create_flag smallint NOT NULL,   -- 同店同一小时集中创建
    suspected_fake_flag smallint NOT NULL,   -- 上面三者任一
    -- 维度列
    repair_type text NOT NULL,   -- warranty 保内索赔 / paid 客户自费 / internal 内部返修
    vehicle_model text NOT NULL,
    part_category text NOT NULL REFERENCES pc_dim_part_category (part_category),
    CONSTRAINT pc_wo_hour_ck CHECK (create_hour BETWEEN 0 AND 23),
    CONSTRAINT pc_wo_type_ck CHECK (repair_type IN ('warranty', 'paid', 'internal')),
    CONSTRAINT pc_wo_amount_ck CHECK (
        parts_amount >= 0 AND labor_amount >= 0 AND total_amount = parts_amount + labor_amount
    ),
    CONSTRAINT pc_wo_flag_ck CHECK (
        dup_repair_flag IN (0, 1) AND model_mismatch_flag IN (0, 1)
        AND batch_create_flag IN (0, 1) AND suspected_fake_flag IN (0, 1)
    ),
    -- 综合标志只是三个标志的或，不允许两者打架
    CONSTRAINT pc_wo_suspect_ck CHECK (
        (suspected_fake_flag = 1) = (dup_repair_flag = 1 OR model_mismatch_flag = 1 OR batch_create_flag = 1)
    )
);
COMMENT ON TABLE pc_fct_work_order IS '备件维修工单，粒度：工单';

-- 发货流向：厂家向经销商名下的发货单，流向他处的部分单列一行
-- 支撑 B14 异常流向发货金额、B15 异常流向发货占比
CREATE TABLE pc_fct_shipment (
    ship_id text PRIMARY KEY,
    dealer_id text NOT NULL REFERENCES pc_dim_dealer (dealer_id),
    part_id text NOT NULL REFERENCES pc_dim_part (part_id),
    ship_date date NOT NULL,
    stat_month date NOT NULL,   -- ship_date 所在账期月，取当月 1 日
    ship_qty integer NOT NULL,
    ship_amount numeric(14, 2) NOT NULL,
    -- 异常标志：规则见 03 的 1.7 节
    cross_region_flag smallint NOT NULL,   -- 实际收货区域不等于经销商授权区域
    abnormal_flow_flag smallint NOT NULL,   -- 跨区，或收货方未登记
    -- 维度列
    dest_type text NOT NULL,   -- dealer 本店 / sub_outlet 登记二级网点 / other_dealer 其他经销商 / unregistered 未登记
    dest_region text NOT NULL,
    part_category text NOT NULL REFERENCES pc_dim_part_category (part_category),
    is_watchlist smallint NOT NULL,
    CONSTRAINT pc_sh_qty_ck CHECK (ship_qty > 0 AND ship_amount >= 0),
    CONSTRAINT pc_sh_type_ck CHECK (dest_type IN ('dealer', 'sub_outlet', 'other_dealer', 'unregistered')),
    CONSTRAINT pc_sh_flag_ck CHECK (
        cross_region_flag IN (0, 1) AND abnormal_flow_flag IN (0, 1) AND is_watchlist IN (0, 1)
    ),
    -- 异常标志由跨区与未登记两项决定，不允许两者打架
    CONSTRAINT pc_sh_abn_ck CHECK (
        (abnormal_flow_flag = 1) = (cross_region_flag = 1 OR dest_type = 'unregistered')
    )
);
COMMENT ON TABLE pc_fct_shipment IS '备件发货流向，粒度：发货单行';

CREATE INDEX pc_sm_stat_month_idx ON pc_fct_part_stock_move (stat_month);
CREATE INDEX pc_wo_create_date_idx ON pc_fct_work_order (create_date);
CREATE INDEX pc_wo_dealer_idx ON pc_fct_work_order (dealer_id, create_date);
CREATE INDEX pc_sh_ship_date_idx ON pc_fct_shipment (ship_date);
CREATE INDEX pc_sh_dealer_part_idx ON pc_fct_shipment (dealer_id, part_id, stat_month);

-- ============================================================
-- 只读账号授权：Agent 运行时的唯一数仓入口
-- ============================================================

GRANT USAGE ON SCHEMA public TO askdata_dw_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO askdata_dw_ro;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO askdata_dw_ro;
