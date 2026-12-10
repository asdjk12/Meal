"""推荐第一期：用户画像（表、工具、拼进提示词）和 meal_check 的测试。内存 SQLite + 假模型。"""

import json
import unittest
from datetime import date, timedelta

from meal.agent import Agent, build_agent
from meal.agent.prompts import PROFILE_UNAVAILABLE, build_system_prompt, render_profile
from meal.database import Pantry, ProfileBook
from meal.database.profile import DEFAULT_STAPLES
from meal.tool_use import PermissionPolicy, ToolCall, ToolContext, ToolExecutor, default_registry
from tests.test_agent import ScriptedLLM, answer, tool_call

TODAY = date.today()


def call(tool, **args):
    return ToolCall("c1", tool, json.dumps(args, ensure_ascii=False))


class Base(unittest.TestCase):
    def setUp(self):
        self.pantry = Pantry("sqlite://")
        self.profile = ProfileBook(self.pantry.engine)
        self.ctx = ToolContext(pantry_provider=lambda: self.pantry, profile_provider=lambda: self.profile)
        self.ex = ToolExecutor(default_registry(), PermissionPolicy(allow=["*"]))

    def tearDown(self):
        self.pantry.engine.dispose()

    def run_tool(self, tool, **args):
        r = self.ex.execute(call(tool, **args), self.ctx)
        self.assertTrue(r.ok, r.error)
        return r


class ProfileBookTest(Base):
    def test_seeds_default_staples_once(self):
        self.assertEqual([e.content for e in self.profile.list("staple")], list(DEFAULT_STAPLES))
        self.profile.remove(self.profile.list("staple")[0].id)
        ProfileBook(self.pantry.engine)   # 画像不是空的，不再补默认
        self.assertEqual(len(self.profile.list("staple")), len(DEFAULT_STAPLES) - 1)

    def test_add_dedupes_and_merges_avoid(self):
        a = self.profile.add("restriction", "对海鲜过敏", ["虾", "蟹"])
        b = self.profile.add("restriction", " 对海鲜过敏 ", ["蟹", "贝"])
        self.assertEqual(a.id, b.id)
        self.assertEqual(b.avoid, ["虾", "蟹", "贝"])
        self.assertEqual(self.profile.add("preference", "口味偏辣", ["辣椒"]).avoid, [])   # 只有硬约束有 avoid

    def test_validation_and_remove(self):
        with self.assertRaises(ValueError):
            self.profile.add("other", "x")
        with self.assertRaises(ValueError):
            self.profile.add("preference", "  ")
        e = self.profile.add("preference", "两口人")
        self.assertEqual(self.profile.remove(e.id).content, "两口人")
        self.assertIsNone(self.profile.remove(e.id))


class PromptTest(Base):
    def test_profile_rendered_with_ids(self):
        r = self.profile.add("restriction", "对花生过敏", ["花生"])
        p = self.profile.add("preference", "口味偏辣")
        text = render_profile(self.profile.list())
        self.assertIn(f"- [#{r.id}] 对花生过敏（避开：花生）", text)
        self.assertIn(f"- [#{p.id}] 口味偏辣", text)
        self.assertIn("]盐", text)

    def test_empty_sections(self):
        text = render_profile([])
        self.assertEqual(text.count("没有记录"), 3)

    def test_build_system_prompt(self):
        self.assertNotIn("## 用户画像\n", build_system_prompt(ToolContext()))
        self.assertIn("## 用户画像\n硬约束", build_system_prompt(self.ctx))

        def down():
            raise RuntimeError("db down")
        with self.assertLogs("meal.agent", "WARNING"):
            self.assertIn(PROFILE_UNAVAILABLE, build_system_prompt(ToolContext(profile_provider=down)))

    def test_agent_sends_latest_profile_each_run(self):
        llm = ScriptedLLM(answer("好"), answer("好"))
        agent = Agent(llm, self.ex)
        r = agent.run("你好", self.ctx)
        self.profile.add("restriction", "不吃香菜", ["香菜"])
        agent.run("再问一次", self.ctx, history=r.history)
        self.assertNotIn("不吃香菜", llm.calls[0]["messages"][0]["content"])
        self.assertIn("不吃香菜", llm.calls[1]["messages"][0]["content"])
        self.assertEqual(sum(m["role"] == "system" for m in llm.calls[1]["messages"]), 1)


