"""钩子：在工具执行前后插入逻辑（日志、审计、拦截）。

- before(call, tool, args, ctx)：返回字符串 = 拦截这次调用（字符串是给模型的原因），返回 None = 放行。
  在权限检查之前运行，对应 Claude Code 的 PreToolUse。
- after(call, result, ctx)：只能观察结果，对应 PostToolUse / PostToolUseFailure。

钩子自己出错只记日志，不影响工具调用。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from .base import Tool, ToolCall, ToolContext, ToolResult

log = logging.getLogger("meal.tool_use")

BeforeHook = Callable[[ToolCall, Tool, Any, ToolContext], "str | None"]
AfterHook = Callable[[ToolCall, ToolResult, ToolContext], None]


@dataclass
class Hooks:
    before: list[BeforeHook] = field(default_factory=list)
    after: list[AfterHook] = field(default_factory=list)

    def run_before(self, call: ToolCall, tool: Tool, args: Any, ctx: ToolContext) -> str | None:
        for hook in self.before:
            try:
                reason = hook(call, tool, args, ctx)
            except Exception:
                log.exception("before 钩子出错：%r", hook)
                continue
            if reason:
                return reason
        return None

    def run_after(self, call: ToolCall, result: ToolResult, ctx: ToolContext) -> None:
        for hook in self.after:
            try:
                hook(call, result, ctx)
            except Exception:
                log.exception("after 钩子出错：%r", hook)


def log_tool_call(call: ToolCall, result: ToolResult, ctx: ToolContext) -> None:
    """默认的 after 钩子：每次调用记一行日志。"""
    log.info("[%s] tool=%s ok=%s %dms args=%s error=%s", ctx.request_id, result.name, result.ok,
             result.duration_ms, result.arguments, result.error)
