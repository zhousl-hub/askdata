#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy", "psycopg[binary]"]
# ///
"""T02 样例数据生成。

依据 03-contracts.md 第 1.4-1.6 节。运行：uv run --env-file .env jobs/gen_sample_data.py

时间窗口：账期月 2024-12 至 2026-11，共 24 个月。
主线 A：按月推进逾期状态马尔可夫链，账龄、迁徙、回收、核销都由模拟产生，不是写死的样例。
主线 B：按发货批次生成应收，按经销商等级模拟回款延迟与违约。
全部随机性来自固定种子，重复运行得到同一份数据。
"""

import os
import time

import numpy as np
import psycopg

SEED = 20261213
N_MONTHS = 24
BASE = np.datetime64("2024-12", "M")
N_CUST = 120_000
N_APP = 150_000
N_DEALER = 1000
DSN = os.environ["ASKDATA_DW_OWNER_DSN"]  # 运行方式：uv run --env-file .env jobs/gen_sample_data.py

# month_start[i] 为第 i 个账期月 1 日；最后一个元素是窗口外的下月 1 日
MONTH_START = (BASE + np.arange(N_MONTHS + 1)).astype("datetime64[D]")
WINDOW_END = MONTH_START[N_MONTHS] - np.timedelta64(1, "D")
DAYS_IN_MONTH = np.diff(MONTH_START).astype(int)
MOY = (11 + np.arange(N_MONTHS)) % 12 + 1  # 每个账期月的自然月份


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def month_idx(d):
    """日期数组 -> 账期月序号（可能超出 0..23）"""
    return (d.astype("datetime64[M]") - BASE).astype(int)


def choice(rng, items, p, size):
    return np.array(items)[rng.choice(len(items), size=size, p=p)]


# ------------------------------------------------------------------
# 地理
# ------------------------------------------------------------------
GEO = {
    "华东": {
        "上海": ["上海"],
        "江苏": ["南京", "苏州", "无锡"],
        "浙江": ["杭州", "宁波", "温州"],
        "山东": ["济南", "青岛"],
    },
    "华南": {"广东": ["广州", "深圳", "东莞"], "福建": ["福州", "厦门"], "广西": ["南宁"]},
    "华北": {"北京": ["北京"], "天津": ["天津"], "河北": ["石家庄"], "山西": ["太原"]},
    "华中": {"湖北": ["武汉"], "湖南": ["长沙"], "河南": ["郑州"]},
    "西南": {"四川": ["成都"], "重庆": ["重庆"], "云南": ["昆明"]},
    "东北": {"辽宁": ["沈阳", "大连"], "吉林": ["长春"], "黑龙江": ["哈尔滨"]},
}
REGIONS = list(GEO)
REGION_P = [0.30, 0.22, 0.14, 0.14, 0.12, 0.08]


def gen_geo(rng, n):
    """返回 region、province、city 三个数组，三者互相一致"""
    reg = rng.choice(len(REGIONS), size=n, p=REGION_P)
    region = np.empty(n, dtype=object)
    province = np.empty(n, dtype=object)
    city = np.empty(n, dtype=object)
    for ri, rname in enumerate(REGIONS):
        mask = reg == ri
        pairs = [(p, c) for p, cs in GEO[rname].items() for c in cs]
        pick = rng.integers(0, len(pairs), size=int(mask.sum()))
        region[mask] = rname
        province[mask] = [pairs[i][0] for i in pick]
        city[mask] = [pairs[i][1] for i in pick]
    return region, province, city


# ------------------------------------------------------------------
# 主线 A
# ------------------------------------------------------------------
SCORE_BANDS = ["A", "B", "C", "D"]
SCORE_P = [0.22, 0.35, 0.30, 0.13]
APPROVE_P = np.array([0.93, 0.82, 0.62, 0.35])
# 月度首次逾期（正常 -> M1）基础概率，按评分段
SCORE_H = np.array([0.003, 0.008, 0.018, 0.040])

