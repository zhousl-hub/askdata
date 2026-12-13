"""运营台接口：候选示例审核、错题归类与闭环、单轮留痕回放。

只有带 `ops` 角色的用户能用，其余一律 403。运营台看的是留痕，不看数据：回放返回口径依据、
意图、展开 SQL 与结果指纹，不含任何结果行或数值，所以角色不会绕过行级权限。

错题的闭环状态：classified（已归类）→ fix_submitted（已关联变更与评测题）→ closed。
关闭时代码核对该评测题的全部判分项都在基线通过集里，口头声明「已修好」不算。
"""

import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from askdata.api.engine import Engine
from askdata.api.routes import ApiError, current_user
from askdata.evaluation.cases import CaseError, item_ids, load_cases
from askdata.evaluation.gate import load_baseline
from askdata.evaluation.overlap import find_overlaps
from askdata.intent.models import QueryIntent

router = APIRouter(prefix="/v1/ops", tags=["ops"])

OPS_ROLE = "ops"
CATEGORY_TITLES = {
    "definition": "口径定义有误",
    "alias_missing": "别名或取值说法缺失",
    "parse": "解析错误（提示词、规则、示例）",
    "data": "数据质量或时效",
    "capability": "超出当前能力",
    "not_a_bug": "回答无误（用户误判）",
}
Category = Literal["definition", "alias_missing", "parse", "data", "capability", "not_a_bug"]


def _engine(request: Request) -> Engine:
    engine: Engine = request.app.state.engine
    return engine


def ops_user(request: Request, user_id: str = Depends(current_user)) -> str:
    if OPS_ROLE not in _engine(request).directory.lookup(user_id).roles:
        raise ApiError(403, "forbidden", "需要运营角色")
    return user_id


@router.get("/categories")
async def categories(_: str = Depends(ops_user)) -> dict[str, Any]:
    return {"categories": [{"id": k, "title": v} for k, v in CATEGORY_TITLES.items()]}


# ---------------------------------------------------------------------------
# 候选示例
# ---------------------------------------------------------------------------


@router.get("/candidates")
async def list_candidates(
    request: Request,
    state: Literal["pending", "accepted", "rejected"] = "pending",
    _: str = Depends(ops_user),
) -> dict[str, Any]:
    async with _engine(request).deps.app_pool.connection() as conn:
        cur = await conn.execute(
            """
            SELECT id, turn_id, question, intent, state, reviewer, reviewed_at
            FROM example_candidate WHERE state = %s ORDER BY id DESC LIMIT 100
            """,
            (state,),
        )
        rows = await cur.fetchall()
    return {
        "candidates": [
            {
                "id": r[0],
                "turn_id": r[1],
                "question": r[2],
                "intent": r[3],
                "state": r[4],
                "reviewer": r[5],
                "reviewed_at": r[6].isoformat() if r[6] else None,
            }
            for r in rows
        ]
    }


class ReviewBody(BaseModel):
    decision: Literal["accept", "reject"]


@router.post("/candidates/{candidate_id}/review")
async def review_candidate(
    candidate_id: int, body: ReviewBody, request: Request, reviewer: str = Depends(ops_user)
) -> dict[str, Any]:
    async with _engine(request).deps.app_pool.connection() as conn:
        cur = await conn.execute(
            "SELECT question, intent, state FROM example_candidate WHERE id = %s FOR UPDATE",
            (candidate_id,),
        )
        row = await cur.fetchone()
        if row is None:
            raise ApiError(404, "not_found", "没有这个候选示例")
        if row[2] != "pending":
            raise ApiError(409, "already_reviewed", "该候选示例已经审核过")
        if body.decision == "accept":
            # 已验证示例会进入提示词，不能与评测题重叠，否则评测退化成背题
            try:
                cases = load_cases()
            except CaseError as exc:
                raise ApiError(500, "eval_bank_invalid", f"评测题库不可用：{exc}") from exc
            overlaps = find_overlaps(cases, [(row[0], QueryIntent.model_validate(row[1]))])
            if overlaps:
                ids = sorted({o.case_id for o in overlaps})
                raise ApiError(409, "eval_overlap", f"与评测题重叠，不能作为示例：{ids}")
        state = "accepted" if body.decision == "accept" else "rejected"
        await conn.execute(
            "UPDATE example_candidate SET state = %s, reviewer = %s, reviewed_at = now() "
            "WHERE id = %s",
            (state, reviewer, candidate_id),
        )
    return {"id": candidate_id, "state": state}


# ---------------------------------------------------------------------------
# 错题队列
# ---------------------------------------------------------------------------

ErrorState = Literal["open", "classified", "fix_submitted", "closed"]


