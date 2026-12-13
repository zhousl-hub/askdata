"""合同加载：读 YAML、注入业务线、按模型校验、算内容摘要。

合同目录结构（semantic-contract/model/）：

    manifest.yaml        版本号
    auto_finance.yaml    主线 A 的表、关联、维度、度量
    parts_credit.yaml    主线 B 的表、关联、维度、度量
    policy.yaml          权限组：可访问业务线、列级拒绝、行级范围

每个文件里的成员以「名字 -> 定义」的映射书写，名字与业务线由加载器注入，
所以文件里写不出别的业务线的成员，也不会出现名字与键不一致。
"""

import hashlib
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from askdata.contract.models import BusinessLine, Contract, LineContract, Policy

LINE_FILES: dict[BusinessLine, str] = {
    "auto_finance": "auto_finance.yaml",
    "parts_credit": "parts_credit.yaml",
}
_LINE_KEYS = {"line", "title", "aliases", "tables", "joins", "dimensions", "measures"}


class ContractLoadError(Exception):
    """合同文件无法解析或不符合类型定义。"""


def _read_yaml(path: Path) -> tuple[bytes, dict[str, Any]]:
    raw = path.read_bytes()
    data = yaml.safe_load(raw)
    if not isinstance(data, dict):
        raise ContractLoadError(f"{path.name}: 顶层必须是映射")
    return raw, data


def _named(section: object, line: BusinessLine, where: str) -> list[dict[str, Any]]:
    """把「名字 -> 定义」的映射展开成带 name 与 line 的列表。"""
    if not isinstance(section, dict):
        raise ContractLoadError(f"{where}: 必须是「名字 -> 定义」的映射")
    items: list[dict[str, Any]] = []
    for name, body in section.items():
        if not isinstance(body, dict):
            raise ContractLoadError(f"{where}.{name}: 定义必须是映射")
        if "name" in body or "line" in body:
            raise ContractLoadError(f"{where}.{name}: name 与 line 由加载器注入，不允许手写")
        items.append({"name": name, "line": line, **body})
    return items


def _format_errors(
    file_name: str, exc: ValidationError, sections: dict[str, list[dict[str, Any]]]
) -> str:
    """把校验错误的位置从列表下标换成成员名，报错能直接定位到具体成员与字段。"""
    lines = [f"{file_name}: {exc.error_count()} 处不符合合同类型定义"]
    for err in exc.errors():
        loc = list(err["loc"])
        if len(loc) >= 2 and isinstance(loc[1], int) and loc[0] in sections:
            loc[1] = sections[str(loc[0])][loc[1]]["name"]
        lines.append(f"  {'.'.join(str(x) for x in loc)}: {err['msg']}")
    return "\n".join(lines)


def _build_line(expected: BusinessLine, file_name: str, data: dict[str, Any]) -> LineContract:
    extra = set(data) - _LINE_KEYS
    if extra:
        raise ContractLoadError(f"{file_name}: 未知的顶层键 {sorted(extra)}")
    if data.get("line") != expected:
        raise ContractLoadError(f"{file_name}: line 必须是 {expected}，实际 {data.get('line')!r}")

    tables = _named(data.get("tables", {}), expected, f"{file_name}:tables")
    joins = _named(data.get("joins", {}), expected, f"{file_name}:joins")
    dimensions = _named(data.get("dimensions", {}), expected, f"{file_name}:dimensions")
    measures = _named(data.get("measures", {}), expected, f"{file_name}:measures")
    # 主体计数度量由事实表的 subject_column 派生，不重复声明
    subject_counts = [
        {
            "name": f"subject_count__{t['name']}",
            "line": expected,
            "table": t["name"],
            "column": t["subject_column"],
        }
        for t in tables
        if t.get("kind") == "fact" and "subject_column" in t
    ]
    try:
        return LineContract.model_validate(
            {
                "line": expected,
                "title": data.get("title"),
                "aliases": data.get("aliases"),
                "tables": tables,
                "joins": joins,
                "dimensions": dimensions,
                "measures": measures,
                "subject_counts": subject_counts,
            }
        )
    except ValidationError as exc:
        sections = {
            "tables": tables,
            "joins": joins,
            "dimensions": dimensions,
            "measures": measures,
        }
        raise ContractLoadError(_format_errors(file_name, exc, sections)) from exc


def _build_policy(data: dict[str, Any]) -> Policy:
    extra = set(data) - {"groups"}
    if extra:
        raise ContractLoadError(f"policy.yaml: 未知的顶层键 {sorted(extra)}")
    groups = _named(data.get("groups", {}), "auto_finance", "policy.yaml:groups")
    for g in groups:
        g.pop("line")  # 权限组不属于某一条业务线，_named 注入的 line 不适用
    try:
        return Policy.model_validate({"groups": groups})
    except ValidationError as exc:
        raise ContractLoadError(_format_errors("policy.yaml", exc, {"groups": groups})) from exc


def load_contract(root: Path) -> Contract:
    """加载合同目录。只做解析与类型校验，一致性检查见 checks.check_contract。"""
    manifest_raw, manifest = _read_yaml(root / "manifest.yaml")
    version = manifest.get("version")
    if not isinstance(version, str) or not version:
        raise ContractLoadError("manifest.yaml: 缺少 version")

    digest = hashlib.sha256(manifest_raw)
    lines: list[LineContract] = []
    for line, file_name in LINE_FILES.items():
        raw, data = _read_yaml(root / file_name)
        digest.update(raw)
        lines.append(_build_line(line, file_name, data))
    policy_raw, policy_data = _read_yaml(root / "policy.yaml")
    digest.update(policy_raw)
    return Contract(
        version=version,
        content_hash=digest.hexdigest()[:12],
        lines=tuple(lines),
        policy=_build_policy(policy_data),
    )
