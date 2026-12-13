"""评测执行：把题库交给真实的问数引擎，逐项判分。

每题一个独立会话（conversation_id 以 `eval-` 开头，运营台的错题队列据此排除评测流量），
多轮题在同一会话里按顺序提问。同一时刻最多并发 `concurrency` 题，避免把模型与数仓打满。
"""

import asyncio
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from askdata.api.engine import Engine
from askdata.evaluation.cases import Case, Expect, Layer, item_ids
from askdata.evaluation.judge import ExpectedInvalidError, Verdict, expected_fingerprint, judge
from askdata.graph.runner import TurnResult

# 固定的「当前时间」：相对时间词（上个月、去年同期）在任何一天跑评测都解析成同一区间
AS_OF = datetime(2026, 12, 13, 14, 35, tzinfo=ZoneInfo("Asia/Shanghai"))


@dataclass(frozen=True)
class ItemResult:
    id: str
    case_id: str
    layer: Layer
    user: str
    question: str
    expect_kind: str
    outcome: str
    passed: bool
    detail: str
    # 系统实际的状态与解析来源；题库错误时为空
    status: str | None
    parser: str | None
    latency_ms: float
    llm_calls: int
    expected_fp: str | None


def _item(
    item_id: str,
    case: Case,
    question: str,
    expect: Expect,
    verdict: Verdict,
    got: TurnResult | None,
    latency_ms: float,
    expected_fp: str | None,
) -> ItemResult:
    return ItemResult(
        id=item_id,
        case_id=case.id,
        layer=case.layer,
        user=case.user,
        question=question,
        expect_kind=expect.kind,
        outcome=verdict.outcome,
        passed=verdict.passed,
        detail=verdict.detail,
        status=got.status if got is not None else None,
        parser=got.parser if got is not None else None,
        latency_ms=round(latency_ms, 1),
        llm_calls=sum(1 for s in got.steps if s.kind == "llm") if got is not None else 0,
        expected_fp=expected_fp,
    )


async def _expected(engine: Engine, expect: Expect, user: str) -> str | None:
    if expect.kind != "answer":
        return None
    if expect.intent is None:
        raise ValueError("answer 期望必须带意图")
    return await expected_fingerprint(engine, expect.intent, user, AS_OF)


async def run_case(
    engine: Engine, case: Case, golden: dict[str, str], run_tag: str
) -> list[ItemResult]:
    conversation_id = f"eval-{run_tag}-{case.id}"
    ids = iter(item_ids(case))
    out: list[ItemResult] = []
    for turn in case.turns:
        main_id = next(ids)
        after_id = next(ids) if turn.after is not None else None
        try:
            main_fp = await _expected(engine, turn.expect, case.user)
            after_fp = await _expected(engine, turn.after, case.user) if turn.after else None
        except ExpectedInvalidError as exc:
            bad = Verdict("authoring_error", str(exc))
            out.append(_item(main_id, case, turn.question, turn.expect, bad, None, 0.0, None))
            if after_id is not None and turn.after is not None:
                out.append(_item(after_id, case, turn.question, turn.after, bad, None, 0.0, None))
            continue

        started = time.perf_counter()
        got = await engine.runner.ask(
            turn.question, conversation_id=conversation_id, user_id=case.user, as_of=AS_OF
        )
        elapsed = (time.perf_counter() - started) * 1000
        out.append(
            _item(
                main_id,
                case,
                turn.question,
                turn.expect,
                judge(turn.expect, got, main_fp, golden.get(main_id)),
                got,
                elapsed,
                main_fp,
            )
        )
        if turn.after is None or after_id is None or turn.choose is None:
            continue
        if got.status != "clarified":
            skipped = Verdict("skipped", "上一步没有产生澄清，无法继续选择")
            out.append(_item(after_id, case, turn.question, turn.after, skipped, None, 0.0, None))
            continue
        started = time.perf_counter()
        resumed = await engine.runner.resume(got.ticket, turn.choose)
        elapsed = (time.perf_counter() - started) * 1000
        out.append(
            _item(
                after_id,
                case,
                f"{turn.question}（选择 {turn.choose}）",
                turn.after,
                judge(turn.after, resumed, after_fp, golden.get(after_id)),
                resumed,
                elapsed,
                after_fp,
            )
        )
    return out


async def run_all(
    engine: Engine,
    cases: list[Case],
    golden: dict[str, str],
    concurrency: int = 4,
) -> list[ItemResult]:
    run_tag = uuid.uuid4().hex[:8]
    sem = asyncio.Semaphore(concurrency)

    async def guarded(case: Case) -> list[ItemResult]:
        async with sem:
            return await run_case(engine, case, golden, run_tag)

    nested = await asyncio.gather(*(guarded(c) for c in cases))
    return [item for items in nested for item in items]


async def compute_golden(
    engine: Engine, cases: list[Case]
) -> tuple[dict[str, str], dict[str, str]]:
    """用当前合同与数据算出每个 answer 判分项的期望结果集指纹，写入金标准用。

    返回 (指纹, 期望不可执行的项及原因)。题库错误一次全部报出，不在第一个处停下。
    """
    golden: dict[str, str] = {}
    invalid: dict[str, str] = {}
    for case in cases:
        ids = iter(item_ids(case))
        for turn in case.turns:
            main_id = next(ids)
            after_id = next(ids) if turn.after is not None else None
            for item_id, expect in ((main_id, turn.expect), (after_id, turn.after)):
                if item_id is None or expect is None:
                    continue
                try:
                    if (fp := await _expected(engine, expect, case.user)) is not None:
                        golden[item_id] = fp
                except ExpectedInvalidError as exc:
                    invalid[item_id] = str(exc)
    return golden, invalid


def to_dicts(items: list[ItemResult]) -> list[dict[str, object]]:
    return [asdict(i) for i in items]