@router.get("/errors")
async def list_errors(
    request: Request, state: ErrorState = "open", _: str = Depends(ops_user)
) -> dict[str, Any]:
    """用户标记「错误」的轮次。open 表示还没有归类。评测流量没有用户反馈，天然不在队列里。"""
    condition = "t.turn_id IS NULL" if state == "open" else "t.state = %s"
    params = () if state == "open" else (state,)
    async with _engine(request).deps.app_pool.connection() as conn:
        cur = await conn.execute(
            f"""
            SELECT q.turn_id, q.asked_at, q.user_id, q.question, q.status, q.contract_version,
                   f.comment, t.category, t.note, t.state, t.change_ref, t.eval_case_id,
                   t.closed_version
            FROM qa_feedback f
            JOIN qa_trace q ON q.turn_id = f.turn_id
            LEFT JOIN error_triage t ON t.turn_id = f.turn_id
            WHERE f.rating = 'wrong' AND {condition}
            ORDER BY q.asked_at DESC LIMIT 100
            """,  # noqa: S608 - condition 只来自上面两个常量
            params,
        )
        rows = await cur.fetchall()
    return {
        "errors": [
            {
                "turn_id": r[0],
                "asked_at": r[1].isoformat(),
                "user_id": r[2],
                "question": r[3],
                "status": r[4],
                "contract_version": r[5],
                "comment": r[6],
                "category": r[7],
                "note": r[8],
                "state": r[9] or "open",
                "change_ref": r[10],
                "eval_case_id": r[11],
                "closed_version": r[12],
            }
            for r in rows
        ]
    }


class ClassifyBody(BaseModel):
    category: Category
    note: str | None = Field(default=None, max_length=500)


@router.post("/errors/{turn_id}/classify")
async def classify_error(
    turn_id: str, body: ClassifyBody, request: Request, user_id: str = Depends(ops_user)
) -> dict[str, Any]:
    engine = _engine(request)
    note = engine.deps.masker.mask(body.note).text if body.note else None
    async with engine.deps.app_pool.connection() as conn:
        cur = await conn.execute(
            "SELECT 1 FROM qa_feedback WHERE turn_id = %s AND rating = 'wrong'", (turn_id,)
        )
        if await cur.fetchone() is None:
            raise ApiError(404, "not_found", "这一轮没有被标记为错误")
        cur = await conn.execute("SELECT state FROM error_triage WHERE turn_id = %s", (turn_id,))
        existing = await cur.fetchone()
        if existing is not None:
            raise ApiError(409, "already_classified", f"已归类，当前状态 {existing[0]}")
        state = "closed" if body.category == "not_a_bug" else "classified"
        if state == "closed":
            await conn.execute(
                """
                INSERT INTO error_triage
                    (turn_id, category, note, state, classified_by, closed_version, closed_at)
                VALUES (%s, %s, %s, 'closed', %s, %s, now())
                """,
                (turn_id, body.category, note, user_id, engine.index.contract.version),
            )
        else:
            await conn.execute(
                "INSERT INTO error_triage (turn_id, category, note, state, classified_by) "
                "VALUES (%s, %s, %s, 'classified', %s)",
                (turn_id, body.category, note, user_id),
            )
    return {"turn_id": turn_id, "state": state}


class FixBody(BaseModel):
    # 变更的引用：合同修复所在的提交或 PR，运营台只记录，不做校验
    change_ref: str = Field(min_length=1, max_length=200)
    eval_case_id: str = Field(min_length=1, max_length=64)


@router.post("/errors/{turn_id}/fix")
async def submit_fix(
    turn_id: str, body: FixBody, request: Request, _: str = Depends(ops_user)
) -> dict[str, Any]:
    try:
        known = {c.id for c in load_cases()}
    except CaseError as exc:
        raise ApiError(500, "eval_bank_invalid", f"评测题库不可用：{exc}") from exc
    if body.eval_case_id not in known:
        raise ApiError(422, "unknown_eval_case", f"评测题库里没有 {body.eval_case_id}")
    async with _engine(request).deps.app_pool.connection() as conn:
        cur = await conn.execute(
            """
            UPDATE error_triage SET state = 'fix_submitted', change_ref = %s, eval_case_id = %s
            WHERE turn_id = %s AND state = 'classified' AND category <> 'not_a_bug'
            RETURNING turn_id
            """,
            (body.change_ref, body.eval_case_id, turn_id),
        )
        if await cur.fetchone() is None:
            raise ApiError(409, "bad_state", "只有已归类且需要修复的错题可以关联变更")
    return {"turn_id": turn_id, "state": "fix_submitted"}


