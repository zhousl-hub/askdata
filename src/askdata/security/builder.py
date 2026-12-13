"""由合同的权限策略与用户身份构造 SecurityContext。

可见成员集与行级条件在这里一次算出，`compile_query` 与映射阶段消费同一个对象，
不存在第二份策略实现。构造失败（用户不存在、权限组不存在、缺少行级属性）一律抛
`SecurityError`，不退化成「不限制」。
"""

from askdata.contract.models import Contract
from askdata.security.context import RowCondition, SecurityContext
from askdata.security.identity import IdentityDirectory, IdentityError


class SecurityError(Exception):
    """无法为该用户构造安全上下文，请求必须被拒绝。"""


def build_context(
    user_id: str, directory: IdentityDirectory, contract: Contract
) -> SecurityContext:
    try:
        entry = directory.lookup(user_id)
    except IdentityError as exc:
        raise SecurityError(str(exc)) from exc
    try:
        group = contract.policy.group(entry.group)
    except KeyError:
        raise SecurityError(f"用户 {user_id} 的权限组 {entry.group} 不在合同策略里") from None

    measures = frozenset(
        m.name
        for m in contract.measures
        if m.line in group.lines and m.name not in group.deny_measures
    )
    dimensions = frozenset(
        (d.line, d.name)
        for d in contract.dimensions
        if d.line in group.lines and f"{d.line}.{d.name}" not in group.deny_dimensions
    )
    conditions: list[RowCondition] = []
    for scope in group.row_scope:
        values = entry.attributes.get(scope.attribute, ())
        if not values:
            # 行级属性为空不能当作「不限制」，也不能生成空的 IN 列表
            raise SecurityError(f"用户 {user_id} 缺少行级属性 {scope.attribute}")
        conditions.append(RowCondition(scope.line, scope.dimension, tuple(values)))
    return SecurityContext(
        user_id=user_id,
        group=group.name,
        visible_measures=measures,
        visible_dimensions=dimensions,
        row_conditions=tuple(conditions),
    )
