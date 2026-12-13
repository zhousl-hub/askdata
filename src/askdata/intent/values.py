"""过滤值的规范化。

V07 要求过滤值是映射得到的规范值而不是用户原文。规范值的来源有三处：
合同里登记的取值标签（编码到中文名的对应）、角色维度的格式（队列月份、账龄）、
维值字典（T11 从数仓刷新，T12 召回时使用）。前两处在合同里就能判断，
第三处通过 `ValueResolver` 注入。
"""

import re
from collections.abc import Mapping
from typing import Protocol

from askdata.contract.models import BusinessLine, Dimension
from askdata.textnorm import normalize

_MONTH_START = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-01$")
# 只写到月的队列月份（2026-04）等同于该月月初，补成规范值而不是让用户重新确认
_MONTH_ONLY = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


class ValueResolver(Protocol):
    """把某个维度上用户说的值解析成规范值；认不出返回 None。"""

    def canonical(self, line: BusinessLine, dimension: str, raw: str) -> str | None: ...


class MappingValueResolver:
    """基于内存字典的维值解析器：(业务线, 维度) -> {说法 -> 规范值}。

    T11 刷新出来的维值字典就是这个形状，运行时由它承载。
    """

    def __init__(self, table: Mapping[tuple[BusinessLine, str], Mapping[str, str]]) -> None:
        self._table = table

    def canonical(self, line: BusinessLine, dimension: str, raw: str) -> str | None:
        return self._table.get((line, dimension), {}).get(raw)


def canonical_value(dim: Dimension, raw: str, resolver: ValueResolver) -> str | None:
    """按维度的性质把一个值规范化；认不出返回 None。"""
    if dim.role == "age":
        return raw if raw.isdigit() else None
    if dim.role == "cohort":
        if _MONTH_ONLY.match(raw):
            return f"{raw}-01"
        return raw if _MONTH_START.match(raw) else None
    if dim.value_labels:
        if raw in dim.value_labels:
            return raw
        for code, label in dim.value_labels.items():
            if normalize(raw) == normalize(label):
                return code
    return resolver.canonical(dim.line, dim.name, raw)
