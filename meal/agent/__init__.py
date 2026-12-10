"""agent：让模型通过 tool_use 里的工具查询数据，再回答用户。"""

from __future__ import annotations

from ..tool_use import Hooks, PermissionPolicy, ToolExecutor, default_registry, log_tool_call
from ..tool_use.tools import PANTRY_WRITE_TOOLS, PROFILE_WRITE_TOOLS
from .llm import LLM, DeepSeekLLM
from .loop import Agent, AgentResult, PendingTurn


def build_agent(llm: LLM | None = None) -> Agent:
    """默认配置：全部内置工具、记日志。

    权限：只读的工具（查库存、查批次、识别图片、meal_check 核对方案）直接放行；
    改数据的工具（入库、用掉、修改、删除库存，修改用户画像）执行前要用户确认——
    ToolContext 里带 Approvals 时 agent 会暂停等用户点按钮，不带时直接拒绝。
    删除库存、修改用户画像每次都要确认，不能"本会话一律允许"。
    用户画像本身不经过工具：每次运行时直接拼进 system prompt（见 prompts.build_system_prompt）。
    """
    policy = PermissionPolicy(ask=PANTRY_WRITE_TOOLS + PROFILE_WRITE_TOOLS,
                              always_ask=["pantry_delete", *PROFILE_WRITE_TOOLS])
    executor = ToolExecutor(default_registry(), policy, Hooks(after=[log_tool_call]))
    return Agent(llm or DeepSeekLLM(), executor)


__all__ = ["Agent", "AgentResult", "PendingTurn", "DeepSeekLLM", "LLM", "build_agent"]
