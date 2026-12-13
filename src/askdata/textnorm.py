"""匹配用的文本归一化。词典、维值字典与意图校验共用同一份，保证「36 期」「36期」是同一个写法。"""

import re
import unicodedata

_WHITESPACE = re.compile(r"\s+")


def normalize(text: str) -> str:
    """全角转半角、转小写、去掉所有空白。只作用于匹配，不改写原文。"""
    return _WHITESPACE.sub("", unicodedata.normalize("NFKC", text)).casefold()
