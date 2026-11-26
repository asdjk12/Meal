"""保质期估算：入库时没填保质期，就按 入库日期 + 这种食材大概能放几天 自动算。

"能放几天"先查保质期表（ShelfLifeBook）；表里没有的食材，一次性把它们都发给 LLM 估算，
结果记进表里，下次同名食材直接查表，不再问 LLM。
LLM 调用失败不影响入库：那几样食材的保质期留空，也不记进表，下次入库时再问。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable, Iterable

from . import config
from .database import ShelfLifeBook
from .database.shelf_life import MAX_DAYS, STORAGES
from .deepseek_client import DeepSeekError, chat_json

log = logging.getLogger("meal.shelf_life")


@dataclass
class Estimate:
    days: int
    storage: str | None


# 名称列表 -> {名称: 估算}；估不出来的名称不出现在结果里
Estimator = Callable[[list[str]], dict[str, Estimate]]


_SYSTEM = f"""你是食品保存专家。用户会给出一组家庭厨房里的食材名称，请估计每种食材从买回家（新鲜状态）起，
按家庭最常见的保存方式能放多少天。

- 需要冷藏的按冷藏算（如鲜肉、牛奶、绿叶菜），通常常温放的按常温算（如土豆、大米、盐）；
- 给保守一点的整数天数，范围 1 到 {MAX_DAYS}；
- storage 是 {"/".join(STORAGES)} 之一；
- name 必须和输入完全一致，不要改写、不要合并、不要遗漏。

只输出 JSON：{{"items": [{{"name": "鸡蛋", "days": 30, "storage": "冷藏"}}]}}"""


def estimate_with_llm(names: list[str]) -> dict[str, Estimate]:
    """一次请求估算多种食材。模型返回的坏条目直接丢弃。"""
    if not names:
        return {}
    result = chat_json(
        [{"role": "system", "content": _SYSTEM},
         {"role": "user", "content": "\n".join(names)}],
        model=config.SHELF_LIFE_MODEL, thinking=False,
    )
    wanted = set(names)
    out: dict[str, Estimate] = {}
    for raw in (result.get("items") if isinstance(result, dict) else None) or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        days = _to_days(raw.get("days"))
        if name in wanted and days is not None:
            storage = raw.get("storage") if raw.get("storage") in STORAGES else None
            out[name] = Estimate(days, storage)
    return out


def shelf_life_days(book: ShelfLifeBook, names: Iterable[str],
                    estimator: Estimator = estimate_with_llm) -> dict[str, int]:
    """返回 {名称: 天数}。先查表，表里没有的交给 estimator 并记进表。估不出来的不在结果里。"""
    names = list(dict.fromkeys(n.strip() for n in names if n and n.strip()))
    known = {n: r.days for n, r in book.get_many(names).items()}
    missing = [n for n in names if n not in known]
    if not missing:
        return known

    try:
        estimates = estimator(missing)
    except DeepSeekError as e:
        log.warning("保质期估算失败，%s 先不填保质期：%s", "、".join(missing), e)
        return known

    for name, est in estimates.items():
        if name not in missing:
            continue
        try:
            row = book.add_estimate(name, est.days, est.storage)
        except ValueError as e:
            log.warning("保质期估算结果不合法（%s）：%s", name, e)
            continue
        if row is not None:
            known[name] = row.days
    return known


def fill_expiry(items: list[dict[str, Any]], book: ShelfLifeBook,
                estimator: Estimator = estimate_with_llm,
                today: date | None = None) -> list[str]:
    """给没有 expires_at 的条目填上 今天 + 天数（原地修改）。返回被自动填了保质期的名称。"""
    today = today or date.today()
    todo = [i for i in items if not i.get("expires_at") and str(i.get("name") or "").strip()]
    if not todo:
        return []
    days = shelf_life_days(book, (i["name"] for i in todo), estimator)
    filled = []
    for item in todo:
        d = days.get(item["name"].strip())
        if d is not None:
            item["expires_at"] = today + timedelta(days=d)
            filled.append(item["name"].strip())
    return filled


def _to_days(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or not 1 <= f <= MAX_DAYS:
        return None
    return int(round(f))
