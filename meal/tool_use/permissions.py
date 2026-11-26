"""权限层：决定一次工具调用能不能执行。

和 Claude Code 一样按 deny → ask → allow 的顺序匹配，第一个命中的规则生效；
都没命中时，只读工具直接放行，其他工具需要询问用户。
规则是工具名，支持通配符，如 "pantry_*"。

"询问用户"目前没有界面：没有提供 ask_user 回调时一律拒绝。
以后做"确认后扣库存"时，传入一个真正去问用户的回调即可。
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any, Callable, Iterable, Literal

from .base import Tool, ToolContext

Behavior = Literal["allow", "deny", "ask"]


@dataclass(frozen=True)
class PermissionDecision:
    behavior: Literal["allow", "deny"]
    reason: str = ""


# (工具, 校验后的参数, 上下文) -> 用户是否同意
AskUser = Callable[[Tool, Any, ToolContext], bool]


class PermissionPolicy:
    def __init__(self, allow: Iterable[str] = (), deny: Iterable[str] = (),
                 ask: Iterable[str] = (), ask_user: AskUser | None = None):
        self.allow, self.deny, self.ask = list(allow), list(deny), list(ask)
        self.ask_user = ask_user

    def rule_for(self, tool: Tool) -> Behavior:
        for behavior, rules in (("deny", self.deny), ("ask", self.ask), ("allow", self.allow)):
            if any(fnmatchcase(tool.name, r) for r in rules):
                return behavior  # type: ignore[return-value]
        return "allow" if tool.read_only else "ask"

    def check(self, tool: Tool, args: Any, ctx: ToolContext) -> PermissionDecision:
        behavior = self.rule_for(tool)
        if behavior == "allow":
            return PermissionDecision("allow")
        if behavior == "deny":
            return PermissionDecision("deny", f"工具 {tool.name} 已被禁用")
        if self.ask_user is None:
            return PermissionDecision("deny", f"工具 {tool.name} 需要用户确认，当前无法确认")
        if self.ask_user(tool, args, ctx):
            return PermissionDecision("allow")
        return PermissionDecision("deny", "用户拒绝了这次操作")
