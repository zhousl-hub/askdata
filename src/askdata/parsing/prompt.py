"""提示词组装。依据 spec/03-contracts.md 第五章的输入契约。

发送：角色与硬约束、当前日期与公司日历、候选成员卡片、歧义标记、用户问题。
不发送：查询结果行、客户与经销商的个体数据、权限策略细节。已验证示例库建好之前没有示例，
多轮的上一轮意图由 T17 接入。

提示词内容全部来自合同与候选集，没有写死任何指标名。
"""

from dataclasses import dataclass
from datetime import datetime

from askdata.contract.index import ContractIndex
from askdata.contract.models import Dimension, Measure
from askdata.intent.timeres import CompanyCalendar, local_date
from askdata.mapping.candidates import Ambiguity, CandidateSet, ValueCandidate
from askdata.parsing.schema import MODEL_REFUSE_REASONS, SchemaScope

# 提示词版本，任何措辞改动都要升版本，留痕里记录
PROMPT_VERSION = "v3"

_WEEKDAY = "一二三四五六日"
_SEMANTICS = {
    "point_in_time": "时点指标（余额类，取查询区间末的值，不能跨月相加）",
    "period": "区间指标（区间内累计）",
    "cohort": "队列指标（按放款月队列与账龄观察）",
}
REFUSE_HELP = {
    "metric_not_registered": "问的指标没有登记在候选里",
    "cross_line_merge": "要求把汽车金融与汽车备件两条业务线合并成一个数",
    "needs_attribution": "要求归因、找根因（为什么涨、为什么跌）",
    "needs_forecast": "要求预测未来",
    "model_performance_eval": "要求评估评分卡或策略的效果",
    "detail_export": "要求客户、借据、经销商级别的明细或名单（问「有多少家、多少笔」是计数，不是名单）",
    "out_of_scope": "与风控数据查询无关，或其他超出范围的请求",
}
_AMBIGUITY_HELP = {
    "cross_line": "该词同时指向两条业务线的成员",
    "line_conflict": "问题里的确定性证据分属两条业务线",
    "metric": "该词指向多个指标",
    "metric_gap": "没有精确命中的指标，前两名候选分数接近，只是提示：问题的措辞（数量词、占比字眼、单位）通常足以选出更贴切的一个",
    "value": "该取值同时属于多个维度",
    "multi_negation": "问题里有多处否定表达",
}

_SYSTEM = """你是风控数据查询的意图解析器。把用户的问题翻译成一个严格 JSON 的决定（Decision），只做翻译，不回答问题。

硬性规则：
1. 只输出符合给定 JSON Schema 的 JSON。名字字段只能取 Schema 枚举里的值，候选里没有的指标或维度不存在，不能自己造。
2. 数字、结果都来自数据库，你不产出任何数字，也不推测查询结果。
3. kind 三选一：answer（能确定查询）、clarify（缺少对结果有影响的口径，只问一个问题）、refuse（超出能力）。
   answer 时只填 intent，clarify 时只填 clarification，refuse 时只填 refuse_reason，其余字段填 null。
4. 用户没有说时间时 time 填 null，由系统按指标的默认时间补全。用户说了时间就必须填。
5. 相对时间一律用相对词（token），不要自己推算成绝对日期；只有用户明确给出具体日期、月份或年份时才用绝对日期。
   「上上周」用 week_before_last，「上上月」用 month_before_last，「近 N 天」用 last_n_days 并填 n（n 必填，不超过 366），
   「近 N 个月」用 last_n_months 并填 n，「近 N 年」换算成 last_n_months（n 等于 12N，最多 36）。
6. 取值过滤用候选里给出的规范值，不用用户原话。「除了、不含、排除」用 notEquals。
   dimensions 只放用户要求分组的维度（「按…」「各…」「每…」）；只用来限定范围的维度（「快易车渠道的」「A 级的」）
   只放 filters，不要同时放进 dimensions，除非用户同时要求按它分组。排除某个取值（「除快易车以外的渠道」）
   也是限定范围，只放 filters。
7. 同比、环比、环期只在用户明确要求时填 compare。用户要求了就一定要填，不要因为担心该指标不支持而省略或
   改成别的对比，是否支持由系统校验后答复用户。
8. 用户没有要求排序时 order 填 null，limit 填 100。要求「前 N 个、最高、最低」时填 order 与 limit。
9. 只有在歧义标记里列出的词确实无法由问题上下文确定时才 clarify。clarify 的选项必须覆盖该歧义的全部候选，
   options 取候选的标题，option_members 取对应的名字，两者一一对应。
   不要用 clarify 询问时间范围：用户没说时间时 time 填 null，由系统按指标的默认时间补全。
10. refuse_reason 的含义：
""" + "\n".join(f"   - {k}：{REFUSE_HELP[k]}" for k in MODEL_REFUSE_REASONS)


