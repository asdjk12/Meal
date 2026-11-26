"""保质期表的读写（只管数据库，不调用 LLM；估算逻辑在 meal/shelf_life.py）。"""

from __future__ import annotations

from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .engine import make_engine
from .models import ShelfLife

SOURCES = ("llm", "manual")
STORAGES = ("常温", "冷藏", "冷冻")
MAX_DAYS = 3650


def shelf_life_to_dict(row: ShelfLife) -> dict[str, Any]:
    return {
        "name": row.name, "days": row.days, "storage": row.storage, "source": row.source,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


class ShelfLifeBook:
    def __init__(self, engine: Engine | str | None = None):
        self.engine = engine if isinstance(engine, Engine) else make_engine(engine)

    def _session(self) -> Session:
        return Session(self.engine, expire_on_commit=False)

    def get_many(self, names: Iterable[str]) -> dict[str, ShelfLife]:
        names = list(dict.fromkeys(names))
        if not names:
            return {}
        with self._session() as s:
            rows = s.scalars(select(ShelfLife).where(ShelfLife.name.in_(names)))
            return {r.name: r for r in rows}

    def list(self) -> list[ShelfLife]:
        with self._session() as s:
            return list(s.scalars(select(ShelfLife).order_by(ShelfLife.name)))

    def add_estimate(self, name: str, days: int, storage: str | None = None) -> ShelfLife | None:
        """记下 LLM 的估算。表里已经有（比如另一个请求刚写进去，或用户改过）就不覆盖，返回已有的那条。"""
        name, days, storage = _clean_name(name), _clean_days(days), _clean_storage(storage)
        try:
            with self._session() as s, s.begin():
                row = s.get(ShelfLife, name)
                if row is None:
                    row = ShelfLife(name=name, days=days, storage=storage, source="llm")
                    s.add(row)
                    s.flush()
                    s.refresh(row)
                return row
        except IntegrityError:  # 并发：别的请求同时插入了同名食材
            return self.get_many([name]).get(name)

    def set_manual(self, name: str, days: int, storage: str | None = None) -> ShelfLife:
        """用户手动设置，标记为 manual，之后 LLM 不会再改它。"""
        name, days, storage = _clean_name(name), _clean_days(days), _clean_storage(storage)
        with self._session() as s, s.begin():
            row = s.get(ShelfLife, name, with_for_update=True)
            if row is None:
                row = ShelfLife(name=name)
                s.add(row)
            row.days, row.storage, row.source = days, storage, "manual"
            s.flush()
            s.refresh(row)
        return row

    def delete(self, name: str) -> bool:
        with self._session() as s, s.begin():
            row = s.get(ShelfLife, name)
            if row is None:
                return False
            s.delete(row)
        return True


def _clean_name(v: Any) -> str:
    s = str(v or "").strip()
    if not s or len(s) > 64:
        raise ValueError("食材名称不能为空，最多 64 字")
    return s


def _clean_days(v: Any) -> int:
    if isinstance(v, bool):
        raise ValueError(f"天数不是整数：{v!r}")
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"天数不是整数：{v!r}") from None
    if f != f or not f.is_integer() or not 1 <= f <= MAX_DAYS:
        raise ValueError(f"天数必须是 1 到 {MAX_DAYS} 的整数：{v!r}")
    return int(f)


def _clean_storage(v: Any) -> str | None:
    if v is None or v == "":
        return None
    if v not in STORAGES:
        raise ValueError(f"保存方式必须是：{'/'.join(STORAGES)}")
    return v
