"""具名函数的实现。合同只登记函数名与所需分量，实现在这里注册。

注册表的键必须与合同的 `NAMED_FUNCTIONS` 完全一致，模块加载时检查，
合同登记了而这里没实现的函数不会等到运行时才发现。
"""

from collections.abc import Callable, Mapping
from decimal import Decimal

from askdata.contract.models import NAMED_FUNCTIONS

# 入参：分量名到取值，以及统计区间的天数。分母为 0 或分量缺失时返回 None
NamedFunction = Callable[[Mapping[str, Decimal | None], int], Decimal | None]


def _dso(parts: Mapping[str, Decimal | None], days: int) -> Decimal | None:
    """DSO = 期末应收余额 / 期间发货额 x 区间天数。"""
    ending = parts["ending_balance"]
    period = parts["period_amount"]
    if ending is None or period is None or period == 0:
        return None
    return ending / period * Decimal(days)


FUNCTIONS: dict[str, NamedFunction] = {"dso": _dso}

if set(FUNCTIONS) != set(NAMED_FUNCTIONS):
    raise RuntimeError(f"具名函数实现与合同登记不一致：{set(FUNCTIONS) ^ set(NAMED_FUNCTIONS)}")
