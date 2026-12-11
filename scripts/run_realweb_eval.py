#!/usr/bin/env python3
"""Real-Web Evaluation & Data Collection (no local mocks).

Runs natural-language goals against live sites and verifies them by declarative predicates:
  video (bilibili) · forum (Hacker News) · blog/media (sspai) · product (apple.com) · dev (github.com)

Usage:
  PYTHONPATH=. .venv/bin/python scripts/run_realweb_eval.py
  ... --headed                     # real Chrome window; needed for sites with bot challenges
  ... --only bilibili,github       # subset
  ... --log-tasks                  # dump every frame's compiled program

Outputs: logs/realweb_eval.json + logs/realweb_eval.md + logs/screenshots/realweb_*.png
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from browser_vm.inference_eval import CHROME_EXEC_PATH, TinyCompilerEngine
from browser_vm.realweb import RealTask, SuccessCheck, run_real_task


UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)

TASKS: List[RealTask] = [
    # --- video -------------------------------------------------------------------------------
    RealTask(
        task_id="bilibili_search",
        site="video/bilibili",
        start_url="https://www.bilibili.com",
        goal="搜索「影视飓风」",
        success=SuccessCheck("url_matches", r"search\.bilibili\.com"),
        note="B 站搜索框无 label，只有 form#nav-searchform + 热搜 placeholder；落地到 search 子域",
    ),
    # --- forum -------------------------------------------------------------------------------
    RealTask(
        task_id="hn_newest",
        site="forum/hn",
        start_url="https://news.ycombinator.com",
        goal="点击顶部导航的 new，查看最新提交",
        success=SuccessCheck("url_matches", r"/newest$"),
        note="老式 table 布局，无 ARIA form；#2 是 new，站内搜索框在全页最底部 (#166)",
    ),
    # --- personal blog -----------------------------------------------------------------------
    RealTask(
        task_id="ruanyifeng_open_post",
        site="blog/ruanyifeng",
        start_url="https://www.ruanyifeng.com/blog/",
        goal="点击最新的一篇文章，进入正文页",
        success=SuccessCheck("url_matches", r"/blog/\d{4}/\d{2}/"),
        note="个人博客，29 个槽位；首页本身就是 index.html，所以判据必须是 /blog/YYYY/MM/ 路径",
    ),
    # --- product -----------------------------------------------------------------------------
    RealTask(
        task_id="stripe_pricing",
        site="product/stripe",
        start_url="https://stripe.com",
        goal="打开定价页面",
        success=SuccessCheck("url_matches", r"/pricing"),
        note="营销站，205 个槽位 / 14000px 长页；定价在 nav 里 (#5)",
    ),
    RealTask(
        task_id="apple_open_iphone",
        site="product/apple",
        start_url="https://www.apple.com",
        goal="打开 iPhone 产品页",
        success=SuccessCheck("url_contains", "iphone"),
        note="营销站，导航折叠 + 巨型页面",
    ),
    RealTask(
        task_id="apple_reveal_search",
        site="product/apple",
        start_url="https://www.apple.com",
        goal="点击右上角的搜索按钮，把搜索框展开",
        success=SuccessCheck("editable_appeared"),
        note="搜索框点开才进 DOM：检验能力位而非文案匹配",
    ),
    # --- dev ---------------------------------------------------------------------------------
    RealTask(
        task_id="github_search",
        site="dev/github",
        start_url="https://github.com",
        goal="在搜索框输入「xerj」并提交搜索",
        success=SuccessCheck("url_contains", "q="),
        note="真实 GitHub，未登录；搜索入口是 aria-haspopup=dialog 的按钮，触发 ELEMENT_NOT_EDITABLE 修复",
    ),
]


def render_markdown(results: List[Dict[str, Any]], stats: Dict[str, Any]) -> str:
    lines = [
        "# Real-Web Evaluation (live sites, predicate-verified)",
        "",
        f"- tasks: **{stats['total_tasks']}**  passed: **{stats['passed']}**  "
        f"pass rate: **{stats['pass_rate']:.2%}**  mean: {stats['mean_elapsed_s']}s/task",
        "",
        "| task | site | result | final url | detail |",
        "|---|---|---|---|---|",
    ]
    for r in results:
        mark = "✅" if r["passed"] else "❌"
        lines.append(
            f"| `{r['task_id']}` | {r['site']} | {mark} | `{r['final_url'][:60]}` | {r['reason'][:110]} |"
        )
    lines.append("")
    for r in results:
        lines.append(f"## {r['task_id']} — {r['goal']}")
        lines.append(f"- start: `{r['start_url']}`")
        lines.append(f"- end: `{r['final_url']}` ({r['elapsed_s']}s)")
        for fr in r["frames"]:
            flag = " `TRUNCATED`" if fr.get("truncated") else ""
            lines.append(f"- frame {fr['frame']} [{fr['status']}] {fr['latency_ms']}ms / {fr.get('new_tokens', 0)} tok{flag}")
            for ln in (fr["program"] or "").splitlines():
                lines.append(f"  - `{ln}`")
            if fr.get("repair"):
                lines.append(f"  - driver repair: `{fr['repair']}`")
            if fr.get("trap"):
                lines.append(f"  - trap: `{fr['trap']}`")
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser()
    ap.add_argument("--headed", action="store_true", help="run a visible Chrome (for bot-challenged sites)")
    ap.add_argument("--only", type=str, default="", help="comma separated site or task filters")
    ap.add_argument("--wait-ms", type=int, default=2500, help="post-navigation settle time")
    args = ap.parse_args()

    tasks = TASKS
    if args.only:
        keys = [k.strip() for k in args.only.split(",") if k.strip()]
        tasks = [t for t in tasks if any(k in t.task_id or k in t.site for k in keys)]

    shots = root / "logs" / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    logs = root / "logs"

    print(f"[realweb] {len(tasks)} tasks, headed={args.headed}", flush=True)
    engine = TinyCompilerEngine(
        model_path=str(root / "models" / "Qwen--Qwen3-0.6B"),
        adapter_path=str(root / "checkpoints" / "qwen3-0.6b-grpo-lora"),
    )

    results: List[Dict[str, Any]] = []
    with sync_playwright() as p:
        launch: Dict[str, Any] = {"headless": not args.headed}
        if Path(CHROME_EXEC_PATH).exists():
            launch["executable_path"] = CHROME_EXEC_PATH
        browser = p.chromium.launch(**launch)
        ctx = browser.new_context(viewport={"width": 1360, "height": 900}, user_agent=UA)
        page = ctx.new_page()

        for task in tasks:
            print(f"\n=== {task.task_id} | {task.site} | {task.goal}", flush=True)
            t0 = time.perf_counter()
            try:
                page.goto(task.start_url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(args.wait_ms)
                title = page.title()
                if any(k in title for k in ("请稍候", "Just a moment", "Attention Required")):
                    print(f"    ! bot challenge page: {title!r}", flush=True)
                res = run_real_task(task, page, engine, screenshot_dir=shots)
            except Exception as exc:
                from browser_vm.realweb import TaskResult

                res = TaskResult(
                    task_id=task.task_id,
                    site=task.site,
                    start_url=task.start_url,
                    goal=task.goal,
                    passed=False,
                    reason=f"harness error: {type(exc).__name__}: {exc}"[:200],
                    elapsed_s=round(time.perf_counter() - t0, 1),
                )
            d = res.__dict__.copy()
            results.append(d)
            print(f"    -> {'PASS' if res.passed else 'FAIL'} ({res.elapsed_s}s) {res.reason}", flush=True)
            for fr in res.frames:
                print(f"       F{fr['frame']} [{fr['status']}] {fr['url'][:70]}", flush=True)
                for ln in (fr["program"] or "").splitlines():
                    print(f"         {ln}", flush=True)
                if fr.get("repair"):
                    print(f"         repair: {fr['repair']}", flush=True)
                if fr.get("trap"):
                    print(f"         trap: {fr['trap'][:140]}", flush=True)
                if fr.get("truncated"):
                    print(f"         ! truncated at {fr['new_tokens']} tokens", flush=True)
        browser.close()

    stats = {
        "total_tasks": len(results),
        "passed": sum(1 for r in results if r["passed"]),
        "pass_rate": round(sum(1 for r in results if r["passed"]) / max(1, len(results)), 4),
        "mean_elapsed_s": round(sum(r["elapsed_s"] for r in results) / max(1, len(results)), 2),
        "per_site": {},
    }
    for r in results:
        b = stats["per_site"].setdefault(r["site"], {"total": 0, "passed": 0})
        b["total"] += 1
        b["passed"] += int(r["passed"])

    (logs / "realweb_eval.json").write_text(
        json.dumps({"stats": stats, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (logs / "realweb_eval.md").write_text(render_markdown(results, stats), encoding="utf-8")
    print("\n" + json.dumps(stats, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
