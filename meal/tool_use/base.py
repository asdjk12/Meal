"""工具层的基础类型：Tool、ToolCall、ToolContext、ToolResult 和两种错误。

设计参照 Claude Code / Claude Agent SDK：
- 工具是一份声明（名称、说明、输入/输出类型、行为标记），执行逻辑只是其中一部分；
- 所有调用都经过同一个 ToolExecutor（查找 → 校验 → 钩子 → 权限 → 执行 → 截断 → 钩子）；
- agent 循环只认识 ToolExecutor，不认识任何具体工具。
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Generic, TypeVar

from pydantic import BaseModel

if TYPE_CHECKING:
    from ..database import Pantry, ProfileBook, ShelfLifeBook
    from .permissions import Approvals
    from ..ingredients import Ingredient
    from ..shelf_life import Estimator

NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

I = TypeVar("I", bound=BaseModel)
O = TypeVar("O", bound=BaseModel)


class ToolError(Exception):
    """工具执行失败，但模型可以据此调整（换参数、换做法）。消息原样发给模型。"""


class FatalToolError(Exception):
    """继续让模型回答没有意义的失败（如数据库连不上）：中止整个 agent 循环。"""


@dataclass
class ToolContext:
    """每次 agent 运行时注入给工具的依赖。工具不自己连数据库，方便测试时替换。"""

    pantry_provider: Callable[[], "Pantry"] | None = None
    request_id: str = ""
    # 入库时自动估算保质期用：保质期表 + 估算器（表里没有的食材问谁）。不配则不自动估算。
    shelf_life_provider: Callable[[], "ShelfLifeBook"] | None = None
    estimator: "Estimator | None" = None
    # 用户在本次会话里上传的图片：{图片编号: 字节}。工具只按编号取，模型看不到图片内容。
    images: dict[str, bytes] = field(default_factory=dict)
    # 图片 → 食材 的识别函数（默认本地 YOLO），测试时换成假的
    image_recognizer: Callable[[bytes], list["Ingredient"]] | None = None
    # 本会话里用户做过的确认。有它时，需要确认的调用不会直接被拒绝，而是暂停等用户（见 permissions.py）
    approvals: "Approvals | None" = None
    # 用户画像（过敏、偏好、常备调料）。agent 每次运行时拼进 system prompt，meal_check 用它检查硬约束
    profile_provider: Callable[[], "ProfileBook"] | None = None

    @property
    def pantry(self) -> "Pantry":
        # 懒加载：用不到仓库的对话（比如"你好"）不需要连数据库
        if self.pantry_provider is None:
            raise FatalToolError("没有配置食材仓库")
        return self.pantry_provider()

    @property
    def profile(self) -> "ProfileBook":
        if self.profile_provider is None:
            raise FatalToolError("没有配置用户画像")
        return self.profile_provider()


@dataclass
class ToolCall:
    """模型发出的一次工具调用。arguments 是模型给的原始 JSON 字符串（或已解析的 dict）。"""

    id: str
    name: str
    arguments: str | dict[str, Any]

    @classmethod
    def from_openai(cls, raw: dict[str, Any]) -> "ToolCall":
        fn = raw.get("function") or {}
        return cls(id=str(raw.get("id") or ""), name=str(fn.get("name") or ""),
                   arguments=fn.get("arguments") or "{}")


@dataclass
class ToolResult:
    """一次调用的结果。model_text 发给模型；data 给前端和日志。"""

    call_id: str
    name: str
    ok: bool
    model_text: str
    data: dict[str, Any] | None = None
    error: str | None = None
    arguments: dict[str, Any] | None = None   # 校验后的参数；校验失败时为 None
    truncated: bool = False
    duration_ms: int = 0
    # 需要用户确认、还没执行：agent 循环据此暂停。confirm 是给用户看的操作说明
    pending: bool = False
    confirm: str | None = None
    can_always_allow: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.call_id, "name": self.name, "ok": self.ok,
            "arguments": self.arguments, "data": self.data, "error": self.error,
            "truncated": self.truncated, "duration_ms": self.duration_ms,
        }


class Tool(ABC, Generic[I, O]):
    """所有工具的基类。子类声明类属性并实现 run()。

    行为标记的默认值和 Claude Code 一致，都按"最保守"取：
    - read_only=False：默认认为会改数据（不能并行，默认权限是"询问"）；
    - destructive=True：默认认为改动不可恢复。
    这些只是标记，真正的拦截在权限层（PermissionPolicy）。
    """

    name: ClassVar[str]
    description: ClassVar[str]
    Input: ClassVar[type[BaseModel]]
    Output: ClassVar[type[BaseModel]]

    read_only: ClassVar[bool] = False
    destructive: ClassVar[bool] = True
    max_result_chars: ClassVar[int] = 20_000

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if getattr(cls, "__abstractmethods__", None):
            return  # 中间抽象类不检查
        for attr in ("name", "description", "Input", "Output"):
            if not hasattr(cls, attr):
                raise TypeError(f"工具 {cls.__name__} 缺少类属性 {attr}")
        if not NAME_PATTERN.match(cls.name):
            raise TypeError(f"工具名不合法：{cls.name!r}（只能用字母、数字、_ 和 -，最长 64）")

    @abstractmethod
    def run(self, args: I, ctx: ToolContext) -> O:
        """执行工具。可预期的失败抛 ToolError，必须中止的失败抛 FatalToolError。"""

    def to_model_text(self, output: O) -> str:
        """把输出转成给模型看的文字。默认是紧凑 JSON，子类可以改成更省 token 的格式。"""
        return json.dumps(output.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))

    def describe(self, args: I, ctx: ToolContext) -> str:
        """请用户确认时显示的一句话，说清楚要做什么。由服务端根据校验后的参数生成，
        不用模型自己的描述——用户确认的是"实际会执行什么"。子类应该改写成人话。"""
        return f"{self.name}：{json.dumps(args.model_dump(mode='json'), ensure_ascii=False)}"

    def schema(self) -> dict[str, Any]:
        """OpenAI / DeepSeek 兼容的 function 定义。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": _clean_schema(self.Input.model_json_schema()),
            },
        }


def _clean_schema(node: Any) -> Any:
    """去掉 Pydantic 自动生成的 title，减少发给模型的 token；其余保持原样。"""
    if isinstance(node, dict):
        return {k: _clean_schema(v) for k, v in node.items()
                if not (k == "title" and isinstance(v, str))}
    if isinstance(node, list):
        return [_clean_schema(v) for v in node]
    return node
