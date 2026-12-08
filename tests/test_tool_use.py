"""工具层测试：注册表、执行流水线、权限、钩子、pantry_list。不需要数据库和 API key。"""

import json
import unittest

from pydantic import BaseModel
from sqlalchemy.exc import OperationalError

from meal.database import Pantry
from meal.tool_use import (Approvals, FatalToolError, Hooks, PermissionPolicy, Tool, ToolCall, ToolContext,
                           ToolError, ToolExecutor, ToolRegistry, default_registry)

# ---------- 测试用的假工具 ----------

class EchoIn(BaseModel):
    text: str
    times: int = 1


class EchoOut(BaseModel):
    text: str


class EchoTool(Tool[EchoIn, EchoOut]):
    name = "echo"
    description = "重复文字"
    Input, Output = EchoIn, EchoOut
    read_only, destructive = True, False

    def run(self, args, ctx):
        if args.text == "bad":
            raise ToolError("不能输入 bad")
        if args.text == "boom":
            raise RuntimeError("secret detail")
        if args.text == "fatal":
            raise FatalToolError("挂了")
        return EchoOut(text=args.text * args.times)


class WriteTool(EchoTool):
    name = "write_something"
    read_only, destructive = False, True


def call(name="echo", **args):
    return ToolCall(id="c1", name=name, arguments=json.dumps(args))


class RegistryTest(unittest.TestCase):
    def test_register_and_schema(self):
        reg = ToolRegistry([EchoTool(), WriteTool()])
        self.assertEqual(reg.names(), ["echo", "write_something"])
        s = reg.schemas(["echo"])
        self.assertEqual(len(s), 1)
        fn = s[0]["function"]
        self.assertEqual(fn["name"], "echo")
        self.assertEqual(fn["parameters"]["required"], ["text"])
        self.assertNotIn("title", json.dumps(fn["parameters"]))
        self.assertEqual(len(reg.schemas(["*"])), 2)

    def test_duplicate_name(self):
        with self.assertRaises(ValueError):
            ToolRegistry([EchoTool(), EchoTool()])

    def test_bad_tool_name(self):
        with self.assertRaises(TypeError):
            class Bad(EchoTool):
                name = "有空格 的名字"


class ExecutorTest(unittest.TestCase):
    def setUp(self):
        self.ctx = ToolContext()
        self.ex = ToolExecutor(ToolRegistry([EchoTool(), WriteTool()]))

    def test_success(self):
        r = self.ex.execute(call(text="ab", times=2), self.ctx)
        self.assertTrue(r.ok)
        self.assertEqual(r.data, {"text": "abab"})
        self.assertEqual(r.arguments, {"text": "ab", "times": 2})
        self.assertEqual(json.loads(r.model_text), {"text": "abab"})

    def test_unknown_tool(self):
        r = self.ex.execute(call("nope"), self.ctx)
        self.assertFalse(r.ok)
        self.assertIn("echo", r.model_text)  # 告诉模型有哪些工具

    def test_bad_json_and_validation(self):
        for arguments in ("{not json", "[1, 2]", json.dumps({"times": 1}), json.dumps({"text": 1})):
            with self.subTest(arguments=arguments):
                r = self.ex.execute(ToolCall("c", "echo", arguments), self.ctx)
                self.assertFalse(r.ok)
                self.assertTrue(r.model_text.startswith("错误："))

    def test_empty_arguments_mean_empty_object(self):
        r = self.ex.execute(ToolCall("c", "echo", ""), self.ctx)
        self.assertFalse(r.ok)
        self.assertIn("text", r.error)

    def test_tool_error_goes_to_model(self):
        r = self.ex.execute(call(text="bad"), self.ctx)
        self.assertEqual((r.ok, r.error), (False, "不能输入 bad"))

    def test_unexpected_exception_hides_details(self):
        with self.assertLogs("meal.tool_use", "ERROR"):
            r = self.ex.execute(call(text="boom"), self.ctx)
        self.assertFalse(r.ok)
        self.assertNotIn("secret detail", r.model_text)
        self.assertIn("RuntimeError", r.model_text)

    def test_fatal_propagates(self):
        with self.assertRaises(FatalToolError):
            self.ex.execute(call(text="fatal"), self.ctx)

    def test_truncation(self):
        class Small(EchoTool):
            name = "small"
            max_result_chars = 20
        ex = ToolExecutor(ToolRegistry([Small()]))
        r = ex.execute(call("small", text="x", times=100), self.ctx)
        self.assertTrue(r.ok and r.truncated)
        self.assertIn("已截断", r.model_text)
        self.assertEqual(len(r.data["text"]), 100)  # data 不截断

    def test_execute_all_keeps_order(self):
        rs = self.ex.execute_all([call(text="a"), call("nope"), call(text="b")], self.ctx)
        self.assertEqual([r.ok for r in rs], [True, False, True])


