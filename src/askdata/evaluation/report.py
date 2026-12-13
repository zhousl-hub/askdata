"""评测报告：指标口径与文本输出。

指标定义（分母都是判分项，不是题目）：
- 应答准确率 = 期望回答的项里，结果集与期望一致的比例
- 错数率 = 期望回答的项里，系统回答了但结果集不一致的比例（最危险的一类）
- 误拒率 / 误澄清率 = 期望回答的项里，系统拒答 / 澄清的比例
- 澄清召回 = 期望澄清的项里，系统确实澄清了的比例；澄清命中 = 澄清目标与必含选项也对
- 澄清精确率 = 系统发出澄清的全部项里，期望也是澄清的比例
- 拒答正确率 = 期望拒答的项里，拒答且原因一致的比例
- 规则命中率 = 系统有结果（回答、澄清、拒答）的项里，由规则解析器直接处理、没有调用模型的比例
- P50 / P95 / 最大：判分项的端到端耗时。并发运行含排队，只用于相对比较；
  度量真实时延必须串行（--concurrency 1）
- 任务完成率 = 题目里全部判分项都通过的比例（分母是题，多轮题任何一问错就算没完成）
- 过程合格率 = 有过程可评的项里，模型调用不超上限、数仓查询无失败无重复、
  不该取数的没有取数的比例
- 数仓查询正确率 = 全部数仓查询里，属于「答对的项」的比例。拒答、澄清、答错的项里
  执行的查询都算错查询，失败的查询也算
- 每题 token：模型调用的 prompt / completion token 平均值，只统计用量已知的项，
  未知的项数另列，不当 0
- 映射召回 = 期望回答的首问里，期望的指标、维度、过滤维度全部出现在映射候选里的比例
- 规则准确率 = 规则解析器直接处理的项里的通过率；
  模型意图准确率 = 召回成功且走了模型解析的项里的通过率
- 分情境：按使用情境统计题数、任务完成率与项通过率（只含带 scenario 标注的题）
"""

import math
from dataclasses import dataclass

from askdata.evaluation.cases import LAYERS
from askdata.evaluation.runner import ItemResult


def _rate(num: int, den: int) -> float | None:
    return num / den if den else None


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.1f}%"


def _num(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}"


def _percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1)]


@dataclass(frozen=True)
class Metrics:
    items: int
    passed: int
    by_layer: dict[str, tuple[int, int]]  # 层 -> (项数, 通过数)
    answer_accuracy: float | None
    wrong_number_rate: float | None
    false_refuse_rate: float | None
    false_clarify_rate: float | None
    clarify_recall: float | None
    clarify_hit: float | None
    clarify_precision: float | None
    refuse_correct: float | None
    rule_hit: float | None
    p50_ms: float
    p95_ms: float
    avg_llm_calls: float
    outcomes: dict[str, int]
    max_ms: float
    cases: int
    task_completion: float | None
    process_rate: float | None
    dw_queries: int
    dw_correct: float | None
    avg_prompt_tokens: float | None
    avg_completion_tokens: float | None
    tokens_unknown_items: int
    recall: float | None
    rule_accuracy: float | None
    llm_accuracy_given_recall: float | None
    # 情境 -> (题数, 完成题数, 项数, 通过项数)
    by_scenario: dict[str, tuple[int, int, int, int]]


