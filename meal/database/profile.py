"""用户画像的读写（只管数据库）。怎么拼进提示词见 meal/agent/prompts.py。

第一次打开一个空画像时写入默认的常备调料，之后用户可以删改。
"""

from __future__ import annotations

from typing import Any, Iterable

from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .engine import make_engine
from .models import ProfileEntry

KINDS = ("restriction", "preference", "staple")
KIND_LABELS = {"restriction": "硬约束", "preference": "偏好", "staple": "常备调料"}
SOURCES = ("chat", "manual")
DEFAULT_STAPLES = ("油", "盐", "糖", "生抽", "老抽", "醋", "料酒", "淀粉", "胡椒粉", "葱", "姜", "蒜")
MAX_CONTENT = 100
MAX_AVOID = 30


def profile_entry_to_dict(e: ProfileEntry) -> dict[str, Any]:
    return {"id": e.id, "kind": e.kind, "content": e.content, "avoid": list(e.avoid or []),
            "source": e.source, "created_at": e.created_at.isoformat() if e.created_at else None}


class ProfileBook:
    def __init__(self, engine: Engine | str | None = None, seed_defaults: bool = True):
        self.engine = engine if isinstance(engine, Engine) else make_engine(engine)
        if seed_defaults:
            self._seed_defaults()

    def _session(self) -> Session:
        return Session(self.engine, expire_on_commit=False)

    def _seed_defaults(self) -> None:
        with self._session() as s, s.begin():
            if s.scalar(select(func.count()).select_from(ProfileEntry)):
                return
            s.add_all(ProfileEntry(kind="staple", content=c, avoid=[], source="manual")
                      for c in DEFAULT_STAPLES)

    def list(self, kind: str | None = None) -> list[ProfileEntry]:
        q = select(ProfileEntry).order_by(ProfileEntry.id)
        if kind:
            q = q.where(ProfileEntry.kind == _clean_kind(kind))
        with self._session() as s:
            return list(s.scalars(q))

    def get(self, entry_id: int) -> ProfileEntry | None:
        with self._session() as s:
            return s.get(ProfileEntry, entry_id)

    def add(self, kind: str, content: str, avoid: Iterable[str] | None = None,
            source: str = "chat") -> ProfileEntry:
        """同一类里内容相同就不重复加；带了新的 avoid 会合并进去。"""
        kind, content = _clean_kind(kind), _clean_content(content)
        avoid = _clean_avoid(avoid) if kind == "restriction" else []
        if source not in SOURCES:
            raise ValueError(f"来源必须是：{'/'.join(SOURCES)}")
        with self._session() as s, s.begin():
            row = s.scalar(select(ProfileEntry).where(ProfileEntry.kind == kind,
                                                      ProfileEntry.content == content))
            if row is None:
                row = ProfileEntry(kind=kind, content=content, avoid=avoid, source=source)
                s.add(row)
            else:
                merged = list(dict.fromkeys([*(row.avoid or []), *avoid]))
                if len(merged) > MAX_AVOID:
                    raise ValueError(f"avoid 最多 {MAX_AVOID} 个")
                row.avoid = merged
            s.flush()
            s.refresh(row)
        return row

    def remove(self, entry_id: int) -> ProfileEntry | None:
        """删掉一条，返回被删的那条；找不到返回 None。"""
        with self._session() as s, s.begin():
            row = s.get(ProfileEntry, entry_id)
            if row is None:
                return None
            s.delete(row)
        return row


def _clean_kind(v: Any) -> str:
    if v not in KINDS:
        raise ValueError(f"类型必须是：{'/'.join(KINDS)}")
    return v


def _clean_content(v: Any) -> str:
    s = str(v or "").strip()
    if not s or len(s) > MAX_CONTENT:
        raise ValueError(f"内容不能为空，最多 {MAX_CONTENT} 字")
    return s


def _clean_avoid(v: Iterable[str] | None) -> list[str]:
    words = [str(w).strip() for w in (v or [])]
    words = list(dict.fromkeys(w for w in words if w))
    if len(words) > MAX_AVOID or any(len(w) > 32 for w in words):
        raise ValueError(f"avoid 最多 {MAX_AVOID} 个，每个最多 32 字")
    return words