REJECT_REASONS = ["征信不良", "多头借贷", "收入不足", "负债过高", "资料不全", "车辆准入不符"]
REJECT_P = np.array(
    [
        [0.05, 0.05, 0.10, 0.10, 0.50, 0.20],
        [0.15, 0.15, 0.20, 0.20, 0.20, 0.10],
        [0.25, 0.20, 0.20, 0.20, 0.10, 0.05],
        [0.35, 0.25, 0.15, 0.15, 0.05, 0.05],
    ]
)

SP = [
    "SP-华通汽车",
    "SP-诚信车行",
    "SP-瑞驰二手车",
    "SP-联盟4S",
    "SP-恒远汽贸",
    "SP-快易车",
    "SP-鑫源汽车",
    "SP-直营线上",
]
SP_P = [0.20, 0.18, 0.15, 0.14, 0.12, 0.09, 0.07, 0.05]
SP_M = np.array([0.8, 1.0, 1.3, 0.7, 1.1, 1.6, 1.4, 0.9])

PRODUCTS = ["新车贷", "二手车贷"]
PRODUCT_P = [0.60, 0.40]
PRODUCT_M = np.array([1.0, 1.25])

BRANDS = [
    "大众朗逸",
    "大众帕萨特",
    "丰田卡罗拉",
    "丰田凯美瑞",
    "本田雅阁",
    "本田思域",
    "比亚迪汉",
    "比亚迪秦",
    "吉利星越",
    "长安CS75",
    "五菱宏光",
    "特斯拉Model3",
]
BRAND_P = [0.14, 0.08, 0.12, 0.08, 0.08, 0.07, 0.09, 0.09, 0.07, 0.07, 0.07, 0.04]

DOWN_BANDS = ["10%-20%", "20%-30%", "30%以上"]
DOWN_P = [0.25, 0.45, 0.30]
DOWN_M = np.array([1.3, 1.0, 0.75])

CUST_TYPES = ["individual", "soho"]
AGE_BANDS = ["18-25", "26-35", "36-45", "46-55", "56+"]
AGE_P = [0.10, 0.38, 0.30, 0.17, 0.05]

EARLY_BAD_RATE = 0.010  # 平均每笔借据成为早期坏账的概率，用于产生真实量级的 FPD30

TERMS = np.array([12, 24, 36, 48])
TERM_P = [0.15, 0.35, 0.35, 0.15]

# 账龄对首次逾期概率的放大系数：放款后头几个月低，6 个月前后最高，之后缓降
_MOB_KNOTS = [0, 1, 2, 3, 4, 5, 6, 8, 10, 12, 18, 23]
_MOB_VALS = [0.0, 0.2, 0.6, 1.0, 1.3, 1.4, 1.4, 1.2, 1.0, 1.0, 0.85, 0.7]
MOB_M = np.interp(np.arange(N_MONTHS), _MOB_KNOTS, _MOB_VALS)