class PermissionTest(unittest.TestCase):
    def setUp(self):
        self.ctx = ToolContext()
        self.reg = ToolRegistry([EchoTool(), WriteTool()])

    def run_call(self, policy, name, **args):
        return ToolExecutor(self.reg, policy).execute(call(name, text="a", **args), self.ctx)

    def test_defaults(self):
        self.assertTrue(self.run_call(PermissionPolicy(), "echo").ok)
        r = self.run_call(PermissionPolicy(), "write_something")
        self.assertFalse(r.ok)
        self.assertIn("需要用户确认", r.error)

    def test_ask_user(self):
        asked = []
        yes = PermissionPolicy(ask_user=lambda t, a, c: asked.append(t.name) or True)
        no = PermissionPolicy(ask_user=lambda t, a, c: False)
        self.assertTrue(self.run_call(yes, "write_something").ok)
        self.assertEqual(asked, ["write_something"])
        self.assertIn("用户拒绝", self.run_call(no, "write_something").error)

    def test_approvals_pause_then_decide(self):
        p = PermissionPolicy(always_ask=["write_*"])
        self.ctx.approvals = Approvals()
        r = self.run_call(p, "write_something")
        self.assertTrue(r.pending)
        self.assertFalse(r.can_always_allow)
        self.assertIn("write_something", r.confirm)
        self.ctx.approvals.decisions[r.call_id] = True
        self.assertTrue(self.run_call(p, "write_something").ok)
        self.ctx.approvals.decisions[r.call_id] = False
        self.assertIn("用户拒绝", self.run_call(p, "write_something").error)
        # always_ask 里的工具，一律允许也不算数
        self.ctx.approvals = Approvals(always_allow={"write_something"})
        self.assertTrue(self.run_call(p, "write_something").pending)
        self.assertTrue(self.run_call(PermissionPolicy(), "write_something").ok)

    def test_rule_order_deny_ask_allow(self):
        p = PermissionPolicy(allow=["*"], deny=["echo"])
        self.assertFalse(self.run_call(p, "echo").ok)              # deny 优先于 allow
        self.assertTrue(self.run_call(p, "write_something").ok)    # allow 放行写工具
        p = PermissionPolicy(allow=["echo"], ask=["e*"])
        self.assertIn("需要用户确认", self.run_call(p, "echo").error)  # ask 优先于 allow


class HooksTest(unittest.TestCase):
    def test_before_blocks_and_after_sees_result(self):
        seen = []
        hooks = Hooks(before=[lambda c, t, a, ctx: "不许" if a.text == "no" else None],
                      after=[lambda c, r, ctx: seen.append((r.name, r.ok))])
        ex = ToolExecutor(ToolRegistry([EchoTool()]), hooks=hooks)
        ctx = ToolContext()
        self.assertTrue(ex.execute(call(text="yes"), ctx).ok)
        r = ex.execute(call(text="no"), ctx)
        self.assertIn("不许", r.error)
        self.assertEqual(seen, [("echo", True), ("echo", False)])

    def test_broken_hook_does_not_break_call(self):
        def broken(*_):
            raise RuntimeError("x")
        ex = ToolExecutor(ToolRegistry([EchoTool()]), hooks=Hooks(before=[broken], after=[broken]))
        with self.assertLogs("meal.tool_use", "ERROR"):
            self.assertTrue(ex.execute(call(text="a"), ToolContext()).ok)


class PantryListTest(unittest.TestCase):
    def setUp(self):
        self.pantry = Pantry("sqlite://")
        self.ctx = ToolContext(pantry_provider=lambda: self.pantry)
        self.ex = ToolExecutor(default_registry())

    def tearDown(self):
        self.pantry.engine.dispose()

    def items(self, **args):
        r = self.ex.execute(call("pantry_list", **args), self.ctx)
        self.assertTrue(r.ok, r.error)
        return {i["name"]: i for i in r.data["items"]}, r

    def test_summarises_by_name_and_unit(self):
        self.pantry.add("鸡蛋", 4, "个", "蛋奶", "2026-01-01")
        self.pantry.add("鸡蛋", 6, "个", "蛋奶", "2026-02-01", note="土鸡蛋")
        self.pantry.add("猪肉", 1, "斤", "肉类")
        self.pantry.add("猪肉", 200, "克", "肉类")
        self.pantry.add("葱", None, "把", "蔬菜")
        r = self.ex.execute(call("pantry_list"), self.ctx)
        self.assertTrue(r.ok, r.error)
        rows = [(i["name"], i["unit"], i["quantity"]) for i in r.data["items"]]
        # 按分类顺序（蔬菜 → 肉类 → 蛋奶），过期与否不区分
        self.assertEqual(rows, [("葱", "把", None), ("猪肉", "克", 200), ("猪肉", "斤", 1), ("鸡蛋", "个", 10)])
        self.assertEqual(r.data["items"][-1]["notes"], ["土鸡蛋"])
        self.assertEqual(r.data["count"], 4)
        # pantry_list 只管"有什么、有多少"；保质期由 pantry_batches 负责
        for word in ("expire", "days_left", "today"):
            self.assertNotIn(word, r.model_text)
            self.assertNotIn(word, json.dumps(default_registry().schemas(["pantry_list"])))

    def test_category_filter(self):
        self.pantry.add("牛奶", 1, "盒", "蛋奶")
        self.pantry.add("苹果", 3, "个", "水果")
        self.assertEqual(set(self.items(category="蛋奶")[0]), {"牛奶"})

    def test_rejects_bad_arguments(self):
        for args in ({"category": "零食"}, {"expiring_within_days": 3}, {"name": "鸡蛋"}):
            with self.subTest(args=args):
                c = ToolCall("c", "pantry_list", json.dumps(args))
                self.assertFalse(self.ex.execute(c, self.ctx).ok)

    def test_empty_pantry(self):
        items, r = self.items()
        self.assertEqual(items, {})
        self.assertIn("没有符合条件的食材", r.model_text)

    def test_database_down_is_fatal(self):
        def down():
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))
        ctx = ToolContext(pantry_provider=down)
        with self.assertRaises(FatalToolError):
            self.ex.execute(call("pantry_list"), ctx)


if __name__ == "__main__":
    unittest.main()
