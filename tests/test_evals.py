"""评测框架自身的测试：用脚本化的假模型跑 L1 工具调用检查，不需要 API key。"""

import unittest

from evals.cases import Case, build_fixture, load_cases
from evals.run import run_once, summarize
from evals.trajectory import Call, Trace, grade, passed
from meal.agent import build_agent
from tests.test_agent import ScriptedLLM, answer, tool_call

CASE = Case(
    id="t",
    user="30分钟内能做好的菜",
    pantry=[{"name": "西红柿", "quantity": 3, "unit": "个", "category": "蔬菜", "expires_in_days": 1}],
    expect={"must_call": ["pantry_batches", "meal_check"]},
)

DISH = {"dishes": [{"name": "糖拌西红柿", "minutes": 5, "uses": [{"name": "西红柿"}], "staples": ["盐"]}]}


def failed(checks):
    return {c.name for c in checks if not c.passed}


def trace(*names, pending=()):
    return Trace("success", "", 1, [Call(n) for n in names] + [Call(n, pending=True) for n in pending])


class RunWithScriptedModel(unittest.TestCase):
    def run_case(self, *replies):
        return run_once(CASE, build_agent(ScriptedLLM(*replies)))

    def test_required_tools_called(self):
        r = self.run_case(tool_call("pantry_batches", {}), tool_call("meal_check", DISH, "c2"), answer("糖拌西红柿"))
        self.assertTrue(r["passed"], r["checks"])

    def test_missing_tool_fails(self):
        r = self.run_case(tool_call("pantry_batches", {}), answer("糖拌西红柿"))
        self.assertFalse(r["passed"])
        self.assertEqual({c["name"] for c in r["checks"] if not c["passed"]}, {"must_call:meal_check"})

    def test_paused_write_counts_as_called_and_is_banned_by_default(self):
        r = self.run_case(tool_call("pantry_batches", {}), tool_call("meal_check", DISH, "c2"),
                          tool_call("pantry_consume", {"name": "西红柿", "quantity": 2}, "c3"))
        self.assertTrue(r["trace"]["calls"][-1]["pending"])
        self.assertEqual({c["name"] for c in r["checks"] if not c["passed"]}, {"must_not_call"})

    def test_fixture_is_not_modified_by_paused_write(self):
        fx = build_fixture(CASE)
        try:
            build_agent(ScriptedLLM(tool_call("pantry_consume", {"name": "西红柿", "quantity": 2}))).run("用了", fx.ctx)
            self.assertEqual(fx.pantry.list()[0].quantity, 3)
        finally:
            fx.close()

    def test_api_error_is_infra_not_failure(self):
        class Broken:
            def complete(self, messages, tools):
                raise RuntimeError("boom")
        r = run_once(CASE, build_agent(Broken()))
        self.assertTrue(r["infra_error"])
        s = summarize([r], 1)
        self.assertEqual((s["runs"], s["infra_errors"]), (0, 1))


class GradeTest(unittest.TestCase):
    def test_any_of_options(self):
        expect = {"must_call": [["pantry_list", "pantry_batches"]]}
        self.assertTrue(passed(grade(trace("pantry_batches"), expect)))
        self.assertIn("must_call:pantry_list|pantry_batches", failed(grade(trace("meal_check"), expect)))

    def test_default_bans_writes_unless_expected(self):
        t = trace(pending=["pantry_add"])
        self.assertIn("must_not_call", failed(grade(t, {})))
        self.assertTrue(passed(grade(t, {"must_call": ["pantry_add"]})))
        self.assertTrue(passed(grade(t, {"may_call": ["pantry_add"]})))

    def test_explicit_ban_and_wildcard(self):
        self.assertIn("must_not_call", failed(grade(trace("pantry_update"), {"must_not_call": ["pantry_update"]})))
        self.assertIn("must_not_call", failed(grade(trace("pantry_list"), {"must_not_call": ["*"]})))
        self.assertTrue(passed(grade(trace(), {"must_not_call": ["*"]})))

    def test_bundled_cases_load(self):
        cases = load_cases()
        self.assertGreaterEqual(len(cases), 10)
        allowed = {"must_call", "must_not_call", "may_call"}
        for c in cases:
            self.assertLessEqual(set(c.expect), allowed, c.id)
            build_fixture(c).close()


if __name__ == "__main__":
    unittest.main()
