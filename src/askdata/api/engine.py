"""问数引擎的装配：合同、索引、映射器、模型客户端、编排与身份目录。

服务启动时装配一次，请求之间共用。依赖任何一项失败都让启动失败，不降级运行。
"""

from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path

import psycopg
from fastapi import FastAPI

from askdata.app.db import Pools
from askdata.app.settings import Settings
from askdata.contract.__main__ import DEFAULT_ROOT
from askdata.contract.index import ContractIndex
from askdata.contract.loader import load_contract
from askdata.graph.checkpoint import open_checkpointer
from askdata.graph.runner import TurnRunner
from askdata.graph.state import Deps
from askdata.mapping.embedding import EmbeddingClient
from askdata.mapping.mapper import Mapper
from askdata.mapping.values import ValueDictionary
from askdata.parsing.llm import LlmClient
from askdata.security.identity import FileDirectory, IdentityDirectory
from askdata.store.masking import Masker, load_dealer_names


@dataclass(frozen=True)
class Engine:
    index: ContractIndex
    deps: Deps
    runner: TurnRunner
    directory: IdentityDirectory


async def build_engine(
    settings: Settings,
    pools: Pools,
    stack: AsyncExitStack,
    contract_root: Path = DEFAULT_ROOT,
) -> Engine:
    contract = load_contract(contract_root)
    index = ContractIndex.build(contract)
    with psycopg.connect(settings.app_dsn.get_secret_value()) as conn:
        dictionary = ValueDictionary.load(conn)
    directory = FileDirectory.load(settings.identity_file)
    masker = Masker(await load_dealer_names(pools.dw))
    deps = Deps(
        index,
        Mapper(contract, dictionary, EmbeddingClient(settings), pools.app),
        LlmClient(settings),
        dictionary,
        pools.app,
        pools.dw,
        directory,
        masker,
    )
    checkpointer = await stack.enter_async_context(
        open_checkpointer(settings.app_dsn.get_secret_value())
    )
    return Engine(index, deps, TurnRunner(deps, checkpointer), directory)


def attach(app: FastAPI, engine: Engine) -> None:
    app.state.engine = engine
