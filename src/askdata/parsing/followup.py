"""多轮追问（T17）：模型输出对上一轮意图的补丁，代码应用后走完整校验。

依据 spec/03-contracts.md 第 2.3 节与 spec/modules/M3-意图决策.md。追问也只有一次模型调用：
同一次调用里模型在 patch、new_question、clarify、refuse 四种里选一种。
- patch：只写需要改的部分，没提到的沿用上一轮（口径、时间、过滤都不丢）。
- new_question：问的是独立的新问题，或要换业务线；丢弃补丁，按全新问题走完整链路。
- 补丁里出现对 line 的修改同样视为全新问题（模型没有选 new_question 时的保护）。

Schema 的名字枚举是「上一轮已用的成员」加「本轮候选」，业务线固定在上一轮的业务线（补丁的
line 字段允许两条线，只是为了让模型能表达换线，代码一律丢弃这样的补丁）。
"""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from askdata.contract.index import ContractIndex
from askdata.contract.models import BusinessLine
from askdata.intent.models import FollowUp, PreviousTurn
from askdata.intent.timeres import DEFAULT_CALENDAR, CompanyCalendar
from askdata.mapping.candidates import CandidateSet
from askdata.parsing.llm import LlmCall, LlmClient, LlmOutputError
from askdata.parsing.prompt import (
    REFUSE_HELP,
    RetryNote,
    clarified_section,
    context_sections,
    with_retry,
)
from askdata.parsing.schema import (
    MODEL_REFUSE_REASONS,
    SchemaError,
    SchemaScope,
    enum_of,
    members_array,
    strictify,
)

FOLLOW_UP_PROMPT_VERSION = "followup-v2"

_SYSTEM = """你是风控数据查询的追问解析器。用户正在基于上一轮已解析的查询继续提问，你把这句追问翻译成一个严格 JSON，只做翻译，不回答问题。

硬性规则：
1. 只输出符合给定 JSON Schema 的 JSON。名字字段只能取 Schema 枚举里的值，不能自己造。
2. kind 四选一：
   - patch：追问是在上一轮查询的基础上改一处或几处。ops 只写需要修改的部分，没提到的一律沿用上一轮，不要重写。
   - new_question：追问其实是一个独立的新问题，或者要换到另一条业务线。此时 ops 为空，系统会按全新问题处理。
   - clarify：缺少对结果有影响的口径，只问一个问题。
   - refuse：超出能力。
3. ops 的写法（op 为 replace、add、remove，path 指向意图字段，载荷放在对应字段，其余字段填 null）：
   - 换指标：path=metrics，op=replace，member=新指标；再加一个指标用 add。
   - 加维度（「按某某拆一下」）：path=dimensions，op=add，member=维度；换分组维度用 replace；去掉用 remove。
   - 换取值（「那华南呢」）：path=filters，op=replace，filter={member=维度, op=equals, values=[规范值]}；
     新增条件用 add；去掉某个维度上的条件用 remove，member=维度。
     只看某个取值是改 filters，不要同时往 dimensions 里加这个维度，除非用户明确要按它拆分。
   - 换时间（「上个月呢」「去年同期」）：path=time，op=replace，time=新的时间；相对时间用 token，不要自己推算日期。
   - 同比、环比、「去年同期」「上期」：这是对比，不是换时间。path=compare，op=replace，compare=yoy、mom 或 pop，
     时间沿用上一轮不动；去掉对比用 remove。
   - 每个 op 只带与 path 对应的那一个载荷字段，其余全部填 null。
   - 排序与条数：「前 N 名、最高、最低」要用两个 op：path=order（member 与 direction，最高用 desc，最低用 asc）加 path=limit。
   - 要换业务线时不要用 path=line，直接 kind=new_question。
4. 取值过滤用「问题中识别出的取值」给出的规范值，不用用户原话。「除了、不含、排除」用 notEquals。
5. 只有在歧义标记里列出的词确实无法由追问和上一轮上下文确定时才 clarify。options 取候选的标题，
   option_members 取对应的名字，两者一一对应。
6. refuse_reason 的含义：
""" + "\n".join(f"   - {k}：{REFUSE_HELP[k]}" for k in MODEL_REFUSE_REASONS)


@dataclass(frozen=True)
class FollowUpOutcome:
    follow_up: FollowUp
    call: LlmCall
    scope: SchemaScope


