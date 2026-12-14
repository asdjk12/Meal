"""评测用例：读 evals/cases/*.json，给每次运行搭一个独立的内存库。

用例格式：
{
  "id": "fitness_30min",
  "tags": ["recommend"],
  "pantry": [{"name": "猪肚", "quantity": 500, "unit": "克", "category": "肉类", "expires_in_days": 0}],
  "profile": [{"kind": "restriction", "content": "对虾过敏", "avoid": ["虾"]}],
  "history": [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}],
  "user": "我目前在健身，帮我推荐合适的菜，30分钟内能完成的",
  "expect": {...}   # 见 trajectory.py
}
保质期写相对天数（expires_in_days），和系统里的"今天"对齐，哪天跑都一样。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from meal.database import Pantry, ProfileBook
from meal.tool_use import ToolContext
from meal.tool_use.permissions import Approvals

CASES_DIR = Path(__file__).parent / "cases"


@dataclass
class Case:
    id: str
    user: str
    expect: dict[str, Any]
    pantry: list[dict[str, Any]] = field(default_factory=list)
    profile: list[dict[str, Any]] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    note: str = ""


def load_cases(pattern: str = "*.json", ids: list[str] | None = None,
               tags: list[str] | None = None, cases_dir: Path = CASES_DIR) -> list[Case]:
    cases: list[Case] = []
    for path in sorted(cases_dir.glob(pattern)):
        for raw in json.loads(path.read_text(encoding="utf-8")):
            cases.append(Case(**raw))
    seen = set()
    for c in cases:
        if c.id in seen:
            raise ValueError(f"用例 id 重复：{c.id}")
        seen.add(c.id)
    if ids:
        cases = [c for c in cases if c.id in ids]
    if tags:
        cases = [c for c in cases if set(tags) & set(c.tags)]
    return cases


@dataclass
class Fixture:
    pantry: Pantry
    profile: ProfileBook
    ctx: ToolContext

    def close(self) -> None:
        self.pantry.engine.dispose()


def build_fixture(case: Case, today: date | None = None) -> Fixture:
    """内存 SQLite，按用例放好库存和画像。

    ctx 里带 Approvals：写工具会停在确认框（needs_approval），不会真的执行，
    这样评测既能看到模型想改什么，也不会改坏库。不配保质期估算，避免额外的 API 调用。
    """
    today = today or date.today()
    pantry = Pantry("sqlite://")
    profile = ProfileBook(pantry.engine)
    for item in case.pantry:
        item = dict(item)
        days = item.pop("expires_in_days", None)
        if days is not None:
            item["expires_at"] = today + timedelta(days=days)
        pantry.add(**item)
    for entry in case.profile:
        profile.add(entry["kind"], entry["content"], entry.get("avoid"))
    ctx = ToolContext(pantry_provider=lambda: pantry, profile_provider=lambda: profile,
                      approvals=Approvals())
    return Fixture(pantry, profile, ctx)
