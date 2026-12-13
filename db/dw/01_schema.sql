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
-- 只读账号授权：Agent 运行时的唯一数仓入口
-- ============================================================

GRANT USAGE ON SCHEMA public TO askdata_dw_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO askdata_dw_ro;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO askdata_dw_ro;
