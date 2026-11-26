"""agent 循环：模型 ↔ 工具，直到模型不再调用工具。

循环只认识 LLM 和 ToolExecutor，不认识任何具体工具；新增工具不需要改这里。
结束状态（参照 Claude Agent SDK 的 ResultMessage）：
- success：模型给出了不带工具调用的回答；
- error_max_turns：超过 max_turns 轮还在调用工具。
FatalToolError 和 DeepSeekError 直接抛出，由调用方转成 HTTP 错误。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from .. import config
from ..tool_use import ToolCall, ToolContext, ToolExecutor, ToolResult
from .llm import LLM
from .prompts import SYSTEM_PROMPT


@dataclass
class AgentResult:
    status: Literal["success", "error_max_turns"]
    answer: str
    turns: int
    tool_results: list[ToolResult] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)
    elapsed_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status, "answer": self.answer, "turns": self.turns,
            "tool_calls": [r.to_dict() for r in self.tool_results],
            "elapsed_ms": self.elapsed_ms,
        }


class Agent:
    def __init__(self, llm: LLM, executor: ToolExecutor, max_turns: int | None = None,
                 allowed_tools: list[str] | None = None):
        self.llm = llm
        self.executor = executor
        self.max_turns = max_turns or config.AGENT_MAX_TURNS
        self.allowed_tools = allowed_tools   # None = 注册表里的全部工具

    def run(self, user_text: str, ctx: ToolContext) -> AgentResult:
        start = time.perf_counter()
        ctx.request_id = ctx.request_id or uuid.uuid4().hex[:8]
        tools = self.executor.registry.schemas(self.allowed_tools)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_text},
        ]
        results: list[ToolResult] = []

        def done(status, answer: str, turns: int) -> AgentResult:
            return AgentResult(status, answer, turns, results, messages,
                               round((time.perf_counter() - start) * 1000))

        for turn in range(1, self.max_turns + 1):
            msg = self.llm.complete(messages, tools)
            # 整条原样追加：思考模式下必须把 reasoning_content 传回
            messages.append(msg)
            raw_calls = msg.get("tool_calls") or []
            if not raw_calls:
                return done("success", (msg.get("content") or "").strip(), turn)

            calls = [ToolCall.from_openai(c) for c in raw_calls]
            for call, result in zip(calls, self.executor.execute_all(calls, ctx)):
                results.append(result)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result.model_text})

        return done("error_max_turns", f"超过 {self.max_turns} 轮还没有得出回答，请换个问法再试。",
                    self.max_turns)
