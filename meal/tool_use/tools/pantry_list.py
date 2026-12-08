"""pantry_list：查询家里食材仓库的库存（只读）。"""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import OperationalError

from ...ingredients import CATEGORIES
from ..base import FatalToolError, Tool, ToolContext

Category = Literal[tuple(CATEGORIES)]  # type: ignore[valid-type]


class PantryListInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: Category | None = Field(
        default=None, description="只看某一类食材；不传 = 全部分类")


class StockItem(BaseModel):
    name: str
    unit: str | None
    category: str
    quantity: float | None = Field(description="数量；null = 有但数量未知")
    notes: list[str]


class PantryListOutput(BaseModel):
    count: int
    items: list[StockItem]


class PantryListTool(Tool[PantryListInput, PantryListOutput]):
    name = "pantry_list"
    description = (
        "查询家里食材仓库的当前库存，按 名称+单位 汇总。"
        "回答任何关于家里有什么食材、还剩多少的问题之前都要先调用它，不要凭记忆回答。"
        "返回全部匹配的食材，不支持按名称搜索：库里的名称可能是同义词（如 西红柿/番茄、土豆/马铃薯），请自己对照。"
        "quantity 为 null 表示有但数量未知；unit 为 null 表示没记单位。"
        "同一种食材可能因单位不同出现多行（如 斤 和 克），不做单位换算。"
    )
    Input = PantryListInput
    Output = PantryListOutput
    read_only = True
    destructive = False

    def describe(self, args: PantryListInput, ctx: ToolContext) -> str:
        return f"查看库存：{args.category or '全部分类'}"

    def run(self, args: PantryListInput, ctx: ToolContext) -> PantryListOutput:
        try:
            rows = ctx.pantry.stock(category=args.category)
        except OperationalError as e:
            raise FatalToolError("连不上食材数据库，先启动 PostgreSQL：docker compose up -d") from e

        items = [StockItem(**r) for r in rows]
        return PantryListOutput(count=len(items), items=items)

    def to_model_text(self, output: PantryListOutput) -> str:
        data = output.model_dump(mode="json")
        if not output.items:
            data["note"] = "没有符合条件的食材"
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
