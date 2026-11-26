"""具体工具。新增工具：在这里写一个 Tool 子类，并加进 BUILTIN_TOOLS。"""

from ..registry import ToolRegistry
from .pantry_list import PantryListTool

BUILTIN_TOOLS = (PantryListTool,)


def default_registry() -> ToolRegistry:
    return ToolRegistry(cls() for cls in BUILTIN_TOOLS)


__all__ = ["BUILTIN_TOOLS", "PantryListTool", "default_registry"]
