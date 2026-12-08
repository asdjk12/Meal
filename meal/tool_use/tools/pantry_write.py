"""改动食材仓库的工具：pantry_batches（只读，查批次和 id）、pantry_add、pantry_consume、
pantry_update、pantry_delete。

它们都是对 database.Pantry 的薄封装：参数校验交给 Pydantic，业务规则（合并批次、先过期先用）
仍在 Pantry 里，web 接口和 agent 走的是同一套逻辑。
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..base import FatalToolError, Tool, ToolContext, ToolError
from ._common import Batch, Category, pantry_errors

log = logging.getLogger("meal.tool_use")


# ---------- pantry_batches：按批次查（带 id 和保质期） ----------

class PantryBatchesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, description="名称包含这几个字（模糊匹配）；不传 = 全部")
    category: Category | None = Field(default=None, description="只看某一类；不传 = 全部分类")
    expiring_within_days: int | None = Field(
        default=None, ge=0, le=365, description="只看已过期或 N 天内过期的批次")


class PantryBatchesOutput(BaseModel):
    count: int
    batches: list[Batch]


class PantryBatchesTool(Tool[PantryBatchesInput, PantryBatchesOutput]):
    name = "pantry_batches"
    description = (
        "按批次查询仓库，每批带 id、保质期和剩余天数，按保质期从近到远排序。"
        "需要修改 / 删除某一批（要用 id）、或者回答“什么快过期了”时用它；只问有什么、有多少时用 pantry_list。"
    )
    Input = PantryBatchesInput
    Output = PantryBatchesOutput
    read_only = True
    destructive = False

    def describe(self, args: PantryBatchesInput, ctx: ToolContext) -> str:
        scope = [args.category or "全部分类"]
        if args.name and args.name.strip():
            scope.append(f"名称含“{args.name.strip()}”")
        if args.expiring_within_days is not None:
            scope.append(f"{args.expiring_within_days} 天内过期")
        return f"查看库存批次和保质期：{'，'.join(scope)}"

    def run(self, args: PantryBatchesInput, ctx: ToolContext) -> PantryBatchesOutput:
        with pantry_errors():
            if args.expiring_within_days is not None:
                items = ctx.pantry.expiring(args.expiring_within_days)
                if args.category:
                    items = [i for i in items if i.category == args.category]
                if args.name and args.name.strip():
                    items = [i for i in items if args.name.strip() in i.name]
            else:
                items = ctx.pantry.list(category=args.category, name=args.name)
        batches = [Batch.from_item(i) for i in items]
        return PantryBatchesOutput(count=len(batches), batches=batches)


# ---------- pantry_add：入库 ----------

class AddItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64,
                      description="中文标准名称，去掉品牌和修饰词，如 西红柿、鸡蛋、五花肉")
    quantity: float | None = Field(default=None, ge=0, description="数量；用户没说具体数量就传 null")
    unit: str | None = Field(default=None, max_length=16, description="单位，如 个/克/斤/把/盒；未知传 null")
    category: Category = "其他"
    expires_at: date | None = Field(
        default=None, description="保质期 YYYY-MM-DD；用户没说就不传，系统会按食材自动估算")
    note: str | None = Field(default=None, max_length=200, description="备注，可选")


class PantryAddInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[AddItem] = Field(min_length=1, max_length=50)
    source: Literal["text", "image", "manual"] = Field(
        default="text", description="来源：用户文字描述 text；来自 recognize_image 的结果 image")


class PantryAddOutput(BaseModel):
    added: list[Batch]
    auto_expiry: list[str] = Field(description="被自动估算了保质期的食材名称")


class PantryAddTool(Tool[PantryAddInput, PantryAddOutput]):
    name = "pantry_add"
    description = (
        "把食材存入家里的仓库。用户说买了 / 有了 / 放进冰箱了什么，或者确认了图片识别结果后调用。"
        "名称、单位、保质期都相同时自动合并数量，否则新开一批。"
        "不传 expires_at 时系统按食材自动估算保质期。一次可以存多种食材。"
    )
    Input = PantryAddInput
    Output = PantryAddOutput
    destructive = False   # 只增不删，可以用 pantry_consume / pantry_delete 撤回

    def describe(self, args: PantryAddInput, ctx: ToolContext) -> str:
        lines = ["入库："]
        for i in args.items:
            expiry = f"保质期到 {i.expires_at}" if i.expires_at else "保质期自动估算"
            lines.append(f"- {i.name} {_qty(i.quantity, i.unit)}，{expiry}")
        return "\n".join(lines)

    def run(self, args: PantryAddInput, ctx: ToolContext) -> PantryAddOutput:
        items = [i.model_dump() for i in args.items]
        auto = _fill_expiry(items, ctx)
        with pantry_errors():
            added = [ctx.pantry.add(**i, source=args.source) for i in items]
        return PantryAddOutput(added=[Batch.from_item(i) for i in added], auto_expiry=auto)


def _fill_expiry(items: list[dict], ctx: ToolContext) -> list[str]:
    """和 POST /api/pantry 一样自动填保质期；没配置或出错就不填，照样入库。"""
    if ctx.shelf_life_provider is None or ctx.estimator is None:
        return []
    from ...shelf_life import fill_expiry   # 延迟导入：shelf_life 依赖数据库层

    try:
        with pantry_errors():   # 数据库连不上 → 直接中止，不再往下连一次
            return fill_expiry(items, ctx.shelf_life_provider(), ctx.estimator)
    except FatalToolError:
        raise
    except Exception:
        log.exception("[%s] 自动估算保质期失败，保质期留空", ctx.request_id)
        return []


# ---------- pantry_consume：用掉 ----------

class PantryConsumeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64, description="仓库里的食材名称（必须和库里完全一致）")
    quantity: float | None = Field(default=None, gt=0, description="用掉多少；不传 = 全部用完")
    unit: str | None = Field(default=None, description="单位；同一食材有多种单位的库存时必须指定")


class PantryConsumeOutput(BaseModel):
    consumed: float | None = Field(description="实际扣掉的量；null = 全部用完")
    shortage: float = Field(description="库存不够、没扣到的量")
    removed: list[int] = Field(description="扣到 0 被删掉的批次 id")
    remaining: list[Batch] = Field(description="这种食材扣完后还剩的批次；空 = 用完了")


class PantryConsumeTool(Tool[PantryConsumeInput, PantryConsumeOutput]):
    name = "pantry_consume"
    description = (
        "用掉一些食材（做饭用了、吃掉了、扔了）。先扣保质期最近的批次，扣到 0 自动删除。"
        "name 必须是仓库里的名称，不确定时先用 pantry_list 查。不传 quantity = 这种食材全部用完。"
    )
    Input = PantryConsumeInput
    Output = PantryConsumeOutput

    def describe(self, args: PantryConsumeInput, ctx: ToolContext) -> str:
        name = args.name.strip()
        amount = "全部用完" if args.quantity is None else _qty(args.quantity, args.unit)
        with pantry_errors():
            have = [i for i in ctx.pantry.list(name=name) if i.name == name]
        stock = "、".join(_qty(i.quantity, i.unit) for i in have) if have else "库里没有"
        return f"用掉：{name} {amount}（现有 {stock}）"

    def run(self, args: PantryConsumeInput, ctx: ToolContext) -> PantryConsumeOutput:
        name = args.name.strip()
        with pantry_errors():
            if not [i for i in ctx.pantry.list(name=name) if i.name == name]:
                similar = sorted({i.name for i in ctx.pantry.list(name=name[:1])})
                hint = f"，相近的有：{'、'.join(similar[:10])}" if similar else ""
                raise ToolError(f"仓库里没有名为“{name}”的食材{hint}")
            r = ctx.pantry.consume(name, args.quantity, args.unit)
            left = [Batch.from_item(i) for i in ctx.pantry.list(name=name) if i.name == name]
        return PantryConsumeOutput(**r, remaining=left)


# ---------- pantry_update：改某一批 ----------

class PantryUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int = Field(description="批次 id，用 pantry_batches 查")
    name: str | None = Field(default=None, min_length=1, max_length=64)
    quantity: float | None = Field(default=None, ge=0)
    unit: str | None = None
    category: Category | None = None
    expires_at: date | None = Field(default=None, description="YYYY-MM-DD")
    note: str | None = None

    @model_validator(mode="after")
    def _has_change(self):
        if not self.model_fields_set - {"id"}:
            raise ValueError("至少要改一个字段")
        return self


class PantryUpdateOutput(BaseModel):
    updated: Batch


class PantryUpdateTool(Tool[PantryUpdateInput, PantryUpdateOutput]):
    name = "pantry_update"
    description = (
        "纠正仓库里某一批食材录错的信息（数量记错了、保质期不对、名称或分类写错）。只传要改的字段。"
        "id 先用 pantry_batches 查。用掉 / 吃掉 / 扔掉食材（包括用掉一部分）一律用 pantry_consume，不要用它扣数量。"
    )
    Input = PantryUpdateInput
    Output = PantryUpdateOutput

    def describe(self, args: PantryUpdateInput, ctx: ToolContext) -> str:
        with pantry_errors():
            item = ctx.pantry.get(args.id)
        if item is None:
            return f"修改批次 #{args.id}（库里找不到这一批）"
        changes = []
        for k in sorted(args.model_fields_set - {"id"}, key=list(_FIELD_LABELS).index):
            new = getattr(args, k)
            if new is None and k in ("name", "category"):
                continue
            changes.append(f"- {_FIELD_LABELS[k]}：{_show(getattr(item, k))} → {_show(new)}")
        return "\n".join([f"修改 {_batch_text(item)}："] + changes)

    def run(self, args: PantryUpdateInput, ctx: ToolContext) -> PantryUpdateOutput:
        fields = {k: getattr(args, k) for k in args.model_fields_set - {"id"}}
        # 模型有时把不改的字段显式传成 null；名称和分类不能为空，当作没传
        fields = {k: v for k, v in fields.items() if not (v is None and k in ("name", "category"))}
        if not fields:
            raise ToolError("没有要改的字段")
        with pantry_errors():
            item = ctx.pantry.update(args.id, **fields)
        if item is None:
            raise ToolError(f"没有 id 为 {args.id} 的批次，请先用 pantry_batches 查")
        return PantryUpdateOutput(updated=Batch.from_item(item))


# ---------- pantry_delete：删某一批 ----------

class PantryDeleteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int = Field(description="批次 id，用 pantry_batches 查")


class PantryDeleteOutput(BaseModel):
    deleted_id: int


class PantryDeleteTool(Tool[PantryDeleteInput, PantryDeleteOutput]):
    name = "pantry_delete"
    description = (
        "删除仓库里的某一批食材（录错了、坏掉扔了）。不可恢复。"
        "id 先用 pantry_batches 查；只是用掉一部分请用 pantry_consume。"
    )
    Input = PantryDeleteInput
    Output = PantryDeleteOutput

    def describe(self, args: PantryDeleteInput, ctx: ToolContext) -> str:
        with pantry_errors():
            item = ctx.pantry.get(args.id)
        if item is None:
            return f"删除批次 #{args.id}（库里找不到这一批）"
        return f"删除 {_batch_text(item)}，不可恢复"

    def run(self, args: PantryDeleteInput, ctx: ToolContext) -> PantryDeleteOutput:
        with pantry_errors():
            ok = ctx.pantry.delete(args.id)
        if not ok:
            raise ToolError(f"没有 id 为 {args.id} 的批次，请先用 pantry_batches 查")
        return PantryDeleteOutput(deleted_id=args.id)


# ---------- 确认说明用的小工具 ----------

_FIELD_LABELS = {"name": "名称", "quantity": "数量", "unit": "单位", "category": "分类",
                 "expires_at": "保质期", "note": "备注"}


def _qty(quantity: float | None, unit: str | None) -> str:
    if quantity is None:
        return "（数量未记）"
    return f"{quantity:g} {unit}" if unit else f"{quantity:g}"


def _show(v) -> str:
    return "空" if v is None or v == "" else (f"{v:g}" if isinstance(v, float) else str(v))


def _batch_text(item) -> str:
    expiry = f"，保质期到 {item.expires_at}" if item.expires_at else ""
    return f"批次 #{item.id}（{item.name} {_qty(item.quantity, item.unit)}{expiry}）"
