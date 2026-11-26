"""工具注册表：按名称登记工具，导出给模型的 schema。"""

from __future__ import annotations

from fnmatch import fnmatchcase
from typing import Any, Iterable

from .base import Tool


class ToolRegistry:
    def __init__(self, tools: Iterable[Tool] = ()):
        self._tools: dict[str, Tool] = {}
        for t in tools:
            self.register(t)

    def register(self, tool: Tool) -> Tool:
        if tool.name in self._tools:
            raise ValueError(f"工具重名：{tool.name}")
        self._tools[tool.name] = tool
        return tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools)

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def __len__(self) -> int:
        return len(self._tools)

    def schemas(self, only: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """导出工具定义。only 支持通配符（如 "pantry_*"），用来限制本次对话能看到哪些工具。"""
        patterns = list(only) if only is not None else None
        return [t.schema() for name, t in self._tools.items()
                if patterns is None or any(fnmatchcase(name, p) for p in patterns)]
