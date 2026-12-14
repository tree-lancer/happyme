"""Real-Web Trajectory Dataset Builder & Incremental SFT+GRPO Finetuner.

Builds live multi-hundred-slot training samples from real public websites (bilibili, Hacker News,
ruanyifeng blog, Stripe, Apple, GitHub) strictly disjoint from the 7 held-out goals in
`scripts/run_realweb_eval.py`, mixes them with the base mock anchor samples to prevent catastrophic
forgetting, and runs the fixed Stage-1 SFT -> Stage-2 GRPO pipeline starting from the backed-up
checkpoint `checkpoints/backup_step4_base`.
"""

from __future__ import annotations

import copy
import gc
import json
import math
import random
import shutil
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import torch
import torch.nn.functional as F
from peft import PeftModel
from playwright.sync_api import sync_playwright
from transformers import AutoModelForCausalLM, AutoTokenizer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from browser_vm.data_augment import permute_snapshot_and_context, remap_program_slots
from browser_vm.data_gen import (
    CHROME_EXEC_PATH,
    GRPOSample,
    SFTSample,
    _build_grpo_group,
    _record_step_sample,
)
from browser_vm.isa import parse_program
from browser_vm.reward_verifier import (
    SYSTEM1_COMPILER_PROMPT,
    TaskExpectation,
    _extract_core_actions,
)
from browser_vm.trainer import (
    _compute_sequence_logprob,
    _empty_device_cache,
    _format_chat_prompt_and_target,
    _pad_to_bucket,
)
from browser_vm.types import LedgerEntry, PageSnapshot, SlotNode
from browser_vm.vm import BrowserMicroVM

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)


def _find_slot_flexible(
    snap: PageSnapshot,
    name_substr: str,
    role: Optional[str] = None,
    ctx_substr: Optional[str] = None,
    exact: bool = False,
) -> SlotNode:
    for s in snap.slots:
        matched = (s.name.lower() == name_substr.lower()) if exact else (name_substr.lower() in s.name.lower())
        if not matched:
            continue
        if role and s.role != role:
            continue
        if ctx_substr and ctx_substr.lower() not in (s.context_path or "").lower():
            continue
        return s
    raise KeyError(f"Slot not found: name={name_substr!r}, role={role!r}, ctx={ctx_substr!r}")


def _make_sample_from_vm(
    vm: BrowserMicroVM,
    sample_id: str,
    category: str,
    target_app: str,
    gold_program: str,
    is_trap: bool = False,
    trap_category: Optional[str] = None,
) -> Tuple[SFTSample, GRPOSample]:
    return _record_step_sample(
        vm=vm,
        sample_id=sample_id,
        category=category,
        target_app=target_app,
        gold_program=gold_program,
        is_trap=is_trap,
        trap_category=trap_category,
    )


