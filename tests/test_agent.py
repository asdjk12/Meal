"""agent 循环测试：用脚本化的假模型，不需要 API key。"""

import json
import unittest

from meal.agent import Agent
from meal.database import Pantry
from meal.tool_use import FatalToolError, ToolContext, ToolExecutor, default_registry


class ScriptedLLM:
    """按顺序返回预先写好的 assistant 消息，并记录每次收到的 messages。"""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def complete(self, messages, tools):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools})
        return self.replies.pop(0)


def tool_call(name, args, call_id="call_1"):
    return {"role": "assistant", "content": None, "reasoning_content": "想一想",
            "tool_calls": [{"id": call_id, "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)}}]}


def answer(text):
    return {"role": "assistant", "content": text}


class AgentTest(unittest.TestCase):
    def setUp(self):
        self.pantry = Pantry("sqlite://")
        self.pantry.add("西红柿", 3, "个", "蔬菜")
        self.ctx = ToolContext(pantry_provider=lambda: self.pantry)

    def tearDown(self):
        self.pantry.engine.dispose()

    def agent(self, llm, **kw):
        return Agent(llm, ToolExecutor(default_registry()), **kw)

    def test_tool_then_answer(self):
        llm = ScriptedLLM(tool_call("pantry_list", {}), answer("有 3 个西红柿"))
        r = self.agent(llm).run("有番茄吗", self.ctx)
        self.assertEqual((r.status, r.answer, r.turns), ("success", "有 3 个西红柿", 2))
        self.assertEqual([t.name for t in r.tool_results], ["pantry_list"])

        # 第二次请求：assistant 消息原样保留（含 reasoning_content），后面跟着工具结果
        second = llm.calls[1]["messages"]
        self.assertEqual(second[2]["reasoning_content"], "想一想")
        self.assertEqual(second[3]["role"], "tool")
        self.assertEqual(second[3]["tool_call_id"], "call_1")
        self.assertIn("西红柿", second[3]["content"])
        self.assertEqual(llm.calls[0]["tools"][0]["function"]["name"], "pantry_list")

    def test_no_tool_needed(self):
        r = self.agent(ScriptedLLM(answer("你好！"))).run("你好", self.ctx)
        self.assertEqual((r.status, r.turns, r.tool_results), ("success", 1, []))

    def test_tool_error_is_sent_back(self):
        llm = ScriptedLLM(tool_call("pantry_list", {"category": "零食"}), answer("参数错了"))
        r = self.agent(llm).run("零食", self.ctx)
        self.assertFalse(r.tool_results[0].ok)
        self.assertTrue(llm.calls[1]["messages"][3]["content"].startswith("错误："))

    def test_max_turns(self):
        llm = ScriptedLLM(*[tool_call("pantry_list", {}) for _ in range(3)])
        r = self.agent(llm, max_turns=3).run("?", self.ctx)
        self.assertEqual((r.status, r.turns, len(r.tool_results)), ("error_max_turns", 3, 3))

    def test_fatal_aborts(self):
        def down():
            raise FatalToolError("连不上")
        ctx = ToolContext(pantry_provider=down)
        with self.assertRaises(FatalToolError):
            self.agent(ScriptedLLM(tool_call("pantry_list", {}))).run("有什么", ctx)

    def test_allowed_tools_limits_schemas(self):
        llm = ScriptedLLM(answer("ok"))
        self.agent(llm, allowed_tools=[]).run("hi", self.ctx)
        self.assertEqual(llm.calls[0]["tools"], [])


if __name__ == "__main__":
    unittest.main()
