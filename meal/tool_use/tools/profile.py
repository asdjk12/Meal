"""profile_update：在用户画像里新增 / 删除条目。

画像本身每次都拼进 system prompt（见 agent/prompts.py），所以没有单独的"读画像"工具；
这里返回改完后的完整画像，让模型在同一次对话里看到最新的。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ...database.profile import KIND_LABELS, profile_entry_to_dict
from ..base import Tool, ToolContext
from ._common import pantry_errors


class ProfileAdd(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["restriction", "preference", "staple"] = Field(
        description="restriction=必须遵守的硬约束（过敏、忌口、没有某种厨具）；"
                    "preference=偏好（口味、饮食目标、几口人、厨艺）；staple=常备调料（家里一直有的油盐酱醋等）")
    content: str = Field(min_length=1, max_length=100,
                         description="一句话写清楚，如 对花生过敏、口味偏辣、两口人、在减脂；staple 只写调料名")
    avoid: list[str] = Field(
        default_factory=list, max_length=30,
        description="只对 restriction：要避开的具体食材名，系统会用它检查推荐的菜。"
                    "要展开写全，如 对海鲜过敏 → [虾, 蟹, 贝, 鱿鱼, 鱼]；对花生过敏 → [花生]（会匹配 花生油、花生酱）")


class ProfileEntryOut(BaseModel):
    id: int
    kind: str
    content: str
    avoid: list[str] = Field(default_factory=list)


class ProfileUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    add: list[ProfileAdd] = Field(default_factory=list, max_length=20)
    remove: list[int] = Field(default_factory=list, max_length=20,
                              description="要删除的条目 id（见系统提示里的用户画像）")

    @model_validator(mode="after")
    def _not_empty(self):
        if not self.add and not self.remove:
            raise ValueError("add 和 remove 至少要有一个")
        return self


class ProfileUpdateOutput(BaseModel):
    added: list[ProfileEntryOut]
    removed: list[ProfileEntryOut]
    not_found: list[int] = Field(description="找不到的 id")
    profile: list[ProfileEntryOut] = Field(description="改完后的完整画像")


def _out(e) -> ProfileEntryOut:
    d = profile_entry_to_dict(e)
    return ProfileEntryOut(id=d["id"], kind=d["kind"], content=d["content"], avoid=d["avoid"])


def _label(kind: str, content: str, avoid: list[str]) -> str:
    extra = f"（避开：{'、'.join(avoid)}）" if kind == "restriction" and avoid else ""
    return f"{KIND_LABELS[kind]}：{content}{extra}"


class ProfileUpdateTool(Tool[ProfileUpdateInput, ProfileUpdateOutput]):
    name = "profile_update"
    description = (
        "修改长期的用户画像（过敏 / 忌口、口味偏好、饮食目标、家里几口人、厨具、常备调料）。"
        "只记长期有效的信息；只针对这一顿的要求（今天想吃清淡点）不要记。"
        "情况变了就用 remove 删掉旧条目（id 见系统提示），需要的话再 add 新的。"
    )
    Input = ProfileUpdateInput
    Output = ProfileUpdateOutput
    destructive = False

    def describe(self, args: ProfileUpdateInput, ctx: ToolContext) -> str:
        lines = ["修改用户画像："]
        lines += [f"- 新增{_label(a.kind, a.content.strip(), a.avoid)}" for a in args.add]
        for entry_id in args.remove:
            try:
                e = ctx.profile.get(entry_id)
            except Exception:
                e = None
            lines.append(f"- 删除 #{entry_id} {_label(e.kind, e.content, e.avoid or [])}" if e
                         else f"- 删除 #{entry_id}（找不到这一条）")
        return "\n".join(lines)

    def run(self, args: ProfileUpdateInput, ctx: ToolContext) -> ProfileUpdateOutput:
        removed, not_found = [], []
        with pantry_errors():
            book = ctx.profile
            for entry_id in args.remove:
                e = book.remove(entry_id)
                (removed.append(_out(e)) if e else not_found.append(entry_id))
            added = [_out(book.add(a.kind, a.content, a.avoid, source="chat")) for a in args.add]
            profile = [_out(e) for e in book.list()]
        return ProfileUpdateOutput(added=added, removed=removed, not_found=not_found, profile=profile)
