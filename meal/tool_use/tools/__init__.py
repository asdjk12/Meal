"""具体工具。新增工具：在这里写一个 Tool 子类，并加进 BUILTIN_TOOLS。"""

from ..registry import ToolRegistry
from .meal_check import MealCheckTool
from .pantry_list import PantryListTool
from .pantry_write import (PantryAddTool, PantryBatchesTool, PantryConsumeTool, PantryDeleteTool,
                           PantryUpdateTool)
from .profile import ProfileUpdateTool
from .recognize_image import RecognizeImageTool

BUILTIN_TOOLS = (
    PantryListTool, PantryBatchesTool, RecognizeImageTool, MealCheckTool,  # 只读
    PantryAddTool, PantryConsumeTool, PantryUpdateTool, PantryDeleteTool,  # 改库存
    ProfileUpdateTool,                                                     # 改画像
)

# 改库存的工具：执行前要用户确认（见 agent.build_agent）
PANTRY_WRITE_TOOLS = ("pantry_add", "pantry_consume", "pantry_update", "pantry_delete")
# 读库存的工具：只读，agent 里直接放行
PANTRY_READ_TOOLS = ("pantry_list", "pantry_batches")
# 推荐时核对方案：只读，直接放行
MEAL_TOOLS = ("meal_check",)
# 改用户画像：每次都要确认（过敏信息不能静默改）
PROFILE_WRITE_TOOLS = ("profile_update",)


def default_registry() -> ToolRegistry:
    return ToolRegistry(cls() for cls in BUILTIN_TOOLS)


__all__ = [
    "BUILTIN_TOOLS", "MEAL_TOOLS", "PANTRY_READ_TOOLS", "PANTRY_WRITE_TOOLS", "PROFILE_WRITE_TOOLS",
    "MealCheckTool", "PantryAddTool", "PantryBatchesTool", "PantryConsumeTool", "PantryDeleteTool",
    "PantryListTool", "PantryUpdateTool", "ProfileUpdateTool", "RecognizeImageTool", "default_registry",
]
