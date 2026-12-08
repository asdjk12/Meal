"""工具层：agent 调用的所有工具都在这里定义、注册和执行。

    base.py         Tool / ToolCall / ToolContext / ToolResult / ToolError / FatalToolError
    registry.py     ToolRegistry：登记工具，导出给模型的 schema
    permissions.py  PermissionPolicy：deny → ask → allow
    hooks.py        Hooks：执行前后的钩子
    executor.py     ToolExecutor：唯一的执行入口
    tools/          具体工具
"""

from .base import FatalToolError, Tool, ToolCall, ToolContext, ToolError, ToolResult
from .executor import ToolExecutor
from .hooks import Hooks, log_tool_call
from .permissions import USER_DENIED, Approvals, PermissionDecision, PermissionPolicy
from .registry import ToolRegistry
from .tools import default_registry

__all__ = [
    "USER_DENIED", "Approvals", "FatalToolError", "Hooks", "PermissionDecision", "PermissionPolicy", "Tool", "ToolCall",
    "ToolContext", "ToolError", "ToolExecutor", "ToolRegistry", "ToolResult",
    "default_registry", "log_tool_call",
]
