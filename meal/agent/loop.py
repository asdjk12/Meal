"""agent 循环：模型 ↔ 工具，直到模型不再调用工具。

循环只认识 LLM 和 ToolExecutor，不认识任何具体工具；新增工具不需要改这里。
结束状态（参照 Claude Agent SDK 的 ResultMessage）：
- success：模型给出了不带工具调用的回答；
- error_max_turns：超过 max_turns 轮还在调用工具；
- needs_approval：有改库存的调用要用户确认。循环停在这一轮，状态存进 PendingTurn；
  用户决定后调用 resume() 接着跑，或者用户直接发了新消息，就用 abandon() 当作拒绝收尾。
FatalToolError 和 DeepSeekError 直接抛出，由调用方转成 HTTP 错误。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from .. import config
from ..tool_use import USER_DENIED, ToolCall, ToolContext, ToolExecutor, ToolResult
from .llm import LLM
from .prompts import build_system_prompt

Status = Literal["success", "error_max_turns", "needs_approval"]

ABANDONED = "用户没有确认，直接发了新消息，这次操作没有执行"


@dataclass
class PendingTurn:
    """暂停在某一轮：模型发出了 calls，其中一部分要等用户确认。"""

    messages: list[dict[str, Any]]      # 截至这一轮 assistant 消息的完整对话（含 system）
    calls: list[ToolCall]                # 这一轮的全部调用，按模型给的顺序
    done: dict[str, ToolResult]          # 已经有结果的调用（不需要确认的、已被拒绝的）
    turn: int

    @property
    def waiting(self) -> list[ToolResult]:
        """还在等确认的调用（ToolResult.pending=True，带 confirm 说明）。"""
        return [r for r in self.done.values() if r.pending]

    @property
    def history(self) -> list[dict[str, Any]]:
        return [m for m in self.messages if m.get("role") != "system"]


@dataclass
class AgentResult:
    status: Status
    answer: str
    turns: int
    tool_results: list[ToolResult] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)
    elapsed_ms: int = 0
    paused: PendingTurn | None = None

    @property
    def history(self) -> list[dict[str, Any]]:
        """本轮结束后的完整对话（不含 system），下一轮作为 history 传回 run()。"""
        return [m for m in self.messages if m.get("role") != "system"]

    def to_dict(self) -> dict[str, Any]:
        d = {
            "status": self.status, "answer": self.answer, "turns": self.turns,
            "tool_calls": [r.to_dict() for r in self.tool_results if not r.pending],
            "elapsed_ms": self.elapsed_ms,
        }
        if self.paused:
            d["pending"] = [{"id": r.call_id, "name": r.name, "confirm": r.confirm,
                             "can_always_allow": r.can_always_allow} for r in self.paused.waiting]
        return d


class Agent:
    def __init__(self, llm: LLM, executor: ToolExecutor, max_turns: int | None = None,
                 allowed_tools: list[str] | None = None):
        self.llm = llm
        self.executor = executor
        self.max_turns = max_turns or config.AGENT_MAX_TURNS
        self.allowed_tools = allowed_tools   # None = 注册表里的全部工具

    def run(self, user_text: str, ctx: ToolContext,
            history: list[dict[str, Any]] | None = None) -> AgentResult:
        """history：之前几轮的消息（上一次 AgentResult.history），用于多轮对话。"""
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": build_system_prompt(ctx)},
            *(history or []),
            {"role": "user", "content": user_text},
        ]
        return self._loop(messages, ctx, first_turn=1)

    def resume(self, pending: PendingTurn, ctx: ToolContext) -> AgentResult:
        """用户对待确认的调用做了决定（写在 ctx.approvals 里）之后，执行它们并接着跑。

        没有决定的调用按拒绝处理。"""
        start = time.perf_counter()
        ctx.request_id = ctx.request_id or uuid.uuid4().hex[:8]
        waiting = [c for c in pending.calls if pending.done[c.id].pending]
        if ctx.approvals is not None:
            for c in waiting:
                ctx.approvals.decisions.setdefault(c.id, False)
        results = []
        for call, result in zip(waiting, self.executor.execute_all(waiting, ctx)):
            if result.pending:   # 没有 approvals 时理论上不会到这里；保险起见当作拒绝
                result = _denied(result, USER_DENIED)
            pending.done[call.id] = result
            results.append(result)
        messages = pending.messages + _tool_messages(pending)
        return self._loop(messages, ctx, first_turn=pending.turn + 1, results=results, start=start)

    @staticmethod
    def abandon(pending: PendingTurn) -> list[dict[str, Any]]:
        """用户没点确认就发了新消息：待确认的调用全部当作没执行，返回收好尾的历史。"""
        for cid, r in list(pending.done.items()):
            if r.pending:
                pending.done[cid] = _denied(r, ABANDONED)
        return [m for m in pending.messages + _tool_messages(pending) if m.get("role") != "system"]

    def _loop(self, messages: list[dict[str, Any]], ctx: ToolContext, first_turn: int,
              results: list[ToolResult] | None = None, start: float | None = None) -> AgentResult:
        start = start if start is not None else time.perf_counter()
        ctx.request_id = ctx.request_id or uuid.uuid4().hex[:8]
        tools = self.executor.registry.schemas(self.allowed_tools)
        results = results if results is not None else []

        def done(status: Status, answer: str, turns: int, paused: PendingTurn | None = None) -> AgentResult:
            return AgentResult(status, answer, turns, results, messages,
                               round((time.perf_counter() - start) * 1000), paused)

        turn = first_turn
        # 刚确认完的调用至少让模型再说一句，哪怕已经到了轮数上限
        while turn <= max(self.max_turns, first_turn):
            msg = self.llm.complete(messages, tools)
            # 整条原样追加：思考模式下必须把 reasoning_content 传回
            messages.append(msg)
            raw_calls = msg.get("tool_calls") or []
            if not raw_calls:
                return done("success", (msg.get("content") or "").strip(), turn)

            calls = [ToolCall.from_openai(c) for c in raw_calls]
            turn_results = self.executor.execute_all(calls, ctx)
            results.extend(r for r in turn_results if not r.pending)
            pending = PendingTurn(list(messages), calls,
                                  {c.id: r for c, r in zip(calls, turn_results)}, turn)
            if pending.waiting:
                return done("needs_approval", (msg.get("content") or "").strip(), turn, pending)
            messages.extend(_tool_messages(pending))
            turn += 1

        return done("error_max_turns", f"超过 {self.max_turns} 轮还没有得出回答，请换个问法再试。",
                    self.max_turns)


def _tool_messages(pending: PendingTurn) -> list[dict[str, Any]]:
    """这一轮每个调用对应一条 tool 消息，顺序和模型发出的调用一致。"""
    return [{"role": "tool", "tool_call_id": c.id, "content": pending.done[c.id].model_text}
            for c in pending.calls]


def _denied(r: ToolResult, reason: str) -> ToolResult:
    return ToolResult(r.call_id, r.name, ok=False, model_text=f"错误：{reason}", error=reason,
                      arguments=r.arguments)
