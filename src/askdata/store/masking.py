"""脱敏：全系统唯一的实现，依据 spec/03-contracts.md 第八章与 spec/modules/M5-安全与隐私.md。

问题文本在进入编排的第一步就脱敏一次，之后发往模型的载荷、澄清与重生成的提示词、留痕、
checkpoint 里的问题全部取这同一个脱敏后的字符串，不存在「两处各自脱敏」的不一致。

处理方式：
- 手机号、身份证号、银行卡号：保留前 3 后 4，中间用 `*` 掩码。
- 车牌号、车架号：整体替换为类型标记。
- 经销商名称：替换为类型标记。名单来自数仓经销商维表，精确匹配。
- 姓名：只处理带明示提示词的写法（「姓名：张三」「名叫张三」）。没有客户姓名的数据源，
  无法可靠识别任意中文姓名，这是已知局限，见 05 的验收记录。

脱敏出错一律抛 `MaskingError`，由调用方中止该轮，不退回到原文。
"""

import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from psycopg_pool import AsyncConnectionPool

Replacer = Callable[[re.Match[str]], str]


class MaskingError(Exception):
    """脱敏失败。宁可不答，不可带着原文继续。"""


@dataclass(frozen=True)
class MaskResult:
    text: str
    # 命中的类型与次数，不含任何原文
    hits: dict[str, int]


@dataclass(frozen=True)
class Rule:
    kind: str
    pattern: re.Pattern[str]
    replace: Replacer


def _keep_edges(m: re.Match[str]) -> str:
    s = m.group(0)
    return s[:3] + "*" * (len(s) - 7) + s[-4:]


def _token(label: str) -> Replacer:
    return lambda _m: f"[{label}]"


_PROVINCES = "京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼"

# 顺序有意义：身份证先于银行卡，两者都先于手机号，已掩码的片段含 `*` 不会再被后面的规则命中
RULES: tuple[Rule, ...] = (
    Rule(
        "id_card",
        re.compile(
            r"(?<![0-9A-Za-z])[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])"
            r"\d{3}[0-9Xx](?![0-9A-Za-z])"
        ),
        _keep_edges,
    ),
    Rule("bank_card", re.compile(r"(?<!\d)\d{16,19}(?!\d)"), _keep_edges),
    Rule("phone", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), _keep_edges),
    Rule(
        "vin",
        re.compile(
            r"(?<![A-Za-z0-9])(?=[A-HJ-NPR-Za-hj-npr-z0-9]*[A-Za-z])"
            r"(?=[A-HJ-NPR-Za-hj-npr-z0-9]*\d)[A-HJ-NPR-Za-hj-npr-z0-9]{17}(?![A-Za-z0-9])"
        ),
        _token("车架号"),
    ),
    Rule(
        "plate",
        re.compile(rf"[{_PROVINCES}][A-Za-z][A-Za-z0-9]{{5,6}}(?![A-Za-z0-9])"),
        _token("车牌号"),
    ),
    Rule(
        "person_name",
        re.compile(
            r"(?<=姓名)[:：]?\s*(?:(?!的)[\u4e00-\u9fff]){2,3}|(?<=名叫)(?:(?!的)[\u4e00-\u9fff]){2,3}"
        ),
        _token("姓名"),
    ),
)


class Masker:
    def __init__(self, dealer_names: Iterable[str] = (), rules: tuple[Rule, ...] = RULES) -> None:
        self._rules = rules
        names = sorted({n for n in dealer_names if n}, key=len, reverse=True)
        # 长名字在前，避免短名字抢先命中其中一段
        self._dealers = re.compile("|".join(re.escape(n) for n in names)) if names else None

    def mask(self, text: str) -> MaskResult:
        hits: Counter[str] = Counter()
        try:
            out = text
            for rule in self._rules:
                out, n = rule.pattern.subn(rule.replace, out)
                if n:
                    hits[rule.kind] += n
            if self._dealers is not None:
                out, n = self._dealers.subn("[经销商名称]", out)
                if n:
                    hits["dealer_name"] += n
        except Exception as exc:
            raise MaskingError(f"脱敏失败：{type(exc).__name__}") from exc
        return MaskResult(out, dict(hits))


async def load_dealer_names(dw_pool: AsyncConnectionPool) -> list[str]:
    """经销商名单取自数仓维表，只在进程内用于匹配，不写入任何留痕。"""
    async with dw_pool.connection() as conn:
        cur = await conn.execute("SELECT dealer_name FROM pc_dim_dealer")
        return [row[0] for row in await cur.fetchall()]
