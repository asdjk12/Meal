"""ToolExecutor：所有工具调用的唯一入口。

一次调用的流程（参照 Claude Code）：
    查找工具 → 解析并校验参数 → before 钩子 → 权限检查（可能返回 pending，等用户确认）→ 执行
    → 转成给模型的文字并截断 → after 钩子 → ToolResult

除了 FatalToolError，任何失败都变成 ok=False 的 ToolResult 返回给模型，让它自己调整；
FatalToolError 直接抛出，由 agent 循环中止本次对话。
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Iterable

from pydantic import ValidationError

from .base import FatalToolError, ToolCall, ToolContext, ToolError, ToolResult
from .hooks import Hooks
from .permissions import PermissionPolicy
from .registry import ToolRegistry

log = logging.getLogger("meal.tool_use")


class ToolExecutor:
    def __init__(self, registry: ToolRegistry, permissions: PermissionPolicy | None = None,
                 hooks: Hooks | None = None):
        self.registry = registry
        self.permissions = permissions or PermissionPolicy()
        self.hooks = hooks or Hooks()

    def execute_all(self, calls: Iterable[ToolCall], ctx: ToolContext) -> list[ToolResult]:
        """一轮里的多个调用。目前按顺序执行；以后可以让 read_only 工具并行。"""
        return [self.execute(c, ctx) for c in calls]

    def execute(self, call: ToolCall, ctx: ToolContext) -> ToolResult:
        start = time.perf_counter()
        result = self._execute(call, ctx)
        result.duration_ms = round((time.perf_counter() - start) * 1000)
        if not result.pending:   # 等确认的调用还没执行，确认后执行那次再跑 after 钩子
            self.hooks.run_after(call, result, ctx)
        return result

    def _execute(self, call: ToolCall, ctx: ToolContext) -> ToolResult:
        def fail(msg: str, args: dict[str, Any] | None = None) -> ToolResult:
            return ToolResult(call.id, call.name, ok=False, model_text=f"错误：{msg}",
                              error=msg, arguments=args)

        # 1. 查找
        tool = self.registry.get(call.name)
        if tool is None:
            return fail(f"没有名为 {call.name!r} 的工具。可用工具：{', '.join(self.registry.names()) or '无'}")

        # 2. 解析 + 校验参数
        try:
            raw = _parse_arguments(call.arguments)
            args = tool.Input.model_validate(raw)
        except ToolError as e:
            return fail(str(e))
        except ValidationError as e:
            return fail(f"参数不合法：{_format_validation_error(e)}")
        args_dict = args.model_dump(mode="json")

        # 3. before 钩子
        reason = self.hooks.run_before(call, tool, args, ctx)
        if reason:
            return fail(f"调用被拦截：{reason}", args_dict)

        # 4. 权限
        decision = self.permissions.check(tool, args, ctx, call.id)
        if decision.behavior == "ask":
            try:
                confirm = tool.describe(args, ctx)
            except FatalToolError:
                raise
            except Exception:
                log.exception("工具 %s 生成确认说明出错", tool.name)
                confirm = Tool.describe(tool, args, ctx)
            return ToolResult(call.id, tool.name, ok=False, model_text="", arguments=args_dict,
                              pending=True, confirm=confirm,
                              can_always_allow=self.permissions.can_always_allow(tool))
        if decision.behavior != "allow":
            return fail(decision.reason or "没有权限", args_dict)

        # 5. 执行
        try:
            output = tool.run(args, ctx)
        except FatalToolError:
            raise
        except ToolError as e:
            return fail(str(e), args_dict)
        except Exception as e:  # 工具自己的 bug：细节只进日志，模型只看到一句话
            log.exception("工具 %s 执行出错", tool.name)
            return fail(f"工具内部错误（{type(e).__name__}），请换个方式或告诉用户稍后再试", args_dict)

        # 6. 转文字 + 截断
        text = tool.to_model_text(output)
        truncated = len(text) > tool.max_result_chars
        if truncated:
            text = (text[:tool.max_result_chars]
                    + f"\n…（结果过长，已截断，原长 {len(text)} 字符。请加筛选参数缩小范围后再查）")
        return ToolResult(call.id, tool.name, ok=True, model_text=text,
                          data=output.model_dump(mode="json"), arguments=args_dict,
                          truncated=truncated)


def _parse_arguments(arguments: str | dict[str, Any]) -> dict[str, Any]:
    if isinstance(arguments, dict):
        return arguments
    text = (arguments or "").strip() or "{}"
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        raise ToolError(f"参数不是合法 JSON：{text[:200]}") from None
    if not isinstance(value, dict):
        raise ToolError("参数必须是 JSON 对象")
    return value


def _format_validation_error(e: ValidationError) -> str:
    parts = []
    for err in e.errors()[:5]:
        loc = ".".join(str(x) for x in err.get("loc", ())) or "(整体)"
        parts.append(f"{loc}：{err.get('msg')}")
    return "；".join(parts)