def gen_line_a(rng):
    log("主线 A：客户与申请")
    # ---- 客户
    c_region, c_prov, c_city = gen_geo(rng, N_CUST)
    cust = {
        "customer_id": np.array([f"C{i:07d}" for i in range(N_CUST)]),
        "city": c_city,
        "province": c_prov,
        "customer_type": choice(rng, CUST_TYPES, [0.92, 0.08], N_CUST),
        "age_band": choice(rng, AGE_BANDS, AGE_P, N_CUST),
    }
    c_score = rng.choice(4, size=N_CUST, p=SCORE_P)

    # ---- 申请
    w = 0.7 + 0.6 * np.arange(N_MONTHS) / (N_MONTHS - 1)
    w = w * np.where(MOY >= 10, 1.10, 1.0) * np.where(MOY == 2, 0.85, 1.0)
    w = w / w.sum()
    a_month = rng.choice(N_MONTHS, size=N_APP, p=w)
    a_day = np.floor(rng.random(N_APP) * DAYS_IN_MONTH[a_month]).astype(int)
    apply_date = MONTH_START[a_month] + a_day.astype("timedelta64[D]")
    order = np.argsort(apply_date, kind="stable")
    apply_date = apply_date[order]

    a_cust = rng.integers(0, N_CUST, size=N_APP)
    a_score = c_score[a_cust]
    approve = rng.random(N_APP) < APPROVE_P[a_score]

    reason = np.empty(N_APP, dtype=object)
    for b in range(4):
        m = (~approve) & (a_score == b)
        reason[m] = np.array(REJECT_REASONS)[
            rng.choice(len(REJECT_REASONS), size=int(m.sum()), p=REJECT_P[b])
        ]

    sp_i = rng.choice(len(SP), size=N_APP, p=SP_P)
    prod_i = rng.choice(2, size=N_APP, p=PRODUCT_P)
    brand_i = rng.choice(len(BRANDS), size=N_APP, p=BRAND_P)
    down_i = rng.choice(3, size=N_APP, p=DOWN_P)

    mean_amt = np.where(prod_i == 0, 120_000, 65_000)
    sigma = np.where(prod_i == 0, 0.45, 0.50)
    amt = np.clip(rng.lognormal(np.log(mean_amt), sigma), 20_000, 600_000)
    amt = np.round(amt, -2)

    app = {
        "application_id": np.array([f"APP{i:08d}" for i in range(N_APP)]),
        "customer_id": cust["customer_id"][a_cust],
        "apply_date": apply_date,
        "decision": np.where(approve, "approve", "reject"),
        "reject_reason": reason,
        "approved_amount": np.where(approve, amt, np.nan),
        "channel_sp": np.array(SP)[sp_i],
        "product_type": np.array(PRODUCTS)[prod_i],
        "score_band": np.array(SCORE_BANDS)[a_score],
        "org_region": np.array(c_region, dtype=object)[a_cust],
    }

    # ---- 放款：批准的申请里 97% 提款，放款日在申请后 2-15 天，超出窗口的视为尚未放款
    drawn = approve & (rng.random(N_APP) < 0.97)
    disburse_date = apply_date + rng.integers(2, 16, size=N_APP).astype("timedelta64[D]")
    loan_mask = drawn & (disburse_date <= WINDOW_END)
    src = np.nonzero(loan_mask)[0]
    src = src[np.argsort(disburse_date[src], kind="stable")]
    n_loans = len(src)
    log(f"主线 A：申请 {N_APP}，批准 {int(approve.sum())}，放款 {n_loans}")

    term_i = rng.choice(4, size=n_loans, p=TERM_P)
    loan = {
        "loan_id": np.array([f"L{i:08d}" for i in range(n_loans)]),
        "application_id": app["application_id"][src],
        "customer_id": app["customer_id"][src],
        "disburse_date": disburse_date[src],
        "amount": amt[src],
        "term": TERMS[term_i],
        "channel_sp": app["channel_sp"][src],
        "product_type": app["product_type"][src],
        "brand_series": np.array(BRANDS)[brand_i[src]],
        "score_band": app["score_band"][src],
        "down_payment_band": np.array(DOWN_BANDS)[down_i[src]],
        "org_region": app["org_region"][src],
    }
    cohort = month_idx(loan["disburse_date"])
    base_h = SCORE_H[a_score[src]] * SP_M[sp_i[src]] * PRODUCT_M[prod_i[src]] * DOWN_M[down_i[src]]

    # 早期坏账子群（欺诈、首期即不还）：占比随风险因子放大，进入逾期后不回头
    early_bad = rng.random(n_loans) < np.clip(EARLY_BAD_RATE * base_h / base_h.mean(), 0, 0.2)
    snap, s1, s2 = simulate_snapshots(
        rng, n_loans, cohort, loan["amount"], loan["term"], base_h, early_bad
    )

    # ---- FPD30：首期未还且超过 30 天。账期窗口内账龄不足 2 个月的借据不可观察
    observable = ((N_MONTHS - 1 - cohort) >= 2).astype(np.int16)
    flag = (observable == 1) & (s1 >= 1) & (s2 >= 2)
    loan["fpd30_observable"] = observable
    loan["fpd30_flag"] = flag.astype(np.int16)

    # ---- 快照补充维度列
    idx = snap["loan_idx"]
    snap["customer_id"] = loan["customer_id"][idx]
    snap["loan_id"] = loan["loan_id"][idx]
    snap["cohort_month"] = MONTH_START[cohort[idx]]
    snap["cohort_origination_amount"] = loan["amount"][idx]
    for k in [
        "channel_sp",
        "product_type",
        "brand_series",
        "score_band",
        "down_payment_band",
        "org_region",
    ]:
        snap[k] = loan[k][idx]
    return cust, app, loan, snap


