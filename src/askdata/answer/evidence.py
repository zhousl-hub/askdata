"""依据组装，依据 spec/01-requirements.md R04 与 spec/03-contracts.md 第六章。

依据回答「这个数是怎么来的」：业务线、口径描述与负责人、合同版本、时间语义与范围、
生效过滤、展开 SQL、数据截至时间。口径取自本轮使用的合同版本，组装后整份写进留痕，
回放历史轮次时直接读留痕里的这一份，不重新读最新合同，所以合同升版后旧轮次看到的仍是
当时的口径。
"""

from dataclasses import dataclass
from datetime import date

from askdata.answer.compose import COMPARE_LABEL, describe_time
from askdata.compile.models import CompiledQuery
from askdata.contract.index import ContractIndex
from askdata.contract.models import Unit
from askdata.intent.models import QueryIntent
from askdata.security.context import SecurityContext

_SEMANTICS_TITLE = {
    "point_in_time": "时点（月末快照）",
    "period": "时期（区间累计）",
    "cohort": "队列（放款月份与账龄）",
}


@dataclass(frozen=True)
class MeasureBasis:
    name: str
    code: str
    title: str
    description: str
    owner: str
    unit: Unit
    time_semantics: str
    time_semantics_title: str


@dataclass(frozen=True)
class DimensionBasis:
    name: str
    title: str
    description: str


@dataclass(frozen=True)
class TimeBasis:
    start: date
    end: date
    text: str
    semantics: str
    semantics_title: str
    granularity: str | None
    # user_explicit 用户明说；contract_default 取合同默认口径
    source: str


@dataclass(frozen=True)
class CompareBasis:
    kind: str
    label: str
    start: date
    end: date


@dataclass(frozen=True)
class Evidence:
    line: str
    line_title: str
    contract_version: str
    contract_hash: str
    parser: str
    measures: tuple[MeasureBasis, ...]
    # 分组与过滤用到的维度
    dimensions: tuple[DimensionBasis, ...]
    time: TimeBasis
    compare: CompareBasis | None
    # 生效过滤：用户的过滤与权限强加的行级条件分开列出
    user_filters: tuple[str, ...]
    security_filters: tuple[str, ...]
    permission_group: str | None
    sql: str
    compare_sql: str | None
    data_as_of: date | None
    # 本轮最终使用的意图，运营台复核与候选示例用
    intent: QueryIntent


def build_evidence(
    index: ContractIndex,
    intent: QueryIntent,
    query: CompiledQuery,
    security: SecurityContext,
    parser: str,
    data_as_of: date | None,
) -> Evidence:
    contract = index.contract
    measures = tuple(
        MeasureBasis(
            name=m.name,
            code=m.code,
            title=m.title,
            description=m.description,
            owner=m.owner,
            unit=m.unit,
            time_semantics=m.time_semantics,
            time_semantics_title=_SEMANTICS_TITLE[m.time_semantics],
        )
        for m in (index.measures[n] for n in intent.metrics)
    )
    used = [
        *intent.dimensions,
        *(f.member for f in intent.filters),
    ]
    seen: dict[str, DimensionBasis] = {}
    for name in used:
        d = index.dimensions[(intent.line, name)]
        seen.setdefault(name, DimensionBasis(d.name, d.title, d.description))

    r = query.resolved
    group_title = (
        contract.policy.group(security.group).title if security.group is not None else None
    )
    compare = None
    if query.compare_query is not None and query.compare_kind is not None:
        pr = query.compare_query.resolved
        compare = CompareBasis(
            kind=query.compare_kind,
            label=COMPARE_LABEL[query.compare_kind],
            start=pr.start,
            end=pr.end,
        )
    return Evidence(
        line=intent.line,
        line_title=contract.line(intent.line).title,
        contract_version=contract.version,
        contract_hash=contract.content_hash,
        parser=parser,
        measures=measures,
        dimensions=tuple(seen.values()),
        time=TimeBasis(
            start=r.start,
            end=r.end,
            text=describe_time(r),
            semantics=r.semantics,
            semantics_title=_SEMANTICS_TITLE[r.semantics],
            granularity=r.granularity,
            source=r.source,
        ),
        compare=compare,
        user_filters=query.where.user,
        security_filters=query.where.security,
        permission_group=group_title,
        sql=query.sql,
        compare_sql=query.compare_query.sql if query.compare_query is not None else None,
        data_as_of=data_as_of,
        intent=intent,
    )
