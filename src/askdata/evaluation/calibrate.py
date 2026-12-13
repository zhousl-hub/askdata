"""评价器校准：用已知对错的样本检验判分器本身。

判分器是确定性的：期望意图与系统答案各自编译执行，取结果集内容指纹，相等判对。
所以它会犯的错只有两种：
- 误杀：答案其实与标准等价（写法不同、冗余列、显式写出默认值），判分器判错
- 误放：答案其实与标准不同（指标、过滤、时间、对比期、取前 N 不同），判分器判对
校准样本是人按构造写的：每组一个标准意图，加若干「等价写法」（应判对）与
「实质不同」（应判错）。对错标签来自构造而不是来自对真实系统输出的人工复核，
报告里必须这样说明。判分器改了口径（如 content_fingerprint），先跑校准再信评测数字。
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict

from askdata.api.engine import Engine
from askdata.evaluation.cases import intent_from_shorthand
from askdata.evaluation.gate import EVAL_ROOT
from askdata.evaluation.judge import ExpectedInvalidError, expected_fingerprint
from askdata.evaluation.runner import AS_OF

CALIBRATION_PATH = EVAL_ROOT / "calibration.yaml"


class _Raw(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Sample(_Raw):
    note: str
    intent: dict[str, Any]
    # 已知判分器判不出的差异（如行序）。照常统计，但单列，不算校准失败
    known_limit: bool = False


class _Group(_Raw):
    id: str
    user: str = "u_analyst"
    standard: dict[str, Any]
    # 与标准等价、应判对
    same: list[_Sample] = []
    # 与标准实质不同、应判错
    different: list[_Sample] = []


class _File(_Raw):
    groups: list[_Group]


@dataclass(frozen=True)
class Sample:
    group: str
    note: str
    # 构造时的标签：True 表示应判对
    should_pass: bool
    # 判分器的结论；None 表示样本意图自己不可执行（校准样本的错，不算判分器的）
    judged_pass: bool | None
    detail: str
    known_limit: bool = False

    @property
    def disagrees(self) -> bool:
        """判分结论与构造标签不一致，且不是已知局限。样本不可执行也算校准失败。"""
        if self.judged_pass is None:
            return True
        return self.judged_pass != self.should_pass and not self.known_limit


def load_groups(path: Path = CALIBRATION_PATH) -> list[_Group]:
    return _File.model_validate(yaml.safe_load(path.read_text(encoding="utf-8"))).groups


async def run_calibration(engine: Engine, groups: list[_Group]) -> list[Sample]:
    out: list[Sample] = []
    for g in groups:
        standard = await expected_fingerprint(
            engine, intent_from_shorthand(g.standard), g.user, AS_OF
        )
        labelled = [(s, True) for s in g.same] + [(s, False) for s in g.different]
        for sample, should in labelled:
            try:
                fp = await expected_fingerprint(
                    engine, intent_from_shorthand(sample.intent), g.user, AS_OF
                )
            except ExpectedInvalidError as exc:
                out.append(Sample(g.id, sample.note, should, None, str(exc), sample.known_limit))
                continue
            out.append(Sample(g.id, sample.note, should, fp == standard, "", sample.known_limit))
    return out


def render(samples: list[Sample]) -> str:
    valid = [s for s in samples if s.judged_pass is not None]
    same = [s for s in valid if s.should_pass]
    different = [s for s in valid if not s.should_pass]
    false_block = [s for s in same if not s.judged_pass]
    false_pass = [s for s in different if s.judged_pass and not s.known_limit]
    limits = [s for s in different if s.judged_pass and s.known_limit]
    invalid = [s for s in samples if s.judged_pass is None]

    def rate(n: int, d: int) -> str:
        return f"{n}/{d} = {n / d * 100:.1f}%" if d else "-"

    lines = [
        f"校准样本 {len(samples)}：等价写法 {len(same)}，实质不同 {len(different)}，"
        f"样本自身不可执行 {len(invalid)}",
        f"  误杀率（等价被判错）{rate(len(false_block), len(same))}",
        f"  误放率（不同被判对）{rate(len(false_pass), len(different) - len(limits))}",
    ]
    if limits:
        lines.append(f"  已知局限（判分器判不出，不计入误放率）{len(limits)} 个")
    for title, group in (("误杀", false_block), ("误放", false_pass), ("已知局限", limits)):
        if group:
            lines += ["", f"{title}样本："]
            lines += [f"  [{s.group}] {s.note}" for s in group]
    if invalid:
        lines += ["", "不可执行的样本（需修正校准文件）："]
        lines += [f"  [{s.group}] {s.note}：{s.detail}" for s in invalid]
    return "\n".join(lines)
