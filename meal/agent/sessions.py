"""多轮对话的会话存储（进程内存）：每个会话记对话历史、上传的图片和权限确认状态。

服务重启会话就没了，测试和单机使用够用；以后要持久化再换成数据库实现，接口不变。
"""

from __future__ import annotations

import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..tool_use import Approvals

if TYPE_CHECKING:
    from .loop import PendingTurn

MAX_SESSIONS = 100          # 超过后淘汰最久没用的会话
MAX_IMAGES = 20             # 每个会话最多保存几张图片
MAX_HISTORY_MESSAGES = 60   # 历史太长时从最早的一轮开始丢


@dataclass
class Session:
    id: str
    history: list[dict[str, Any]] = field(default_factory=list)
    images: dict[str, bytes] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # 暂停中、等用户确认的那一轮；有它时 history 还不完整
    pending: "PendingTurn | None" = None
    # 用户点过"本会话一律允许"的工具名
    always_allow: set[str] = field(default_factory=set)
    _next_image: int = 1

    def approvals(self) -> Approvals:
        """每次请求一个新的 Approvals：具体调用的决定只在这次请求里有效，一律允许跨请求保留。"""
        return Approvals(always_allow=self.always_allow)

    def add_image(self, data: bytes) -> str:
        if len(self.images) >= MAX_IMAGES:
            self.images.pop(next(iter(self.images)))   # 丢最早的一张
        image_id = f"img{self._next_image}"
        self._next_image += 1
        self.images[image_id] = data
        return image_id

    def set_history(self, messages: list[dict[str, Any]]) -> None:
        self.history = trim_history(messages)


def trim_history(messages: list[dict[str, Any]], limit: int = MAX_HISTORY_MESSAGES) -> list[dict[str, Any]]:
    """只保留最近的消息，并且从某条 user 消息开始截，保证 tool_calls 和工具结果不被拆开。"""
    if len(messages) <= limit:
        return messages
    starts = [i for i, m in enumerate(messages) if m.get("role") == "user" and i >= len(messages) - limit]
    return messages[starts[0]:] if starts else []


class SessionStore:
    def __init__(self, max_sessions: int = MAX_SESSIONS):
        self.max_sessions = max_sessions
        self._sessions: OrderedDict[str, Session] = OrderedDict()
        self._lock = threading.Lock()

    def get_or_create(self, session_id: str | None = None) -> Session:
        """session_id 为空或已过期就新建一个。"""
        with self._lock:
            if session_id and session_id in self._sessions:
                self._sessions.move_to_end(session_id)
                return self._sessions[session_id]
            s = Session(uuid.uuid4().hex[:12])
            self._sessions[s.id] = s
            while len(self._sessions) > self.max_sessions:
                self._sessions.popitem(last=False)
            return s

    def get(self, session_id: str) -> Session | None:
        with self._lock:
            return self._sessions.get(session_id)

    def delete(self, session_id: str) -> bool:
        with self._lock:
            return self._sessions.pop(session_id, None) is not None