@router.post("/errors/{turn_id}/close")
async def close_error(turn_id: str, request: Request, _: str = Depends(ops_user)) -> dict[str, Any]:
    """关闭：该评测题的全部判分项都在基线通过集里才允许。"""
    engine = _engine(request)
    async with engine.deps.app_pool.connection() as conn:
        cur = await conn.execute(
            "SELECT state, eval_case_id FROM error_triage WHERE turn_id = %s FOR UPDATE",
            (turn_id,),
        )
        row = await cur.fetchone()
        if row is None or row[0] != "fix_submitted":
            raise ApiError(409, "bad_state", "只有已关联变更的错题可以关闭")
        case = next((c for c in load_cases() if c.id == row[1]), None)
        if case is None:
            raise ApiError(422, "unknown_eval_case", f"评测题库里没有 {row[1]}")
        baseline = load_baseline()
        not_passing = [i for i in item_ids(case) if i not in baseline]
        if not_passing:
            raise ApiError(
                409, "eval_not_passing", f"评测题 {row[1]} 在基线里尚未通过：{not_passing}"
            )
        await conn.execute(
            "UPDATE error_triage SET state = 'closed', closed_version = %s, closed_at = now() "
            "WHERE turn_id = %s",
            (engine.index.contract.version, turn_id),
        )
    return {"turn_id": turn_id, "state": "closed", "closed_version": engine.index.contract.version}


# ---------------------------------------------------------------------------
# 单轮回放
# ---------------------------------------------------------------------------


@router.get("/turns/{turn_id}")
async def replay_turn(turn_id: str, request: Request, _: str = Depends(ops_user)) -> dict[str, Any]:
    """一轮的完整留痕。不含结果行与数值，只含决定、意图、展开 SQL、结果指纹与当时的口径依据。"""
    async with _engine(request).deps.app_pool.connection() as conn:
        cur = await conn.execute(
            """
            SELECT q.user_id, q.conversation_id, q.asked_at, q.question, q.business_line,
                   q.contract_version, q.prompt_version, q.model, q.parser, q.candidates,
                   q.decision, q.resolved_time, q.expanded_sql, q.row_count, q.truncated,
                   q.suppressed_rows, q.result_fingerprint, q.status, q.refuse_reason,
                   q.error_code, q.latency_ms, q.evidence,
                   f.rating, f.comment, t.category, t.note, t.state, t.change_ref,
                   t.eval_case_id, t.closed_version,
                   q.ticket, q.resumed_from, q.detail, q.steps
            FROM qa_trace q
            LEFT JOIN qa_feedback f ON f.turn_id = q.turn_id
            LEFT JOIN error_triage t ON t.turn_id = q.turn_id
            WHERE q.turn_id = %s
            """,
            (turn_id,),
        )
        r = await cur.fetchone()
        if r is None:
            raise ApiError(404, "not_found", "没有这一轮")
        # 同一次提问（含澄清往返）的全部轮次，按时间排序
        siblings: list[tuple[Any, ...]] = []
        if r[30] is not None:
            cur = await conn.execute(
                "SELECT turn_id, asked_at, status, error_code FROM qa_trace "
                "WHERE ticket = %s ORDER BY asked_at",
                (r[30],),
            )
            siblings = await cur.fetchall()
    body: dict[str, Any] = json.loads(
        json.dumps(
            {
                "turn_id": turn_id,
                "user_id": r[0],
                "conversation_id": r[1],
                "asked_at": r[2].isoformat(),
                "question": r[3],
                "business_line": r[4],
                "contract_version": r[5],
                "prompt_version": r[6],
                "model": r[7],
                "parser": r[8],
                "candidates": r[9],
                "decision": r[10],
                "resolved_time": r[11],
                "expanded_sql": r[12],
                "row_count": r[13],
                "truncated": r[14],
                "suppressed_rows": r[15],
                "result_fingerprint": r[16],
                "status": r[17],
                "refuse_reason": r[18],
                "error_code": r[19],
                "latency_ms": r[20],
                "evidence": r[21],
                "ticket": r[30],
                "resumed_from": r[31],
                "detail": r[32],
                "steps": r[33],
                "ticket_turns": [
                    {"turn_id": t, "asked_at": a, "status": st, "error_code": ec}
                    for t, a, st, ec in siblings
                ],
                "feedback": {"rating": r[22], "comment": r[23]} if r[22] else None,
                "triage": {
                    "category": r[24],
                    "note": r[25],
                    "state": r[26],
                    "change_ref": r[27],
                    "eval_case_id": r[28],
                    "closed_version": r[29],
                }
                if r[24]
                else None,
            },
            ensure_ascii=False,
            default=str,
        )
    )
    return body