def compute(items: list[ItemResult]) -> Metrics:
    answers = [i for i in items if i.expect_kind == "answer"]
    clarifies = [i for i in items if i.expect_kind == "clarify"]
    refuses = [i for i in items if i.expect_kind == "refuse"]
    system_clarified = [i for i in items if i.status == "clarified"]
    with_result = [i for i in items if i.status in ("answered", "clarified", "refused")]

    by_layer: dict[str, tuple[int, int]] = {}
    for layer in LAYERS:
        group = [i for i in items if i.layer == layer]
        by_layer[layer] = (len(group), sum(i.passed for i in group))

    outcomes: dict[str, int] = {}
    for i in items:
        outcomes[i.outcome] = outcomes.get(i.outcome, 0) + 1
    timed = [i.latency_ms for i in items if i.latency_ms > 0]

    by_case: dict[str, list[ItemResult]] = {}
    for i in items:
        by_case.setdefault(i.case_id, []).append(i)
    case_done = {cid: all(x.passed for x in group) for cid, group in by_case.items()}

    judged = [i for i in items if i.process_ok is not None]
    dw_total = sum(i.dw_queries for i in items)
    dw_right = sum(i.dw_queries for i in items if i.outcome == "correct")
    # 用量未知（None）的项不进均值，另计个数
    known = [i for i in items if i.prompt_tokens is not None and i.completion_tokens is not None]
    recalled = [i for i in items if i.recall_ok is not None]
    rule_items = [i for i in with_result if i.parser == "rule"]
    llm_items = [i for i in recalled if i.recall_ok and i.parser == "llm"]

    by_scenario: dict[str, tuple[int, int, int, int]] = {}
    for sc in sorted({i.scenario for i in items if i.scenario}):
        group = [i for i in items if i.scenario == sc]
        ids = {i.case_id for i in group}
        by_scenario[sc] = (
            len(ids),
            sum(case_done[c] for c in ids),
            len(group),
            sum(i.passed for i in group),
        )

    return Metrics(
        items=len(items),
        passed=sum(i.passed for i in items),
        by_layer=by_layer,
        answer_accuracy=_rate(sum(i.outcome == "correct" for i in answers), len(answers)),
        wrong_number_rate=_rate(sum(i.outcome == "wrong_number" for i in answers), len(answers)),
        false_refuse_rate=_rate(sum(i.status == "refused" for i in answers), len(answers)),
        false_clarify_rate=_rate(sum(i.status == "clarified" for i in answers), len(answers)),
        clarify_recall=_rate(sum(i.status == "clarified" for i in clarifies), len(clarifies)),
        clarify_hit=_rate(sum(i.outcome == "clarify_ok" for i in clarifies), len(clarifies)),
        clarify_precision=_rate(
            sum(i.expect_kind == "clarify" for i in system_clarified), len(system_clarified)
        ),
        refuse_correct=_rate(sum(i.outcome == "refuse_ok" for i in refuses), len(refuses)),
        rule_hit=_rate(sum(i.parser == "rule" for i in with_result), len(with_result)),
        p50_ms=_percentile(timed, 0.5) if timed else 0.0,
        p95_ms=_percentile(timed, 0.95) if timed else 0.0,
        avg_llm_calls=sum(i.llm_calls for i in items) / len(items) if items else 0.0,
        outcomes=outcomes,
        max_ms=max(timed) if timed else 0.0,
        cases=len(by_case),
        task_completion=_rate(sum(case_done.values()), len(case_done)),
        process_rate=_rate(sum(bool(i.process_ok) for i in judged), len(judged)),
        dw_queries=dw_total,
        dw_correct=_rate(dw_right, dw_total),
        avg_prompt_tokens=(
            sum(i.prompt_tokens or 0 for i in known) / len(known) if known else None
        ),
        avg_completion_tokens=(
            sum(i.completion_tokens or 0 for i in known) / len(known) if known else None
        ),
        tokens_unknown_items=len(items) - len(known),
        recall=_rate(sum(bool(i.recall_ok) for i in recalled), len(recalled)),
        rule_accuracy=_rate(sum(i.passed for i in rule_items), len(rule_items)),
        llm_accuracy_given_recall=_rate(sum(i.passed for i in llm_items), len(llm_items)),
        by_scenario=by_scenario,
    )


def render(items: list[ItemResult], contract_version: str) -> str:
    m = compute(items)
    lines = [
        f"合同版本 {contract_version}，判分项 {m.items}，"
        f"通过 {m.passed}（{_pct(_rate(m.passed, m.items))}）",
        "",
        "分层：",
    ]
    for layer, (n, ok) in m.by_layer.items():
        lines.append(f"  {layer:<20} {ok:>3}/{n:<3} {_pct(_rate(ok, n))}")
    lines += [
        "",
        "指标：",
        f"  应答准确率   {_pct(m.answer_accuracy)}",
        f"  错数率       {_pct(m.wrong_number_rate)}",
        f"  误拒率       {_pct(m.false_refuse_rate)}",
        f"  误澄清率     {_pct(m.false_clarify_rate)}",
        f"  澄清召回     {_pct(m.clarify_recall)}（目标与选项也命中 {_pct(m.clarify_hit)}）",
        f"  澄清精确率   {_pct(m.clarify_precision)}",
        f"  拒答正确率   {_pct(m.refuse_correct)}",
        f"  规则命中率   {_pct(m.rule_hit)}",
        f"  耗时         P50 {m.p50_ms:.0f} ms，P95 {m.p95_ms:.0f} ms，最大 {m.max_ms:.0f} ms",
        f"  平均模型调用 {m.avg_llm_calls:.2f} 次/项",
        f"  每项 token   prompt {_num(m.avg_prompt_tokens)}，"
        f"completion {_num(m.avg_completion_tokens)}（用量未知 {m.tokens_unknown_items} 项）",
        "",
        "过程与单步：",
        f"  任务完成率   {_pct(m.task_completion)}（{m.cases} 题）",
        f"  过程合格率   {_pct(m.process_rate)}",
        f"  数仓查询正确率 {_pct(m.dw_correct)}（共 {m.dw_queries} 条）",
        f"  映射召回     {_pct(m.recall)}",
        f"  规则准确率   {_pct(m.rule_accuracy)}",
        f"  模型意图准确率（召回成功时）{_pct(m.llm_accuracy_given_recall)}",
        "",
        "判分结果分布：",
    ]
    lines += [f"  {k:<22} {v}" for k, v in sorted(m.outcomes.items(), key=lambda kv: -kv[1])]
    if m.by_scenario:
        lines += ["", "分情境（题数 / 完成题数 / 项通过率）："]
        for sc, (cn, cd, n, ok) in m.by_scenario.items():
            lines.append(
                f"  {sc:<18} {cn:>3} 题，完成 {cd:>3}，项通过 {ok}/{n} {_pct(_rate(ok, n))}"
            )
    unprocessed = [i for i in items if i.process_ok is False]
    if unprocessed:
        lines += ["", f"过程不合格 {len(unprocessed)} 项："]
        lines += [f"  [{i.id}] {i.process_detail}" for i in sorted(unprocessed, key=lambda x: x.id)]
    failed = [i for i in items if not i.passed]
    if failed:
        lines += ["", f"未通过 {len(failed)} 项："]
        for i in sorted(failed, key=lambda x: x.id):
            lines.append(f"  [{i.id}] {i.outcome} | {i.question}")
            if i.detail:
                lines.append(f"      {i.detail}")
    return "\n".join(lines)
