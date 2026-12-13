"""回归门禁：金标准指纹与基线通过集。

金标准（golden.json）记录每个 answer 判分项的期望结果集指纹：口径或数据一变，指纹就变，
对应项判为 golden_drift。口径有意修改时，由修改者重新 bless 并在评审里看到指纹的差异。
基线（baseline.json）记录上次认可的全量评测里通过的判分项编号，门禁只拦「以前通过、现在失败」。
"""

import json
from dataclasses import dataclass
from pathlib import Path

from askdata.evaluation.runner import ItemResult

EVAL_ROOT = Path(__file__).resolve().parents[3] / "semantic-contract" / "eval"
GOLDEN_PATH = EVAL_ROOT / "golden.json"
BASELINE_PATH = EVAL_ROOT / "baseline.json"
# 留出集：独立的题目目录与金标准，不进基线与门禁
HOLDOUT_CASES_DIR = EVAL_ROOT / "holdout" / "cases"
HOLDOUT_GOLDEN_PATH = EVAL_ROOT / "holdout" / "golden.json"
HOLDOUT2_CASES_DIR = EVAL_ROOT / "holdout2" / "cases"
HOLDOUT2_GOLDEN_PATH = EVAL_ROOT / "holdout2" / "golden.json"


def load_golden(path: Path = GOLDEN_PATH) -> dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return dict(data["items"])


def save_golden(items: dict[str, str], contract_version: str, path: Path = GOLDEN_PATH) -> None:
    body = {"contract_version": contract_version, "items": dict(sorted(items.items()))}
    path.write_text(json.dumps(body, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def load_baseline(path: Path = BASELINE_PATH) -> set[str]:
    return set(json.loads(path.read_text(encoding="utf-8"))["passed"])


def save_baseline(passed: set[str], contract_version: str, path: Path = BASELINE_PATH) -> None:
    body = {"contract_version": contract_version, "passed": sorted(passed)}
    path.write_text(json.dumps(body, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


@dataclass(frozen=True)
class GateVerdict:
    regressions: list[ItemResult]  # 基线里通过、现在失败
    removed: list[str]  # 基线里通过、题库里已经没有
    newly_passing: list[str]

    @property
    def blocked(self) -> bool:
        return bool(self.regressions or self.removed)


def compare(baseline: set[str], items: list[ItemResult]) -> GateVerdict:
    by_id = {i.id: i for i in items}
    regressions = sorted(
        (by_id[b] for b in baseline if b in by_id and not by_id[b].passed), key=lambda i: i.id
    )
    removed = sorted(b for b in baseline if b not in by_id)
    newly = sorted(i.id for i in items if i.passed and i.id not in baseline)
    return GateVerdict(regressions, removed, newly)
