"""模型调用：一次温度 0、严格结构化输出的请求，产出 Decision。

依据 spec/modules/M3-意图决策.md 的预算：单次超时 15 秒，超时或错误直接抛出，不在这里重试。
「校验不通过时重生成一次」由编排层（T15）决定，这里每次调用只发一个请求。

服务接口是 OpenAI 兼容的 /chat/completions，用 response_format=json_schema（strict）。
`thinking` 关闭：结构化输出已把答案空间收窄到枚举，思考只会把单次耗时从约 1 秒拉到数秒。
"""

import time
from dataclasses import dataclass
from datetime import datetime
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


class LlmError(Exception):
    """模型服务不可用、超时或返回了非成功状态。"""


class LlmOutputError(Exception):
    """模型返回的内容不是合法的 Decision，或澄清选项与成员不对应。携带原文供留痕。"""

    def __init__(self, message: str, raw: str) -> None:
        super().__init__(message)
        self.raw = raw


@dataclass(frozen=True)
class LlmCall:
    """一次模型调用的留痕。请求体不含密钥（密钥只在请求头里）。"""

    model: str
    prompt_version: str
    request: dict[str, Any]
    response_text: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: float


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
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(
                    self._url, json=body, headers={"Authorization": f"Bearer {self._key}"}
                )
        except httpx.HTTPError as exc:
            raise LlmError(f"模型调用失败：{type(exc).__name__}") from exc
        latency = (time.perf_counter() - started) * 1000
        if resp.status_code != 200:
            raise LlmError(f"模型服务返回 {resp.status_code}：{resp.text[:300]}")
        data = resp.json()
        usage = data.get("usage", {})
        return LlmCall(
            model=self._model,
            prompt_version=prompt_version,
            request=body,
            response_text=data["choices"][0]["message"]["content"] or "",
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
            latency_ms=round(latency, 1),
        )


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
    return LlmOutcome(parse_decision(call.response_text, scope), call, scope)
