"""合同检查命令行。

    uv run python -m askdata.contract                 加载、输出成员清单、跑离线检查
    uv run python -m askdata.contract --warehouse     另外对照数仓真实表结构检查

任何检查失败时退出码为 1，发布流程据此阻止合并。
"""

import argparse
import sys
from pathlib import Path

import psycopg

from askdata.contract.checks import CHECKS, Issue, WarehouseSchema, check_contract, check_warehouse
from askdata.contract.loader import ContractLoadError, load_contract
from askdata.contract.models import Contract

DEFAULT_ROOT = Path(__file__).resolve().parents[3] / "semantic-contract" / "model"

# information_schema.data_type 归并为合同检查用的三个大类
_TYPE_CLASS = {
    "text": "string",
    "character varying": "string",
    "character": "string",
    "date": "date",
    "smallint": "number",
    "integer": "number",
    "bigint": "number",
    "numeric": "number",
}


def out(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def print_members(contract: Contract) -> None:
    out(f"合同版本 {contract.version}，内容摘要 {contract.content_hash}")
    for line in contract.lines:
        out()
        out(
            f"[{line.line}] 表 {len(line.tables)}，关联 {len(line.joins)}，"
            f"维度 {len(line.dimensions)}，度量 {len(line.measures)}，"
            f"内部主体计数 {len(line.subject_counts)}"
        )
        out("  度量:")
        for m in line.measures:
            out(
                f"    {m.code} {m.name:<32} {m.type:<14} {m.time_semantics:<14} "
                f"owner={m.owner} subject_count={m.subject_count_measure}"
            )
        out("  维度: " + "、".join(d.name for d in line.dimensions))
        out("  内部主体计数: " + "、".join(s.name for s in line.subject_counts))


def print_results(results: dict[str, list[Issue]], titles: dict[str, str]) -> bool:
    ok = True
    for code, issues in results.items():
        status = "PASS" if not issues else "FAIL"
        out(f"[{status}] {code} {titles[code]}")
        for issue in issues:
            out(f"       {issue.where}: {issue.message}")
        ok = ok and not issues
    return ok


def fetch_schema(dsn: str) -> WarehouseSchema:
    """读取数仓 public 模式下全部表的列与类型大类。"""
    sql = (
        "SELECT table_name, column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'public' ORDER BY table_name, ordinal_position"
    )
    schema: dict[str, dict[str, str]] = {}
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(sql)
        for table, column, data_type in cur.fetchall():
            klass = _TYPE_CLASS.get(data_type)
            if klass is None:
                raise SystemExit(f"未识别的列类型 {table}.{column}: {data_type}")
            schema.setdefault(table, {})[column] = klass
    return schema


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m askdata.contract", description=__doc__)
    parser.add_argument("--dir", type=Path, default=DEFAULT_ROOT, help="合同目录")
    parser.add_argument("--warehouse", action="store_true", help="对照数仓真实表结构")
    args = parser.parse_args()

    try:
        contract = load_contract(args.dir)
    except ContractLoadError as exc:
        out(f"[FAIL] 合同加载失败\n{exc}")
        return 1

    print_members(contract)
    out()
    titles = {code: title for code, title, _ in CHECKS}
    ok = print_results(check_contract(contract), titles)

    if args.warehouse:
        from askdata.app.settings import Settings

        schema = fetch_schema(Settings().dw_dsn.get_secret_value())
        out()
        ok = (
            print_results(
                check_warehouse(contract, schema), {"W01": "合同引用的表与列在数仓存在且类型匹配"}
            )
            and ok
        )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
