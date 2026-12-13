"""T11 维值字典刷新：按合同声明的 value_source 从数仓取去重值，写入业务库。

    uv run --env-file .env python jobs/refresh_values.py [--cap N]

数仓侧只用只读账号，查询形状固定。全部维度取完后才在一个事务里整表替换业务库里的字典。
"""

import argparse
import sys

import psycopg

from askdata.app.settings import Settings
from askdata.contract import load_contract
from askdata.contract.__main__ import DEFAULT_ROOT
from askdata.mapping.values import DISTINCT_CAP, ValueDictionary, refresh, store, unmatchable


def out(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cap", type=int, default=DISTINCT_CAP, help="每个维度的取值数上限")
    args = parser.parse_args()

    settings = Settings()
    contract = load_contract(DEFAULT_ROOT)
    with psycopg.connect(
        settings.dw_dsn.get_secret_value(),
        options=f"-c statement_timeout={settings.dw_statement_timeout_ms}",
    ) as dw:
        results = refresh(dw, contract, args.cap)

    for r in results:
        out(f"{r.line}.{r.dimension}: {r.status}，{len(r.values)} 个值")
        out(f"    {r.query_sql}")

    with psycopg.connect(settings.app_dsn.get_secret_value()) as app:
        store(app, results)
        dictionary = ValueDictionary.load(app)

    total = sum(len(r.values) for r in results)
    out(
        f"刷新 {len(results)} 个维度，共 {total} 个值；"
        f"超限只走向量召回的维度：{sorted(dictionary.skipped)}"
    )
    for (line, dim), surfaces in unmatchable(contract, dictionary).items():
        out(f"不进自动机的写法 {line}.{dim}: {surfaces}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
