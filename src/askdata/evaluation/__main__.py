"""评测命令行。

    python -m askdata.evaluation check                 题库自检：编号、分层数量、期望意图可执行、
                                                       金标准指纹、与已验证示例不重叠（不调用模型）
    python -m askdata.evaluation run [--layer L]       全量评测并输出报告
    python -m askdata.evaluation bless                 用当前合同与数据重写金标准指纹
    python -m askdata.evaluation baseline              全量评测后把通过的判分项写成基线
    python -m askdata.evaluation gate                  回归门禁：check 加全量评测，对照基线
    python -m askdata.evaluation calibrate             评价器校准：已知对错的样本检验判分器

`--set holdout` / `--set holdout2` 切到留出集（semantic-contract/eval/holdout/、holdout2/）：
各有自己的金标准，只允许 check、run、bless，不进基线与门禁；run 是一次性的曝光，
用法见 spec/08-evaluation.md；留出集二的来历见 spec/09-optimization.md。

`--contract-dir` 指向另一份合同目录（默认是仓库里的发布版本），用于对改动后的合同做门禁。
任何失败项或回归都使退出码为 1。
"""

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import psycopg

from askdata.api.engine import Engine, build_engine
from askdata.app.db import Pools
from askdata.app.logconfig import configure_logging
from askdata.app.settings import Settings
from askdata.contract.__main__ import DEFAULT_ROOT
from askdata.evaluation.calibrate import load_groups, run_calibration
from askdata.evaluation.calibrate import render as render_calibration
from askdata.evaluation.cases import (
    DEFAULT_CASES_DIR,
    LAYERS,
    MIN_CASES_PER_LAYER,
    MIN_CASES_PER_SCENARIO,
    SCENARIOS,
    Case,
    CaseError,
    item_ids,
    load_cases,
)
from askdata.evaluation.gate import (
    GOLDEN_PATH,
    HOLDOUT2_CASES_DIR,
    HOLDOUT2_GOLDEN_PATH,
    HOLDOUT_CASES_DIR,
    HOLDOUT_GOLDEN_PATH,
    compare,
    load_baseline,
    load_golden,
    save_baseline,
    save_golden,
)
from askdata.evaluation.overlap import find_overlaps
from askdata.evaluation.report import render
from askdata.evaluation.runner import (
    compute_golden,
    run_all,
    to_dicts,
)
from askdata.intent.models import QueryIntent


def out(text: str = "") -> None:
    sys.stdout.write(text + "\n")


@asynccontextmanager
async def open_engine(contract_root: Path) -> AsyncIterator[Engine]:
    settings = Settings()
    pools = Pools.create(settings)
    await pools.open()
    try:
        async with AsyncExitStack() as stack:
            yield await build_engine(settings, pools, stack, contract_root)
    finally:
        await pools.close()


def _accepted_examples(settings: Settings) -> list[tuple[str, QueryIntent | None]]:
    with psycopg.connect(settings.app_dsn.get_secret_value()) as conn:
        rows = conn.execute(
            "SELECT question, intent FROM example_candidate WHERE state = 'accepted'"
        ).fetchall()
    return [(str(q), QueryIntent.model_validate(i) if i else None) for q, i in rows]


_CASE_DIRS = {
    "dev": DEFAULT_CASES_DIR,
    "holdout": HOLDOUT_CASES_DIR,
    "holdout2": HOLDOUT2_CASES_DIR,
}
_GOLDEN_PATHS = {
    "dev": GOLDEN_PATH,
    "holdout": HOLDOUT_GOLDEN_PATH,
    "holdout2": HOLDOUT2_GOLDEN_PATH,
}


def _check_layers(cases: list[Case]) -> list[str]:
    problems: list[str] = []
    for layer in LAYERS:
        n = sum(c.layer == layer for c in cases)
        if n < MIN_CASES_PER_LAYER:
            problems.append(f"层 {layer} 只有 {n} 题，少于 {MIN_CASES_PER_LAYER}")
    return problems