def simulate_snapshots(rng, n_loans, cohort, amount, term, base_h, early_bad):
    """逐月推进逾期状态，返回借据月快照的列数组，以及每笔借据 MOB1、MOB2 的状态。

    状态：0 正常，1 M1(1-30天)，2 M2(31-60)，3 M3(61-90)，4 M4+(91-180)，9 已核销。
    规则：每月最多上升一档；可回退；M4 停留 3 个月后核销；逾期期间本金冻结，
    转回正常时追平到还款计划（这笔追回的逾期余额记为 recovered_amount）。
    已结清与已核销借据继续出行到窗口末尾，余额为 0。
    """
    stage = np.zeros(n_loans, np.int8)
    bal = amount.copy()
    cnt4 = np.zeros(n_loans, np.int8)
    ever3 = np.zeros(n_loans, np.int8)
    s1 = np.full(n_loans, -1, np.int8)
    s2 = np.full(n_loans, -1, np.int8)
    macro = 1.0 + 0.2 * np.arange(N_MONTHS) / (N_MONTHS - 1)

    out = {
        k: []
        for k in [
            "loan_idx",
            "t",
            "mob",
            "stage",
            "bal",
            "prev_stage",
            "prev_bal",
            "prev_overdue",
            "recovered",
            "written_off",
            "ever3",
            "has_prev",
        ]
    }

    def push(idx, t, mob, ns, nb, ps, pb, pov, rec, wo, ev, has_prev):
        out["loan_idx"].append(idx)
        out["t"].append(np.full(len(idx), t, np.int16))
        out["mob"].append(mob.astype(np.int16))
        out["stage"].append(ns)
        out["bal"].append(nb)
        out["prev_stage"].append(ps)
        out["prev_bal"].append(pb)
        out["prev_overdue"].append(pov)
        out["recovered"].append(rec)
        out["written_off"].append(wo)
        out["ever3"].append(ev)
        out["has_prev"].append(np.full(len(idx), has_prev))

    for t in range(N_MONTHS):
        new_idx = np.nonzero(cohort == t)[0]
        if len(new_idx):
            n = len(new_idx)
            z = np.zeros(n)
            push(
                new_idx,
                t,
                np.zeros(n, int),
                np.zeros(n, np.int8),
                amount[new_idx],
                np.zeros(n, np.int8),
                z,
                z,
                z,
                z,
                np.zeros(n, np.int8),
                False,
            )

        old = np.nonzero(cohort < t)[0]
        if len(old) == 0:
            continue
        mob = t - cohort[old]
        ps = stage[old]
        pb = bal[old]
        u = rng.random(len(old))
        h = np.minimum(base_h[old] * MOB_M[np.minimum(mob, N_MONTHS - 1)] * macro[t], 0.5)

        ns = ps.copy()
        m = (ps == 0) & (pb > 0) & (u < h)
        ns[m] = 1
        m = ps == 1
        ns[m & (u < 0.55)] = 0
        ns[m & (u >= 0.55) & (u < 0.95)] = 2
        m = ps == 2
        ns[m & (u < 0.20)] = 0
        ns[m & (u >= 0.20) & (u < 0.35)] = 1
        ns[m & (u >= 0.40)] = 3
        m = ps == 3
        ns[m & (u < 0.10)] = 0
        ns[m & (u >= 0.10) & (u < 0.25)] = 2
        ns[m & (u >= 0.25)] = 4
        m = ps == 4
        wo_mask = m & (cnt4[old] >= 3)
        ns[wo_mask] = 9
        ns[m & ~wo_mask & (u < 0.04)] = 0

        # 早期坏账：第 1 个月几乎必然首期逾期，之后逐月恶化且不回头
        eb = early_bad[old]
        m = eb & (ps == 0) & (mob == 1)
        ns[m] = np.where(u[m] < 0.95, 1, 0)
        m = eb & (ps >= 1) & (ps <= 3)
        ns[m] = np.where(u[m] < 0.90, ps[m] + 1, ps[m])
        m = eb & (ps == 4) & ~wo_mask
        ns[m] = 4

        # 余额：正常则追平还款计划，逾期则冻结，核销清零
        sched = np.round(amount[old] * np.maximum(0.0, 1.0 - mob / term[old]), 2)
        nb = pb.copy()
        n0 = ns == 0
        nb[n0] = np.minimum(pb[n0], sched[n0])
        prepay = (ps == 0) & (ns == 0) & (pb > 0) & (rng.random(len(old)) < 0.004)
        nb[prepay] = 0.0
        nb[ns == 9] = 0.0
        written = np.where((ns == 9) & (ps != 9), pb, 0.0)
        overdue_prev = (ps >= 1) & (ps <= 4)
        prev_overdue = np.where(overdue_prev, pb, 0.0)
        recovered = np.where(overdue_prev & (ns == 0), pb, 0.0)

        new_cnt4 = np.where(
            (ns == 4) & (ps == 3), 1, np.where((ns == 4) & (ps == 4), cnt4[old] + 1, 0)
        )
        ever3[old] = np.maximum(ever3[old], (ns >= 3).astype(np.int8))

        stage[old] = ns
        bal[old] = nb
        cnt4[old] = new_cnt4
        s1[old[mob == 1]] = ns[mob == 1]
        s2[old[mob == 2]] = ns[mob == 2]

        push(old, t, mob, ns, nb, ps, pb, prev_overdue, recovered, written, ever3[old].copy(), True)

    snap = {k: np.concatenate(v) for k, v in out.items()}
    return snap, s1, s2


