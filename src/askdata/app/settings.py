"""运行配置。全部来自环境变量或项目根目录的 .env，没有内置默认连接串。"""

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
