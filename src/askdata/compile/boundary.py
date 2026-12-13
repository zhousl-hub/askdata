"""越界检查：解析将要执行的那条 SQL，引用的表必须恰好等于编译声明的表集合。

渲染与解析同源，检查的就是实际执行的语句。它是最后一道防线，不替代权限策略：
通过只说明没有查不该查的表，不说明口径选对了。
"""

import sqlglot
from sqlglot import exp

from askdata.compile.models import CompiledQuery


class BoundaryViolationError(Exception):
    """SQL 引用了编译声明之外的表，或少引用了应有的表。"""


def referenced_tables(sql: str) -> frozenset[str]:
    tree = sqlglot.parse_one(sql, read="postgres")
    return frozenset(t.name for t in tree.find_all(exp.Table))


def check_boundary(query: CompiledQuery) -> None:
    """主查询与分组计数必须恰好引用声明的表；数据截至时间查询只能引用声明表的子集。"""
    for label, sql in (("主查询", query.sql), ("分组计数", query.count_sql)):
        if sql is None:
            continue
        found = referenced_tables(sql)
        if found != query.tables:
            extra = sorted(found - query.tables)
            missing = sorted(query.tables - found)
            raise BoundaryViolationError(f"{label}引用表与声明不符：多出 {extra}，缺少 {missing}")
    extra = sorted(referenced_tables(query.as_of_sql) - query.tables)
    if extra:
        raise BoundaryViolationError(f"数据截至时间查询引用了声明之外的表：{extra}")
    if query.compare_query is not None:
        check_boundary(query.compare_query)
