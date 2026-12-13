"""对外接口，依据 spec/03-contracts.md 4.1。

身份：请求头 `X-Askdata-User` 带用户 ID，由身份目录校验。这是演示实现，真实环境由企业
单点登录在网关处换成用户 ID，接口其余部分不变。查不到的用户一律 401，没有游客身份。
错误统一为 `{code, message}`。
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

import structlog
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from askdata.api.engine import Engine
from askdata.api.payload import ERROR_MESSAGES, to_json_value, turn_payload
from askdata.graph.runner import StageCallback, TurnResult
from askdata.intent.timeres import DEFAULT_CALENDAR
from askdata.security.builder import SecurityError, build_context
from askdata.security.identity import FileDirectory, IdentityError

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/v1", tags=["askdata"])

USER_HEADER = "X-Askdata-User"


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        self.status, self.code, self.message = status, code, message


async def api_error_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, ApiError):
        raise exc
    return JSONResponse(status_code=exc.status, content={"code": exc.code, "message": exc.message})


def _engine(request: Request) -> Engine:
    engine: Engine = request.app.state.engine
    return engine


def current_user(request: Request) -> str:
    user_id = request.headers.get(USER_HEADER, "")
    try:
        build_context(user_id, _engine(request).directory, _engine(request).index.contract)
    except (IdentityError, SecurityError) as exc:
        raise ApiError(401, "unauthorized", "用户身份无效") from exc
    return user_id


# ---------------------------------------------------------------------------
# 提问与澄清（SSE）
# ---------------------------------------------------------------------------


class AskBody(BaseModel):
    conversation_id: str | None = Field(default=None, max_length=64)
    question: str = Field(min_length=1, max_length=500)


class ClarifyBody(BaseModel):
    option_member: str = Field(min_length=1, max_length=64)


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _stage_event(
    engine: Engine, node: str, update: dict[str, Any]
) -> tuple[str, dict[str, Any]] | None:
    index = engine.index
    if node == "map" and "cs" in update:
        cs = update["cs"]
        line = cs.decision.line
        return "mapped", {
            "line": index.contract.line(line).title if line else None,
            "metrics": [index.measures[c.name].title for c in cs.metrics[:3]],
            "dimensions": [index.dimensions[(c.line, c.name)].title for c in cs.dimensions[:3]],
            "ambiguous": bool(cs.ambiguities),
        }
    if node == "compile" and "compiled" in update:
        return "compiled", {"sql": update["compiled"].sql}
    return None


async def _stream(
    engine: Engine,
    conversation_id: str,
    start: Callable[[StageCallback], Awaitable[TurnResult]],
) -> AsyncIterator[str]:
    """一轮的事件流。轮次在独立任务里跑完，客户端中途断开不会让留痕写一半。"""
    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()

    async def on_stage(node: str, update: dict[str, Any]) -> None:
        event = _stage_event(engine, node, update)
        if event is not None:
            await queue.put((event[0], {"conversation_id": conversation_id, **event[1]}))

    async def worker() -> None:
        try:
            result = await start(on_stage)
            await queue.put(turn_payload(result, conversation_id))
        except Exception:
            log.exception("turn_failed")
            await queue.put(
                (
                    "error",
                    {
                        "conversation_id": conversation_id,
                        "status": "error",
                        "error": {
                            "code": "internal",
                            "message": ERROR_MESSAGES.get("internal", "系统出错了，请稍后重试"),
                        },
                    },
                )
            )
        finally:
            await queue.put(None)

    task = asyncio.create_task(worker())
    try:
        while (item := await queue.get()) is not None:
            yield _sse(*item)
    finally:
        # 不取消任务：让它写完留痕。持有引用避免被回收
        task.add_done_callback(lambda _t: None)


def _now() -> datetime:
    return datetime.now(tz=ZoneInfo(DEFAULT_CALENDAR.tz))


async def _check_conversation(engine: Engine, conversation_id: str, user_id: str) -> None:
    """已有会话只能由它的主人续问，否则会话里上一轮的意图会泄露给别人。"""
    async with engine.deps.app_pool.connection() as conn:
        cur = await conn.execute(
            "SELECT user_id FROM qa_conversation WHERE conversation_id = %s", (conversation_id,)
        )
        row = await cur.fetchone()
    if row is not None and row[0] != user_id:
        raise ApiError(403, "forbidden", "该会话不属于当前用户")


_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


@router.post("/ask")
async def ask(
    body: AskBody, request: Request, user_id: str = Depends(current_user)
) -> StreamingResponse:
    engine = _engine(request)
    conversation_id = body.conversation_id or str(uuid.uuid4())
    await _check_conversation(engine, conversation_id, user_id)

    def start(on_stage: StageCallback) -> Awaitable[TurnResult]:
        return engine.runner.ask(
            body.question,
            conversation_id=conversation_id,
            user_id=user_id,
            as_of=_now(),
            on_stage=on_stage,
        )

    return StreamingResponse(
        _stream(engine, conversation_id, start),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.post("/ask/{ticket}/clarify")
async def clarify(
    ticket: str, body: ClarifyBody, request: Request, user_id: str = Depends(current_user)
) -> StreamingResponse:
    engine = _engine(request)
    pending = await engine.runner.pending(ticket)
    if pending is None or pending.user_id != user_id:
        raise ApiError(404, "not_found", "没有等待回答的澄清")
    if body.option_member not in pending.option_members:
        raise ApiError(422, "invalid_choice", "所选项不在给出的选项内")

    def start(on_stage: StageCallback) -> Awaitable[TurnResult]:
        return engine.runner.resume(ticket, body.option_member, on_stage=on_stage)

    return StreamingResponse(
        _stream(engine, pending.conversation_id, start),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


# ---------------------------------------------------------------------------
# 反馈、回放、清单
# ---------------------------------------------------------------------------


class FeedbackBody(BaseModel):
    turn_id: str = Field(min_length=1, max_length=64)
    rating: Literal["correct", "wrong", "unclear"]
    comment: str | None = Field(default=None, max_length=500)


@router.post("/feedback")
async def feedback(
    body: FeedbackBody, request: Request, user_id: str = Depends(current_user)
) -> dict[str, bool]:
    engine = _engine(request)
    # 自由文本入库前同样脱敏
    comment = engine.deps.masker.mask(body.comment).text if body.comment else None
    async with engine.deps.app_pool.connection() as conn:
        cur = await conn.execute(
            "SELECT user_id, status, question, evidence FROM qa_trace WHERE turn_id = %s",
            (body.turn_id,),
        )
        row = await cur.fetchone()
        if row is None or row[0] != user_id:
            raise ApiError(404, "not_found", "没有这一轮")
        await conn.execute(
            """
            INSERT INTO qa_feedback (turn_id, user_id, rating, comment) VALUES (%s, %s, %s, %s)
            ON CONFLICT (turn_id) DO UPDATE
            SET rating = EXCLUDED.rating, comment = EXCLUDED.comment, created_at = now()
            """,
            (body.turn_id, user_id, body.rating, comment),
        )
        # 候选示例：只有用户标记正确且该轮 answered 才入库，状态 pending，不自动生效
        if body.rating == "correct" and row[1] == "answered" and row[3] is not None:
            await conn.execute(
                """
                INSERT INTO example_candidate (turn_id, question, intent, state)
                SELECT %s, %s, %s::jsonb, 'pending'
                WHERE NOT EXISTS (SELECT 1 FROM example_candidate WHERE turn_id = %s)
                """,
                (
                    body.turn_id,
                    row[2],
                    json.dumps(row[3]["intent"], ensure_ascii=False),
                    body.turn_id,
                ),
            )
    return {"ok": True}


@router.get("/turns/{turn_id}")
async def get_turn(
    turn_id: str, request: Request, user_id: str = Depends(current_user)
) -> dict[str, Any]:
    """回放一轮：返回当时存下的依据。口径描述与负责人是当时合同版本的，不随合同升版变化。"""
    engine = _engine(request)
    async with engine.deps.app_pool.connection() as conn:
        cur = await conn.execute(
            """
            SELECT user_id, conversation_id, asked_at, question, status, refuse_reason,
                   error_code, contract_version, evidence
            FROM qa_trace WHERE turn_id = %s
            """,
            (turn_id,),
        )
        row = await cur.fetchone()
    if row is None or row[0] != user_id:
        raise ApiError(404, "not_found", "没有这一轮")
    return {
        "turn_id": turn_id,
        "conversation_id": row[1],
        "asked_at": row[2].isoformat(),
        "question": row[3],
        "status": row[4],
        "refuse_reason": row[5],
        "error_code": row[6],
        "contract_version": row[7],
        "evidence": row[8],
    }


@router.get("/catalog")
async def catalog(request: Request, user_id: str = Depends(current_user)) -> dict[str, Any]:
    """当前用户可问的业务线、指标与维度，按安全上下文裁剪。"""
    engine = _engine(request)
    contract = engine.index.contract
    sec = build_context(user_id, engine.directory, contract)
    lines = []
    for line in contract.lines:
        measures = [
            {"name": m.name, "title": m.title, "description": m.description}
            for m in line.measures
            if sec.visible_measures is None or m.name in sec.visible_measures
        ]
        dims = [
            {"name": d.name, "title": d.title}
            for d in line.dimensions
            if sec.visible_dimensions is None or (line.line, d.name) in sec.visible_dimensions
        ]
        if measures:
            lines.append(
                {"line": line.line, "title": line.title, "measures": measures, "dimensions": dims}
            )
    group = contract.policy.group(sec.group).title if sec.group else None
    return to_json_value({"user_id": user_id, "group": group, "lines": lines})  # type: ignore[no-any-return]


@router.get("/demo/users")
async def demo_users(request: Request) -> dict[str, Any]:
    """演示用：列出身份目录里的用户，供前端切换身份。真实环境不提供这个接口。"""
    directory = _engine(request).directory
    if not isinstance(directory, FileDirectory):
        raise ApiError(404, "not_found", "该环境不提供演示身份")
    contract = _engine(request).index.contract
    users = []
    for uid in directory.user_ids():
        sec = build_context(uid, directory, contract)
        group = contract.policy.group(sec.group) if sec.group else None
        users.append(
            {
                "user_id": uid,
                "group": group.title if group else None,
                "roles": list(directory.lookup(uid).roles),
            }
        )
    return {"users": users}
