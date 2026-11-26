"""agent：让模型通过 tool_use 里的工具查询数据，再回答用户。"""

from __future__ import annotations

from ..tool_use import Hooks, PermissionPolicy, ToolExecutor, default_registry, log_tool_call
from .llm import LLM, DeepSeekLLM
from .loop import Agent, AgentResult


def build_agent(llm: LLM | None = None) -> Agent:
    """默认配置：全部内置工具、默认权限（只读放行，其余需确认）、记日志。"""
    executor = ToolExecutor(default_registry(), PermissionPolicy(), Hooks(after=[log_tool_call]))
    return Agent(llm or DeepSeekLLM(), executor)


__all__ = ["Agent", "AgentResult", "DeepSeekLLM", "LLM", "build_agent"]
