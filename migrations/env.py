"""Alembic 环境。只管理业务库 askdata_app；样例数仓不在迁移范围内（见 db/dw）。

连接串取自服务同一份配置（ASKDATA_APP_DSN），避免两处维护。
迁移使用 SQLAlchemy 的 psycopg 驱动，因此把 postgresql:// 改写为 postgresql+psycopg://。
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from askdata.app.settings import Settings

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 迁移全部手写 SQL，不使用 ORM 元数据，因此不开启 autogenerate
target_metadata = None


def _database_url() -> str:
    dsn = Settings().app_dsn.get_secret_value()
    return dsn.replace("postgresql://", "postgresql+psycopg://", 1)


def run_migrations_offline() -> None:
    """离线模式：只输出 SQL，不连接数据库。"""
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_database_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