class ProfileUpdateToolTest(Base):
    def test_add_and_remove(self):
        old = self.profile.add("preference", "不能吃辣")
        r = self.run_tool("profile_update",
                          add=[{"kind": "preference", "content": "口味偏辣"},
                               {"kind": "restriction", "content": "对海鲜过敏", "avoid": ["虾", "蟹"]}],
                          remove=[old.id, 999])
        self.assertEqual([e["content"] for e in r.data["added"]], ["口味偏辣", "对海鲜过敏"])
        self.assertEqual([e["content"] for e in r.data["removed"]], ["不能吃辣"])
        self.assertEqual(r.data["not_found"], [999])
        self.assertNotIn("不能吃辣", [e.content for e in self.profile.list()])
        self.assertEqual(self.profile.list("restriction")[0].source, "chat")

    def test_needs_something_to_do(self):
        r = self.ex.execute(call("profile_update"), self.ctx)
        self.assertFalse(r.ok)

    def test_confirm_text(self):
        old = self.profile.add("preference", "不能吃辣")
        tool = default_registry().get("profile_update")
        args = tool.Input(add=[{"kind": "restriction", "content": "对花生过敏", "avoid": ["花生"]}],
                          remove=[old.id, 999])
        self.assertEqual(tool.describe(args, self.ctx),
                         f"修改用户画像：\n- 新增硬约束：对花生过敏（避开：花生）\n"
                         f"- 删除 #{old.id} 偏好：不能吃辣\n- 删除 #999（找不到这一条）")


class MealCheckTest(Base):
    def setUp(self):
        super().setUp()
        self.pantry.add("西红柿", 3, "个", "蔬菜", expires_at=TODAY + timedelta(days=1))
        self.pantry.add("鸡蛋", 6, "个", "蛋奶", expires_at=TODAY + timedelta(days=20))
        self.pantry.add("五花肉", 0.5, "斤", "肉类", expires_at=TODAY + timedelta(days=2))
        self.pantry.add("土豆", None, None, "蔬菜")

    def check(self, dishes, **kw):
        return self.run_tool("meal_check", dishes=dishes, **kw).data

    def test_ok(self):
        d = self.check([{"name": "西红柿炒鸡蛋", "minutes": 15,
                         "uses": [{"name": "西红柿", "quantity": 2, "unit": "个"},
                                  {"name": "鸡蛋", "quantity": 3, "unit": "个"}],
                         "staples": ["油", "盐", "糖"]}])
        self.assertTrue(d["ok"])
        self.assertEqual(d["dishes"][0]["warnings"], [])
        self.assertEqual([(e["name"], e["used_in"]) for e in d["expiring"]],
                         [("西红柿", ["西红柿炒鸡蛋"]), ("五花肉", [])])

    def test_name_not_in_stock_suggests_pantry_name(self):
        d = self.check([{"name": "番茄炒蛋", "uses": [{"name": "番茄"}, {"name": "鸡蛋"}, {"name": "蛋"}]}])
        problems = d["dishes"][0]["problems"]
        self.assertFalse(d["ok"])
        self.assertIn("库里没有“番茄”：", problems[0])
        self.assertIn("库里有：鸡蛋", problems[1])

    def test_quantity(self):
        d = self.check([{"name": "红烧肉", "uses": [{"name": "五花肉", "quantity": 1, "unit": "斤"}]},
                        {"name": "回锅肉", "uses": [{"name": "五花肉", "quantity": 300, "unit": "克"}]},
                        {"name": "土豆丝", "uses": [{"name": "土豆", "quantity": 2, "unit": "个"}]}])
        self.assertEqual(d["dishes"][0]["problems"], ["五花肉 要用 1斤，库里只有 0.5斤"])
        self.assertTrue(d["dishes"][1]["ok"])   # 单位不同，不换算，不算问题
        self.assertTrue(d["dishes"][2]["ok"])   # 库里数量没记

    def test_together_sums_quantities(self):
        dishes = [{"name": "西红柿炒鸡蛋", "uses": [{"name": "鸡蛋", "quantity": 4, "unit": "个"}]},
                  {"name": "蒸蛋", "uses": [{"name": "鸡蛋", "quantity": 3, "unit": "个"}]}]
        self.assertTrue(self.check(dishes)["ok"])   # 备选方案：各自够就行
        d = self.check(dishes, together=True)
        self.assertFalse(d["ok"])
        self.assertEqual(d["together_problems"], ["几个菜加起来：鸡蛋 要用 7个，库里只有 6个"])

    def test_restrictions_checked_everywhere(self):
        self.profile.add("restriction", "对花生过敏", ["花生"])
        self.profile.add("restriction", "不吃香菜", ["香菜"])
        d = self.check([{"name": "宫保鸡丁", "buy": ["鸡胸肉", "花生米"], "staples": ["花生油"]},
                        {"name": "香菜拌土豆", "uses": [{"name": "土豆"}]}])
        self.assertEqual(d["dishes"][0]["problems"], ["违反硬约束“对花生过敏”：花生油、花生米"])
        self.assertEqual(d["dishes"][1]["problems"], ["违反硬约束“不吃香菜”：香菜拌土豆"])

    def test_constraints(self):
        d = self.check([{"name": "土豆烧肉", "minutes": 60, "uses": [{"name": "五花肉"}], "buy": ["青椒"]},
                        {"name": "炒土豆", "uses": [{"name": "土豆"}]}],
                       constraints={"max_minutes": 30, "pantry_only": True, "servings": 2, "notes": ["清淡"]})
        self.assertEqual(d["dishes"][0]["problems"],
                         ["用户要求只用家里有的，但要买：青椒", "要 60 分钟，超过了用户要求的 30 分钟"])
        self.assertEqual(d["dishes"][1]["problems"], ["用户要求 30 分钟内做好，请填 minutes"])

    def test_warnings(self):
        self.pantry.add("牛奶", 1, "盒", "蛋奶", expires_at=TODAY - timedelta(days=2))
        d = self.check([{"name": "奶香土豆泥", "uses": [{"name": "牛奶"}, {"name": "土豆"}],
                         "staples": ["盐", "黄油"]}])
        self.assertTrue(d["ok"])
        self.assertEqual(d["dishes"][0]["warnings"], [
            f"牛奶 有 1 批已过期（最早 {TODAY - timedelta(days=2)}），用之前确认还能不能吃",
            "黄油 不在常备调料里，库里也没有：放进 buy，或者跟用户确认家里有没有",
        ])
        self.assertEqual(d["expiring"][0], {"name": "牛奶", "days_left": -2, "used_in": ["奶香土豆泥"]})

    def test_model_text_says_what_next(self):
        r = self.ex.execute(call("meal_check", dishes=[{"name": "x", "uses": [{"name": "龙虾"}]}]), self.ctx)
        self.assertIn("必须修改后重新调用 meal_check", r.model_text)


