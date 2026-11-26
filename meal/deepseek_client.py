"""DeepSeek Chat Completions（OpenAI 兼容格式）的最小封装。"""

from __future__ import annotations

import json
from typing import Any

import requests

from . import config


class DeepSeekError(RuntimeError):
    pass


def chat_json(messages: list[dict[str, Any]], model: str, thinking: bool | None = None) -> dict[str, Any]:
    """调用 chat/completions，要求模型返回 JSON 对象，并解析成 dict。

    thinking 为 None 时不传（用 API 默认：开启思考）；传 False 关闭思考，更快。
    """
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "response_format": {"type": "json_object"},
        "temperature": 0.1,
    }
    if thinking is not None:
        payload["thinking"] = {"type": "enabled" if thinking else "disabled"}
    data = _post(payload)
    content = data["choices"][0]["message"].get("content") or ""
    try:
        return json.loads(content)
    except json.JSONDecodeError as e:
        raise DeepSeekError(f"模型没有返回合法 JSON: {content[:500]}") from e


def chat_with_tools(messages: list[dict[str, Any]], model: str, tools: list[dict[str, Any]],
                    thinking: bool = False) -> dict[str, Any]:
    """带工具定义调用一次，返回 assistant 消息（原样，含 tool_calls / reasoning_content）。

    思考模式下带 tools 时，之后每次请求都必须把 reasoning_content 原样传回，否则 API 返回 400；
    所以调用方应把返回的消息整条追加进 messages。
    """
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "thinking": {"type": "enabled" if thinking else "disabled"},
    }
    if tools:
        payload["tools"] = tools
    data = _post(payload)
    try:
        return data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as e:
        raise DeepSeekError(f"DeepSeek 返回格式不对：{str(data)[:500]}") from e


def _post(payload: dict[str, Any]) -> dict[str, Any]:
    if not config.DEEPSEEK_API_KEY:
        raise DeepSeekError("缺少环境变量 DEEPSEEK_API_KEY")
    try:
        resp = requests.post(
            f"{config.DEEPSEEK_BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {config.DEEPSEEK_API_KEY}"},
            json=payload,
            timeout=config.REQUEST_TIMEOUT,
        )
    except requests.RequestException as e:  # 超时、断网等
        raise DeepSeekError(f"请求 DeepSeek 失败：{e}") from e
    if resp.status_code != 200:
        raise DeepSeekError(f"DeepSeek API {resp.status_code}: {resp.text[:500]}")
    try:
        return resp.json()
    except ValueError as e:
        raise DeepSeekError(f"DeepSeek 返回的不是 JSON：{resp.text[:500]}") from e
