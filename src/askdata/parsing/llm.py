"""模型调用：一次温度 0、严格结构化输出的请求，产出 Decision。

依据 spec/modules/M3-意图决策.md 的预算：单次超时 15 秒，超时或错误直接抛出，不在这里重试。
「校验不通过时重生成一次」由编排层（T15）决定，这里每次调用只发一个请求。

服务接口是 OpenAI 兼容的 /chat/completions，用 response_format=json_schema（strict）。
`thinking` 关闭：结构化输出已把答案空间收窄到枚举，思考只会把单次耗时从约 1 秒拉到数秒。
"""

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import ValidationError

from askdata.app.settings import Settings
from askdata.contract.index import ContractIndex
from askdata.intent.models import Decision
from askdata.intent.timeres import DEFAULT_CALENDAR, CompanyCalendar
from askdata.mapping.candidates import CandidateSet
from askdata.parsing.prompt import PROMPT_VERSION, RetryNote, build_messages
from askdata.parsing.schema import SchemaScope, build_schema, build_scope


@dataclass(frozen=True)
class LlmCall:
    """一次模型调用的留痕。请求体不含密钥（密钥只在请求头里）。

    messages 是实际发出的消息；Schema 体积大且可由合同与候选复现，只留摘要。
    用量以服务返回的 usage 原样保留，缺失时 token 数为 None（未知），不当作 0。
    失败的调用 error 非空，response_text 是服务返回的错误体或空。
    """

    model: str
    prompt_version: str
    started_at: datetime
    messages: list[dict[str, str]]
    schema_sha256: str
    response_text: str
    usage: dict[str, Any] | None
    prompt_tokens: int | None
    completion_tokens: int | None
    latency_ms: float
    error: str | None = None


class LlmError(Exception):
    """模型服务不可用、超时或返回了非成功状态。携带这次失败的调用记录。"""

    def __init__(self, message: str, call: LlmCall) -> None:
        super().__init__(message)
        self.call = call


class LlmOutputError(Exception):
    """模型返回的内容不是合法的 Decision，或澄清选项与成员不对应。携带原文与这次调用。"""

    def __init__(self, message: str, raw: str) -> None:
        super().__init__(message)
        self.raw = raw
        # 解析发生在调用之后，由调用方（generate_*）补上
        self.call: LlmCall | None = None


@dataclass(frozen=True)
class LlmOutcome:
    decision: Decision
    call: LlmCall
    scope: SchemaScope


class LlmClient:
    def __init__(self, settings: Settings) -> None:
        self._url = settings.llm_base_url.rstrip("/") + "/chat/completions"
        self._key = settings.llm_api_key.get_secret_value()
        self._model = settings.llm_model
        self._timeout = settings.llm_timeout_s

    @property
    def model(self) -> str:
        return self._model

    async def complete(
        self,
        messages: list[dict[str, str]],
        schema: dict[str, Any],
        prompt_version: str = PROMPT_VERSION,
    ) -> LlmCall:
        body: dict[str, Any] = {
            "model": self._model,
            "temperature": 0,
            "thinking": {"type": "disabled"},
            "messages": messages,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "decision", "strict": True, "schema": schema},
            },
        }
        started_at = datetime.now(tz=UTC)
        started = time.perf_counter()
        digest = hashlib.sha256(
            json.dumps(schema, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()

        def record(
            text: str,
            usage: dict[str, Any] | None = None,
            error: str | None = None,
        ) -> LlmCall:
            return LlmCall(
                model=self._model,
                prompt_version=prompt_version,
                started_at=started_at,
                messages=messages,
                schema_sha256=digest,
                response_text=text,
                usage=usage,
                prompt_tokens=_count(usage, "prompt_tokens"),
                completion_tokens=_count(usage, "completion_tokens"),
                latency_ms=round((time.perf_counter() - started) * 1000, 1),
                error=error,
            )

        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(
                    self._url, json=body, headers={"Authorization": f"Bearer {self._key}"}
                )
        except httpx.HTTPError as exc:
            message = f"模型调用失败：{type(exc).__name__}"
            raise LlmError(message, record("", error=message)) from exc
        if resp.status_code != 200:
            message = f"模型服务返回 {resp.status_code}：{resp.text[:300]}"
            raise LlmError(message, record(resp.text[:2000], error=message))
        data = resp.json()
        usage = data.get("usage")
        return record(
            data["choices"][0]["message"]["content"] or "",
            usage if isinstance(usage, dict) else None,
        )


def _count(usage: dict[str, Any] | None, key: str) -> int | None:
    value = usage.get(key) if usage else None
    return int(value) if value is not None else None


def parse_decision(raw: str, scope: SchemaScope) -> Decision:
    try:
        decision = Decision.model_validate_json(raw)
    except ValidationError as exc:
        raise LlmOutputError(f"输出不是合法的 Decision：{exc.error_count()} 处错误", raw) from exc
    if not scope.metrics and decision.kind != "refuse":
        raise LlmOutputError("没有候选指标时只能拒答", raw)
    clarification = decision.clarification
    if clarification is not None:
        for option, member in zip(clarification.options, clarification.option_members, strict=True):
            if scope.titles.get(member) != option:
                raise LlmOutputError(f"澄清选项「{option}」与成员 {member} 的合同标题不一致", raw)
    return decision


async def generate_decision(
    client: LlmClient,
    question: str,
    cs: CandidateSet,
    index: ContractIndex,
    as_of: datetime,
    cal: CompanyCalendar = DEFAULT_CALENDAR,
    retry: RetryNote | None = None,
    clarified: tuple[str, ...] = (),
) -> LlmOutcome:
    """调用一次模型。没有候选指标时 Schema 只允许拒答，由模型判断拒答原因。"""
    scope = build_scope(cs, index)
    schema = build_schema(scope)
    messages = build_messages(question, cs, scope, index, as_of, cal, retry, clarified)
    call = await client.complete(messages, schema)
    try:
        decision = parse_decision(call.response_text, scope)
    except LlmOutputError as exc:
        exc.call = call
        raise
    return LlmOutcome(decision, call, scope)
