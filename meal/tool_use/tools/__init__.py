"""具体工具。新增工具：在这里写一个 Tool 子类，并加进 BUILTIN_TOOLS。"""

from ..registry import ToolRegistry
from .pantry_list import PantryListTool
from .pantry_write import (PantryAddTool, PantryBatchesTool, PantryConsumeTool, PantryDeleteTool,
                           PantryUpdateTool)
from .recognize_image import RecognizeImageTool

BUILTIN_TOOLS = (
    PantryListTool, PantryBatchesTool, RecognizeImageTool,          # 只读
    PantryAddTool, PantryConsumeTool, PantryUpdateTool, PantryDeleteTool,  # 改库存
)

# 改库存的工具：执行前要用户确认（见 agent.build_agent）
PANTRY_WRITE_TOOLS = ("pantry_add", "pantry_consume", "pantry_update", "pantry_delete")
# 读库存的工具：在 agent 里同样要用户确认
PANTRY_READ_TOOLS = ("pantry_list", "pantry_batches")


def default_registry() -> ToolRegistry:
    return ToolRegistry(cls() for cls in BUILTIN_TOOLS)


__all__ = [
    "BUILTIN_TOOLS", "PANTRY_READ_TOOLS", "PANTRY_WRITE_TOOLS", "PantryAddTool", "PantryBatchesTool",
    "PantryConsumeTool", "PantryDeleteTool", "PantryListTool", "PantryUpdateTool",
    "RecognizeImageTool", "default_registry",
]
