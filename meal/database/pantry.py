"""食材仓库：增删改查 + 按"先过期先用"消耗。

一行 = 一批食材（名称 + 数量 + 单位 + 保质期）：
- 入库：名称、单位、保质期都相同的批次直接累加数量，否则新开一批。
- 消耗：按保质期从近到远扣减同名同单位的批次，扣到 0 的批次自动删除。
- 汇总：按 名称+单位 合并，给后续推荐用。
不做单位换算（斤 和 克 分开记）。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Iterable

from sqlalchemy import case, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from ..ingredients import CATEGORIES, Ingredient
from .engine import make_engine
from .models import PantryItem

SOURCES = ("text", "image", "manual")
EDITABLE_FIELDS = ("name", "quantity", "unit", "category", "expires_at", "note")
_EPS = 1e-9


def item_to_dict(item: PantryItem, today: date | None = None) -> dict[str, Any]:
    return {
        "id": item.id,
        "name": item.name,
        "quantity": item.quantity,
        "unit": item.unit,
        "category": item.category,
        "expires_at": item.expires_at.isoformat() if item.expires_at else None,
        "days_left": days_left(item.expires_at, today),
        "source": item.source,
        "note": item.note,
        "added_at": _iso(item.added_at),
        "updated_at": _iso(item.updated_at),
    }


def days_left(expires_at: date | None, today: date | None = None) -> int | None:
    """距离保质期还有几天；负数表示已过期。"""
    if expires_at is None:
        return None
    return (expires_at - (today or date.today())).days


class Pantry:
    def __init__(self, engine: Engine | str | None = None):
        self.engine = engine if isinstance(engine, Engine) else make_engine(engine)

    def _session(self) -> Session:
        # expire_on_commit=False：提交后对象仍可读，方便直接转 dict 返回
        return Session(self.engine, expire_on_commit=False)

    # ---------- 入库 ----------

    def add(self, name: str, quantity: float | None = None, unit: str | None = None,
            category: str = "其他", expires_at: str | date | None = None,
            source: str = "manual", note: str | None = None) -> PantryItem:
        name, unit = _clean_name(name), _clean_str(unit)
        quantity, expires = _clean_qty(quantity), _clean_date(expires_at)
        category = category if category in CATEGORIES else "其他"
        source = source if source in SOURCES else "manual"

        with self._session() as s, s.begin():
            item = s.scalars(
                select(PantryItem)
                .where(PantryItem.name == name, _eq(PantryItem.unit, unit),
                       _eq(PantryItem.expires_at, expires))
                .order_by(PantryItem.id).limit(1).with_for_update()
            ).first()
            if item is None:
                item = PantryItem(name=name, quantity=quantity, unit=unit, category=category,
                                  expires_at=expires, source=source, note=_clean_str(note))
                s.add(item)
            else:
                # 同一批次：两边数量都已知才相加；任一边未知，结果也是未知
                item.quantity = (item.quantity + quantity
                                 if item.quantity is not None and quantity is not None else None)
            s.flush()
            s.refresh(item)
        return item

    def add_ingredients(self, items: Iterable[Ingredient], source: str = "manual",
                        expires_at: str | date | None = None) -> list[PantryItem]:
        """把图片识别 / 文字解析出的 Ingredient 列表直接入库。"""
        return [self.add(i.name, i.quantity, i.unit, i.category, expires_at, source) for i in items]

    # ---------- 查询 ----------

    def get(self, item_id: int) -> PantryItem | None:
        with self._session() as s:
            return s.get(PantryItem, item_id)

    def list(self, category: str | None = None, name: str | None = None) -> list[PantryItem]:
        """按保质期从近到远排序，没填保质期的排最后。name 为模糊匹配。"""
        q = select(PantryItem)
        if category:
            q = q.where(PantryItem.category == category)
        if name and name.strip():
            q = q.where(PantryItem.name.contains(name.strip(), autoescape=True))
        q = q.order_by(PantryItem.expires_at.asc().nulls_last(), PantryItem.name, PantryItem.id)
        with self._session() as s:
            return list(s.scalars(q))

    def expiring(self, within_days: int = 3, today: date | None = None) -> list[PantryItem]:
        """已过期或 within_days 天内过期的批次。"""
        today = today or date.today()
        return [i for i in self.list()
                if i.expires_at is not None and days_left(i.expires_at, today) <= within_days]

    def summary(self, today: date | None = None) -> list[dict[str, Any]]:
        """按 名称+单位 汇总库存。只要有一批数量未知，汇总数量就是 None。"""
        q = (
            select(
                PantryItem.name, PantryItem.unit,
                func.min(PantryItem.category).label("category"),
                case((func.count(PantryItem.quantity) == func.count(), func.sum(PantryItem.quantity)),
                     else_=None).label("quantity"),
                func.min(PantryItem.expires_at).label("earliest_expiry"),
                func.count().label("batches"),
            )
            .group_by(PantryItem.name, PantryItem.unit)
            .order_by(func.min(PantryItem.expires_at).asc().nulls_last(), PantryItem.name)
        )
        with self._session() as s:
            rows = s.execute(q).all()
        return [{
            "name": r.name, "unit": r.unit, "category": r.category,
            "quantity": float(r.quantity) if r.quantity is not None else None,
            "earliest_expiry": _iso(r.earliest_expiry),
            "days_left": days_left(_as_date(r.earliest_expiry), today),
            "batches": r.batches,
        } for r in rows]

    def stock(self, category: str | None = None) -> list[dict[str, Any]]:
        """按 名称+单位 汇总库存（给 agent 用），不考虑保质期。

        quantity 为 None 表示至少一批数量未知。按分类、名称排序。
        """
        groups: dict[tuple[str, str | None], list[PantryItem]] = {}
        for item in self.list(category=category):
            groups.setdefault((item.name, item.unit), []).append(item)

        rows = [{
            "name": name, "unit": unit, "category": batches[0].category,
            "quantity": _sum_quantity(batches),
            "notes": list(dict.fromkeys(b.note for b in batches if b.note)),
        } for (name, unit), batches in groups.items()]
        order = {c: i for i, c in enumerate(CATEGORIES)}
        rows.sort(key=lambda r: (order.get(r["category"], len(order)), r["name"], r["unit"] or ""))
        return rows

    # ---------- 修改 / 删除 ----------

    def update(self, item_id: int, **fields: Any) -> PantryItem | None:
        unknown = set(fields) - set(EDITABLE_FIELDS)
        if unknown:
            raise ValueError(f"不能修改字段：{', '.join(sorted(unknown))}")
        cleaners = {"name": _clean_name, "quantity": _clean_qty, "unit": _clean_str,
                    "note": _clean_str, "expires_at": _clean_date, "category": _clean_category}
        fields = {k: cleaners[k](v) for k, v in fields.items()}

        with self._session() as s, s.begin():
            item = s.get(PantryItem, item_id, with_for_update=True)
            if item is None:
                return None
            for k, v in fields.items():
                setattr(item, k, v)
            s.flush()
            s.refresh(item)
        return item

    def delete(self, item_id: int) -> bool:
        with self._session() as s, s.begin():
            item = s.get(PantryItem, item_id)
            if item is None:
                return False
            s.delete(item)
        return True

    def consume(self, name: str, quantity: float | None = None, unit: str | None = None) -> dict[str, Any]:
        """用掉一些食材，先过期的批次先扣。

        quantity 为 None 表示"全部用完"：删掉该名称（指定了 unit 则只删该单位）的所有批次。
        数量未知的批次没法扣减，按数量消耗时跳过它们。
        返回 {"consumed": 实际扣掉的量, "shortage": 还差多少没扣到, "removed": 被删掉的批次 id}。
        """
        name, unit = _clean_name(name), _clean_str(unit)
        q = select(PantryItem).where(PantryItem.name == name)
        if unit is not None:
            q = q.where(PantryItem.unit == unit)
        q = q.order_by(PantryItem.expires_at.asc().nulls_last(), PantryItem.id).with_for_update()

        removed: list[int] = []
        with self._session() as s, s.begin():
            batches = list(s.scalars(q))

            if quantity is None:
                for b in batches:
                    removed.append(b.id)
                    s.delete(b)
                return {"consumed": None, "shortage": 0.0, "removed": removed}

            need = _clean_qty(quantity) or 0.0
            countable = [b for b in batches if b.quantity is not None]
            if unit is None and len({b.unit for b in countable}) > 1:
                raise ValueError(f"{name} 有多种单位的库存，请指定单位")

            left = need
            for b in countable:
                if left <= _EPS:
                    break
                take = min(b.quantity, left)
                left -= take
                if b.quantity - take <= _EPS:
                    removed.append(b.id)
                    s.delete(b)
                else:
                    b.quantity -= take
        left = max(left, 0.0)
        return {"consumed": need - left, "shortage": left, "removed": removed}


# ---------- 内部工具 ----------

def _eq(col, value):
    """value 为 None 时生成 IS NULL，否则 = value。"""
    return col.is_(None) if value is None else col == value


def _sum_quantity(batches: list[PantryItem]) -> float | None:
    """任一批数量未知 = None。"""
    if any(b.quantity is None for b in batches):
        return None
    return float(sum(b.quantity for b in batches))


def _iso(v: Any) -> str | None:
    if v is None:
        return None
    return v.isoformat() if hasattr(v, "isoformat") else str(v)


def _as_date(v: Any) -> date | None:
    if v is None or isinstance(v, date):
        return v
    return date.fromisoformat(str(v))  # SQLite 聚合后可能返回字符串


def _clean_name(v: Any) -> str:
    s = str(v or "").strip()
    if not s:
        raise ValueError("食材名称不能为空")
    if len(s) > 64:
        raise ValueError("食材名称太长（最多 64 字）")
    return s


def _clean_str(v: Any) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _clean_category(v: Any) -> str:
    if v not in CATEGORIES:
        raise ValueError(f"分类必须是：{'/'.join(CATEGORIES)}")
    return v


def _clean_qty(v: Any) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        raise ValueError(f"数量不是数字：{v!r}")
    try:
        q = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"数量不是数字：{v!r}") from None
    if q < 0 or q != q:  # 负数或 NaN
        raise ValueError("数量不能为负数")
    return q


def _clean_date(v: Any) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v).strip())
    except ValueError:
        raise ValueError(f"日期格式应为 YYYY-MM-DD：{v!r}") from None