class PolicyTest(Base):
    def test_build_agent_policy(self):
        policy = build_agent(llm=ScriptedLLM()).executor.permissions
        tools = default_registry()
        for name in ("pantry_list", "pantry_batches", "recognize_image", "meal_check"):
            self.assertEqual(policy.rule_for(tools.get(name)), "allow", name)
        for name in ("pantry_add", "pantry_consume", "pantry_update", "pantry_delete"):
            self.assertEqual(policy.rule_for(tools.get(name)), "ask", name)
        self.assertEqual(policy.rule_for(tools.get("profile_update")), "ask")
        self.assertFalse(policy.can_always_allow(tools.get("profile_update")))

    def test_recommend_flow_with_fake_model(self):
        """查库存 → 核对没通过 → 改了再核对 → 回答。"""
        self.pantry.add("西红柿", 3, "个", "蔬菜")
        self.profile.add("restriction", "对花生过敏", ["花生"])
        bad = {"dishes": [{"name": "花生拌西红柿", "uses": [{"name": "西红柿"}]}]}
        good = {"dishes": [{"name": "糖拌西红柿", "uses": [{"name": "西红柿"}], "staples": ["糖"]}]}
        llm = ScriptedLLM(tool_call("pantry_batches", {}), tool_call("meal_check", bad, "c2"),
                          tool_call("meal_check", good, "c3"), answer("糖拌西红柿"))
        r = Agent(llm, self.ex).run("吃什么", self.ctx)
        self.assertEqual(r.status, "success")
        self.assertFalse(r.tool_results[1].data["ok"])
        self.assertTrue(r.tool_results[2].data["ok"])
        self.assertIn("对花生过敏", llm.calls[0]["messages"][0]["content"])


if __name__ == "__main__":
    unittest.main()