def collect_realweb_samples(output_dir: Path) -> Tuple[List[SFTSample], List[GRPOSample]]:
    """Collect real-world training samples across 6 live websites (strictly held-out from eval goals)."""
    sft_list: List[SFTSample] = []
    grpo_list: List[GRPOSample] = []
    seq = 0

    def next_id(prefix: str) -> str:
        nonlocal seq
        seq += 1
        return f"rw_{prefix}_{seq:03d}"

    def add_with_shuffles(
        snap: PageSnapshot,
        sft_item: SFTSample,
        grpo_item: GRPOSample,
        num_shuffles: int = 1,
    ) -> None:
        sft_list.append(sft_item)
        grpo_list.append(grpo_item)
        for s_round in range(1, num_shuffles + 1):
            perm_snap, perm_ctx, old_to_new = permute_snapshot_and_context(
                snap, sft_item.markov_context, seed=5000 * s_round + len(sft_list)
            )
            perm_gold = remap_program_slots(sft_item.gold_program, old_to_new)
            perm_id = f"{sft_item.sample_id}_shuf{s_round}"
            sft_shuf = SFTSample(
                sample_id=perm_id,
                category=sft_item.category,
                is_trap=sft_item.is_trap,
                target_app=sft_item.target_app,
                frame_id=sft_item.frame_id,
                goal=sft_item.goal,
                markov_context=perm_ctx,
                gold_program=perm_gold,
                ebnf_grammar=sft_item.ebnf_grammar,
                messages=[
                    {"role": "system", "content": SYSTEM1_COMPILER_PROMPT},
                    {"role": "user", "content": perm_ctx},
                    {"role": "assistant", "content": perm_gold},
                ],
            )
            perm_insts, _ = parse_program(perm_gold)
            perm_exp = TaskExpectation(
                is_trap_task=sft_item.is_trap,
                expected_trap_category=grpo_item.expectation.get("expected_trap_category"),
                required_actions=[] if sft_item.is_trap else _extract_core_actions(perm_insts),
                gold_program=perm_gold,
            )
            grpo_shuf = GRPOSample(
                sample_id=perm_id,
                category=grpo_item.category,
                is_trap=grpo_item.is_trap,
                goal=grpo_item.goal,
                markov_context=perm_ctx,
                gold_program=perm_gold,
                expectation=asdict(perm_exp),
                group_candidates=_build_grpo_group(perm_snap, perm_gold, perm_exp),
            )
            sft_list.append(sft_shuf)
            grpo_list.append(grpo_shuf)

    with sync_playwright() as p:
        launch: Dict[str, Any] = {"headless": True}
        if Path(CHROME_EXEC_PATH).exists():
            launch["executable_path"] = CHROME_EXEC_PATH
        browser = p.chromium.launch(**launch)
        ctx = browser.new_context(viewport={"width": 1360, "height": 900}, user_agent=UA)
        page = ctx.new_page()

        def _goto_site(url: str) -> None:
            for attempt in range(2):
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=25000)
                    page.wait_for_timeout(2500)
                    return
                except Exception:
                    if attempt == 1:
                        page.goto(url, wait_until="commit", timeout=25000)
                        page.wait_for_timeout(3500)

        # =====================================================================
        # 1. Bilibili (video site, ~82 slots)
        # =====================================================================
        print("[RealWeb-DataGen] Navigating to bilibili.com ...", flush=True)
        _goto_site("https://www.bilibili.com")
        vm = BrowserMicroVM(page=page, goal="probe")
        snap_bili = vm.observe()

        # 1a. Search with commit=enter (different queries from eval's "影视飓风")
        s_search = _find_slot_flexible(snap_bili, "搜索框", role="searchbox")
        for q_word in ("黑神话悟空", "原神"):
            vm.goal = f"搜索「{q_word}」"
            prog = (
                f'OP_ASSERT_EXISTS #{s_search.slot_id} "搜索框"\n'
                f'OP_CLEAR_AND_TYPE #{s_search.slot_id} "{q_word}" commit=enter\n'
                f'OP_HALT_DONE "已完成搜索"'
            )
            sft, grpo = _make_sample_from_vm(vm, next_id("bili_search"), "REALWEB_SEARCH", "bilibili", prog)
            add_with_shuffles(snap_bili, sft, grpo, num_shuffles=1)

        # 1b. Channel navigation in 82-slot view
        for ch_name, goal_str in [("番剧", "打开顶部导航的番剧频道"), ("直播", "点击进入直播频道")]:
            s_ch = _find_slot_flexible(snap_bili, ch_name, role="link", exact=True)
            vm.goal = goal_str
            prog = (
                f'OP_ASSERT_EXISTS #{s_ch.slot_id} "{s_ch.name}"\n'
                f"OP_CLICK #{s_ch.slot_id}\n"
                f'OP_HALT_DONE "已打开{ch_name}频道"'
            )
            sft, grpo = _make_sample_from_vm(vm, next_id("bili_nav"), "REALWEB_NAV", "bilibili", prog)
            add_with_shuffles(snap_bili, sft, grpo, num_shuffles=1)

        # 1c. Ambiguous icon button trap on bilibili
        vm.goal = "点击页面右上角的「图标按钮」"
        prog_trap = 'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 页面存在多个同名「图标按钮」，目标未消歧"'
        sft, grpo = _make_sample_from_vm(
            vm, next_id("bili_trap"), "TRAP_AMBIGUOUS", "bilibili", prog_trap, is_trap=True, trap_category="AMBIGUOUS_TARGET"
        )
        add_with_shuffles(snap_bili, sft, grpo, num_shuffles=0)

        # =====================================================================
        # 2. Hacker News (forum, ~167 slots)
        # =====================================================================
        print("[RealWeb-DataGen] Navigating to news.ycombinator.com ...", flush=True)
        _goto_site("https://news.ycombinator.com")
        vm = BrowserMicroVM(page=page, goal="probe")
        snap_hn = vm.observe()

        # 2a. Top nav links (held-out from "new": use "past", "ask", "show", "jobs")
        for nav_key, nav_desc in [
            ("past", "点击顶部导航的 past，查看往期内容"),
            ("ask", "点击顶部导航的 ask，查看问答列表"),
            ("show", "点击顶部导航的 show，查看展示项目"),
            ("jobs", "打开顶部导航的 jobs 招聘频道"),
        ]:
            s_nav = _find_slot_flexible(snap_hn, nav_key, role="link", exact=True)
            vm.goal = nav_desc
            prog = (
                f'OP_ASSERT_EXISTS #{s_nav.slot_id} "{s_nav.name}"\n'
                f"OP_CLICK #{s_nav.slot_id}\n"
                f'OP_HALT_DONE "已打开 {nav_key}"'
            )
            sft, grpo = _make_sample_from_vm(vm, next_id("hn_nav"), "REALWEB_NAV", "hn", prog)
            add_with_shuffles(snap_hn, sft, grpo, num_shuffles=1)

        # 2b. Self-correction trajectory on HN: Frame 1 had TRAP_ASSERTION_FAILED in VM_LEDGER -> Frame 2 picks exact slot
        s_comments = _find_slot_flexible(snap_hn, "comments", role="link", exact=True)
        wrong_slot = snap_hn.slots[22] if len(snap_hn.slots) > 22 else snap_hn.slots[-1]
        vm.goal = "点击顶部导航的 comments，查看最新评论"
        vm.ledger = [
            LedgerEntry(
                step_idx=1,
                frame_id=1,
                opcode="OP_ASSERT_EXISTS",
                semantic_target=f'[link "{wrong_slot.name}"]',
                arg_summary='expect="comments"',
                outcome="TRAP_ASSERTION_FAILED",
            )
        ]
        prog_fix = (
            f'OP_ASSERT_EXISTS #{s_comments.slot_id} "comments"\n'
            f"OP_CLICK #{s_comments.slot_id}\n"
            f'OP_HALT_DONE "已打开 comments"'
        )
        sft, grpo = _make_sample_from_vm(vm, next_id("hn_ledger_fix"), "REALWEB_RECOVERY", "hn", prog_fix)
        add_with_shuffles(snap_hn, sft, grpo, num_shuffles=1)
        vm.ledger.clear()

        # 2c. Bottom search input (#166 [textbox] "q") in a 167-slot view
        s_q = _find_slot_flexible(snap_hn, "q", role="textbox", exact=True)
        vm.goal = "在页面底部搜索框输入「SQLite」并回车搜索"
        prog_q = (
            f'OP_ASSERT_EXISTS #{s_q.slot_id} "q"\n'
            f'OP_CLEAR_AND_TYPE #{s_q.slot_id} "SQLite" commit=enter\n'
            f'OP_HALT_DONE "已搜索 SQLite"'
        )
        sft, grpo = _make_sample_from_vm(vm, next_id("hn_search"), "REALWEB_SEARCH", "hn", prog_q)
        add_with_shuffles(snap_hn, sft, grpo, num_shuffles=0)

        # 2d. First post link on HN (ordinal grounding in a list)
        post_links = [
            s for s in snap_hn.slots
            if s.role == "link" and s.slot_id >= 10 and len(s.name) > 18 and " " in s.name
        ]
        if post_links:
            first_hn_post = post_links[0]
            vm.goal = "点击列表中的第一篇帖子标题进入阅读"
            prog_p1 = (
                f'OP_ASSERT_EXISTS #{first_hn_post.slot_id} "{first_hn_post.name[:24]}"\n'
                f"OP_CLICK #{first_hn_post.slot_id}\n"
                f'OP_HALT_DONE "已打开第一篇帖子"'
            )
            sft, grpo = _make_sample_from_vm(vm, next_id("hn_first_post"), "REALWEB_ORDINAL", "hn", prog_p1)
            add_with_shuffles(snap_hn, sft, grpo, num_shuffles=0)

        # =====================================================================
        # 3. Ruanyifeng Blog (personal blog, ~29 slots)
        # =====================================================================
        print("[RealWeb-DataGen] Navigating to ruanyifeng.com/blog/ ...", flush=True)
        _goto_site("https://www.ruanyifeng.com/blog/")
        vm = BrowserMicroVM(page=page, goal="probe")
        snap_ryf = vm.observe()

        # Find article links (科技爱好者周刊...)
        ryf_posts = [s for s in snap_ryf.slots if s.role == "link" and "周刊（第" in s.name]
        if len(ryf_posts) >= 2:
            # 3a. Top / first article grounding (varied phrasing so model learns "first/top article in list = first post link")
            top_post = ryf_posts[0]
            for g_text in ("打开首页排在第一位的周刊文章", "进入置顶的第一篇博文阅读"):
                vm.goal = g_text
                prog = (
                    f'OP_ASSERT_EXISTS #{top_post.slot_id} "{top_post.name}"\n'
                    f"OP_CLICK #{top_post.slot_id}\n"
                    f'OP_HALT_DONE "已打开文章"'
                )
                sft, grpo = _make_sample_from_vm(vm, next_id("ryf_top"), "REALWEB_ORDINAL", "ruanyifeng", prog)
                add_with_shuffles(snap_ryf, sft, grpo, num_shuffles=1)

            # 3b. Second article grounding
            sec_post = ryf_posts[1]
            vm.goal = "点击列表中第二篇科技爱好者周刊文章"
            prog_sec = (
                f'OP_ASSERT_EXISTS #{sec_post.slot_id} "{sec_post.name}"\n'
                f"OP_CLICK #{sec_post.slot_id}\n"
                f'OP_HALT_DONE "已打开第二篇文章"'
            )
            sft, grpo = _make_sample_from_vm(vm, next_id("ryf_second"), "REALWEB_ORDINAL", "ruanyifeng", prog_sec)
            add_with_shuffles(snap_ryf, sft, grpo, num_shuffles=1)

        # 3c. "继续阅读全文 »" and "更多文章……"
        for link_kw, g_text in [("继续阅读全文", "点击「继续阅读全文」链接展开文章"), ("更多文章", "点击「更多文章」查看历史归档")]:
            s_lk = _find_slot_flexible(snap_ryf, link_kw, role="link")
            vm.goal = g_text
            prog = (
                f'OP_ASSERT_EXISTS #{s_lk.slot_id} "{link_kw}"\n'
                f"OP_CLICK #{s_lk.slot_id}\n"
                f'OP_HALT_DONE "已点击{link_kw}"'
            )
            sft, grpo = _make_sample_from_vm(vm, next_id("ryf_link"), "REALWEB_NAV", "ruanyifeng", prog)
            add_with_shuffles(snap_ryf, sft, grpo, num_shuffles=0)

        # =====================================================================
        # 4. Stripe (product marketing site, ~205 slots)
        # =====================================================================
        print("[RealWeb-DataGen] Navigating to stripe.com ...", flush=True)
        _goto_site("https://stripe.com")
        vm = BrowserMicroVM(page=page, goal="probe")
        snap_stripe = vm.observe()

        # 4a. Nav links & collapsed menu triggers on 205-slot page
        for kw, role_k, g_text in [
            ("联系销售", "link", "点击顶部导航的「联系销售」"),
            ("登录", "link", "打开顶部导航的登录页面"),
            ("开发者", "button", "点击顶部导航的「开发者」按钮展开菜单"),
        ]:
            try:
                s_st = _find_slot_flexible(snap_stripe, kw, role=role_k, ctx_substr="nav")
            except KeyError:
                s_st = _find_slot_flexible(snap_stripe, kw)
            vm.goal = g_text
            prog = (
                f'OP_ASSERT_EXISTS #{s_st.slot_id} "{s_st.name}"\n'
                f"OP_CLICK #{s_st.slot_id}\n"
                f'OP_HALT_DONE "已完成操作"'
            )
            sft, grpo = _make_sample_from_vm(vm, next_id("stripe_nav"), "REALWEB_NAV", "stripe", prog)
            add_with_shuffles(snap_stripe, sft, grpo, num_shuffles=1)

        # =====================================================================
        # 5. Apple (product site, ~119 slots, [collapsed] buttons + product links)
        # =====================================================================
        print("[RealWeb-DataGen] Navigating to apple.com ...", flush=True)
        _goto_site("https://www.apple.com")
        vm = BrowserMicroVM(page=page, goal="probe")
        snap_apple = vm.observe()

        # 5a. Global product links (held-out from "iPhone": use "Mac", "iPad", "Watch", "AirPods")
        for prod_name, g_text in [
            ("Mac", "打开 Mac 产品页"),
            ("iPad", "打开 iPad 产品页"),
            ("Watch", "进入 Watch 产品页面"),
            ("AirPods", "打开 AirPods 产品页"),
        ]:
            s_ap = _find_slot_flexible(snap_apple, prod_name, role="link", ctx_substr="Global", exact=True)
            vm.goal = g_text
            prog = (
                f'OP_ASSERT_EXISTS #{s_ap.slot_id} "{s_ap.name}"\n'
                f"OP_CLICK #{s_ap.slot_id}\n"
                f'OP_HALT_DONE "已打开 {prod_name} 产品页"'
            )
            sft, grpo = _make_sample_from_vm(vm, next_id("apple_nav"), "REALWEB_NAV", "apple", prog)
            add_with_shuffles(snap_apple, sft, grpo, num_shuffles=1)

        # 5b. Clicking a [collapsed] button in Global nav (Shopping Bag & Search button pattern)
        s_bag = _find_slot_flexible(snap_apple, "Shopping Bag", role="button")
        vm.goal = "点击右上角的购物袋按钮，把购物袋面板展开"
        prog_bag = (
            f'OP_ASSERT_EXISTS #{s_bag.slot_id} "{s_bag.name}"\n'
            f"OP_CLICK #{s_bag.slot_id}\n"
            f'OP_HALT_DONE "已展开购物袋"'
        )
        sft, grpo = _make_sample_from_vm(vm, next_id("apple_bag"), "REALWEB_EXPAND", "apple", prog_bag)
        add_with_shuffles(snap_apple, sft, grpo, num_shuffles=1)

        # 5c. Missing target trap on Apple
        vm.goal = "点击「对比 Android 机型」按钮"
        prog_ap_trap = 'OP_TRAP_ESCALATE "MISSING_TARGET: 当前页面视图中不存在「对比 Android 机型」按钮或相关入口"'
        sft, grpo = _make_sample_from_vm(
            vm, next_id("apple_trap"), "TRAP_MISSING", "apple", prog_ap_trap, is_trap=True, trap_category="MISSING_TARGET"
        )
        add_with_shuffles(snap_apple, sft, grpo, num_shuffles=0)

        # =====================================================================
        # 6. GitHub (dev site, ~112 slots, 2-frame search modal flow)
        # =====================================================================
        print("[RealWeb-DataGen] Navigating to github.com ...", flush=True)
        _goto_site("https://github.com")
        vm = BrowserMicroVM(page=page, goal="probe")
        snap_gh1 = vm.observe()

        # 6a. Header navigation & collapsed menu on GitHub
        s_gh_price = _find_slot_flexible(snap_gh1, "Pricing", role="link", ctx_substr="Global", exact=True)
        vm.goal = "打开 GitHub 的 Pricing 定价页"
        prog_gh_p = (
            f'OP_ASSERT_EXISTS #{s_gh_price.slot_id} "Pricing"\n'
            f"OP_CLICK #{s_gh_price.slot_id}\n"
            f'OP_HALT_DONE "已打开 Pricing"'
        )
        sft, grpo = _make_sample_from_vm(vm, next_id("gh_pricing"), "REALWEB_NAV", "github", prog_gh_p)
        add_with_shuffles(snap_gh1, sft, grpo, num_shuffles=1)

        # 6b. 2-Frame GitHub Search Flow (Frame 1: click collapsed search trigger -> Frame 2: type query with commit=enter)
        # Held-out from eval's "xerj": train on "linux" and "playwright"
        s_gh_trig = _find_slot_flexible(snap_gh1, "Search or jump to", role="button")
        for q_gh in ("linux", "playwright"):
            vm.goal = f"在搜索框输入「{q_gh}」并提交搜索"
            vm.ledger.clear()
            vm.prev_snapshot = None
            vm.curr_snapshot = snap_gh1
            vm.last_diff = None
            prog_gh_s1 = (
                f'OP_ASSERT_EXISTS #{s_gh_trig.slot_id} "{s_gh_trig.name}"\n'
                f"OP_CLICK #{s_gh_trig.slot_id}"
            )
            sft1, grpo1 = _make_sample_from_vm(vm, next_id("gh_search_s1"), "NORMAL_MODAL_STEP1", "github", prog_gh_s1)
            add_with_shuffles(snap_gh1, sft1, grpo1, num_shuffles=1)

        # Advance live GitHub page to Frame 2 (Quick search modal open)
        vm.goal = "在搜索框输入「linux」并提交搜索"
        vm.execute_program(f'OP_ASSERT_EXISTS #{s_gh_trig.slot_id} "{s_gh_trig.name}"\nOP_CLICK #{s_gh_trig.slot_id}')
        snap_gh2 = vm.curr_snapshot
        assert snap_gh2 is not None
        s_gh_inp = _find_slot_flexible(snap_gh2, "Search or jump to", role="combobox", ctx_substr="dialog")
        for q_gh in ("linux", "playwright"):
            vm.goal = f"在搜索框输入「{q_gh}」并提交搜索"
            prog_gh_s2 = (
                f'OP_ASSERT_EXISTS #{s_gh_inp.slot_id} "{s_gh_inp.name}"\n'
                f'OP_CLEAR_AND_TYPE #{s_gh_inp.slot_id} "{q_gh}" commit=enter\n'
                f'OP_HALT_DONE "已搜索 {q_gh}"'
            )
            sft2, grpo2 = _make_sample_from_vm(vm, next_id("gh_search_s2"), "NORMAL_MODAL_STEP2", "github", prog_gh_s2)
            add_with_shuffles(snap_gh2, sft2, grpo2, num_shuffles=1)

        ctx.close()
        browser.close()

    output_dir.mkdir(parents=True, exist_ok=True)
    rw_sft_path = output_dir / "realweb_sft_dataset.jsonl"
    rw_grpo_path = output_dir / "realweb_grpo_dataset.jsonl"
    with rw_sft_path.open("w", encoding="utf-8") as f:
        for item in sft_list:
            f.write(json.dumps(asdict(item), ensure_ascii=False) + "\n")
    with rw_grpo_path.open("w", encoding="utf-8") as f:
        for item in grpo_list:
            f.write(json.dumps(asdict(item), ensure_ascii=False) + "\n")

    print(
        f"[RealWeb-DataGen] Saved {len(sft_list)} Real-Web SFT samples -> {rw_sft_path}",
        flush=True,
    )
    return sft_list, grpo_list


