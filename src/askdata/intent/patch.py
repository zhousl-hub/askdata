"""意图补丁的应用，依据 spec/03-contracts.md 第 2.3 节。

补丁只做结构性的增删改，不判断业务含义：应用后的意图必须走完整的 V01-V10，不走捷径。
补丁试图修改业务线时抛 LineChangeError，上层据此丢弃补丁、按全新问题走完整链路。
"""

from pydantic import ValidationError

from askdata.intent.models import Filter, PatchOp, QueryIntent


class PatchError(Exception):
    """补丁与上一轮意图对不上：路径与载荷不匹配、删除不存在的成员、应用后违反意图的形状约束。"""


class LineChangeError(Exception):
    """补丁要改业务线，视为全新问题。"""


def _members(op: PatchOp, items: list[str]) -> list[str]:
    if op.member is None:
        raise PatchError(f"{op.path} 的 {op.op} 缺少 member")
    if op.op == "replace":
        return [op.member]
    if op.op == "add":
        return items if op.member in items else [*items, op.member]
    if op.member not in items:
        raise PatchError(f"{op.path} 中没有 {op.member}，无法删除")
    return [m for m in items if m != op.member]


def _filters(op: PatchOp, items: list[Filter]) -> list[Filter]:
    if op.op == "remove":
        if op.member is None or not any(f.member == op.member for f in items):
            raise PatchError(f"filters 中没有维度 {op.member} 的过滤，无法删除")
        return [f for f in items if f.member != op.member]
    if op.filter is None:
        raise PatchError(f"filters 的 {op.op} 缺少 filter")
    if op.op == "replace":
        # 同一维度上的旧过滤被整体换掉
        return [f for f in items if f.member != op.filter.member] + [op.filter]
    return [*items, op.filter]


_PAYLOADS = ("member", "filter", "time", "compare", "order", "limit")


def _allowed_payload(op: PatchOp) -> str | None:
    """path 与 op 对应的唯一载荷字段；remove 且无载荷的返回 None。"""
    match op.path:
        case "metrics" | "dimensions":
            return "member"
        case "filters":
            return "member" if op.op == "remove" else "filter"
        case _:
            return None if op.op == "remove" else op.path


def _check_payload(op: PatchOp) -> None:
    """载荷必须放在与 path 对应的字段里。放错字段的补丁会悄悄丢掉用户的要求，一律打回重生成。"""
    allowed = _allowed_payload(op)
    stray = [f for f in _PAYLOADS if f != allowed and getattr(op, f) is not None]
    if stray:
        raise PatchError(
            f"{op.path} 的 {op.op} 不应带有 {'、'.join(stray)}，载荷只能放在 {allowed}"
        )


def apply_patch(base: QueryIntent, ops: list[PatchOp]) -> QueryIntent:
    metrics = list(base.metrics)
    dimensions = list(base.dimensions)
    filters = list(base.filters)
    time, compare, order, limit = base.time, base.compare, base.order, base.limit
    for op in ops:
        if op.path != "line":
            _check_payload(op)
        match op.path:
            case "line":
                raise LineChangeError
            case "metrics":
                metrics = _members(op, metrics)
            case "dimensions":
                dimensions = _members(op, dimensions)
            case "filters":
                filters = _filters(op, filters)
            case "time" | "compare" | "order" | "limit":
                value = getattr(op, op.path)
                if op.op == "remove":
                    value = None
                elif value is None:
                    raise PatchError(f"{op.path} 的 {op.op} 缺少同名载荷")
                if op.path == "time":
                    time = value
                elif op.path == "compare":
                    compare = value
                elif op.path == "order":
                    order = value
                else:
                    if value is None:
                        raise PatchError("limit 不能删除，只能 replace")
                    limit = value
    try:
        out = QueryIntent(
            line=base.line,
            metrics=metrics,
            dimensions=dimensions,
            time=time,
            filters=filters,
            compare=compare,
            order=order,
            limit=limit,
        )
    except ValidationError as exc:
        raise PatchError(f"补丁应用后意图不合法：{exc.errors()[0]['msg']}") from exc
    if out == base:
        # 追问的说法在候选里找不到对应成员时，模型容易给出空操作：
        # 系统会原样返回上一轮的数字，用户却以为已经改成了新的
        raise PatchError(
            "补丁没有改变上一轮意图：追问提到的内容在候选成员里找不到对应项时，"
            "请 refuse 或 clarify，不要给空操作"
        )
    return out
