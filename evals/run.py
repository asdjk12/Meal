"""跑评测：真模型 × 每个用例 N 次 → L1 工具调用检查 → 报告。

    python -m evals.run                      # 全部用例，每个跑 3 次
    python -m evals.run -n 5 --tag recommend
    python -m evals.run --case fitness_30min -v

模型有随机性，所以每个用例跑 N 次：
- 通过率 = 通过的次数 / N；
- pass^N = N 次全部通过才算这个用例稳定通过。
每次运行的完整轨迹存在 evals/runs/<时间>/，并和上一次的结果对比。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from meal.agent import Agent, build_agent
from meal.agent.llm import LLM

from .cases import Case, build_fixture, load_cases
from .trajectory import Trace, grade, passed

RUNS_DIR = Path(__file__).parent / "runs"


def run_once(case: Case, agent: Agent) -> dict[str, Any]:
    fx = build_fixture(case)
    try:
        try:
            trace = Trace.from_result(agent.run(case.user, fx.ctx, history=case.history or None))
        except Exception as e:  # API 出错等：记下来，不算 agent 的失败
            trace = Trace("error", "", 0, error=f"{type(e).__name__}: {e}")
    finally:
        fx.close()
    checks = grade(trace, case.expect)
    return {"case": case.id, "passed": passed(checks), "infra_error": trace.error is not None,
            "checks": [c.__dict__ for c in checks], "trace": trace.to_dict()}


def run_all(cases: list[Case], n: int, make_agent: Callable[[], Agent], workers: int = 4,
            on_done: Callable[[dict[str, Any]], None] | None = None) -> list[dict[str, Any]]:
    jobs = [(c, i) for c in cases for i in range(n)]

    def job(arg):
        case, i = arg
        r = run_once(case, make_agent())
        r["attempt"] = i
        if on_done:
            on_done(r)
        return r

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(job, jobs))


def summarize(results: list[dict[str, Any]], n: int) -> dict[str, Any]:
    by_case: dict[str, list[dict]] = {}
    for r in results:
        by_case.setdefault(r["case"], []).append(r)
    cases = {}
    failed_checks: Counter = Counter()
    for cid, rs in by_case.items():
        valid = [r for r in rs if not r["infra_error"]]
        ok = sum(r["passed"] for r in valid)
        fails = Counter(c["name"] for r in valid for c in r["checks"] if not c["passed"])
        failed_checks.update(fails)
        cases[cid] = {"runs": len(valid), "passed": ok, "rate": ok / len(valid) if valid else None,
                      "pass_all": bool(valid) and ok == len(valid), "infra_errors": len(rs) - len(valid),
                      "failed_checks": dict(fails)}
    valid = [r for r in results if not r["infra_error"]]
    return {
        "n": n,
        "runs": len(valid),
        "run_pass_rate": sum(r["passed"] for r in valid) / len(valid) if valid else None,
        "case_pass_all_rate": sum(c["pass_all"] for c in cases.values()) / len(cases) if cases else None,
        "infra_errors": len(results) - len(valid),
        "failed_checks": dict(failed_checks.most_common()),
        "cases": cases,
    }


def previous_summary(current: Path) -> dict[str, Any] | None:
    if not RUNS_DIR.exists():
        return None
    dirs = sorted(d for d in RUNS_DIR.iterdir() if d.is_dir() and d != current and (d / "summary.json").exists())
    return json.loads((dirs[-1] / "summary.json").read_text(encoding="utf-8")) if dirs else None


def _pct(x: float | None) -> str:
    return "  -  " if x is None else f"{x * 100:5.1f}%"


def print_report(summary: dict[str, Any], prev: dict[str, Any] | None, results: list[dict], verbose: bool) -> None:
    prev_cases = (prev or {}).get("cases", {})
    w = max([len(k) for k in summary["cases"]] + [8]) + 2
    print(f"\n{'用例':<{w}}{'通过':>8}{'pass^N':>8}{'对比上次':>10}  没过的检查")
    for cid, c in sorted(summary["cases"].items()):
        delta = ""
        p = prev_cases.get(cid)
        if p and p.get("rate") is not None and c["rate"] is not None:
            d = c["rate"] - p["rate"]
            delta = "" if abs(d) < 1e-9 else f"{d * 100:+.0f}%"
        fails = ", ".join(f"{k}×{v}" for k, v in c["failed_checks"].items())
        errs = f" [接口出错 {c['infra_errors']} 次]" if c["infra_errors"] else ""
        print(f"{cid:<{w}}{c['passed']:>4}/{c['runs']:<3}{'✓' if c['pass_all'] else '✗':>6}{delta:>10}  {fails}{errs}")
    print(f"\n单次通过率 {_pct(summary['run_pass_rate'])}   用例 pass^{summary['n']} {_pct(summary['case_pass_all_rate'])}"
          + (f"（上次 {_pct(prev['run_pass_rate'])} / {_pct(prev['case_pass_all_rate'])}）" if prev else ""))
    if summary["failed_checks"]:
        print("最常没过的检查：" + ", ".join(f"{k}×{v}" for k, v in summary["failed_checks"].items()))
    if verbose:
        for r in results:
            if r["passed"]:
                continue
            print(f"\n--- {r['case']} #{r['attempt']} ---")
            for c in r["checks"]:
                if not c["passed"]:
                    print(f"  ✗ {c['name']}：{c['detail']}")
            print("  调用：" + " → ".join(
                f"{c['name']}{'(待确认)' if c['pending'] else ''}" for c in r["trace"]["calls"]))
            print("  回答：" + r["trace"]["answer"][:300].replace("\n", " "))


def main(argv: list[str] | None = None, make_llm: Callable[[], LLM] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Meal agent 评测（L1 工具调用）")
    ap.add_argument("-n", type=int, default=3, help="每个用例跑几次")
    ap.add_argument("--case", action="append", help="只跑这个 id（可多次）")
    ap.add_argument("--tag", action="append", help="只跑带这个 tag 的用例（可多次）")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("-v", "--verbose", action="store_true", help="打印没通过的运行的细节")
    ap.add_argument("--no-save", action="store_true")
    args = ap.parse_args(argv)

    cases = load_cases(ids=args.case, tags=args.tag)
    if not cases:
        print("没有匹配的用例", file=sys.stderr)
        return 2
    make_agent = (lambda: build_agent(make_llm())) if make_llm else build_agent
    total = len(cases) * args.n
    done = [0]

    def progress(r):
        done[0] += 1
        mark = "E" if r["infra_error"] else ("." if r["passed"] else "F")
        print(mark, end="" if done[0] < total else "\n", flush=True)

    print(f"{len(cases)} 个用例 × {args.n} 次")
    start = time.perf_counter()
    results = run_all(cases, args.n, make_agent, args.workers, progress)
    summary = summarize(results, args.n)
    summary["elapsed_s"] = round(time.perf_counter() - start, 1)

    out = RUNS_DIR / datetime.now().strftime("%Y%m%d-%H%M%S")
    prev = previous_summary(out)
    print_report(summary, prev, results, args.verbose)
    if not args.no_save:
        out.mkdir(parents=True, exist_ok=True)
        (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        (out / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2, default=str),
                                          encoding="utf-8")
        print(f"结果已保存：{out}")
    return 0 if summary["case_pass_all_rate"] == 1 else 1


if __name__ == "__main__":
    sys.exit(main())
