"""仓库类工具共用的类型和错误转换。"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from typing import Iterator, Literal

from pydantic import BaseModel, Field
from sqlalchemy.exc import OperationalError

from ...database.pantry import days_left
from ...ingredients import CATEGORIES
from ..base import FatalToolError, ToolError

Category = Literal[tuple(CATEGORIES)]  # type: ignore[valid-type]

DB_DOWN = "连不上食材数据库，先启动 PostgreSQL：docker compose up -d"


@contextmanager
def pantry_errors() -> Iterator[None]:
    """数据库连不上 → 中止整个对话；参数不合法（仓库层的 ValueError）→ 告诉模型，让它改参数。"""
    try:
        yield
    except OperationalError as e:
        raise FatalToolError(DB_DOWN) from e
    except ValueError as e:
        raise ToolError(str(e)) from e


class Batch(BaseModel):
    """仓库里的一批食材。id 用于修改 / 删除。"""

    id: int
    name: str
    quantity: float | None = Field(description="数量；null = 有但数量未知")
    unit: str | None
    category: str
    expires_at: date | None
    days_left: int | None = Field(description="距保质期还有几天；负数 = 已过期；null = 没记保质期")
    note: str | None = None

    @classmethod
    def from_item(cls, item) -> "Batch":
        return cls(id=item.id, name=item.name, quantity=item.quantity, unit=item.unit,
                   category=item.category, expires_at=item.expires_at,
                   days_left=days_left(item.expires_at), note=item.note)
