"""评测题的数据结构与加载。

题库是 YAML，每层一个文件（`semantic-contract/eval/cases/<layer>.yaml`）。期望意图用紧凑写法，
加载时转换成与系统同构的 `QueryIntent`，字段拼错、成员名写错在加载阶段就失败。

一题 = 一段对话：单轮题只有一个 turn，多轮题是一串 turn，系统按顺序在同一会话里回答。
每个 turn 的期望是三选一：answer（期望意图，判分时编译执行后比结果集）、
clarify（期望澄清目标，可选期望选项）、refuse（期望拒答原因）。
clarify 之后可带 choose 与 then：模拟用户选择某个选项，再对最终结果给出期望。

紧凑写法：
    time:  "last_month"、"last_n_months:6"、"2026-10-01..2026-10-31"
    granularity: month        （与 time 同级，合并成 TimeSpec）
    filters: [{member: channel_sp, values: [SP-快易车]}]   （op 缺省 equals）
    order: {member: disbursement_amount, direction: desc}
"""

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, model_validator

from askdata.intent.models import ClarifyTarget, QueryIntent, RefuseReason

Layer = Literal[
    "single_metric",
    "filter_group",
    "time_semantics",
    "vintage",
    "parts_audit",
    "cross_line_clarify",
    "refuse",
    "multi_turn",
    "permission",
]
LAYERS: tuple[Layer, ...] = (
    "single_metric",
    "filter_group",
    "time_semantics",
    "vintage",
    "parts_audit",
    "cross_line_clarify",
    "refuse",
    "multi_turn",
    "permission",
)
MIN_CASES_PER_LAYER = 15

# 使用情境（spec/08-evaluation.md 第四章）。留出集的每道题必须标注其一，开发集可不标
Scenario = Literal[
    "analyst_slice",
    "director_trend",
    "cohort",
    "channel_manager",
    "region_admin",
    "parts_audit",
    "ambiguity",
    "out_of_bounds",
    "followup",
]
SCENARIOS: tuple[Scenario, ...] = (
    "analyst_slice",
    "director_trend",
    "cohort",
    "channel_manager",
    "region_admin",
    "parts_audit",
    "ambiguity",
    "out_of_bounds",
    "followup",
)
# 留出集每个情境至少的题数：再少，情境通过率只是几道题的偶然
MIN_CASES_PER_SCENARIO = 4
DEFAULT_CASES_DIR = Path(__file__).resolve().parents[3] / "semantic-contract" / "eval" / "cases"

_RELATIVE_WITH_N = ("last_n_days", "last_n_months")


class CaseError(ValueError):
    """题库本身有错（格式、重复编号、成员名不存在）。"""


@dataclass(frozen=True)
class Expect:
    kind: Literal["answer", "clarify", "refuse"]
    intent: QueryIntent | None = None
    target: ClarifyTarget | None = None
    # 期望澄清选项里至少包含这些成员（为空表示不检查）
    options: tuple[str, ...] = ()
    reason: RefuseReason | None = None


@dataclass(frozen=True)
class Turn:
    question: str
    expect: Expect
    # 澄清后用户选择的选项成员；有它时 `after` 是选择之后最终结果的期望
    choose: str | None = None
    after: Expect | None = None


@dataclass(frozen=True)
class Case:
    id: str
    layer: Layer
    user: str
    turns: tuple[Turn, ...]
    # 使用情境（08-evaluation.md 第四章）。开发集的题没有标注，留出集的题必须标注
    scenario: Scenario | None = None


# ---------------------------------------------------------------------------
# 原始 YAML 结构
# ---------------------------------------------------------------------------


class _Raw(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _RawClarify(_Raw):
    target: ClarifyTarget
    options: list[str] = []


class _RawOutcome(_Raw):
    answer: dict[str, Any] | None = None
    clarify: _RawClarify | None = None
    refuse: RefuseReason | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        given = [n for n in ("answer", "clarify", "refuse") if getattr(self, n) is not None]
        if len(given) != 1:
            raise ValueError(f"answer、clarify、refuse 必须且只能给一个，现在给了 {given}")
        return self


class _RawThen(_Raw):
    answer: dict[str, Any] | None = None
    refuse: RefuseReason | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.answer is None) == (self.refuse is None):
            raise ValueError("then 里 answer 与 refuse 必须且只能给一个")
        return self


