"""仓库逻辑测试。

默认用内存 SQLite，不需要启动 Docker。
想在真实 PostgreSQL 上跑：设置 MEAL_TEST_DATABASE_URL（会清空 pantry_items 表，别指向正式库）。
"""

import os
import unittest
from datetime import date, timedelta

from meal.database import Base, Pantry, item_to_dict
from meal.ingredients import Ingredient

TEST_URL = os.environ.get("MEAL_TEST_DATABASE_URL", "sqlite://")
TODAY = date.today()


def d(days: int) -> date:
    return TODAY + timedelta(days=days)


class PantryTest(unittest.TestCase):
    def setUp(self):
        self.p = Pantry(TEST_URL)
        with self.p.engine.begin() as conn:
            for t in reversed(Base.metadata.sorted_tables):
                conn.execute(t.delete())

    def tearDown(self):
        self.p.engine.dispose()

    # ---------- 入库 ----------

    def test_same_batch_merges(self):
        a = self.p.add("鸡蛋", 6, "个", "蛋奶", d(10))
        b = self.p.add("鸡蛋", 4, "个", "蛋奶", d(10).isoformat())
        self.assertEqual(a.id, b.id)
        self.assertEqual(b.quantity, 10)
        self.assertEqual(len(self.p.list()), 1)

    def test_different_expiry_or_unit_is_new_batch(self):
        self.p.add("鸡蛋", 6, "个", "蛋奶", d(10))
        self.p.add("鸡蛋", 6, "个", "蛋奶", d(20))
        self.p.add("鸡蛋", 1, "盒", "蛋奶", d(10))
        self.p.add("鸡蛋", 2, "个", "蛋奶")  # 无保质期
        self.assertEqual(len(self.p.list()), 4)

    def test_unknown_quantity_stays_unknown(self):
        self.p.add("葱", None, "把")
        item = self.p.add("葱", 2, "把")
        self.assertIsNone(item.quantity)

    def test_add_cleans_input(self):
        item = self.p.add("  西红柿 ", "3", " 个 ", "不存在的分类", "", "奇怪来源")
        self.assertEqual((item.name, item.quantity, item.unit), ("西红柿", 3.0, "个"))
        self.assertEqual((item.category, item.source, item.expires_at), ("其他", "manual", None))
        self.assertIsNotNone(item.added_at)

    def test_add_rejects_bad_input(self):
        for kwargs in ({"name": ""}, {"name": "x", "quantity": -1}, {"name": "x", "quantity": "abc"},
                       {"name": "x", "expires_at": "明天"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.p.add(**kwargs)

    def test_add_ingredients(self):
        items = self.p.add_ingredients([
            Ingredient("苹果", 3, "个", "水果", 0.9),
            Ingredient("五花肉", 0.5, "斤", "肉类", 1.0),
        ], source="image", expires_at=d(5))
        self.assertEqual([i.name for i in items], ["苹果", "五花肉"])
        self.assertTrue(all(i.source == "image" and i.expires_at == d(5) for i in items))

    # ---------- 查询 ----------

    def test_list_sorted_by_expiry_nulls_last(self):
        self.p.add("A", 1, expires_at=None)
        self.p.add("B", 1, expires_at=d(5))
        self.p.add("C", 1, expires_at=d(-1))
        self.assertEqual([i.name for i in self.p.list()], ["C", "B", "A"])

    def test_list_filters(self):
        self.p.add("西红柿", 2, "个", "蔬菜")
        self.p.add("小西红柿", 10, "个", "水果")
        self.p.add("鸡蛋", 2, "个", "蛋奶")
        self.assertEqual({i.name for i in self.p.list(name="西红柿")}, {"西红柿", "小西红柿"})
        self.assertEqual([i.name for i in self.p.list(category="蔬菜")], ["西红柿"])
        self.assertEqual(self.p.list(name="%"), [])  # 通配符被转义

    def test_expiring(self):
        self.p.add("过期", 1, expires_at=d(-2))
        self.p.add("快了", 1, expires_at=d(2))
        self.p.add("还早", 1, expires_at=d(30))
        self.p.add("不知道", 1)
        self.assertEqual([i.name for i in self.p.expiring(3)], ["过期", "快了"])

    def test_summary(self):
        self.p.add("鸡蛋", 6, "个", "蛋奶", d(10))
        self.p.add("鸡蛋", 4, "个", "蛋奶", d(3))
        self.p.add("葱", None, "把", "蔬菜")
        self.p.add("葱", 1, "把", "蔬菜", d(1))
        s = {r["name"]: r for r in self.p.summary()}
        self.assertEqual(s["鸡蛋"]["quantity"], 10)
        self.assertEqual(s["鸡蛋"]["batches"], 2)
        self.assertEqual(s["鸡蛋"]["earliest_expiry"], d(3).isoformat())
        self.assertEqual(s["鸡蛋"]["days_left"], 3)
        self.assertIsNone(s["葱"]["quantity"])  # 有一批数量未知

    def test_item_to_dict(self):
        item = self.p.add("牛奶", 1, "盒", "蛋奶", d(2))
        out = item_to_dict(item)
        self.assertEqual(out["expires_at"], d(2).isoformat())
        self.assertEqual(out["days_left"], 2)
        self.assertIsInstance(out["added_at"], str)

    # ---------- 修改 / 删除 ----------

    def test_update(self):
        item = self.p.add("牛奶", 1, "盒", "蛋奶")
        out = self.p.update(item.id, quantity=3, expires_at="2030-01-01", note=" 冷藏 ")
        self.assertEqual((out.quantity, out.expires_at, out.note), (3, date(2030, 1, 1), "冷藏"))
        self.assertIsNone(self.p.update(99999, quantity=1))
        with self.assertRaises(ValueError):
            self.p.update(item.id, category="乱写")
        with self.assertRaises(ValueError):
            self.p.update(item.id, id=5)

    def test_delete(self):
        item = self.p.add("牛奶", 1, "盒")
        self.assertTrue(self.p.delete(item.id))
        self.assertFalse(self.p.delete(item.id))
        self.assertIsNone(self.p.get(item.id))

    # ---------- 消耗 ----------

    def test_consume_earliest_expiry_first(self):
        late = self.p.add("鸡蛋", 6, "个", expires_at=d(20))
        early = self.p.add("鸡蛋", 4, "个", expires_at=d(3))
        r = self.p.consume("鸡蛋", 5, "个")
        self.assertEqual((r["consumed"], r["shortage"], r["removed"]), (5, 0, [early.id]))
        self.assertEqual(self.p.get(late.id).quantity, 5)

    def test_consume_shortage(self):
        self.p.add("鸡蛋", 2, "个")
        r = self.p.consume("鸡蛋", 5)
        self.assertEqual((r["consumed"], r["shortage"]), (2, 3))
        self.assertEqual(self.p.list(), [])

    def test_consume_all(self):
        self.p.add("葱", None, "把")
        self.p.add("葱", 2, "根")
        self.p.add("姜", 1, "块")
        r = self.p.consume("葱")
        self.assertEqual(len(r["removed"]), 2)
        self.assertEqual([i.name for i in self.p.list()], ["姜"])

    def test_consume_skips_unknown_quantity(self):
        unknown = self.p.add("鸡蛋", None, "个", expires_at=d(1))
        self.p.add("鸡蛋", 3, "个", expires_at=d(5))
        r = self.p.consume("鸡蛋", 2, "个")
        self.assertEqual(r["shortage"], 0)
        self.assertIsNotNone(self.p.get(unknown.id))

    def test_consume_requires_unit_when_ambiguous(self):
        self.p.add("猪肉", 1, "斤")
        self.p.add("猪肉", 200, "克")
        with self.assertRaises(ValueError):
            self.p.consume("猪肉", 1)
        self.assertEqual(self.p.consume("猪肉", 100, "克")["consumed"], 100)


if __name__ == "__main__":
    unittest.main()