def _check_scenarios(cases: list[Case]) -> list[str]:
    """留出集：每题都标注情境，每个情境题数不少于下限。"""
    problems = [f"题 {c.id} 没有标注情境" for c in cases if c.scenario is None]
    for sc in SCENARIOS:
        n = sum(c.scenario == sc for c in cases)
        if n < MIN_CASES_PER_SCENARIO:
            problems.append(f"情境 {sc} 只有 {n} 题，少于 {MIN_CASES_PER_SCENARIO}")
    return problems


async def cmd_check(engine: Engine, cases: list[Case], case_set: str) -> int:
    holdout = case_set != "dev"
    problems = _check_scenarios(cases) if holdout else _check_layers(cases)
    out(f"题目 {len(cases)} 道，判分项 {sum(len(item_ids(c)) for c in cases)} 个")
    for layer in LAYERS:
        group = [c for c in cases if c.layer == layer]
        out(f"  {layer:<20} {len(group)} 题 / {sum(len(item_ids(c)) for c in group)} 项")
    if holdout:
        for sc in SCENARIOS:
            out(f"  {sc:<20} {sum(c.scenario == sc for c in cases)} 题")

    actual, invalid = await compute_golden(engine, cases)
    problems += [f"[{i}] 期望意图不可执行：{why}" for i, why in sorted(invalid.items())]
    golden = load_golden(_GOLDEN_PATHS[case_set])
    drift = sorted(i for i, fp in actual.items() if i in golden and golden[i] != fp)
    unrecorded = sorted(i for i in actual if i not in golden)
    stale = sorted(i for i in golden if i not in actual)
    if drift:
        problems.append(f"金标准指纹不一致 {len(drift)} 项：{drift}")
    if unrecorded:
        problems.append(f"金标准缺少 {len(unrecorded)} 项（先 bless）：{unrecorded[:8]} ...")
    if stale:
        problems.append(f"金标准里有题库已没有的 {len(stale)} 项：{stale}")

    examples = _accepted_examples(Settings())
    if holdout:
        # 留出集的问句不得与开发集重合，否则开发时调过的题就混进了留出集
        earlier = [DEFAULT_CASES_DIR] + ([HOLDOUT_CASES_DIR] if case_set == "holdout2" else [])
        examples += [(t.question, None) for d in earlier for c in load_cases(d) for t in c.turns]
    overlaps = find_overlaps(cases, examples)
    for o in overlaps:
        problems.append(f"题 {o.case_id} 与已验证示例重叠（{o.kind}）：{o.example_question}")

    for p in problems:
        out(f"[失败] {p}")
    if not problems:
        out("题库自检通过")
    return 1 if problems else 0


async def cmd_run(
    engine: Engine, cases: list[Case], args: argparse.Namespace, golden_path: Path
) -> int:
    items = await run_all(engine, cases, load_golden(golden_path), args.concurrency)
    out(render(items, engine.index.contract.version))
    if args.json:
        body = json.dumps(to_dicts(items), ensure_ascii=False, indent=1)
        await asyncio.to_thread(Path(args.json).write_text, body, encoding="utf-8")
    return 0 if all(i.passed for i in items) else 1


async def cmd_bless(engine: Engine, cases: list[Case], golden_path: Path) -> int:
    golden, invalid = await compute_golden(engine, cases)
    if invalid:
        for item_id, why in sorted(invalid.items()):
            out(f"[失败] [{item_id}] 期望意图不可执行：{why}")
        return 1
    save_golden(golden, engine.index.contract.version, golden_path)
    out(f"金标准已写入 {len(golden)} 项（合同版本 {engine.index.contract.version}）")
    return 0


async def cmd_baseline(engine: Engine, cases: list[Case], args: argparse.Namespace) -> int:
    """连续评测 runs 次，只有每次都通过的判分项才进基线：模型输出有随机性，偶然通过不算。"""
    golden = load_golden()
    runs = [await run_all(engine, cases, golden, args.concurrency) for _ in range(args.runs)]
    stable = {i.id for i in runs[0] if all(r.passed for run in runs for r in run if r.id == i.id)}
    save_baseline(stable, engine.index.contract.version)
    out(render(runs[-1], engine.index.contract.version))
    flaky = sorted({r.id for run in runs for r in run if r.passed} - stable)
    out(f"\n连续 {args.runs} 次评测，稳定通过 {len(stable)} / {len(runs[-1])} 项，基线已写入")
    if flaky:
        out(f"时通时不通（未进基线）{len(flaky)} 项：{flaky}")
    return 0


