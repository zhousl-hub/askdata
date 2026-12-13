"""判分：期望意图与系统结果比结果集，不比 SQL 文本，也不比意图的写法。

期望意图走与系统完全相同的后半段（时间解析、V01-V10 校验、编译、执行、抑制与指纹），
两边的结果集指纹相等就算答对。这样「按渠道取前 3」写成 limit 3 还是别的等价写法都不影响判分，
而口径变了（同一个指标算出不同的数）会让期望指纹变化，被金标准指纹拦下。
"""

from dataclasses import dataclass
from datetime import datetime

from askdata.answer.checks import QueryResult, build_result, fingerprint_rows
from askdata.api.engine import Engine
from askdata.compile.compiler import compile_query
from askdata.compile.execute import run
from askdata.compile.models import CompileError
from askdata.evaluation.cases import Expect
from askdata.graph.runner import TurnResult
from askdata.intent.models import QueryIntent
from askdata.intent.timeres import resolve
from askdata.intent.validate import Whitelist, validate
from askdata.security.builder import build_context

# 判分结果。通过的三种，其余都是失败
PASS_OUTCOMES = frozenset({"correct", "clarify_ok", "refuse_ok"})


class ExpectedInvalidError(Exception):
    """期望意图自己通不过校验或编译：是题库的错，不是系统的错。"""


@dataclass(frozen=True)
class Verdict:
    outcome: str
    detail: str = ""

    @property
    def passed(self) -> bool:
        return self.outcome in PASS_OUTCOMES


_BUCKET = "time_bucket"


def content_fingerprint(result: QueryResult, intent: QueryIntent) -> str:
    """结果集的内容指纹：去掉不携带信息的列后再取指纹。

    不携带信息的列有两种，数字都与不加这一列时完全一样：
    - time_bucket：只有单个取值，或与队列月份重复。模型常给「去年全年」多加一个年粒度。
    - 被单值等值过滤锁死的维度列：「A 级经销商的余额」既过滤等级 A 又按等级分组。
    - 被时间区间限定在单个月的队列月份列：「4 月放款的队列」时间区间已经锁定了队列月份，
      模型再多写一条队列月份的等值过滤，或者只写时间区间，数字是同一个。
    其余差异（多一个指标、多一个维度、过滤不同、对比期不同）都算答错。
    """
    rows = result.rows
    drop: set[str] = {
        f.member for f in intent.filters if f.op == "equals" and len(f.values) == 1
    } & set(intent.dimensions)
    if (
        intent.time is not None
        and "cohort_month" in intent.dimensions
        and rows
        and len({r.get("cohort_month") for r in rows}) == 1
    ):
        drop.add("cohort_month")
    if rows and _BUCKET in rows[0]:
        distinct = {r[_BUCKET] for r in rows}
        if len(distinct) == 1 or all(r[_BUCKET] == r.get("cohort_month") for r in rows):
            drop.add(_BUCKET)
    if drop:
        rows = [{k: v for k, v in r.items() if k not in drop} for r in rows]
    return fingerprint_rows(rows)


async def expected_fingerprint(
    engine: Engine, intent: QueryIntent, user_id: str, as_of: datetime
) -> str:
    index = engine.index
    deps = engine.deps
    security = build_context(user_id, deps.directory, index.contract)
    if any(m not in index.measures for m in intent.metrics):
        raise ExpectedInvalidError(f"指标不存在：{intent.metrics}")
    first = index.measures[intent.metrics[0]]
    resolved = resolve(intent.time, first.default_time, first.time_semantics, as_of)
    # 白名单放开到合同全部成员：期望意图是人写的，不经过召回
    whitelist = Whitelist(
        frozenset((m.line, m.name) for m in index.contract.measures),
        frozenset((d.line, d.name) for d in index.contract.dimensions),
    )
    outcome = validate(intent, index, whitelist, resolved, deps.dictionary)
    if not outcome.ok:
        raise ExpectedInvalidError("；".join(f"{v.rule} {v.message}" for v in outcome.blocking))
    compiled = compile_query(outcome.intent, index, security, resolved)
    if isinstance(compiled, CompileError):
        raise ExpectedInvalidError(f"编译失败：{compiled.message}")
    result = build_result(await run(deps.dw_pool, compiled))
    return content_fingerprint(result, outcome.intent)


def judge(
    expect: Expect, got: TurnResult, expected_fp: str | None, golden_fp: str | None
) -> Verdict:
    if expect.kind == "answer":
        if expected_fp is None:
            raise ValueError("answer 期望必须带期望指纹")
        if golden_fp is not None and golden_fp != expected_fp:
            return Verdict(
                "golden_drift",
                f"期望结果集指纹 {expected_fp} 与金标准 {golden_fp} 不一致：口径或数据变了",
            )
        return _judge_answer(got, expected_fp)
    if expect.kind == "clarify":
        return _judge_clarify(expect, got)
    return _judge_refuse(expect, got)


def _describe(got: TurnResult) -> str:
    if got.status == "clarified" and got.clarification is not None:
        return f"澄清 {got.clarification.target}：{got.clarification.question}"
    if got.status == "refused":
        return f"拒答 {got.refuse_reason}：{got.detail}"
    if got.status == "error":
        return f"error {got.error_code}：{got.detail}"
    return "已回答"


def _judge_answer(got: TurnResult, expected_fp: str) -> Verdict:
    if got.status == "answered" and got.result is not None:
        if got.intent is None:
            return Verdict("error", "回答没有最终意图")
        actual = content_fingerprint(got.result, got.intent)
        if actual == expected_fp:
            return Verdict("correct")
        return Verdict("wrong_number", f"系统结果集 {actual}，期望 {expected_fp}")
    outcome = {
        "clarified": "unexpected_clarify",
        "refused": "unexpected_refuse",
        "error": "error",
    }.get(got.status, "error")
    return Verdict(outcome, _describe(got))


def _judge_clarify(expect: Expect, got: TurnResult) -> Verdict:
    if got.status != "clarified" or got.clarification is None:
        return Verdict("missed_clarify", _describe(got))
    if got.clarification.target != expect.target:
        return Verdict(
            "wrong_clarify_target",
            f"期望澄清 {expect.target}，实际 {got.clarification.target}",
        )
    missing = [o for o in expect.options if o not in got.clarification.option_members]
    if missing:
        return Verdict("wrong_clarify_options", f"选项缺少 {missing}")
    return Verdict("clarify_ok")


def _judge_refuse(expect: Expect, got: TurnResult) -> Verdict:
    if got.status != "refused":
        return Verdict("missed_refuse", _describe(got))
    if got.refuse_reason != expect.reason:
        return Verdict(
            "wrong_refuse_reason", f"期望 {expect.reason}，实际 {got.refuse_reason}：{got.detail}"
        )
    return Verdict("refuse_ok")