class _RawTurn(_RawOutcome):
    q: str
    choose: str | None = None
    then: _RawThen | None = None

    @model_validator(mode="after")
    def _choose_pairs_with_then(self) -> Self:
        if (self.choose is None) != (self.then is None):
            raise ValueError("choose 与 then 必须成对出现")
        if self.choose is not None and self.clarify is None:
            raise ValueError("choose 只能跟在 clarify 之后")
        return self


class _RawCase(_Raw):
    id: str
    user: str | None = None
    scenario: Scenario | None = None
    turns: list[_RawTurn]

    @model_validator(mode="before")
    @classmethod
    def _flatten_single_turn(cls, data: Any) -> Any:
        if isinstance(data, dict) and "turns" not in data:
            head = {k: data[k] for k in ("id", "user", "scenario") if k in data}
            rest = {k: v for k, v in data.items() if k not in head}
            return head | {"turns": [rest]}
        return data


class _RawFile(_Raw):
    layer: Layer
    title: str
    user: str = "u_analyst"
    cases: list[_RawCase]


# ---------------------------------------------------------------------------
# 紧凑意图 -> QueryIntent
# ---------------------------------------------------------------------------


def _time_spec(token: str, granularity: str | None) -> dict[str, Any]:
    if ".." in token:
        start, end = token.split("..", 1)
        rng: dict[str, Any] = {
            "kind": "absolute",
            "start": date.fromisoformat(start),
            "end": date.fromisoformat(end),
        }
    else:
        name, _, n = token.partition(":")
        rng = {"kind": "relative", "token": name}
        if name in _RELATIVE_WITH_N:
            rng["n"] = int(n)
    spec: dict[str, Any] = {"range": rng}
    if granularity is not None:
        spec["granularity"] = granularity
    return spec


def intent_from_shorthand(raw: dict[str, Any]) -> QueryIntent:
    data = dict(raw)
    granularity = data.pop("granularity", None)
    time_token = data.pop("time", None)
    if time_token is not None:
        data["time"] = _time_spec(time_token, granularity)
    elif granularity is not None:
        raise CaseError("给了 granularity 就必须同时给 time")
    data["filters"] = [{"op": "equals"} | f for f in data.get("filters", [])]
    return QueryIntent.model_validate(data)


def _expect(
    outcome: _RawOutcome | _RawThen,
) -> Expect:
    if outcome.answer is not None:
        return Expect("answer", intent=intent_from_shorthand(outcome.answer))
    if isinstance(outcome, _RawOutcome) and outcome.clarify is not None:
        return Expect(
            "clarify", target=outcome.clarify.target, options=tuple(outcome.clarify.options)
        )
    if outcome.refuse is None:
        raise CaseError("期望必须是 answer、clarify、refuse 之一")
    return Expect("refuse", reason=outcome.refuse)


def _turn(raw: _RawTurn) -> Turn:
    after = _expect(raw.then) if raw.then is not None else None
    return Turn(raw.q, _expect(raw), raw.choose, after)


def load_file(path: Path) -> list[Case]:
    try:
        raw = _RawFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except ValueError as exc:
        raise CaseError(f"{path.name}: {exc}") from exc
    cases: list[Case] = []
    for c in raw.cases:
        try:
            turns = tuple(_turn(t) for t in c.turns)
        except ValueError as exc:
            raise CaseError(f"{path.name} 题 {c.id}: {exc}") from exc
        cases.append(Case(c.id, raw.layer, c.user or raw.user, turns, c.scenario))
    return cases


def load_cases(directory: Path = DEFAULT_CASES_DIR) -> list[Case]:
    """加载全部题目。编号重复、同一层分在多个文件都视为题库错误。"""
    cases: list[Case] = []
    seen_layers: dict[str, str] = {}
    for path in sorted(directory.glob("*.yaml")):
        loaded = load_file(path)
        layers = {c.layer for c in loaded}
        for layer in layers:
            if layer in seen_layers:
                raise CaseError(f"层 {layer} 同时出现在 {seen_layers[layer]} 与 {path.name}")
            seen_layers[layer] = path.name
        cases += loaded
    ids = [c.id for c in cases]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        raise CaseError(f"题目编号重复：{dup}")
    return cases


def item_ids(case: Case) -> list[str]:
    """一题拆成的判分项编号。单轮题就是题号本身；多轮题与澄清后的期望带后缀。"""
    out: list[str] = []
    for i, turn in enumerate(case.turns, start=1):
        base = case.id if len(case.turns) == 1 else f"{case.id}#{i}"
        out.append(base)
        if turn.after is not None:
            out.append(f"{base}.after")
    return out
