"""agent 用的模型接口。循环只依赖 LLM 协议，测试时换成脚本化的假模型。"""

from __future__ import annotations

from typing import Any, Protocol

from .. import config
from ..deepseek_client import chat_with_tools


class LLM(Protocol):
    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        """返回一条 assistant 消息（OpenAI 格式，可能带 tool_calls）。"""
        ...


class DeepSeekLLM:
    def __init__(self, model: str | None = None, thinking: bool | None = None):
        self.model = model or config.AGENT_MODEL
        self.thinking = config.AGENT_THINKING if thinking is None else thinking

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        return chat_with_tools(messages, self.model, tools, thinking=self.thinking)
