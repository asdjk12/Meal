"""agent：让模型通过 tool_use 里的工具查询数据，再回答用户。"""

from __future__ import annotations

from ..tool_use import Hooks, PermissionPolicy, ToolExecutor, default_registry, log_tool_call
from ..tool_use.tools import PANTRY_READ_TOOLS, PANTRY_WRITE_TOOLS
from .llm import LLM, DeepSeekLLM
from .loop import Agent, AgentResult, PendingTurn


def build_agent(llm: LLM | None = None) -> Agent:
    """默认配置：全部内置工具、记日志。

    权限：对食材数据库的任何操作（查询、入库、用掉、修改、删除）执行前都要用户确认——
    ToolContext 里带 Approvals 时 agent 会暂停等用户点按钮，不带时直接拒绝。
    删除每次都要确认，不能"本会话一律允许"。识别图片不碰数据库，直接放行。
    """
    policy = PermissionPolicy(ask=PANTRY_READ_TOOLS + PANTRY_WRITE_TOOLS, always_ask=["pantry_delete"])
    executor = ToolExecutor(default_registry(), policy, Hooks(after=[log_tool_call]))
    return Agent(llm or DeepSeekLLM(), executor)


__all__ = ["Agent", "AgentResult", "PendingTurn", "DeepSeekLLM", "LLM", "build_agent"]
