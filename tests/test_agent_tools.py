"""改库存的工具、图片识别工具、多轮会话和 agent 接口的测试。全部用内存 SQLite 和假模型，不需要 API key。"""

import json
import unittest
import warnings
from datetime import date, timedelta

from meal.agent import Agent, build_agent
from meal.agent.sessions import SessionStore, trim_history
from meal.database import Pantry, ProfileBook, ShelfLifeBook
from meal.ingredients import Ingredient
from meal.shelf_life import Estimate
from meal.tool_use import (Approvals, FatalToolError, PermissionPolicy, ToolCall, ToolContext, ToolExecutor,
                           default_registry)
from tests.test_agent import ScriptedLLM, answer, tool_call


def call(tool, **args):
    return ToolCall("c1", tool, json.dumps(args, ensure_ascii=False))


class FakeEstimator:
    def __init__(self, table):
        self.table, self.calls = table, []

    def __call__(self, names):
        self.calls.append(list(names))
        return {n: Estimate(*self.table[n]) for n in names if n in self.table}


class WriteToolsTest(unittest.TestCase):
    def setUp(self):
        self.pantry = Pantry("sqlite://")
        self.book = ShelfLifeBook(self.pantry.engine)
        self.est = FakeEstimator({"牛奶": (7, "冷藏")})
        self.ctx = ToolContext(pantry_provider=lambda: self.pantry,
                               shelf_life_provider=lambda: self.book, estimator=self.est)
        # 这里测工具本身的行为，全部放行；权限（确认）在 PermissionFlowTest 里测
        self.ex = ToolExecutor(default_registry(), PermissionPolicy(allow=["*"]))

    def tearDown(self):
        self.pantry.engine.dispose()

    def run_ok(self, tool, **args):
        r = self.ex.execute(call(tool, **args), self.ctx)
        self.assertTrue(r.ok, r.error)
        return r

    def test_add_fills_expiry_and_merges(self):
        r = self.run_ok("pantry_add", items=[
            {"name": "牛奶", "quantity": 1, "unit": "盒", "category": "蛋奶"},
            {"name": "鸡蛋", "quantity": 6, "unit": "个", "category": "蛋奶", "expires_at": "2030-01-01"},
        ])
        self.assertEqual(r.data["auto_expiry"], ["牛奶"])
        milk, egg = r.data["added"]
        self.assertEqual(milk["expires_at"], (date.today() + timedelta(days=7)).isoformat())
        self.assertEqual(milk["days_left"], 7)
        self.assertEqual(egg["expires_at"], "2030-01-01")
        self.assertEqual(self.book.get_many(["牛奶"])["牛奶"].days, 7)   # 估算结果记进保质期表

        # 同名同单位同保质期 → 合并成一批
        self.run_ok("pantry_add", items=[{"name": "鸡蛋", "quantity": 4, "unit": "个", "expires_at": "2030-01-01"}])
        eggs = self.pantry.list(name="鸡蛋")
        self.assertEqual([(e.quantity, e.source) for e in eggs], [(10, "text")])

    def test_add_without_shelf_life_config_still_adds(self):
        ctx = ToolContext(pantry_provider=lambda: self.pantry)
        r = self.ex.execute(call("pantry_add", items=[{"name": "牛奶", "quantity": 1}]), ctx)
        self.assertTrue(r.ok, r.error)
        self.assertEqual(r.data["auto_expiry"], [])
        self.assertIsNone(r.data["added"][0]["expires_at"])

    def test_add_rejects_bad_items(self):
        for items in ([], [{"name": ""}], [{"name": "牛奶", "quantity": -1}], [{"name": "牛奶", "category": "零食"}],
                      [{"name": "牛奶", "colour": "白"}]):
            r = self.ex.execute(call("pantry_add", items=items), self.ctx)
            self.assertFalse(r.ok, items)
        self.assertEqual(self.pantry.list(), [])

    def test_consume_oldest_first_and_unknown_name(self):
        self.pantry.add("西红柿", 2, "个", "蔬菜", "2030-01-01")
        self.pantry.add("西红柿", 3, "个", "蔬菜", "2030-02-01")
        r = self.run_ok("pantry_consume", name="西红柿", quantity=3, unit="个")
        self.assertEqual((r.data["consumed"], r.data["shortage"]), (3, 0))
        self.assertEqual([b["quantity"] for b in r.data["remaining"]], [2])   # 模型据此回答还剩多少
        self.assertEqual([(i.quantity, i.expires_at.isoformat()) for i in self.pantry.list()],
                         [(2, "2030-02-01")])

        r = self.ex.execute(call("pantry_consume", name="番茄"), self.ctx)
        self.assertFalse(r.ok)
        self.assertIn("没有名为“番茄”", r.error)
        r = self.ex.execute(call("pantry_consume", name="西"), self.ctx)
        self.assertIn("西红柿", r.error)   # 给出相近名称

    def test_consume_all(self):
        self.pantry.add("葱", None, "把", "蔬菜")
        r = self.run_ok("pantry_consume", name="葱")
        self.assertIsNone(r.data["consumed"])
        self.assertEqual(r.data["remaining"], [])
        self.assertEqual(self.pantry.list(), [])

    def test_consume_multiple_units_needs_unit(self):
        self.pantry.add("猪肉", 1, "斤", "肉类")
        self.pantry.add("猪肉", 200, "克", "肉类")
        r = self.ex.execute(call("pantry_consume", name="猪肉", quantity=1), self.ctx)
        self.assertFalse(r.ok)
        self.assertIn("请指定单位", r.error)

    def test_batches_update_delete(self):
        a = self.pantry.add("牛奶", 1, "盒", "蛋奶", date.today() + timedelta(days=1))
        self.pantry.add("大米", 5, "斤", "主食", date.today() + timedelta(days=300))
        r = self.run_ok("pantry_batches", expiring_within_days=3)
        self.assertEqual([b["name"] for b in r.data["batches"]], ["牛奶"])
        self.assertEqual(r.data["batches"][0]["id"], a.id)

        r = self.run_ok("pantry_update", id=a.id, quantity=2, expires_at="2030-05-01")
        self.assertEqual((r.data["updated"]["quantity"], r.data["updated"]["expires_at"]), (2, "2030-05-01"))
        self.assertEqual(self.pantry.get(a.id).unit, "盒")   # 没传的字段不动

        r = self.ex.execute(call("pantry_update", id=a.id), self.ctx)
        self.assertFalse(r.ok)                                   # 什么都不改
        r = self.ex.execute(call("pantry_update", id=999, quantity=1), self.ctx)
        self.assertIn("没有 id 为 999", r.error)

        self.run_ok("pantry_delete", id=a.id)
        self.assertIsNone(self.pantry.get(a.id))
        self.assertFalse(self.ex.execute(call("pantry_delete", id=a.id), self.ctx).ok)

    def test_update_can_clear_expiry(self):
        a = self.pantry.add("牛奶", 1, "盒", "蛋奶", "2030-01-01")
        r = self.run_ok("pantry_update", id=a.id, expires_at=None, name=None, category=None)
        self.assertIsNone(r.data["updated"]["expires_at"])
        self.assertEqual(r.data["updated"]["name"], "牛奶")   # 显式 null 的名称当作没传
        self.assertFalse(self.ex.execute(call("pantry_update", id=a.id, name=None), self.ctx).ok)

    def test_write_tools_default_policy(self):
        # 不经过 build_agent 的默认 PermissionPolicy：改库存的工具需要确认，没有确认回调就拒绝
        ex = ToolExecutor(default_registry())
        r = ex.execute(call("pantry_add", items=[{"name": "牛奶"}]), self.ctx)
        self.assertFalse(r.ok)
        self.assertIn("需要用户确认", r.error)
        self.assertEqual(self.pantry.list(), [])

    def test_confirm_texts(self):
        a = self.pantry.add("牛奶", 2, "盒", "乳制品", expires_at=date(2026, 12, 20))
        tools = default_registry()
        desc = lambda tool_name, **args: tools.get(tool_name).describe(tools.get(tool_name).Input(**args), self.ctx)
        self.assertEqual(desc("pantry_consume", name="牛奶", quantity=1, unit="盒"), "用掉：牛奶 1 盒（现有 2 盒）")
        self.assertEqual(desc("pantry_consume", name="牛奶"), "用掉：牛奶 全部用完（现有 2 盒）")
        self.assertEqual(desc("pantry_update", id=a.id, quantity=3),
                         f"修改 批次 #{a.id}（牛奶 2 盒，保质期到 2026-12-20）：\n- 数量：2 → 3")
        self.assertEqual(desc("pantry_delete", id=999), "删除批次 #999（库里找不到这一批）")

    def test_database_down_is_fatal(self):
        def down():
            from sqlalchemy.exc import OperationalError
            raise OperationalError("select 1", {}, Exception("refused"))
        ctx = ToolContext(pantry_provider=down)
        with self.assertRaises(FatalToolError):
            self.ex.execute(call("pantry_add", items=[{"name": "牛奶"}]), ctx)


