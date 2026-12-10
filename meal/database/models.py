"""数据库表定义（SQLAlchemy 2.0）。

只用 PostgreSQL 和 SQLite 都支持的通用类型：正式环境用 PostgreSQL，单元测试用内存 SQLite。
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Date, DateTime, Float, Index, Integer, String, Text, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class PantryItem(Base):
    """仓库里的一批食材。同名食材不同保质期分开存。"""

    __tablename__ = "pantry_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    quantity: Mapped[float | None] = mapped_column(Float)          # None = 数量未知（"几个鸡蛋"）
    unit: Mapped[str | None] = mapped_column(String(16))
    category: Mapped[str] = mapped_column(String(16), default="其他")
    expires_at: Mapped[date | None] = mapped_column(Date)           # 保质期，可空
    source: Mapped[str] = mapped_column(String(16), default="manual")  # text / image / manual
    note: Mapped[str | None] = mapped_column(Text)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("ix_pantry_name_unit", "name", "unit"),
        Index("ix_pantry_expires_at", "expires_at"),
    )


class ShelfLife(Base):
    """保质期表：每种食材从入库起大概能放几天。

    入库时没填保质期，就用 入库日期 + days 作为保质期；表里没有的食材先问 LLM，再记进来。
    source = llm（模型估算）/ manual（用户改过；模型永远不会覆盖它）。
    """

    __tablename__ = "shelf_life"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    days: Mapped[int] = mapped_column(Integer)
    storage: Mapped[str | None] = mapped_column(String(16))           # 常温 / 冷藏 / 冷冻
    source: Mapped[str] = mapped_column(String(16), default="llm")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ProfileEntry(Base):
    """用户画像的一条：长期有效的饮食信息，每次对话都拼进 system prompt。

    kind：
    - restriction：硬约束（过敏、忌口、没有某种厨具），推荐时绝不能违反；
      avoid 是要避开的具体食材名，meal_check 用它在代码里检查（如 对海鲜过敏 → 虾、蟹、贝）；
    - preference：软偏好（口味、饮食目标、几口人、厨艺），只影响怎么选；
    - staple：常备调料（油盐酱醋），不在库存里也默认家里有。
    source = chat（对话里用户确认后记的）/ manual（接口或页面手动加的）。
    """

    __tablename__ = "profile_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(String(100))
    avoid: Mapped[list[str]] = mapped_column(JSON, default=list)
    source: Mapped[str] = mapped_column(String(16), default="chat")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (Index("ix_profile_kind", "kind"),)