# ------------------------------------------------------------------
# 主线 B
# ------------------------------------------------------------------
GRADES = ["A", "B", "C", "D"]
GRADE_P = [0.10, 0.30, 0.40, 0.20]
SCALE = np.array([600_000, 300_000, 150_000, 80_000], dtype=float)  # 月发货量级
LATE_P = np.array([0.05, 0.12, 0.22, 0.35])
DEFAULT_P = np.array([0.001, 0.004, 0.010, 0.025])
LATE_MEAN = np.array([12, 20, 28, 40], dtype=float)
TERM_DAYS = np.array([30, 60, 90])
TERM_BY_GRADE = np.array(
    [[0.15, 0.35, 0.50], [0.30, 0.40, 0.30], [0.45, 0.35, 0.20], [0.60, 0.30, 0.10]]
)

PART_CATEGORIES = [
    ("FILTER", "滤清器"),
    ("BRAKE", "制动系统"),
    ("ENGINE", "发动机部件"),
    ("SUSP", "底盘悬挂"),
    ("ELEC", "电气电子"),
    ("TIRE", "轮胎"),
    ("BODY", "车身件"),
    ("AC", "空调系统"),
    ("FLUID", "润滑油液"),
    ("MAINT", "保养耗材"),
]
PART_P = [0.12, 0.10, 0.10, 0.08, 0.10, 0.14, 0.08, 0.06, 0.12, 0.10]

NAME_A = ["鑫", "恒", "宏", "顺", "通", "达", "诚", "瑞", "泰", "永", "源", "盛"]
NAME_B = ["远", "达", "信", "利", "隆", "兴", "华", "博"]
NAME_C = ["汽配", "汽车配件", "汽配城", "汽车用品"]


