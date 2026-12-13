"""编排的状态与依赖。

状态里只放可序列化的对象（数据类、pydantic 模型、基本类型）：澄清中断时整份状态要写进
Postgres checkpointer，恢复后继续使用。连接池、模型客户端等运行时依赖放在 Deps，不进状态。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypedDict

from psycopg_pool import AsyncConnectionPool

from askdata.answer.checks import Finding, QueryResult
from askdata.answer.compose import Answer
from askdata.answer.evidence import Evidence
from askdata.compile.execute import QueryRun
from askdata.compile.models import CompiledQuery
from askdata.contract.index import ContractIndex
from askdata.intent.models import Decision, IntentPatch, PreviousTurn, QueryIntent, ResolvedTime
from askdata.intent.validate import Violation
from askdata.mapping.candidates import CandidateSet
from askdata.mapping.mapper import Mapper
from askdata.mapping.values import ValueDictionary
from askdata.parsing.clarify import ClarifyPlan
from askdata.parsing.llm import LlmClient
from askdata.parsing.prompt import RetryNote
from askdata.parsing.schema import SchemaScope
from askdata.security.identity import IdentityDirectory
from askdata.store.masking import Masker

TurnStatus = Literal["answered", "clarified", "refused", "error"]

# 单轮模型调用上限：意图生成 1 次加校验或预检失败后的重生成 1 次
MAX_LLM_CALLS = 2
# 端到端硬上限（秒）
END_TO_END_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class LlmRecord:
    """一次模型调用的留痕：输出原文与 token 数。请求体不留，含完整 Schema，体积大且可由合同复现。"""

    attempt: int
    model: str
    prompt_version: str
    latency_ms: float
    prompt_tokens: int
    completion_tokens: int
    response_text: str


@dataclass(frozen=True)
class Deps:
    index: ContractIndex
    mapper: Mapper
    llm: LlmClient
    dictionary: ValueDictionary
    # 业务库连接池：留痕与会话
    app_pool: AsyncConnectionPool
    # 数仓只读连接池
    dw_pool: AsyncConnectionPool
    # 身份目录。安全上下文不进状态（不进 checkpoint），每个需要它的节点按用户现算，
    # 这样澄清恢复时用的是当时的最新策略，而不是中断前的快照
    directory: IdentityDirectory
    # 脱敏器。runner 在问题进入编排之前调用一次
    masker: Masker


class TurnState(TypedDict, total=False):
    # 输入。ticket 是一次提问（含其澄清往返）的编号，也是 LangGraph 的 thread_id
    ticket: str
    turn_id: str
    resumed_from: str | None
    conversation_id: str
    user_id: str
    # 脱敏后的问题。整个编排、模型载荷、留痕与 checkpoint 里都只有这一份
    question: str
    # 脱敏命中的类型与次数。非空说明问题里带着个人或经销商标识，首版不做个体查询，直接拒答
    masked: dict[str, int]
    as_of: datetime
    asked_at: datetime
    previous: PreviousTurn | None
    # 追问：模型选的类型（patch、new_question、clarify、refuse）与应用的补丁，留痕用
    follow_kind: str | None
    patch: IntentPatch | None

    # 映射与决策
    cs: CandidateSet
    parser: Literal["rule", "llm"]
    template: str | None
    rule_miss: str | None
    decision: Decision | None
    scope: SchemaScope | None
    llm_calls: list[LlmRecord]
    llm_attempts: int
    retry: RetryNote | None

    # 校验、编译、执行
    intent: QueryIntent
    resolved: ResolvedTime
    violations: list[Violation]
    compiled: CompiledQuery
    run: QueryRun
    result: QueryResult
    findings: list[Finding]
    answer: Answer
    evidence: Evidence

    # 澄清
    plan: ClarifyPlan | None
    clarify_count: int
    # 用户已回答的澄清，形如「问题 用户选择：选项」，随后的模型调用把它们当作硬约束
    clarified: list[str]

    # 终态
    status: TurnStatus | None
    refuse_reason: str | None
    detail: str | None
    error_code: str | None
    timings: dict[str, float]