async def cmd_calibrate(engine: Engine) -> int:
    samples = await run_calibration(engine, load_groups())
    out(render_calibration(samples))
    bad = [s for s in samples if s.disagrees]
    return 1 if bad else 0


async def cmd_gate(engine: Engine, cases: list[Case], args: argparse.Namespace) -> int:
    golden = load_golden()
    baseline = load_baseline()
    items = await run_all(engine, cases, golden, args.concurrency)
    verdict = compare(baseline, items)

    # 模型输出有随机性：对回归项所在的题再跑一次，两次都失败才算回归
    if verdict.regressions:
        again_ids = {r.case_id for r in verdict.regressions}
        retried = await run_all(engine, [c for c in cases if c.id in again_ids], golden, 1)
        passed_again = {i.id for i in retried if i.passed}
        items = [i for i in items if i.id not in {r.id for r in retried}] + retried
        verdict = compare(baseline, items)
        out(f"回归项复跑一次，其中 {len(passed_again & baseline)} 项第二次通过，视为波动")

    out(render(items, engine.index.contract.version))
    out("")
    out("门禁结论：" + ("拦截" if verdict.blocked else "放行"))
    if verdict.regressions:
        out(f"回归题（基线通过、现在失败）{len(verdict.regressions)} 项：")
        for r in verdict.regressions:
            out(f"  [{r.id}] {r.outcome} | {r.question}")
            if r.detail:
                out(f"      {r.detail}")
    if verdict.removed:
        out(f"基线里通过、题库已删除 {len(verdict.removed)} 项（删题需重新 baseline）：")
        out(f"  {verdict.removed}")
    if verdict.newly_passing:
        out(f"新通过 {len(verdict.newly_passing)} 项（合并后请重新 baseline）：")
        out(f"  {verdict.newly_passing}")
    return 1 if verdict.blocked else 0


def _select(cases: list[Case], layer: str | None) -> list[Case]:
    return [c for c in cases if layer is None or c.layer == layer]


async def amain(argv: list[str]) -> int:
    # 评测输出是报告，不是日志：只留警告以上，每轮的 turn_done 不打印
    configure_logging(logging.WARNING)
    parser = argparse.ArgumentParser(prog="askdata.evaluation")
    parser.add_argument(
        "command", choices=["check", "run", "bless", "baseline", "gate", "calibrate"]
    )
    parser.add_argument("--contract-dir", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--set", choices=list(_CASE_DIRS), default="dev", dest="case_set")
    parser.add_argument("--layer", choices=LAYERS)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--runs", type=int, default=3, help="baseline 连续评测的次数")
    parser.add_argument("--json", help="把逐项结果写到该文件")
    args = parser.parse_args(argv)

    holdout = args.case_set != "dev"
    if holdout and args.command in ("baseline", "gate"):
        out("[失败] 留出集不进基线与门禁，只允许 check、run、bless")
        return 1
    golden_path = _GOLDEN_PATHS[args.case_set]
    try:
        cases = load_cases(_CASE_DIRS[args.case_set])
    except CaseError as exc:
        out(f"[失败] 题库格式错误：{exc}")
        return 1
    cases = _select(cases, args.layer)
    async with open_engine(args.contract_dir) as engine:
        match args.command:
            case "check":
                return await cmd_check(engine, cases, args.case_set)
            case "run":
                return await cmd_run(engine, cases, args, golden_path)
            case "bless":
                return await cmd_bless(engine, cases, golden_path)
            case "baseline":
                return await cmd_baseline(engine, cases, args)
            case "calibrate":
                return await cmd_calibrate(engine)
            case _:
                code = await cmd_check(engine, cases, "dev")
                return max(code, await cmd_gate(engine, cases, args))


def main() -> None:
    sys.exit(asyncio.run(amain(sys.argv[1:])))


if __name__ == "__main__":
    main()
