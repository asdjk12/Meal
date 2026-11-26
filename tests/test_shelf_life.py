"""保质期表 + 自动估算测试。用假的估算函数和内存 SQLite，不需要 API key 和 Docker。"""

import unittest
import warnings
from datetime import date, timedelta

from meal.database import Pantry, ShelfLifeBook
from meal.deepseek_client import DeepSeekError
from meal.shelf_life import Estimate, fill_expiry, shelf_life_days

TODAY = date(2026, 11, 26)


class FakeEstimator:
    def __init__(self, table=None, fail=False):
        self.table = table or {}
        self.fail = fail
        self.calls = []

    def __call__(self, names):
        self.calls.append(list(names))
        if self.fail:
            raise DeepSeekError("网络错误")
        return {n: Estimate(*self.table[n]) for n in names if n in self.table}


class ShelfLifeBookTest(unittest.TestCase):
    def setUp(self):
        self.book = ShelfLifeBook("sqlite://")

    def tearDown(self):
        self.book.engine.dispose()

    def test_estimate_does_not_overwrite(self):
        self.book.add_estimate("鸡蛋", 30, "冷藏")
        row = self.book.add_estimate("鸡蛋", 5, "常温")
        self.assertEqual((row.days, row.storage, row.source), (30, "冷藏", "llm"))

    def test_manual_wins_over_llm(self):
        self.book.add_estimate("牛奶", 7, "冷藏")
        self.book.set_manual("牛奶", 3)
        self.book.add_estimate("牛奶", 10)
        row = self.book.get_many(["牛奶"])["牛奶"]
        self.assertEqual((row.days, row.source), (3, "manual"))

    def test_validation(self):
        for days in (0, -1, 3651, 1.5, "abc", True):
            with self.subTest(days=days), self.assertRaises(ValueError):
                self.book.set_manual("x", days)
        with self.assertRaises(ValueError):
            self.book.set_manual("x", 3, "冰箱")

    def test_list_and_delete(self):
        self.book.add_estimate("苹果", 14)
        self.book.add_estimate("大米", 365, "常温")
        names = [r.name for r in self.book.list()]
        self.assertEqual(names, sorted(names))
        self.assertEqual(set(names), {"大米", "苹果"})
        self.assertTrue(self.book.delete("苹果"))
        self.assertFalse(self.book.delete("苹果"))


class ResolveTest(unittest.TestCase):
    def setUp(self):
        self.book = ShelfLifeBook("sqlite://")

    def tearDown(self):
        self.book.engine.dispose()

    def test_only_missing_names_go_to_llm_once(self):
        self.book.add_estimate("鸡蛋", 30)
        est = FakeEstimator({"牛奶": (7, "冷藏"), "西红柿": (5, "冷藏")})
        days = shelf_life_days(self.book, ["鸡蛋", "牛奶", "西红柿", "牛奶"], est)
        self.assertEqual(days, {"鸡蛋": 30, "牛奶": 7, "西红柿": 5})
        self.assertEqual(est.calls, [["牛奶", "西红柿"]])  # 一次请求，去重，不含已知的

        # 第二次全部命中，不再问 LLM
        shelf_life_days(self.book, ["牛奶", "西红柿"], est)
        self.assertEqual(len(est.calls), 1)

    def test_llm_failure_is_not_cached(self):
        days = shelf_life_days(self.book, ["牛奶"], FakeEstimator(fail=True))
        self.assertEqual(days, {})
        self.assertEqual(self.book.list(), [])

    def test_ignores_unrequested_and_invalid_estimates(self):
        est = lambda names: {"牛奶": Estimate(0, None), "外星食物": Estimate(3, None)}
        self.assertEqual(shelf_life_days(self.book, ["牛奶"], est), {})
        self.assertEqual(self.book.list(), [])


class FillExpiryTest(unittest.TestCase):
    def setUp(self):
        self.book = ShelfLifeBook("sqlite://")

    def tearDown(self):
        self.book.engine.dispose()

    def test_fills_only_missing(self):
        given = TODAY + timedelta(days=99)
        items = [{"name": "牛奶", "expires_at": None},
                 {"name": "鸡蛋", "expires_at": given},
                 {"name": "神秘调料", "expires_at": None}]
        est = FakeEstimator({"牛奶": (7, "冷藏")})
        filled = fill_expiry(items, self.book, est, today=TODAY)
        self.assertEqual(filled, ["牛奶"])
        self.assertEqual(items[0]["expires_at"], TODAY + timedelta(days=7))
        self.assertEqual(items[1]["expires_at"], given)          # 用户填了就不动
        self.assertIsNone(items[2]["expires_at"])                 # 估不出来就留空
        self.assertEqual(est.calls, [["牛奶", "神秘调料"]])       # 用户填了保质期的不问


class PantryAddApiTest(unittest.TestCase):
    def setUp(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            from fastapi.testclient import TestClient
        from meal import web

        self.pantry = Pantry("sqlite://")
        self.book = ShelfLifeBook(self.pantry.engine)
        self.est = FakeEstimator({"牛奶": (7, "冷藏"), "大米": (365, "常温")})
        web.app.dependency_overrides = {
            web.get_pantry: lambda: self.pantry,
            web.get_shelf_life_book: lambda: self.book,
            web.get_estimator: lambda: self.est,
        }
        self.web = web
        self.client = TestClient(web.app)

    def tearDown(self):
        self.web.app.dependency_overrides = {}
        self.pantry.engine.dispose()

    def test_add_fills_expiry_and_records_added_at(self):
        r = self.client.post("/api/pantry", json={"items": [
            {"name": "牛奶", "quantity": 1, "unit": "盒"},
            {"name": "鸡蛋", "quantity": 6, "unit": "个", "expires_at": "2030-01-01"},
        ]})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data["auto_expiry"], ["牛奶"])
        milk, egg = data["items"]
        self.assertEqual(milk["expires_at"], (date.today() + timedelta(days=7)).isoformat())
        self.assertEqual(egg["expires_at"], "2030-01-01")
        self.assertIsNotNone(milk["added_at"])

    def test_llm_down_still_adds(self):
        self.est.fail = True
        r = self.client.post("/api/pantry", json={"items": [{"name": "牛奶", "quantity": 1}]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["auto_expiry"], [])
        self.assertIsNone(r.json()["items"][0]["expires_at"])

    def test_shelf_life_api(self):
        self.client.post("/api/pantry", json={"items": [{"name": "大米", "quantity": 5, "unit": "斤"}]})
        items = self.client.get("/api/shelf-life").json()["items"]
        self.assertEqual([(i["name"], i["days"], i["source"]) for i in items], [("大米", 365, "llm")])

        r = self.client.put("/api/shelf-life/大米", json={"days": 180, "storage": "常温"})
        self.assertEqual((r.status_code, r.json()["source"]), (200, "manual"))
        self.assertEqual(self.client.put("/api/shelf-life/大米", json={"days": 0}).status_code, 422)

        self.assertEqual(self.client.delete("/api/shelf-life/大米").status_code, 200)
        self.assertEqual(self.client.delete("/api/shelf-life/大米").status_code, 404)


if __name__ == "__main__":
    unittest.main()