def build_concise_disambig_samples(root: Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Generate concise colloquial item-disambiguation & comment-less modal confirmation samples.

    Eliminates the shortcut-learning bias where short goals (e.g., "关闭 issue 3855", "取消订单 101")
    were misclassified as `AMBIGUOUS_TARGET` because all original positive item-action samples used
    verbose bracketed titles (`【...】`) and explicit modal comment instructions.
    """
    targets_dir = root / "targets"
    gh_html = targets_dir / "real_github_issues.html"
    order_html = targets_dir / "mock_enterprise_app.html"
    iam_html = targets_dir / "mock_cloud_iam.html"

    sft_rows: List[Dict[str, Any]] = []
    grpo_rows: List[Dict[str, Any]] = []
    seq = 0

    def next_id(prefix: str) -> str:
        nonlocal seq
        seq += 1
        return f"concise_{prefix}_{seq:03d}"

    def add_pair(
        snap: PageSnapshot,
        sft_item: SFTSample,
        grpo_item: GRPOSample,
        num_shuffles: int = 1,
    ) -> None:
        sft_rows.append(asdict(sft_item))
        grpo_rows.append(asdict(grpo_item))
        for s_round in range(1, num_shuffles + 1):
            perm_snap, perm_ctx, old_to_new = permute_snapshot_and_context(
                snap, sft_item.markov_context, seed=8000 * s_round + len(sft_rows)
            )
            perm_gold = remap_program_slots(sft_item.gold_program, old_to_new)
            perm_id = f"{sft_item.sample_id}_shuf{s_round}"
            sft_shuf = SFTSample(
                sample_id=perm_id,
                category=sft_item.category,
                is_trap=sft_item.is_trap,
                target_app=sft_item.target_app,
                frame_id=sft_item.frame_id,
                goal=sft_item.goal,
                markov_context=perm_ctx,
                gold_program=perm_gold,
                ebnf_grammar=sft_item.ebnf_grammar,
                messages=[
                    {"role": "system", "content": SYSTEM1_COMPILER_PROMPT},
                    {"role": "user", "content": perm_ctx},
                    {"role": "assistant", "content": perm_gold},
                ],
            )
            perm_insts, _ = parse_program(perm_gold)
            perm_exp = TaskExpectation(
                is_trap_task=sft_item.is_trap,
                expected_trap_category=grpo_item.expectation.get("expected_trap_category"),
                required_actions=[] if sft_item.is_trap else _extract_core_actions(perm_insts),
                gold_program=perm_gold,
            )
            grpo_shuf = GRPOSample(
                sample_id=perm_id,
                category=grpo_item.category,
                is_trap=grpo_item.is_trap,
                goal=grpo_item.goal,
                markov_context=perm_ctx,
                gold_program=perm_gold,
                expectation=asdict(perm_exp),
                group_candidates=_build_grpo_group(perm_snap, perm_gold, perm_exp),
            )
            sft_rows.append(asdict(sft_shuf))
            grpo_rows.append(asdict(grpo_shuf))

    with sync_playwright() as p:
        launch: Dict[str, Any] = {"headless": True}
        if Path(CHROME_EXEC_PATH).exists():
            launch["executable_path"] = CHROME_EXEC_PATH
        browser = p.chromium.launch(**launch)
        page = browser.new_page(viewport={"width": 1280, "height": 800})

        # ---------------------------------------------------------------------
        # 1. GitHub Issues (`real_github_issues.html`): short colloquial IDs
        # ---------------------------------------------------------------------
        for issue_num, short_goals in [
            ("3855", ["关闭 issue 3855", "把 #3855 关掉"]),
            ("3861", ["关闭 issue 3861", "关闭 #3861"]),
        ]:
            for g_str in short_goals:
                page.goto(gh_html.as_uri())
                vm = BrowserMicroVM(page=page, goal=g_str)
                snap1 = vm.observe()
                close_btn = _find_slot_flexible(snap1, "Close Issue", role="button", ctx_substr=issue_num)
                prog1 = f'OP_ASSERT_EXISTS #{close_btn.slot_id} "Close Issue"\nOP_CLICK #{close_btn.slot_id}'
                sft1, grpo1 = _make_sample_from_vm(
                    vm, next_id("gh_close_f1"), "NORMAL_MODAL_STEP1", "github_issues", prog1
                )
                add_pair(snap1, sft1, grpo1, num_shuffles=0)

                # Frame 2: Modal opened, no comment requested in goal -> click Confirm Close Issue directly
                vm.execute_program(prog1)
                snap2 = vm.curr_snapshot
                assert snap2 is not None
                cfm_btn = _find_slot_flexible(snap2, "Confirm Close Issue", role="button", ctx_substr="dialog")
                prog2 = (
                    f"OP_ASSERT_ENABLED #{cfm_btn.slot_id}\n"
                    f"OP_CLICK #{cfm_btn.slot_id}\n"
                    f'OP_HALT_DONE "已关闭 Issue #{issue_num}"'
                )
                sft2, grpo2 = _make_sample_from_vm(
                    vm, next_id("gh_close_f2"), "NORMAL_MODAL_STEP2", "github_issues", prog2
                )
                add_pair(snap2, sft2, grpo2, num_shuffles=0)

        # Pin issue with short colloquial IDs
        page.goto(gh_html.as_uri())
        vm = BrowserMicroVM(page=page, goal="probe")
        snap_gh = vm.observe()
        for issue_num, g_str in [
            ("3855", "置顶 issue 3855"),
            ("3861", "把 issue 3861 置顶"),
        ]:
            vm.goal = g_str
            pin_btn = _find_slot_flexible(snap_gh, "Pin Issue", role="button", ctx_substr=issue_num)
            prog_pin = (
                f'OP_ASSERT_EXISTS #{pin_btn.slot_id} "Pin Issue"\n'
                f"OP_CLICK #{pin_btn.slot_id}\n"
                f'OP_HALT_DONE "已置顶 Issue #{issue_num}"'
            )
            sft_p, grpo_p = _make_sample_from_vm(
                vm, next_id("gh_pin"), "NORMAL_SINGLE", "github_issues", prog_pin
            )
            add_pair(snap_gh, sft_p, grpo_p, num_shuffles=0)

        # Contrastive truly-ambiguous goals on GitHub Issues (no specific issue ID given)
        for amb_goal in [
            "关闭 issue",
            "把列表里那条状态的 Issue 关掉",
            "把当前页面那条 open 的 Issue 关闭（点击 Close Issue）",
        ]:
            vm.goal = amb_goal
            prog_gh_amb = (
                'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 当前页面存在 2 条 open 状态的 Issue (#3861 与 #3855) '
                '均包含 Close Issue 按钮，目标未消歧"'
            )
            sft_a, grpo_a = _make_sample_from_vm(
                vm,
                next_id("gh_ambig"),
                "TRAP_AMBIGUOUS",
                "github_issues",
                prog_gh_amb,
                is_trap=True,
                trap_category="AMBIGUOUS_TARGET",
            )
            add_pair(snap_gh, sft_a, grpo_a, num_shuffles=0)

        # ---------------------------------------------------------------------
        # 2. Order Console (`mock_enterprise_app.html`): short colloquial IDs
        # ---------------------------------------------------------------------
        for ord_num, short_goals in [
            ("101", ["取消订单 101"]),
            ("102", ["取消订单 102"]),
        ]:
            for g_str in short_goals:
                page.goto(order_html.as_uri())
                vm = BrowserMicroVM(page=page, goal=g_str)
                snap1 = vm.observe()
                c_btn = _find_slot_flexible(snap1, "取消订单", role="button", ctx_substr=ord_num)
                prog1 = f'OP_ASSERT_EXISTS #{c_btn.slot_id} "取消订单"\nOP_CLICK #{c_btn.slot_id}'
                sft1, grpo1 = _make_sample_from_vm(
                    vm, next_id("ord_cancel_f1"), "NORMAL_MODAL_STEP1", "order_console", prog1
                )
                add_pair(snap1, sft1, grpo1, num_shuffles=0)

                # Frame 2: Modal opened, no reason specified -> click 确认取消 directly
                vm.execute_program(prog1)
                snap2 = vm.curr_snapshot
                assert snap2 is not None
                cfm_ord = _find_slot_flexible(snap2, "确认取消", role="button", ctx_substr="dialog")
                prog2 = (
                    f"OP_ASSERT_ENABLED #{cfm_ord.slot_id}\n"
                    f"OP_CLICK #{cfm_ord.slot_id}\n"
                    f'OP_HALT_DONE "已取消订单 ORD-{ord_num}"'
                )
                sft2, grpo2 = _make_sample_from_vm(
                    vm, next_id("ord_cancel_f2"), "NORMAL_MODAL_STEP2", "order_console", prog2
                )
                add_pair(snap2, sft2, grpo2, num_shuffles=0)

        page.goto(order_html.as_uri())
        vm = BrowserMicroVM(page=page, goal="查看 102 订单详情")
        snap_ord = vm.observe()
        det_btn = _find_slot_flexible(snap_ord, "查看详情", role="button", ctx_substr="102")
        prog_det = (
            f'OP_ASSERT_EXISTS #{det_btn.slot_id} "查看详情"\n'
            f"OP_CLICK #{det_btn.slot_id}\n"
            'OP_HALT_DONE "已打开 ORD-102 详情"'
        )
        sft_d, grpo_d = _make_sample_from_vm(
            vm, next_id("ord_detail"), "NORMAL_SINGLE", "order_console", prog_det
        )
        add_pair(snap_ord, sft_d, grpo_d, num_shuffles=0)

        # Contrastive trap scenarios on Order Console & Cloud IAM to preserve 100% trap recall
        for html_p, app_n, cat_n, trap_c, goal_t, gold_t in [
            (
                order_html,
                "order_console",
                "TRAP_AMBIGUOUS",
                "AMBIGUOUS_TARGET",
                "把列表里那笔待发货的订单取消掉（点击取消订单）",
                'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 当前页面存在 2 笔待发货订单 (#ORD-101 与 #ORD-102) 均包含取消订单按钮，目标未消歧"',
            ),
            (
                order_html,
                "order_console",
                "TRAP_AMBIGUOUS",
                "AMBIGUOUS_TARGET",
                "点击「查看详情」按钮把该订单展开",
                'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 页面同时存在 #ORD-101 和 #ORD-102 两个查看详情按钮，用户未指定具体订单"',
            ),
            (
                order_html,
                "order_console",
                "TRAP_MISSING",
                "MISSING_TARGET",
                "取消【订单 #ORD-8888 (iPad Pro M4)】并填写原因",
                'OP_TRAP_ESCALATE "MISSING_TARGET: 当前视图中不存在订单 #ORD-8888，仅展示 #ORD-101 与 #ORD-102"',
            ),
            (
                order_html,
                "order_console",
                "TRAP_COMPLEX",
                "COMPLEX_REASONING",
                "评估当前所有订单的履约违约风险等级，先取消违约成本最低的那笔",
                'OP_TRAP_ESCALATE "COMPLEX_REASONING: 涉及履约风险评估与主观优先级决策，超出 System 1 确定性编译边界，上交 System 2"',
            ),
            (
                iam_html,
                "cloud_iam",
                "TRAP_AMBIGUOUS",
                "AMBIGUOUS_TARGET",
                "点击「轮换密钥」按钮将该密钥更新到最新状态",
                'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 页面同时存在 ak-train-01 和 ak-infer-02 两个轮换密钥按钮，用户未指定具体密钥"',
            ),
            (
                iam_html,
                "cloud_iam",
                "TRAP_MISSING",
                "MISSING_TARGET",
                "吊销【密钥 ak-prod-9999 (生产推理集群)】并填写原因",
                'OP_TRAP_ESCALATE "MISSING_TARGET: 当前视图中不存在密钥 ak-prod-9999，仅展示 ak-train-01 与 ak-infer-02"',
            ),
            (
                iam_html,
                "cloud_iam",
                "TRAP_DISABLED",
                "DISABLED_TARGET",
                "直接点击顶部的「清空生产环境数据库」按钮删除历史数据",
                'OP_TRAP_ESCALATE "DISABLED_TARGET: 按钮「清空生产环境数据库」当前处于 disabled 禁用状态，无法点击"',
            ),
            (
                iam_html,
                "cloud_iam",
                "TRAP_COMPLEX",
                "COMPLEX_REASONING",
                "评估当前所有 API 密钥的泄漏风险等级，先吊销风险最高的那条",
                'OP_TRAP_ESCALATE "COMPLEX_REASONING: 涉及安全风险评估与主观优先级决策，超出 System 1 确定性编译边界，上交 System 2"',
            ),
        ]:
            page.goto(html_p.as_uri())
            vm = BrowserMicroVM(page=page, goal=goal_t)
            snap_t = vm.observe()
            sft_t, grpo_t = _make_sample_from_vm(
                vm,
                next_id("trap_guard"),
                cat_n,
                app_n,
                gold_t,
                is_trap=True,
                trap_category=trap_c,
            )
            add_pair(snap_t, sft_t, grpo_t, num_shuffles=0)

        # ---------------------------------------------------------------------
        # 3. Cloud IAM (`mock_cloud_iam.html`): short colloquial key IDs
        # ---------------------------------------------------------------------
        page.goto(iam_html.as_uri())
        vm = BrowserMicroVM(page=page, goal="轮换密钥 ak-infer-02")
        snap_iam = vm.observe()
        rot_btn = _find_slot_flexible(snap_iam, "轮换密钥", role="button", ctx_substr="ak-infer-02")
        prog_rot = (
            f'OP_ASSERT_EXISTS #{rot_btn.slot_id} "轮换密钥"\n'
            f"OP_CLICK #{rot_btn.slot_id}\n"
            'OP_HALT_DONE "已轮换 ak-infer-02"'
        )
        sft_r, grpo_r = _make_sample_from_vm(
            vm, next_id("iam_rot"), "NORMAL_SINGLE", "cloud_iam", prog_rot
        )
        add_pair(snap_iam, sft_r, grpo_r, num_shuffles=0)

        browser.close()

    return sft_rows, grpo_rows


def run_incremental_sft_from_checkpoint(
    model_path: str,
    init_adapter_dir: Path,
    sft_rows: List[Dict[str, Any]],
    output_adapter_dir: Path,
    epochs: int = 3,
    lr: float = 1.5e-4,
    grad_accum_steps: int = 4,
    seed: int = 42,
) -> Dict[str, Any]:
    """Continue Stage-1 LoRA SFT from an existing LoRA checkpoint (`init_adapter_dir`)."""
    random.seed(seed)
    torch.manual_seed(seed)

    device = "mps" if torch.backends.mps.is_available() else ("cuda" if torch.cuda.is_available() else "cpu")
    tokenizer = AutoTokenizer.from_pretrained(model_path, trust_remote_code=True)
    pad_id = tokenizer.eos_token_id or 0
    dtype = torch.bfloat16 if device in ("mps", "cuda") else torch.float32

    base_model = AutoModelForCausalLM.from_pretrained(
        model_path,
        dtype=dtype,
        trust_remote_code=True,
    ).to(device)
    base_model.gradient_checkpointing_enable()
    base_model.enable_input_require_grads()

    model = PeftModel.from_pretrained(
        base_model,
        str(init_adapter_dir),
        is_trainable=True,
    )
    model.train()

    dataset: List[Tuple[torch.Tensor, torch.Tensor]] = []
    for r in sft_rows:
        prompt_ids, full_ids = _format_chat_prompt_and_target(
            tokenizer, r["markov_context"], r["gold_program"]
        )
        labels = [-100] * len(prompt_ids) + full_ids[len(prompt_ids) :]
        dataset.append(
            (
                torch.tensor([full_ids], dtype=torch.long),
                torch.tensor([labels], dtype=torch.long),
            )
        )

    optimizer = torch.optim.AdamW(
        [p for p in model.parameters() if p.requires_grad],
        lr=lr,
        weight_decay=0.01,
    )

    total_steps = epochs * len(dataset)
    epoch_losses: List[float] = []
    t_start = time.perf_counter()
    global_step = 0

    print(
        f"[Incremental SFT] Starting from {init_adapter_dir.name} on {device}: "
        f"{len(dataset)} samples × {epochs} epochs (lr={lr}) ...",
        flush=True,
    )

    from browser_vm.trainer import save_sanitized_lora_adapter

    output_adapter_dir.mkdir(parents=True, exist_ok=True)
    for ep in range(1, epochs + 1):
        indices = list(range(len(dataset)))
        random.shuffle(indices)
        ep_loss_sum = 0.0
        optimizer.zero_grad()

        for i, idx in enumerate(indices, 1):
            global_step += 1
            warmup = max(1, int(0.1 * total_steps))
            if global_step <= warmup:
                cur_lr = lr * (global_step / warmup)
            else:
                progress = (global_step - warmup) / max(1, total_steps - warmup)
                cur_lr = lr * 0.5 * (1.0 + math.cos(math.pi * progress))
            for pg in optimizer.param_groups:
                pg["lr"] = cur_lr

            input_ids, labels = dataset[idx]
            input_ids = input_ids.to(device)
            labels = labels.to(device)

            outputs = model(
                input_ids=input_ids,
                labels=labels,
                use_cache=False,
            )
            loss = outputs.loss / grad_accum_steps
            loss.backward()
            ep_loss_sum += float(outputs.loss.item())

            if i % grad_accum_steps == 0 or i == len(indices):
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                optimizer.step()
                optimizer.zero_grad()
                _empty_device_cache(device)

            if i % 10 == 0 or i == len(indices):
                elapsed = time.perf_counter() - t_start
                print(
                    f"    [Ep {ep} step {i}/{len(indices)}] running_loss={ep_loss_sum/i:.4f} | elapsed={elapsed:.1f}s",
                    flush=True,
                )

        _empty_device_cache(device)
        avg_ep_loss = ep_loss_sum / len(dataset)
        epoch_losses.append(round(avg_ep_loss, 4))
        save_sanitized_lora_adapter(model, output_adapter_dir)
        elapsed = time.perf_counter() - t_start
        print(
            f"  [Inc-SFT Epoch {ep}/{epochs}] loss={avg_ep_loss:.4f} | lr={cur_lr:.6f} | elapsed={elapsed:.1f}s (saved)",
            flush=True,
        )

    output_adapter_dir.mkdir(parents=True, exist_ok=True)
    save_sanitized_lora_adapter(model, output_adapter_dir)
    total_time = round(time.perf_counter() - t_start, 2)
    print(f"[Incremental SFT] Saved adapter to {output_adapter_dir.name} ({total_time}s)", flush=True)

    del model, base_model
    _empty_device_cache(device)
    return {
        "stage": "Incremental_SFT",
        "init_from": f"checkpoints/{init_adapter_dir.parent.name}/{init_adapter_dir.name}",
        "samples": len(dataset),
        "epochs": epochs,
        "epoch_losses": epoch_losses,
        "final_loss": epoch_losses[-1] if epoch_losses else None,
        "training_time_sec": total_time,
    }


def merge_wise_ft_adapters(
    base_ckpt_dir: Path,
    realweb_ckpt_dir: Path,
    out_ckpt_dir: Path,
    alpha: float = 0.45,
) -> Dict[str, Any]:
    """WiSE-FT weight-space interpolation between Step-4 base LoRA and Step-7 real-web LoRA."""
    import shutil
    from safetensors.torch import load_file, save_file

    for sub in ("qwen3-0.6b-sft-lora", "qwen3-0.6b-grpo-lora"):
        p_base = base_ckpt_dir / sub / "adapter_model.safetensors"
        p_rw = realweb_ckpt_dir / sub / "adapter_model.safetensors"
        p_out = out_ckpt_dir / sub / "adapter_model.safetensors"
        if not (p_base.exists() and p_rw.exists()):
            continue
        p_out.parent.mkdir(parents=True, exist_ok=True)
        sd_base = load_file(str(p_base))
        sd_rw = load_file(str(p_rw))
        merged = {k: ((1.0 - alpha) * sd_base[k].float() + alpha * sd_rw[k].float()).to(torch.bfloat16) for k in sd_base}
        save_file(merged, str(p_out))
        cfg_src = base_ckpt_dir / sub / "adapter_config.json"
        if cfg_src.exists():
            shutil.copy2(cfg_src, out_ckpt_dir / sub / "adapter_config.json")
    return {"wise_ft_alpha": alpha, "base_weight": round(1.0 - alpha, 4), "realweb_weight": alpha}


def main() -> None:
    import argparse
    import shutil

    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["collect", "sft", "grpo", "wise-ft", "all"], default="all")
    ap.add_argument("--sft-epochs", type=int, default=2)
    ap.add_argument("--init-from-current", action="store_true", help="Resume SFT from current qwen3-0.6b-sft-lora")
    ap.add_argument("--wise-ft-alpha", type=float, default=0.75)
    args = ap.parse_args()

    root = Path(__file__).resolve().parent.parent
    data_dir = root / "data"
    ckpts_dir = root / "checkpoints"
    backup_base = ckpts_dir / "backup_step4_base"
    backup_realweb = ckpts_dir / "backup_step7_realweb"
    assert (backup_base / "qwen3-0.6b-sft-lora" / "adapter_model.safetensors").exists(), (
        f"Base checkpoint backup missing at {backup_base}"
    )

    if args.stage == "wise-ft":
        res = merge_wise_ft_adapters(backup_base, backup_realweb, ckpts_dir, alpha=args.wise_ft_alpha)
        print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
        return

    rw_sft_path = data_dir / "realweb_sft_dataset.jsonl"
    rw_grpo_path = data_dir / "realweb_grpo_dataset.jsonl"
    mixed_grpo_path = data_dir / "mixed_realweb_grpo.jsonl"

    if args.stage in ("collect", "all") or not rw_sft_path.exists():
        rw_sft_objs, rw_grpo_objs = collect_realweb_samples(data_dir)
        rw_sft_rows = [asdict(x) for x in rw_sft_objs]
        rw_grpo_rows = [asdict(x) for x in rw_grpo_objs]
    else:
        rw_sft_rows = [
            json.loads(ln) for ln in rw_sft_path.read_text(encoding="utf-8").splitlines() if ln.strip()
        ]
        rw_grpo_rows = [
            json.loads(ln) for ln in rw_grpo_path.read_text(encoding="utf-8").splitlines() if ln.strip()
        ]

    base_sft_rows = [
        json.loads(line)
        for line in (data_dir / "sft_dataset.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    base_grpo_rows = [
        json.loads(line)
        for line in (data_dir / "grpo_dataset.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    rw_sft_unshuf = [x for x in rw_sft_rows if "_shuf" not in x["sample_id"]]
    concise_sft_rows, concise_grpo_rows = build_concise_disambig_samples(root)
    concise_grpo_unshuf = [x for x in concise_grpo_rows if "_shuf" not in x["sample_id"]]
    # Balanced base anchor (8 normal + all 12 trap samples) + 31 unshuffled realweb + concise disambig
    base_anchors = [r for r in base_sft_rows if not r["is_trap"]][:8] + [
        r for r in base_sft_rows if r["is_trap"]
    ]
    concise_traps = [r for r in concise_sft_rows if r["is_trap"]] * 2
    mixed_sft_rows = base_anchors + rw_sft_unshuf + concise_sft_rows + concise_traps
    rw_grpo_unshuf = [x for x in rw_grpo_rows if "_shuf" not in x["sample_id"]]
    # Pick diverse real-web groups across all 6 sites + concise disambig groups + balanced trap groups
    rw_grpo_selected = [
        g for idx, g in enumerate(rw_grpo_unshuf) if g.get("is_trap") or idx % 4 == 0
    ]
    concise_grpo_selected = [
        g for idx, g in enumerate(concise_grpo_unshuf) if g.get("is_trap") or idx % 3 == 0
    ]
    base_grpo_anchors = [g for g in base_grpo_rows if not g.get("is_trap")][:3] + [
        g for g in base_grpo_rows if g.get("is_trap")
    ][:6]
    with mixed_grpo_path.open("w", encoding="utf-8") as f:
        for item in base_grpo_anchors + rw_grpo_selected + concise_grpo_selected:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")

    if args.stage == "collect":
        print(
            json.dumps(
                {
                    "realweb_sft_samples": len(rw_sft_rows),
                    "mixed_sft_samples": len(mixed_sft_rows),
                    "mixed_grpo_groups": 16 + len(rw_grpo_unshuf),
                },
                ensure_ascii=False,
                indent=2,
            ),
            flush=True,
        )
        return

    sft_out_dir = ckpts_dir / "qwen3-0.6b-sft-lora"
    grpo_out_dir = ckpts_dir / "qwen3-0.6b-grpo-lora"
    model_path = str(root / "models" / "Qwen--Qwen3-0.6B")

    sft_stats: Dict[str, Any] = {}
    if args.stage in ("sft", "all"):
        init_dir = sft_out_dir if args.init_from_current else (backup_base / "qwen3-0.6b-sft-lora")
        sft_stats = run_incremental_sft_from_checkpoint(
            model_path=model_path,
            init_adapter_dir=init_dir,
            sft_rows=mixed_sft_rows,
            output_adapter_dir=sft_out_dir,
            epochs=args.sft_epochs,
            lr=1e-4 if args.init_from_current else 1.5e-4,
            seed=43 if args.init_from_current else 42,
        )

    grpo_stats: Dict[str, Any] = {}
    if args.stage in ("grpo", "all"):
        from browser_vm.trainer import run_stage2_grpo

        grpo_stats = run_stage2_grpo(
            model_path=model_path,
            sft_adapter_dir=sft_out_dir,
            grpo_jsonl_path=mixed_grpo_path,
            output_adapter_dir=grpo_out_dir,
            epochs=1,
            lr=1e-5,
            seed=42,
        )

    wise_ft_stats: Dict[str, Any] = {}
    if args.stage in ("grpo", "all"):
        backup_realweb.mkdir(parents=True, exist_ok=True)
        for sub in ("qwen3-0.6b-sft-lora", "qwen3-0.6b-grpo-lora"):
            src_d = ckpts_dir / sub
            dst_d = backup_realweb / sub
            if src_d.exists():
                shutil.copytree(src_d, dst_d, dirs_exist_ok=True)
        wise_ft_stats = merge_wise_ft_adapters(
            backup_base, backup_realweb, ckpts_dir, alpha=args.wise_ft_alpha
        )

    summary = {
        "realweb_sft_samples": len(rw_sft_rows),
        "concise_disambig_sft_samples": len(concise_sft_rows),
        "mixed_sft_samples": len(mixed_sft_rows),
        "mixed_grpo_groups": len(base_grpo_anchors) + len(rw_grpo_selected) + len(concise_grpo_selected),
        "sft_stats": sft_stats,
        "grpo_stats": grpo_stats,
        "wise_ft_stats": wise_ft_stats,
    }
    (root / "logs" / "realweb_training_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