def _measure_card(m: Measure, index: ContractIndex) -> str:
    parts = [
        f"- {m.name}｜{m.title}｜{_SEMANTICS[m.time_semantics]}",
        f"  口径：{m.description}",
    ]
    dt = m.default_time
    default = dt.token if dt.n is None else f"{dt.token}（n={dt.n}）"
    parts.append(f"  默认时间：{default}；可对比：{'、'.join(m.compare) if m.compare else '无'}")
    if m.ambiguous_with:
        near = "、".join(f"{index.measures[n].title}({n})" for n in m.ambiguous_with)
        parts.append(f"  易混指标：{near}")
    return "\n".join(parts)


def _dimension_card(d: Dimension) -> str:
    return f"- {d.name}｜{d.title}\n  口径：{d.description}"


def _ambiguity_line(a: Ambiguity, index: ContractIndex) -> str:
    names = []
    for q in a.candidates:
        line, _, short = q.partition(".")
        member = index.measures.get(short) or index.dimensions.get((line, short))  # type: ignore[arg-type]
        names.append(f"{member.title if member else short}({short})")
    return f"- 「{a.term}」：{_AMBIGUITY_HELP[a.kind]}。候选：{'、'.join(names)}"


def _value_line(v: ValueCandidate) -> str:
    neg = "（前面有否定表达）" if v.negated else ""
    return f"- 「{v.surface}」是维度 {v.dimension} 的取值，规范值 {v.value}{neg}"


@dataclass(frozen=True)
class RetryNote:
    """重生成时附带的上一次输出与校验错误摘要。"""

    previous_output: str
    errors: str


def context_sections(
    cs: CandidateSet,
    scope: SchemaScope,
    index: ContractIndex,
    as_of: datetime,
    cal: CompanyCalendar,
) -> list[str]:
    """日期、业务线、候选成员卡片、取值与歧义标记。首问与追问共用。"""
    today = local_date(as_of, cal)
    sections = [
        f"当前日期：{today.isoformat()} 星期{_WEEKDAY[today.weekday()]}，时区 {cal.tz}。"
        "财年是自然年，季度是自然季，一周从周一开始。",
        "业务线：" + "、".join(f"{ln}（{index.contract.line(ln).title}）" for ln in scope.lines),
    ]
    if not scope.metrics:
        return [
            *sections,
            "候选指标：无。问题没有命中任何已登记的指标，不可能给出查询，kind 只能是 refuse，"
            "按问题的性质选 refuse_reason；问的是未登记的指标时用 metric_not_registered。",
        ]
    sections.append(
        "候选指标：\n" + "\n".join(_measure_card(index.measures[n], index) for n in scope.metrics)
    )
    if scope.dimensions:
        dims = [
            index.dimensions[(ln, n)]
            for ln in scope.lines
            for n in scope.dimensions
            if (ln, n) in index.dimensions
        ]
        sections.append("候选维度：\n" + "\n".join(_dimension_card(d) for d in dims))
    else:
        sections.append("候选维度：无。dimensions 与 filters 只能为空。")
    if cs.values:
        sections.append("问题中识别出的取值：\n" + "\n".join(_value_line(v) for v in cs.values))
    if cs.ambiguities:
        sections.append(
            "歧义标记：\n" + "\n".join(_ambiguity_line(a, index) for a in cs.ambiguities)
        )
    return sections


def clarified_section(clarified: tuple[str, ...]) -> list[str]:
    if not clarified:
        return []
    return [
        "用户已澄清（以此为准，候选里已剔除未选的成员，问题原文里提到它们的说法一律忽略）：\n"
        + "\n".join(f"- {c}" for c in clarified)
    ]


def with_retry(messages: list[dict[str, str]], retry: RetryNote | None) -> list[dict[str, str]]:
    if retry is None:
        return messages
    return [
        *messages,
        {"role": "assistant", "content": retry.previous_output},
        {
            "role": "user",
            "content": f"上一次输出没有通过校验：{retry.errors}\n请只修正这些问题，重新输出完整的 JSON。",
        },
    ]


def build_messages(
    question: str,
    cs: CandidateSet,
    scope: SchemaScope,
    index: ContractIndex,
    as_of: datetime,
    cal: CompanyCalendar,
    retry: RetryNote | None = None,
    clarified: tuple[str, ...] = (),
) -> list[dict[str, str]]:
    sections = [
        *context_sections(cs, scope, index, as_of, cal),
        *clarified_section(clarified),
        f"用户问题：{question}",
    ]
    messages = [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": "\n\n".join(sections)},
    ]
    return with_retry(messages, retry)