class RecognizeImageToolTest(unittest.TestCase):
    def setUp(self):
        self.seen = []

        def fake(data):
            self.seen.append(data)
            return [Ingredient("苹果", 3.0, "个", "水果", 0.912), Ingredient("香蕉", 1.0, "根", "水果", 0.4)]

        self.ctx = ToolContext(images={"img1": b"jpeg"}, image_recognizer=fake)
        self.ex = ToolExecutor(default_registry())

    def test_recognize(self):
        r = self.ex.execute(call("recognize_image", image_id="img1"), self.ctx)
        self.assertTrue(r.ok, r.error)   # 只读，默认权限就放行
        self.assertEqual(self.seen, [b"jpeg"])
        self.assertEqual([(i["name"], i["quantity"], i["confidence"]) for i in r.data["items"]],
                         [("苹果", 3, 0.91), ("香蕉", 1, 0.4)])

    def test_unknown_image(self):
        r = self.ex.execute(call("recognize_image", image_id="img9"), self.ctx)
        self.assertFalse(r.ok)
        self.assertIn("img1", r.error)


class MultiTurnTest(unittest.TestCase):
    def setUp(self):
        self.pantry = Pantry("sqlite://")
        # 用户之前点过"本会话一律允许"入库
        self.ctx = ToolContext(pantry_provider=lambda: self.pantry,
                               approvals=Approvals(always_allow={"pantry_add"}))

    def tearDown(self):
        self.pantry.engine.dispose()

    def test_history_is_sent_and_returned(self):
        llm = ScriptedLLM(
            tool_call("pantry_add", {"items": [{"name": "西红柿", "quantity": 2, "unit": "个"}]}),
            answer("已入库 2 个西红柿"),
            answer("刚才存的是西红柿"),
        )
        agent = build_agent(llm=llm)
        first = agent.run("买了两个番茄", self.ctx)
        self.assertEqual(first.answer, "已入库 2 个西红柿")
        self.assertEqual([m["role"] for m in first.history], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(self.pantry.list()[0].name, "西红柿")

        second = agent.run("刚才存了什么", self.ctx, history=first.history)
        sent = llm.calls[2]["messages"]
        self.assertEqual(sent[0]["role"], "system")
        self.assertIn("今天是", sent[0]["content"])
        self.assertEqual([m["role"] for m in sent[1:]], ["user", "assistant", "tool", "assistant", "user"])
        self.assertEqual(len(second.history), 6)

    def test_trim_history_keeps_tool_pairs(self):
        msgs = []
        for n in range(5):
            msgs += [{"role": "user", "content": str(n)}, {"role": "assistant", "tool_calls": [1]},
                     {"role": "tool", "content": "x"}, {"role": "assistant", "content": "ok"}]
        trimmed = trim_history(msgs, limit=6)
        self.assertEqual(trimmed[0], {"role": "user", "content": "4"})
        self.assertEqual(len(trimmed), 4)
        self.assertIs(trim_history(msgs, limit=100), msgs)

    def test_session_store(self):
        store = SessionStore(max_sessions=2)
        a = store.get_or_create()
        self.assertIs(store.get_or_create(a.id), a)
        self.assertEqual([a.add_image(b"1"), a.add_image(b"2")], ["img1", "img2"])
        b, c = store.get_or_create(), store.get_or_create()
        self.assertIsNone(store.get(a.id))           # 最久没用的被淘汰
        self.assertIsNot(store.get_or_create("nope"), b)
        self.assertTrue(store.delete(c.id))


class AgentApiTest(unittest.TestCase):
    def setUp(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            from fastapi.testclient import TestClient
        from meal import web

        self.pantry = Pantry("sqlite://")
        self.book = ShelfLifeBook(self.pantry.engine)
        self.profile = ProfileBook(self.pantry.engine)
        self.store = SessionStore()
        self.llm = ScriptedLLM()
        web.app.dependency_overrides = {
            web.get_pantry: lambda: self.pantry,
            web.get_shelf_life_book: lambda: self.book,
            web.get_profile_book: lambda: self.profile,
            web.get_estimator: lambda: FakeEstimator({"西红柿": (7, "冷藏")}),
            web.get_sessions: lambda: self.store,
        }
        self.orig_agent = web.get_agent
        web.get_agent = lambda: build_agent(llm=self.llm)
        self.web = web
        self.client = TestClient(web.app)

    def tearDown(self):
        self.web.app.dependency_overrides = {}
        self.web.get_agent = self.orig_agent
        self.pantry.engine.dispose()

    def chat(self, message, sid=None):
        r = self.client.post("/api/agent/chat", json={"message": message, "session_id": sid})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def approve(self, sid, decision):
        r = self.client.post(f"/api/agent/sessions/{sid}/approve", json={"decision": decision})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_chat_adds_and_keeps_session(self):
        self.llm.replies += [
            tool_call("pantry_add", {"items": [{"name": "西红柿", "quantity": 2, "unit": "个", "category": "蔬菜"}]}),
            answer("已入库"),
            answer("你刚存了西红柿"),
        ]
        data = self.chat("买了两个番茄")
        sid = data["session_id"]
        # 先暂停等确认：还没入库，确认说明由服务端生成
        self.assertEqual(data["status"], "needs_approval")
        self.assertEqual(data["tool_calls"], [])
        self.assertEqual(data["pending"], [{"id": "call_1", "name": "pantry_add", "can_always_allow": True,
                                            "confirm": "入库：\n- 西红柿 2 个，保质期自动估算"}])
        self.assertEqual(self.pantry.list(), [])

        data = self.approve(sid, "allow")
        self.assertEqual((data["status"], data["answer"]), ("success", "已入库"))
        self.assertEqual([t["name"] for t in data["tool_calls"]], ["pantry_add"])
        self.assertEqual(data["tool_calls"][0]["data"]["auto_expiry"], ["西红柿"])
        item = self.pantry.list()[0]
        self.assertEqual((item.name, item.quantity, item.expires_at),
                         ("西红柿", 2, date.today() + timedelta(days=7)))

        self.assertEqual(self.chat("刚才存了什么", sid)["session_id"], sid)
        self.assertEqual(len(self.llm.calls[-1]["messages"]), 6)   # system + 上一轮 4 条 + 这条

        self.assertEqual(self.client.delete(f"/api/agent/sessions/{sid}").json(), {"deleted": True})

    def test_deny(self):
        self.llm.replies += [tool_call("pantry_add", {"items": [{"name": "西红柿"}]}), answer("好的，没存")]
        sid = self.chat("买了番茄")["session_id"]
        data = self.approve(sid, "deny")
        self.assertEqual(data["answer"], "好的，没存")
        self.assertEqual(self.pantry.list(), [])
        self.assertIn("用户拒绝", data["tool_calls"][0]["error"])
        self.assertIn("用户拒绝", self.llm.calls[-1]["messages"][-1]["content"])   # 模型看到了拒绝
        # 处理过了再点：409
        r = self.client.post(f"/api/agent/sessions/{sid}/approve", json={"decision": "allow"})
        self.assertEqual(r.status_code, 409)

    def test_always_allow_skips_later_asks_but_not_delete(self):
        add = lambda n, cid: tool_call("pantry_add", {"items": [{"name": n}]}, cid)
        self.llm.replies += [add("西红柿", "c1"), answer("存了"), add("黄瓜", "c2"), answer("也存了"),
                             tool_call("pantry_delete", {"id": 1}, "c3")]
        sid = self.chat("买了番茄")["session_id"]
        self.approve(sid, "always")
        data = self.chat("还有黄瓜", sid)          # 不再询问，直接入库
        self.assertEqual(data["status"], "success")
        self.assertEqual(sorted(i.name for i in self.pantry.list()), ["西红柿", "黄瓜"])
        data = self.chat("删掉番茄", sid)          # 删除每次都问
        self.assertEqual(data["status"], "needs_approval")
        self.assertFalse(data["pending"][0]["can_always_allow"])
        self.assertIn("不可恢复", data["pending"][0]["confirm"])

    def test_new_message_abandons_pending(self):
        self.llm.replies += [tool_call("pantry_add", {"items": [{"name": "西红柿"}]}), answer("那就不存")]
        sid = self.chat("买了番茄")["session_id"]
        self.chat("算了，不用存", sid)
        sent = self.llm.calls[-1]["messages"]
        self.assertEqual([m["role"] for m in sent[1:]], ["user", "assistant", "tool", "user"])
        self.assertIn("没有执行", sent[3]["content"])
        self.assertEqual(self.pantry.list(), [])
        self.assertIsNone(self.store.get(sid).pending)

    def test_reads_run_without_approval(self):
        self.pantry.add("西红柿", 2, "个", "蔬菜")
        self.llm.replies += [tool_call("pantry_list", {}), tool_call("pantry_batches", {}, "call_2"),
                             answer("有 2 个西红柿")]
        data = self.chat("我有什么")
        self.assertEqual(data["status"], "success")
        self.assertNotIn("pending", data)
        self.assertEqual([t["name"] for t in data["tool_calls"]], ["pantry_list", "pantry_batches"])

    def test_one_card_for_read_and_write_in_same_turn(self):
        self.llm.replies += [
            {"role": "assistant", "content": "我来看看", "tool_calls": [
                {"id": "r1", "type": "function", "function": {"name": "pantry_list", "arguments": "{}"}},
                {"id": "w1", "type": "function",
                 "function": {"name": "pantry_add", "arguments": json.dumps({"items": [{"name": "鸡蛋"}]})}},
            ]},
            answer("好了"),
        ]
        data = self.chat("看看库存然后存鸡蛋")
        self.assertEqual(data["answer"], "我来看看")
        self.assertEqual([t["name"] for t in data["tool_calls"]], ["pantry_list"])   # 读已经执行了
        self.assertEqual([p["id"] for p in data["pending"]], ["w1"])   # 只有写要确认
        data = self.approve(data["session_id"], "allow")
        self.assertEqual([t["name"] for t in data["tool_calls"]], ["pantry_add"])
        sent = self.llm.calls[-1]["messages"]
        self.assertEqual([m.get("tool_call_id") for m in sent[-2:]], ["r1", "w1"])   # 顺序和调用一致
        self.assertEqual(self.pantry.list()[0].name, "鸡蛋")

    def test_image_upload_then_chat(self):
        r = self.client.post("/api/agent/images", files={"file": ("a.jpg", b"jpeg", "image/jpeg")})
        self.assertEqual(r.status_code, 200, r.text)
        up = r.json()
        self.assertEqual(up["image_id"], "img1")
        self.assertEqual(self.store.get(up["session_id"]).images, {"img1": b"jpeg"})

        self.llm.replies.append(answer("收到"))
        r = self.client.post("/api/agent/chat", json={"session_id": up["session_id"], "image_ids": ["img1"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.llm.calls[-1]["messages"][-1]["content"], "[图片 img1]")

        r = self.client.post("/api/agent/chat", json={"session_id": up["session_id"], "image_ids": ["img7"]})
        self.assertEqual(r.status_code, 400)

    def test_empty_message(self):
        self.assertEqual(self.client.post("/api/agent/chat", json={"message": "  "}).status_code, 400)

    def test_failed_turn_does_not_touch_history(self):
        from meal.deepseek_client import DeepSeekError

        class Down:
            def complete(self, *_):
                raise DeepSeekError("超时")
        self.web.get_agent = lambda: build_agent(llm=Down())
        r = self.client.post("/api/agent/chat", json={"message": "你好"})
        self.assertEqual(r.status_code, 502)
        self.assertTrue(all(not s.history for s in self.store._sessions.values()))


if __name__ == "__main__":
    unittest.main()
