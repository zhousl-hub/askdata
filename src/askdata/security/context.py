"""进程内的安全上下文，依据 spec/modules/M5-安全与隐私.md。

它是单次请求内的普通对象，不持久化、不签发令牌、不跨进程传递。
`compile()` 是它的唯一执行点：成员不在可见集里编译失败，行级条件由编译器写入 WHERE。
可见集与行级条件由 `security.builder.build_context` 按合同策略与用户身份算出。
"""

from dataclasses import dataclass

from askdata.contract.models import BusinessLine


@dataclass(frozen=True)
class RowCondition:
    """行级条件：某业务线的某个维度只能取这些值。编译为 `维度列 IN (...)`。"""

    line: BusinessLine
    dimension: str
    values: tuple[str, ...]


@dataclass(frozen=True)
class SecurityContext:
    user_id: str
    # 权限组名，留痕与审计用
    group: str | None = None
    # None 表示不限制。可见集用「业务线 + 成员名」标识，度量名全局唯一但维度名不是
    visible_measures: frozenset[str] | None = None
    visible_dimensions: frozenset[tuple[BusinessLine, str]] | None = None
    row_conditions: tuple[RowCondition, ...] = ()
