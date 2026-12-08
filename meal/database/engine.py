"""数据库连接。

默认连 PostgreSQL（config.DATABASE_URL，见根目录 docker-compose.yml）。
表在第一次连接时自动创建（create_all），目前不做迁移；以后改表结构再引入 Alembic（放在 database/migrations/）。
"""

from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

from .. import config
from .models import Base


def make_engine(url: str | None = None) -> Engine:
    url = url or config.DATABASE_URL
    if url in ("sqlite://", "sqlite+pysqlite://") or (url.startswith("sqlite") and ":memory:" in url):
        # 内存 SQLite：所有连接共用一个，否则每个连接都是一个空库
        engine = create_engine(url, connect_args={"check_same_thread": False}, poolclass=StaticPool)
    else:
        # connect_timeout：数据库没启动时有的 Windows 机器上连接会一直挂着，几秒后报错转成 503
        connect_args = {"connect_timeout": config.DB_CONNECT_TIMEOUT} if url.startswith("postgresql") else {}
        engine = create_engine(url, pool_pre_ping=True, connect_args=connect_args)
    Base.metadata.create_all(engine)
    return engine
