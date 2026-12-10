"""meal_check：核对模型想出来的推荐方案（只读）。

菜谱由模型自己生成，但它会编：用库里没有的食材、数量不够、忘了用户过敏。
这些能确定的事交给代码查，模型按返回的问题修改后再提交：生成 → 核对 → 修改。

查什么：
- uses 里的食材库里有没有（名称要和库里一致）、数量够不够（同单位才比）、是不是已经过期；
- 菜名、uses、buy、staples 有没有命中硬约束的 avoid 词；
- 本次要求：只用家里有的（pantry_only）就不能有 buy；限时（max_minutes）就看耗时；
- staples 不在常备调料里、库里也没有 → 提醒；
- 快过期（3 天内）的食材哪些方案用上了。
together=true（一顿饭的几个菜要一起做）时还要按总量核对库存。
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date

from pydantic import BaseModel, ConfigDict, Field

from ...database.pantry import days_left
from ..base import Tool, ToolContext
from ._common import pantry_errors

EXPIRING_DAYS = 3
_EPS = 1e-9


class UseItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64, description="库里的名称，必须和库存里写的一致")
    quantity: float | None = Field(default=None, ge=0, description="要用多少；说不准就传 null")
    unit: str | None = Field(default=None, max_length=16, description="单位，尽量和库里的单位一致，才能核对数量")


class Dish(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64, description="菜名")
    minutes: int | None = Field(default=None, ge=1, le=600, description="大约多少分钟做好")
    uses: list[UseItem] = Field(default_factory=list, max_length=30, description="用到的库存食材")
    buy: list[str] = Field(default_factory=list, max_length=30, description="库里没有、需要买的食材")
    staples: list[str] = Field(default_factory=list, max_length=30, description="用到的调料（油盐酱醋等）")


class Constraints(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_minutes: int | None = Field(default=None, ge=1, le=600, description="用户要求多少分钟内做好")
    pantry_only: bool = Field(default=False, description="用户要求只用家里有的、不买菜")
    servings: int | None = Field(default=None, ge=1, le=50, description="几个人吃（只记录，不核对）")
    notes: list[str] = Field(default_factory=list, max_length=10,
                             description="其他要求，照用户原话写（清淡、要有汤……；只记录，不核对）")


class MealCheckInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dishes: list[Dish] = Field(min_length=1, max_length=6)
    together: bool = Field(default=False, description="true = 这几个菜是同一顿一起做的（按总量核对库存）；"
                                                      "false = 几个备选方案，任选其一")
    constraints: Constraints = Field(default_factory=Constraints, description="这次用户提出的要求")


class DishCheck(BaseModel):
    name: str
    ok: bool
    problems: list[str] = Field(description="必须改：改完重新核对，或者放弃这个方案")
    warnings: list[str] = Field(description="不用改，但回复里要告诉用户")


class ExpiringItem(BaseModel):
    name: str
    days_left: int
    used_in: list[str] = Field(description="用上它的方案；空 = 没有方案用上")


class MealCheckOutput(BaseModel):
    ok: bool
    dishes: list[DishCheck]
    together_problems: list[str] = Field(default_factory=list)
    expiring: list[ExpiringItem] = Field(description=f"{EXPIRING_DAYS} 天内过期的库存")


class MealCheckTool(Tool[MealCheckInput, MealCheckOutput]):
    name = "meal_check"
    description = (
        "推荐菜之前核对方案：库存够不够、有没有违反用户的硬约束（过敏 / 忌口）、是否符合这次的要求。"
        "uses 只填库里有的食材（名称和库存一致），需要买的放 buy，调料放 staples。"
        "返回每个方案的 problems（必须改）和 warnings（要告诉用户）。只有 ok=true 的方案可以推荐。"
    )
    Input = MealCheckInput
    Output = MealCheckOutput
    read_only = True
    destructive = False

    def describe(self, args: MealCheckInput, ctx: ToolContext) -> str:
        return f"核对推荐方案（读取库存和用户画像）：{'、'.join(d.name for d in args.dishes)}"

    def run(self, args: MealCheckInput, ctx: ToolContext) -> MealCheckOutput:
        with pantry_errors():
            batches = ctx.pantry.list()
            profile = ctx.profile.list()
        today = date.today()

        stock: dict[str, list] = defaultdict(list)
        for b in batches:
            stock[b.name].append(b)
        restrictions = [(e.content, e.avoid or []) for e in profile if e.kind == "restriction"]
        staples = {e.content for e in profile if e.kind == "staple"}
        c = args.constraints

        checks = []
        for d in args.dishes:
            problems: list[str] = []
            warnings: list[str] = []
            for u in d.uses:
                if u.name not in stock:
                    problems.append(_not_in_stock(u.name, stock))
                    continue
                problems += _quantity_problems(u.name, [(u.quantity, u.unit)], stock[u.name])
                warnings += _expired_warning(u.name, stock[u.name], today)
            problems += _restriction_hits(d, restrictions)
            if c.pantry_only and d.buy:
                problems.append(f"用户要求只用家里有的，但要买：{'、'.join(d.buy)}")
            if c.max_minutes is not None:
                if d.minutes is None:
                    problems.append(f"用户要求 {c.max_minutes} 分钟内做好，请填 minutes")
                elif d.minutes > c.max_minutes:
                    problems.append(f"要 {d.minutes} 分钟，超过了用户要求的 {c.max_minutes} 分钟")
            for s in d.staples:
                if s not in staples and s not in stock:
                    warnings.append(f"{s} 不在常备调料里，库里也没有：放进 buy，或者跟用户确认家里有没有")
            checks.append(DishCheck(name=d.name, ok=not problems, problems=problems, warnings=warnings))

        together_problems: list[str] = []
        if args.together and len(args.dishes) > 1:
            needs: dict[str, list] = defaultdict(list)
            for d in args.dishes:
                for u in d.uses:
                    if u.name in stock:
                        needs[u.name].append((u.quantity, u.unit))
            for name, reqs in needs.items():
                if len(reqs) > 1:
                    together_problems += [f"几个菜加起来：{p}" for p in _quantity_problems(name, reqs, stock[name])]

        expiring = []
        for name, bs in stock.items():
            left = [days_left(b.expires_at, today) for b in bs if b.expires_at is not None]
            left = [x for x in left if x <= EXPIRING_DAYS]
            if left:
                used_in = [d.name for d in args.dishes if any(u.name == name for u in d.uses)]
                expiring.append(ExpiringItem(name=name, days_left=min(left), used_in=used_in))
        expiring.sort(key=lambda e: (e.days_left, e.name))

        ok = all(ch.ok for ch in checks) and not together_problems
        return MealCheckOutput(ok=ok, dishes=checks, together_problems=together_problems, expiring=expiring)

    def to_model_text(self, output: MealCheckOutput) -> str:
        data = output.model_dump(mode="json")
        if output.ok:
            data["next"] = "全部通过，可以推荐；warnings 里重要的、快过期但没用上的食材，在回复里简短提一句"
        else:
            data["next"] = "有 problems 的方案必须修改后重新调用 meal_check，或者放弃该方案；不要推荐没通过的方案"
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _not_in_stock(name: str, stock: dict) -> str:
    similar = [n for n in stock if name in n or n in name]
    if similar:
        return f"库里没有“{name}”，库里有：{'、'.join(similar)}。是同一种就用库里的名称，否则放进 buy"
    return f"库里没有“{name}”：如果库里是别的叫法请用库里的名称，确实没有就放进 buy"


def _quantity_problems(name: str, reqs: list[tuple[float | None, str | None]], batches: list) -> list[str]:
    """按单位分组核对：要用的总量 > 库里同单位的总量 就是问题。单位对不上、数量未知都不算问题。"""
    need: dict[str | None, float] = defaultdict(float)
    for qty, unit in reqs:
        if qty is not None:
            need[unit] += qty
    problems = []
    for unit, total in need.items():
        same = [b for b in batches if b.unit == unit]
        if not same or any(b.quantity is None for b in same):
            continue   # 单位不同（不换算）或者库里数量没记：没法核对
        have = sum(b.quantity for b in same)
        if total > have + _EPS:
            problems.append(f"{name} 要用 {_fmt(total)}{unit or ''}，库里只有 {_fmt(have)}{unit or ''}")
    return problems


def _expired_warning(name: str, batches: list, today: date) -> list[str]:
    expired = [b for b in batches if b.expires_at is not None and days_left(b.expires_at, today) < 0]
    if not expired:
        return []
    first = min(b.expires_at for b in expired)
    return [f"{name} 有 {len(expired)} 批已过期（最早 {first}），用之前确认还能不能吃"]


def _restriction_hits(d: Dish, restrictions: list[tuple[str, list[str]]]) -> list[str]:
    names = [d.name, *(u.name for u in d.uses), *d.buy, *d.staples]
    problems = []
    for content, avoid in restrictions:
        hits = sorted({n for n in names for w in avoid if w and w in n})
        if hits:
            problems.append(f"违反硬约束“{content}”：{'、'.join(hits)}")
    return problems


def _fmt(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else f"{x:g}"