def build_follow_up_scope(
    cs: CandidateSet, previous: PreviousTurn, index: ContractIndex
) -> SchemaScope:
    """名字枚举 = 上一轮用过的成员 + 本轮候选。业务线固定在上一轮的业务线。"""
    line: BusinessLine = previous.line
    intent = previous.intent
    prev_dims = [*intent.dimensions, *(f.member for f in intent.filters)]
    metrics = tuple(
        dict.fromkeys([*intent.metrics, *(c.name for c in cs.metrics if c.line == line)])
    )
    dimensions = tuple(
        dict.fromkeys([*prev_dims, *(c.name for c in cs.dimensions if c.line == line)])
    )
    if not metrics:
        raise SchemaError("追问的候选与上一轮都没有指标")
    titles = {n: index.measures[n].title for n in metrics}
    titles |= {n: index.dimensions[(line, n)].title for n in dimensions}
    return SchemaScope(
        lines=(line,),
        metrics=metrics,
        dimensions=dimensions,
        titles=titles,
        members_before_cap=cs.members_before_cap,
        truncated=cs.truncated,
    )


def build_follow_up_schema(
    scope: SchemaScope, all_lines: tuple[BusinessLine, ...]
) -> dict[str, Any]:
    schema = FollowUp.model_json_schema()
    defs = schema["$defs"]
    members = tuple(dict.fromkeys((*scope.metrics, *scope.dimensions)))

    op = defs["PatchOp"]["properties"]
    op["member"] = {"anyOf": [enum_of(members), {"type": "null"}]}
    op["line"] = {"anyOf": [enum_of(all_lines), {"type": "null"}]}
    if scope.dimensions:
        defs["Filter"]["properties"]["member"] = enum_of(scope.dimensions)
    else:
        op["filter"] = {"type": "null"}
    defs["Order"]["properties"]["member"] = enum_of(members)

    clarification = defs["Clarification"]["properties"]
    members_array(clarification["option_members"], members)
    titles = tuple(dict.fromkeys(scope.titles[m] for m in members))
    clarification["options"]["items"] = enum_of(titles)

    schema["properties"]["refuse_reason"] = {
        "anyOf": [enum_of(MODEL_REFUSE_REASONS), {"type": "null"}]
    }
    defs["TimeSpec"]["properties"]["range"] = {
        "anyOf": [{"$ref": "#/$defs/RelativeRange"}, {"$ref": "#/$defs/AbsoluteRange"}]
    }
    strictify(schema)
    return schema


def build_follow_up_messages(
    question: str,
    cs: CandidateSet,
    scope: SchemaScope,
    previous: PreviousTurn,
    index: ContractIndex,
    as_of: datetime,
    cal: CompanyCalendar,
    retry: RetryNote | None,
    clarified: tuple[str, ...],
) -> list[dict[str, str]]:
    last = json.dumps(
        previous.intent.model_dump(mode="json", exclude_none=True), ensure_ascii=False
    )
    sections = [
        *context_sections(cs, scope, index, as_of, cal),
        f"上一轮已解析的意图（本轮追问以它为基线）：\n{last}",
        *clarified_section(clarified),
        f"用户追问：{question}",
    ]
    messages = [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": "\n\n".join(sections)},
    ]
    return with_retry(messages, retry)


def parse_follow_up(raw: str, scope: SchemaScope) -> FollowUp:
    try:
        out = FollowUp.model_validate_json(raw)
    except ValidationError as exc:
        raise LlmOutputError(f"输出不是合法的 FollowUp：{exc.error_count()} 处错误", raw) from exc
    clar = out.clarification
    if clar is not None:
        for option, member in zip(clar.options, clar.option_members, strict=True):
            if scope.titles.get(member) != option:
                raise LlmOutputError(f"澄清选项「{option}」与成员 {member} 的合同标题不一致", raw)
    return out


async def generate_follow_up(
    client: LlmClient,
    question: str,
    cs: CandidateSet,
    previous: PreviousTurn,
    index: ContractIndex,
    as_of: datetime,
    cal: CompanyCalendar = DEFAULT_CALENDAR,
    retry: RetryNote | None = None,
    clarified: tuple[str, ...] = (),
) -> FollowUpOutcome:
    scope = build_follow_up_scope(cs, previous, index)
    lines = tuple(ln.line for ln in index.contract.lines)
    schema = build_follow_up_schema(scope, lines)
    messages = build_follow_up_messages(
        question, cs, scope, previous, index, as_of, cal, retry, clarified
    )
    call = await client.complete(messages, schema, FOLLOW_UP_PROMPT_VERSION)
    try:
        follow_up = parse_follow_up(call.response_text, scope)
    except LlmOutputError as exc:
        exc.call = call
        raise
    return FollowUpOutcome(follow_up, call, scope)