def gen_line_b(rng):
    log("主线 B：经销商与应收")
    g = rng.choice(4, size=N_DEALER, p=GRADE_P)
    region, prov, city = gen_geo(rng, N_DEALER)
    names = [
        f"{city[i]}{rng.choice(NAME_A)}{rng.choice(NAME_B)}{rng.choice(NAME_C)}{i % 97:02d}"
        for i in range(N_DEALER)
    ]
    dealer = {
        "dealer_id": np.array([f"D{i:04d}" for i in range(N_DEALER)]),
        "dealer_name": np.array(names),
        "dealer_grade": np.array(GRADES)[g],
        "org_region": region,
        "province": prov,
    }
    join = np.where(rng.random(N_DEALER) < 0.85, 0, rng.integers(1, 19, size=N_DEALER))
    dealer_factor = rng.lognormal(0, 0.4, size=N_DEALER)
    limit_k = rng.uniform(3.0, 5.0, size=N_DEALER)

    # 经销商 × 月 网格
    counts = N_MONTHS - join
    d_idx = np.repeat(np.arange(N_DEALER), counts)
    starts = np.cumsum(counts) - counts
    m_idx = join[d_idx] + (np.arange(len(d_idx)) - np.repeat(starts, counts))

    growth = 0.8 + 0.4 * np.arange(N_MONTHS) / (N_MONTHS - 1)
    seas = np.where(MOY >= 10, 1.10, 1.0) * np.where(MOY == 2, 0.85, 1.0)
    vol = (
        SCALE[g[d_idx]]
        * dealer_factor[d_idx]
        * rng.lognormal(0, 0.35, size=len(d_idx))
        * growth[m_idx]
        * seas[m_idx]
    )

    # 发货批次
    k = rng.integers(1, 5, size=len(d_idx))
    dm_of = np.repeat(np.arange(len(d_idx)), k)
    n_ship = len(dm_of)
    u = rng.random(n_ship) + 0.1
    share = u / np.bincount(dm_of, u)[dm_of]
    amount = np.maximum(500.0, np.round(vol[dm_of] * share, -2))
    ar_d = d_idx[dm_of]
    ar_m = m_idx[dm_of]
    gs = g[ar_d]

    ship_date = MONTH_START[ar_m] + np.floor(rng.random(n_ship) * DAYS_IN_MONTH[ar_m]).astype(
        int
    ).astype("timedelta64[D]")
    cum = np.cumsum(TERM_BY_GRADE[gs], axis=1)
    term_i = (rng.random(n_ship)[:, None] > cum).sum(axis=1)
    term_i = np.minimum(term_i, 2)
    due = ship_date + TERM_DAYS[term_i].astype("timedelta64[D]")

    # 回款：按时（到期日前 10 天至后 3 天）、逾期（指数分布延迟）、违约（窗口内不回款）
    r = rng.random(n_ship)
    is_def = r < DEFAULT_P[gs]
    is_late = (~is_def) & (r < DEFAULT_P[gs] + LATE_P[gs])
    delay = np.where(
        is_late, 4 + rng.exponential(LATE_MEAN[gs]), rng.integers(-10, 4, size=n_ship)
    ).astype(int)
    settle = due + delay.astype("timedelta64[D]")
    # 提前回款不能跨到到期月之前，否则到期月没有这条应收的行，due_amount 会丢
    settle = np.maximum(settle, due.astype("datetime64[M]").astype("datetime64[D]"))
    settle = np.maximum(settle, ship_date + np.timedelta64(1, "D"))
    settle[is_def] = np.datetime64("2100-01-01")
    settled_in = settle <= WINDOW_END

    # 按发货日排序后编号
    order = np.argsort(ship_date, kind="stable")
    ar_id = np.empty(n_ship, dtype=object)
    ar_id[order] = [f"AR{i:07d}" for i in range(n_ship)]

    due_m = month_idx(due)
    settle_m = np.where(
        settled_in, month_idx(np.where(settled_in, settle, WINDOW_END)), N_MONTHS - 1
    )
    n_rows = settle_m - ar_m + 1
    ar_of = np.repeat(np.arange(n_ship), n_rows)
    offs = np.arange(len(ar_of)) - np.repeat(np.cumsum(n_rows) - n_rows, n_rows)
    m_row = ar_m[ar_of] + offs
    eom = MONTH_START[m_row + 1] - np.timedelta64(1, "D")

    bal = np.where(settle[ar_of] > eom, amount[ar_of], 0.0)
    od = np.where(bal > 0, np.maximum(0, (eom - due[ar_of]).astype(int)), 0)
    bucket = np.select(
        [od == 0, od <= 30, od <= 60, od <= 90], ["not_overdue", "1-30", "31-60", "61-90"], "90+"
    )
    cat_i = rng.choice(len(PART_CATEGORIES), size=n_ship, p=PART_P)

    ar = {
        "ar_id": ar_id[ar_of],
        "stat_month": MONTH_START[m_row],
        "dealer_id": dealer["dealer_id"][ar_d[ar_of]],
        "ship_month": MONTH_START[ar_m[ar_of]],
        "ar_balance": bal,
        "overdue_days": od,
        "aging_bucket": bucket,
        "due_amount_in_month": np.where(due_m[ar_of] == m_row, amount[ar_of], 0.0),
        "settled_amount_in_month": np.where(
            settled_in[ar_of] & (settle_m[ar_of] == m_row), amount[ar_of], 0.0
        ),
        "shipped_amount_in_month": np.where(offs == 0, amount[ar_of], 0.0),
        "part_category": np.array([c for c, _ in PART_CATEGORIES])[cat_i][ar_of],
        "term_type": np.array(["30", "60", "90"])[term_i][ar_of],
    }
    log(f"主线 B：发货批次 {n_ship}，应收月快照 {len(ar_of)}")

    # 经销商月快照：已用额度 = 当月末应收余额；额度不低于已用额度的 1/0.98，并按 10000 取整
    expo = np.bincount(
        ar_d[ar_of] * N_MONTHS + m_row, weights=bal, minlength=N_DEALER * N_MONTHS
    ).reshape(N_DEALER, N_MONTHS)
    planned = SCALE[g[d_idx]] * limit_k[d_idx] * (1 + 0.08 * ((m_idx - join[d_idx]) // 6))
    planned = np.ceil(planned / 1e4) * 1e4
    e = expo[d_idx, m_idx]
    limit = np.maximum(planned, np.ceil(e / 0.98 / 1e4) * 1e4)
    dsnap = {
        "dealer_id": dealer["dealer_id"][d_idx],
        "stat_month": MONTH_START[m_idx],
        "credit_limit": limit,
        "used_limit": np.round(e, 2),
    }
    return dealer, dsnap, ar


# ------------------------------------------------------------------
# 写库
# ------------------------------------------------------------------
def to_py(arr):
    """numpy 数组转 COPY 可写的 python 列表；NaN 与 None 都写成 NULL"""
    if arr.dtype.kind == "M":
        return arr.astype("datetime64[D]").tolist()
    if arr.dtype.kind == "f":
        out = np.round(arr, 2).astype(object)
        out[np.isnan(arr)] = None
        return out.tolist()
    return arr.tolist()


def copy_table(conn, table, cols, data, n=None, chunk=200_000):
    n = len(data[cols[0]]) if n is None else n
    with conn.cursor() as cur, cur.copy(f"COPY {table} ({','.join(cols)}) FROM STDIN") as cp:
        for s in range(0, n, chunk):
            parts = [to_py(data[c][s : s + chunk]) for c in cols]
            for row in zip(*parts, strict=True):
                cp.write_row(row)
    log(f"写入 {table}: {n} 行")


def main():
    t0 = time.time()
    rng = np.random.default_rng(SEED)
    cust, app, loan, snap = gen_line_a(rng)
    dealer, dsnap, ar = gen_line_b(rng)

    # 快照里的可空列：首个 MOB 行为空
    hp = snap["has_prev"]
    for src, dst, dt in [
        ("prev_stage", "prev_stage_level", np.int16),
        ("prev_bal", "prev_balance", float),
        ("prev_overdue", "prev_overdue_balance", float),
    ]:
        a = snap[src].astype(dt).astype(object)
        a[~hp] = None
        snap[dst] = a
    snap["stat_month"] = MONTH_START[snap["t"]]
    snap["mob"] = snap["mob"]
    snap["ever_m3_flag"] = snap["ever3"].astype(np.int16)
    snap["outstanding_balance"] = snap["bal"]
    snap["overdue_stage_level"] = snap["stage"].astype(np.int16)
    snap["recovered_amount"] = snap["recovered"]
    snap["written_off_amount"] = snap["written_off"]

    loan_out = {
        "loan_id": loan["loan_id"],
        "application_id": loan["application_id"],
        "customer_id": loan["customer_id"],
        "disburse_date": loan["disburse_date"],
        "disburse_amount": loan["amount"],
        "term_months": loan["term"].astype(np.int16),
        "fpd30_flag": loan["fpd30_flag"],
        "fpd30_observable": loan["fpd30_observable"],
        **{
            k: loan[k]
            for k in [
                "channel_sp",
                "product_type",
                "brand_series",
                "score_band",
                "down_payment_band",
                "org_region",
            ]
        },
    }
    parts_out = {
        "part_category": np.array([c for c, _ in PART_CATEGORIES]),
        "category_name": np.array([n for _, n in PART_CATEGORIES]),
    }

    log(f"生成完成，耗时 {time.time() - t0:.1f}s，开始写库")
    with psycopg.connect(DSN) as conn:
        conn.execute(
            "TRUNCATE af_fct_loan_snapshot, af_fct_disbursement, af_fct_application,"
            " af_dim_customer, pc_fct_ar_snapshot, pc_fct_dealer_snapshot,"
            " pc_dim_part_category, pc_dim_dealer"
        )
        copy_table(
            conn,
            "af_dim_customer",
            ["customer_id", "city", "province", "customer_type", "age_band"],
            cust,
        )
        copy_table(
            conn,
            "af_fct_application",
            [
                "application_id",
                "customer_id",
                "apply_date",
                "decision",
                "reject_reason",
                "approved_amount",
                "channel_sp",
                "product_type",
                "score_band",
                "org_region",
            ],
            app,
        )
        copy_table(
            conn,
            "af_fct_disbursement",
            [
                "loan_id",
                "application_id",
                "customer_id",
                "disburse_date",
                "disburse_amount",
                "term_months",
                "fpd30_flag",
                "fpd30_observable",
                "channel_sp",
                "product_type",
                "brand_series",
                "score_band",
                "down_payment_band",
                "org_region",
            ],
            loan_out,
        )
        copy_table(
            conn,
            "af_fct_loan_snapshot",
            [
                "loan_id",
                "stat_month",
                "customer_id",
                "cohort_month",
                "mob",
                "cohort_origination_amount",
                "ever_m3_flag",
                "outstanding_balance",
                "overdue_stage_level",
                "prev_stage_level",
                "prev_balance",
                "prev_overdue_balance",
                "recovered_amount",
                "written_off_amount",
                "channel_sp",
                "product_type",
                "brand_series",
                "score_band",
                "down_payment_band",
                "org_region",
            ],
            snap,
        )
        copy_table(
            conn,
            "pc_dim_dealer",
            ["dealer_id", "dealer_name", "dealer_grade", "org_region", "province"],
            dealer,
        )
        copy_table(conn, "pc_dim_part_category", ["part_category", "category_name"], parts_out)
        copy_table(
            conn,
            "pc_fct_dealer_snapshot",
            ["dealer_id", "stat_month", "credit_limit", "used_limit"],
            dsnap,
        )
        copy_table(
            conn,
            "pc_fct_ar_snapshot",
            [
                "ar_id",
                "stat_month",
                "dealer_id",
                "ship_month",
                "ar_balance",
                "overdue_days",
                "aging_bucket",
                "due_amount_in_month",
                "settled_amount_in_month",
                "shipped_amount_in_month",
                "part_category",
                "term_type",
            ],
            ar,
        )
        conn.commit()
        conn.autocommit = True
        for t in [
            "af_dim_customer",
            "af_fct_application",
            "af_fct_disbursement",
            "af_fct_loan_snapshot",
            "pc_dim_dealer",
            "pc_dim_part_category",
            "pc_fct_dealer_snapshot",
            "pc_fct_ar_snapshot",
        ]:
            conn.execute(f"ANALYZE {t}")
    log(f"全部完成，总耗时 {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
