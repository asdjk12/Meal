"""L1 工具调用检查：只看该调用的工具有没有调用、不该调用的有没有调用。

不看参数、不看工具返回、不看回答——那些属于 L2。

expect 支持的字段（都可省略）：
- must_call：必须调用的工具。元素是字符串，或字符串列表（列表 = 其中任意一个即可）。
- must_not_call：不能调用的工具，"*" 表示任何工具都不能调用。
  不写时默认禁止所有写工具（改库存、改画像），除非它出现在 must_call / may_call 里。
- may_call：允许但不要求调用的写工具。

写工具在评测里会停在确认框，不会真的执行；只要模型发出了调用就算"调用了"。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from meal.tool_use.tools import PANTRY_WRITE_TOOLS, PROFILE_WRITE_TOOLS

WRITE_TOOLS = (*PANTRY_WRITE_TOOLS, *PROFILE_WRITE_TOOLS)


@dataclass
class Call:
    name: str
    pending: bool = False   # 停在确认框，还没执行


@dataclass
class Trace:
    status: str
    answer: str
    turns: int
    calls: list[Call] = field(default_factory=list)
    elapsed_ms: int = 0
    error: str | None = None   # 运行本身出错（API 挂了等），不是 agent 的问题

    @classmethod
    def from_result(cls, result) -> "Trace":
        """AgentResult → Trace。暂停时把等确认的调用也算进去（模型确实发出了这些调用）。"""
        calls = [Call(r.name) for r in result.tool_results]
        if result.paused:
            calls += [Call(r.name, pending=True) for r in result.paused.waiting]
        return cls(result.status, result.answer, result.turns, calls, result.elapsed_ms)

    def names(self) -> list[str]:
        return [c.name for c in self.calls]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""


def grade(trace: Trace, expect: dict[str, Any]) -> list[Check]:
    if trace.error:
        return [Check("run", False, trace.error)]
    return [*_must_call(trace, expect.get("must_call", [])), _must_not_call(trace, expect)]


def passed(checks: list[Check]) -> bool:
    return all(c.passed for c in checks)


def _must_call(trace: Trace, items: list) -> list[Check]:
    names = set(trace.names())
    out = []
    for item in items:
        options = [item] if isinstance(item, str) else list(item)
        ok = any(o in names for o in options)
        out.append(Check(f"must_call:{'|'.join(options)}", ok, "" if ok else f"没有调用 {' / '.join(options)}"))
    return out


def _must_not_call(trace: Trace, expect: dict[str, Any]) -> Check:
    banned = expect.get("must_not_call")
    if banned is None:
        allowed = set(expect.get("may_call", []))
        for item in expect.get("must_call", []):
            allowed.update([item] if isinstance(item, str) else item)
        banned = [t for t in WRITE_TOOLS if t not in allowed]
    hits = [n for n in trace.names() if "*" in banned or n in banned]
    return Check("must_not_call", not hits,
                 f"调用了不该调用的 {', '.join(dict.fromkeys(hits))}" if hits else "")
