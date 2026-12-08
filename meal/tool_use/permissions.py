"""权限层：决定一次工具调用能不能执行。

和 Claude Code 一样按 deny → ask → allow 的顺序匹配，第一个命中的规则生效；
都没命中时，只读工具直接放行，其他工具需要询问用户。
规则是工具名，支持通配符，如 "pantry_*"。

"询问用户"有两种方式：
- 同步：传入 ask_user 回调，当场问（命令行、测试用）；
- 暂停：ToolContext 里带一个 Approvals（web 对话用）。还没决定的调用得到 "ask"，
  agent 循环据此暂停，把待确认的调用交给前端；用户点了允许 / 拒绝之后，
  决定写进 Approvals，再执行一次同样的调用。
两种都没有时一律拒绝。

always_ask 里的工具（如删除）每次都要确认，不能"本会话一律允许"。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any, Callable, Iterable, Literal

from .base import Tool, ToolContext

Behavior = Literal["allow", "deny", "ask"]

USER_DENIED = "用户拒绝了这次操作，没有执行"


@dataclass(frozen=True)
class PermissionDecision:
    behavior: Behavior
    reason: str = ""


@dataclass
class Approvals:
    """一个会话里用户做过的确认。

    decisions：具体某次调用（按 call_id）允许 / 拒绝；
    always_allow：用户点了"本会话一律允许"的工具名。
    """

    decisions: dict[str, bool] = field(default_factory=dict)
    always_allow: set[str] = field(default_factory=set)


# (工具, 校验后的参数, 上下文) -> 用户是否同意
AskUser = Callable[[Tool, Any, ToolContext], bool]


class PermissionPolicy:
    def __init__(self, allow: Iterable[str] = (), deny: Iterable[str] = (),
                 ask: Iterable[str] = (), ask_user: AskUser | None = None,
                 always_ask: Iterable[str] = ()):
        self.allow, self.deny, self.ask = list(allow), list(deny), list(ask)
        self.always_ask = list(always_ask)
        self.ask_user = ask_user

    def rule_for(self, tool: Tool) -> Behavior:
        for behavior, rules in (("deny", self.deny), ("ask", self.ask), ("allow", self.allow)):
            if any(fnmatchcase(tool.name, r) for r in rules):
                return behavior  # type: ignore[return-value]
        return "allow" if tool.read_only else "ask"

    def can_always_allow(self, tool: Tool) -> bool:
        """这个工具能不能"本会话一律允许"。"""
        return not any(fnmatchcase(tool.name, r) for r in self.always_ask)

    def check(self, tool: Tool, args: Any, ctx: ToolContext, call_id: str = "") -> PermissionDecision:
        behavior = self.rule_for(tool)
        if behavior == "allow":
            return PermissionDecision("allow")
        if behavior == "deny":
            return PermissionDecision("deny", f"工具 {tool.name} 已被禁用")

        approvals = ctx.approvals
        if approvals is not None:
            decided = approvals.decisions.get(call_id) if call_id else None
            if decided is True:
                return PermissionDecision("allow")
            if decided is False:
                return PermissionDecision("deny", USER_DENIED)
            if tool.name in approvals.always_allow and self.can_always_allow(tool):
                return PermissionDecision("allow")
        if self.ask_user is not None:
            if self.ask_user(tool, args, ctx):
                return PermissionDecision("allow")
            return PermissionDecision("deny", USER_DENIED)
        if approvals is not None:
            return PermissionDecision("ask")
        return PermissionDecision("deny", f"工具 {tool.name} 需要用户确认，当前无法确认")
