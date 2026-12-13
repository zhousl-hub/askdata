"""运行配置。全部来自环境变量或项目根目录的 .env，没有内置默认连接串。"""

from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ASKDATA_",
        env_file=".env",
        # .env 里还有造数用的 owner 连接串与 psql 脚本用的 ssh 配置，不属于服务运行配置
        extra="ignore",
    )

    # 数仓只读账号 askdata_dw_ro，Agent 查询数仓的唯一入口。SecretStr 保证 repr 与日志里不出现密码
    dw_dsn: SecretStr
    # 业务库账号 askdata_app，不具备连数仓的权限
    app_dsn: SecretStr
    # 数仓连接上的 statement_timeout（毫秒），规格为 30 秒
    dw_statement_timeout_ms: int = Field(gt=0)

    # 向量化服务，OpenAI 兼容的 /embeddings 接口。只发送合同元数据与用户问题，不发送数仓数据
    embedding_base_url: str
    embedding_api_key: SecretStr
    embedding_model: str
    # 向量维度，必须与 term_vector.embedding 的列定义一致
    embedding_dimensions: int = Field(gt=0)

    # 意图生成用的大模型，OpenAI 兼容的 /chat/completions 接口，只发送问题与合同元数据
    llm_base_url: str
    llm_api_key: SecretStr
    llm_model: str
    # 单次调用超时（秒），规格为 15 秒，超时按 error 终止，不重试
    llm_timeout_s: float = Field(gt=0)

    # 身份目录文件（演示实现）。真实环境由企业身份系统提供，见 security/identity.py
    identity_file: Path
