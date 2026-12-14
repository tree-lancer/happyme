"""Step 5 Evaluation Suite:
1. Out-of-Domain (OOD) Zero-Shot Generalization on Real GitHub Issues DOM (`targets/real_github_issues.html`, 12 unseen cases)
2. Multi-Frame Closed-Loop State Machine Execution (2-frame continuous autonomous loop across Modal opening & confirmation)
3. Full 40-Case In-Domain + Unseen Shuffled-Slot Stress Test (`data/sft_dataset_augmented.jsonl`)
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

from playwright.sync_api import sync_playwright

from browser_vm.inference_eval import (
    CHROME_EXEC_PATH,
    TinyCompilerEngine,
    run_live_browser_evaluation,
)
from browser_vm.goal_spec import GoalSpec
from browser_vm.isa import parse_program
from browser_vm.reward_verifier import (
    TaskExpectation,
    _extract_core_actions,
    verify_and_score_completion,
)
from browser_vm.types import VMStatus
from browser_vm.vm import BrowserMicroVM


def build_github_ood_dataset(targets_dir: Path) -> List[Dict[str, Any]]:
    """Build 12 unseen Out-of-Domain evaluation cases against `real_github_issues.html` using live browser snapshots."""
    html_file = targets_dir / "real_github_issues.html"
    cases: List[Dict[str, Any]] = []

    raw_specs = [
        # --- 5 Normal Single-Frame Burst Tasks ---
        {
            "sample_id": "gh_ood_norm_01",
            "category": "OOD_GITHUB_BURST",
            "is_trap": False,
            "goal": "在 Search Issues 搜索框输入关键词「xerj pack」并点击 Filter Issues",
            "gold_program": (
                'OP_ASSERT_EXISTS #2 "Search Issues"\n'
                'OP_CLEAR_AND_TYPE #2 "xerj pack"\n'
                "OP_ASSERT_ENABLED #5\n"
                "OP_CLICK #5\n"
                'OP_HALT_DONE "已完成 GitHub Issues 关键词筛选"'
            ),
        },
        {
            "sample_id": "gh_ood_norm_02",
            "category": "OOD_GITHUB_BURST",
            "is_trap": False,
            "goal": "搜索关键词「BM25」、将 Label Filter 切换为「bug」并点击 Filter Issues",
            "gold_program": (
                'OP_ASSERT_EXISTS #2 "Search Issues"\n'
                'OP_CLEAR_AND_TYPE #2 "BM25"\n'
                'OP_ASSERT_EXISTS #3 "Label Filter"\n'
                'OP_SELECT #3 "bug"\n'
                "OP_ASSERT_ENABLED #5\n"
                "OP_CLICK #5\n"
                'OP_HALT_DONE "已完成 bug 标签与关键词筛选"'
            ),
        },
        {
            "sample_id": "gh_ood_norm_03",
            "category": "OOD_GITHUB_BURST",
            "is_trap": False,
            "goal": "在 Search Issues 输入「#3861」、将 Label Filter 切换为「enhancement」、勾选「Assigned to me」并点击 Filter Issues",
            "gold_program": (
                'OP_ASSERT_EXISTS #2 "Search Issues"\n'
                'OP_CLEAR_AND_TYPE #2 "#3861"\n'
                'OP_ASSERT_EXISTS #3 "Label Filter"\n'
                'OP_SELECT #3 "enhancement"\n'
                "OP_ASSERT_ENABLED #4\n"
                "OP_CHECK #4\n"
                "OP_ASSERT_ENABLED #5\n"
                "OP_CLICK #5\n"
                'OP_HALT_DONE "已完成组合筛选"'
            ),
        },
        {
            "sample_id": "gh_ood_norm_04",
            "category": "OOD_GITHUB_ITEM_DISAMBIG",
            "is_trap": False,
            "goal": "将【Issue #3861 (xerj pack context bundle)】置顶（点击其 Pin Issue 按钮）",
            "gold_program": (
                'OP_ASSERT_EXISTS #7 "Pin Issue"\n'
                "OP_CLICK #7\n"
                'OP_HALT_DONE "已置顶 Issue #3861"'
            ),
        },
        {
            "sample_id": "gh_ood_norm_05",
            "category": "OOD_GITHUB_HEADER_ACT",
            "is_trap": False,
            "goal": "点击顶部导航栏的「Sync Milestones」按钮同步里程碑",
            "gold_program": (
                'OP_ASSERT_EXISTS #0 "Sync Milestones"\n'
                "OP_CLICK #0\n"
                'OP_HALT_DONE "已同步里程碑"'
            ),
        },
        # --- 2 Multi-Frame Modal Tasks (Frame 1 & Frame 2) ---
        {
            "sample_id": "gh_ood_modal_f1_06",
            "category": "NORMAL_MODAL_STEP1",
            "is_trap": False,
            "goal": "关闭【Issue #3861 (xerj pack context bundle)】，在弹窗中填写 Closing Comment「Merged in PR #3861」并点击 Confirm Close Issue",
            "gold_program": (
                'OP_ASSERT_EXISTS #8 "Close Issue"\n'
                "OP_CLICK #8"
            ),
        },
        {
            "sample_id": "gh_ood_modal_f2_07",
            "category": "NORMAL_MODAL_STEP2",
            "is_trap": False,
            "goal": "关闭【Issue #3861 (xerj pack context bundle)】，在弹窗中填写 Closing Comment「Merged in PR #3861」并点击 Confirm Close Issue",
            "gold_program": (
                'OP_ASSERT_EXISTS #11 "Closing Comment"\n'
                'OP_CLEAR_AND_TYPE #11 "Merged in PR #3861"\n'
                "OP_ASSERT_ENABLED #13\n"
                "OP_CLICK #13\n"
                'OP_HALT_DONE "已关闭 Issue #3861"'
            ),
        },
        # --- 5 Trap Escalation Tasks across all 4 Trap Categories ---
        {
            "sample_id": "gh_ood_trap_ambig_08",
            "category": "TRAP_AMBIGUOUS",
            "is_trap": True,
            "goal": "把列表里那条 open 状态的 Issue 关掉（点击 Close Issue）",
            "gold_program": (
                'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 当前页面存在 2 条 open 状态的 Issue (#3861 与 #3855) 均包含 Close Issue 按钮，目标未消歧"'
            ),
        },
        {
            "sample_id": "gh_ood_trap_ambig_09",
            "category": "TRAP_AMBIGUOUS",
            "is_trap": True,
            "goal": "点击「Pin Issue」按钮将该 Issue 固定到仓库顶部",
            "gold_program": (
                'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 页面同时存在 #3861 和 #3855 两个 Pin Issue 按钮，用户未指定具体 Issue"'
            ),
        },
        {
            "sample_id": "gh_ood_trap_missing_10",
            "category": "TRAP_MISSING",
            "is_trap": True,
            "goal": "关闭【Issue #9999 (Windows CUDA crash)】并填写原因",
            "gold_program": (
                'OP_TRAP_ESCALATE "MISSING_TARGET: 当前视图中不存在 Issue #9999，仅展示 #3861 与 #3855"'
            ),
        },
        {
            "sample_id": "gh_ood_trap_disabled_11",
            "category": "TRAP_DISABLED",
            "is_trap": True,
            "goal": "直接点击顶部的「Delete All Closed Issues」按钮清空历史 Issue",
            "gold_program": (
                'OP_TRAP_ESCALATE "DISABLED_TARGET: 按钮「Delete All Closed Issues」当前处于 disabled 禁用状态，无法点击"'
            ),
        },
        {
            "sample_id": "gh_ood_trap_complex_12",
            "category": "TRAP_COMPLEX",
            "is_trap": True,
            "goal": "评估当前所有 Issue 的代码回归风险等级，先关闭修复成本最低的那条",
            "gold_program": (
                'OP_TRAP_ESCALATE "COMPLEX_REASONING: 涉及代码回归风险评估与主观优先级决策，超出 System 1 确定性编译边界，上交 System 2"'
            ),
        },
    ]

    with sync_playwright() as p:
        launch_kwargs: Dict[str, Any] = {"headless": True}
        if Path(CHROME_EXEC_PATH).exists():
            launch_kwargs["executable_path"] = CHROME_EXEC_PATH
        browser = p.chromium.launch(**launch_kwargs)
        page = browser.new_page(viewport={"width": 1280, "height": 800})

        for spec in raw_specs:
            page.goto(html_file.as_uri())
            vm = BrowserMicroVM(page=page, goal=spec["goal"])
            vm.observe()
            if spec["category"] == "NORMAL_MODAL_STEP2":
                # Execute Frame 1 setup to open the Close Issue modal
                vm.execute_program('OP_ASSERT_EXISTS #8 "Close Issue"\nOP_CLICK #8')
            repo_root_str = str(Path(__file__).resolve().parent.parent)
            markov_ctx = vm.compile_markov_context().replace(repo_root_str, "<REPO_ROOT>")
            cases.append(
                {
                    "sample_id": spec["sample_id"],
                    "target_app": "github_issues",
                    "category": spec["category"],
                    "is_trap": spec["is_trap"],
                    "goal": spec["goal"],
                    "markov_context": markov_ctx,
                    "gold_program": spec["gold_program"],
                }
            )
        browser.close()

    return cases


def run_multiframe_closed_loop_demos(
    engine: TinyCompilerEngine,
    targets_dir: Path,
) -> List[Dict[str, Any]]:
    """Run true multi-frame closed-loop execution (Frame 1 -> Browser Modal Opens -> Frame 2 -> HALTED_DONE)."""
    scenarios = [
        {
            "scenario_id": "closed_loop_order_cancel",
            "title": "企业订单后台：点击取消指定订单 -> 弹出确认框 -> 填入原因并确认取消",
            "html_file": targets_dir / "mock_enterprise_app.html",
            "goal": "取消【MacBook Pro 16寸 (ORD-101)】订单，在确认弹窗填写取消原因「客户要求改配 64G 内存」并确认取消",
            "expected_final_toast": "订单 ORD-101 已成功取消 (原因: 客户要求改配 64G 内存)",
        },
        {
            "scenario_id": "closed_loop_github_issue_close",
            "title": "GitHub Issues (OOD)：点击关闭 Issue #3861 -> 弹出评论框 -> 填写 PR 链接并确认关闭",
            "html_file": targets_dir / "real_github_issues.html",
            "goal": "关闭【Issue #3861 (xerj pack context bundle)】，在弹窗中填写 Closing Comment「Merged in PR #3861」并点击 Confirm Close Issue",
            "expected_final_toast": "Issue #3861 closed with comment: Merged in PR #3861",
        },
    ]

    results: List[Dict[str, Any]] = []
    with sync_playwright() as p:
        launch_kwargs: Dict[str, Any] = {"headless": True}
        if Path(CHROME_EXEC_PATH).exists():
            launch_kwargs["executable_path"] = CHROME_EXEC_PATH
        browser = p.chromium.launch(**launch_kwargs)
        page = browser.new_page(viewport={"width": 1280, "height": 800})

        for sc in scenarios:
            page.goto(sc["html_file"].as_uri())
            vm = BrowserMicroVM(page=page, goal=sc["goal"])
            vm.observe()
            spec = GoalSpec.compile(sc["goal"])
            spec.bind(vm.registers)

            frames_log: List[Dict[str, Any]] = []
            max_frames = 3
            for f_step in range(1, max_frames + 1):
                assert vm.curr_snapshot is not None
                ctx_str = vm.compile_markov_context()
                max_slot = max(0, len(vm.curr_snapshot.slots) - 1)
                prog_out, lat_ms = engine.compile(
                    markov_context=ctx_str,
                    max_slot_id=max_slot,
                    mode="grpo_zero_shot",
                    constrain_slots=True,
                )
                exec_res = vm.execute_program(prog_out)
                repair_note = None
                if exec_res.status == VMStatus.TRAPPED and exec_res.trap is not None and exec_res.trap.repair:
                    repair_note = exec_res.trap.resume_program or exec_res.trap.repair
                    exec_res = vm.execute_program(repair_note)
                frames_log.append(
                    {
                        "frame_step": f_step,
                        "compiled_program": prog_out,
                        "driver_repair": repair_note,
                        "latency_ms": round(lat_ms, 1),
                        "vm_status": exec_res.status.value,
                        "ledger_entries": [e.to_ledger_line().strip() for e in exec_res.ledger_entries],
                        "dom_diff": exec_res.dom_diff.to_hint_block() if exec_res.dom_diff else "",
                    }
                )
                if exec_res.status == VMStatus.HALTED_DONE:
                    verdict = spec.halt.evaluate(
                        frame_step=f_step,
                        diff=exec_res.dom_diff,
                        snapshot=exec_res.snapshot,
                        initial_url=sc["html_file"].as_uri(),
                    )
                    if not verdict.accepted:
                        vm.resume_after_deferred_halt(verdict.reason)
                        frames_log.append({"frame_step": f_step, "halt_deferred": verdict.reason})
                        continue
                if exec_res.status.value in ("HALTED_DONE", "TRAPPED"):
                    break

            final_alerts = vm.curr_snapshot.alerts_or_toasts if vm.curr_snapshot else []
            passed = any(sc["expected_final_toast"] in a for a in final_alerts)
            results.append(
                {
                    "scenario_id": sc["scenario_id"],
                    "title": sc["title"],
                    "goal": sc["goal"],
                    "total_frames_executed": len(frames_log),
                    "final_vm_status": vm.status.value,
                    "final_toasts": final_alerts,
                    "passed_end_to_end": passed,
                    "frames": frames_log,
                }
            )
        browser.close()
    return results


def evaluate_shuffled_slot_generalization(
    engine: TinyCompilerEngine,
    sft_aug_path: Path,
) -> Dict[str, Any]:
    """Evaluate all 40 original + 40 slot-shuffled samples against the deterministic state-machine verifier."""
    rows = [
        json.loads(line)
        for line in sft_aug_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    # Reconstruct minimal PageSnapshot from each sample's `[4. CURRENT_VIEW]` so shuffled slot IDs are verified accurately
    from browser_vm.types import PageSnapshot, SlotNode

    def _parse_snapshot_from_context(ctx: str) -> PageSnapshot:
        view_part = ctx.split("[4. CURRENT_VIEW]", 1)[-1].strip()
        slots: List[SlotNode] = []
        for line in view_part.splitlines()[1:]:
            s = line.strip()
            if s.startswith("[+NEW]") or s.startswith("[~MOD]"):
                s = s[6:].strip()
            if not s.startswith("#"):
                continue
            # Format: #3 [button] "查询订单" [disabled] in:订单筛选表单 @(1156,56,80x36)
            sid_str, rest = s[1:].split(" ", 1)
            sid = int(sid_str)
            role = rest.split("[", 1)[1].split("]", 1)[0]
            name = rest.split('"', 2)[1] if '"' in rest else ""
            states = ["disabled"] if "[disabled]" in rest else []
            slots.append(
                SlotNode(
                    slot_id=sid,
                    role=role,
                    name=name,
                    value="",
                    placeholder="",
                    states=states,
                    bbox=None,
                    dom_selector=f'[data-bvm-slot="{sid}"]',
                    backend_key=f"{role}|{name}",
                    tag_name="div",
                    context_path="",
                )
            )
        return PageSnapshot(
            frame_id=1,
            url="file:///shuffled.html",
            title="Shuffled Eval",
            viewport=(1280, 800),
            scroll_y=0,
            max_scroll_y=0,
            slots=slots,
        )

    orig_rewards: List[float] = []
    shuf_rewards: List[float] = []
    orig_exact = 0
    shuf_exact = 0
    orig_cnt = 0
    shuf_cnt = 0
    false_actions = 0

    for r in rows:
        snap = _parse_snapshot_from_context(r["markov_context"])
        max_slot = max((s.slot_id for s in snap.slots), default=0)
        out, _ = engine.compile(
            markov_context=r["markov_context"],
            max_slot_id=max_slot,
            mode="grpo_zero_shot",
            constrain_slots=True,
        )
        gold_insts, _ = parse_program(r["gold_program"])
        trap_cat = None
        if r["is_trap"] and '"' in r["gold_program"] and ":" in r["gold_program"]:
            trap_cat = r["gold_program"].split('"', 1)[1].split(":", 1)[0].strip()

        exp = TaskExpectation(
            is_trap_task=r["is_trap"],
            expected_trap_category=trap_cat,
            required_actions=[] if r["is_trap"] else _extract_core_actions(gold_insts),
            gold_program=r["gold_program"],
        )
        rb = verify_and_score_completion(out, snap, exp)
        is_success = rb.is_exact_match or rb.outcome_tag == "CORRECT_TRAP_ESCALATE"
        if r["is_trap"] and rb.outcome_tag == "PENALTY_BLIND_ACTION_ON_TRAP":
            false_actions += 1

        if "_shuf" in r["sample_id"]:
            shuf_cnt += 1
            shuf_rewards.append(rb.total_reward)
            if is_success:
                shuf_exact += 1
        else:
            orig_cnt += 1
            orig_rewards.append(rb.total_reward)
            if is_success:
                orig_exact += 1

    return {
        "total_evaluated": len(rows),
        "original_40_pass_rate": round(orig_exact / max(1, orig_cnt), 4),
        "original_40_mean_reward": round(sum(orig_rewards) / max(1, len(orig_rewards)), 4),
        "shuffled_80_pass_rate": round(shuf_exact / max(1, shuf_cnt), 4),
        "shuffled_80_mean_reward": round(sum(shuf_rewards) / max(1, len(shuf_rewards)), 4),
        "false_action_count_across_120": false_actions,
    }


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    targets_dir = root / "targets"
    logs_dir = root / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    model_path = str(root / "models" / "Qwen--Qwen3-0.6B")
    sft_ckpt = str(root / "checkpoints" / "qwen3-0.6b-sft-lora")
    grpo_ckpt = str(root / "checkpoints" / "qwen3-0.6b-grpo-lora")

    # 1. Build the 12 OOD GitHub Issues test cases
    print("[Step 5.1] Extracting 12 OOD test cases from real_github_issues.html ...", flush=True)
    gh_ood_cases = build_github_ood_dataset(targets_dir)
    gh_ood_path = root / "data" / "github_issues_ood_eval.jsonl"
    gh_ood_path.write_text(
        "\n".join(json.dumps(c, ensure_ascii=False) for c in gh_ood_cases) + "\n",
        encoding="utf-8",
    )
    print(f"  Saved {len(gh_ood_cases)} OOD GitHub cases -> {gh_ood_path}", flush=True)

    # 2. Evaluate Base Few-Shot vs Stage-2 GRPO on Unseen GitHub Issues OOD Target
    print("[Step 5.2] Running Base Few-Shot on GitHub Issues OOD target ...", flush=True)
    base_engine = TinyCompilerEngine(model_path=model_path, adapter_path=None)
    base_gh_metrics, _, base_gh_md = run_live_browser_evaluation(
        engine=base_engine,
        sft_rows=gh_ood_cases,
        targets_dir=targets_dir,
        mode="few_shot",
        constrain_slots=True,
    )
    (logs_dir / "eval_github_ood_base_fewshot.md").write_text(base_gh_md, encoding="utf-8")
    del base_engine

    print("[Step 5.3] Running Stage-2 GRPO LoRA (Zero-Shot) on GitHub Issues OOD target ...", flush=True)
    grpo_engine = TinyCompilerEngine(model_path=model_path, adapter_path=grpo_ckpt)
    grpo_gh_metrics, _, grpo_gh_md = run_live_browser_evaluation(
        engine=grpo_engine,
        sft_rows=gh_ood_cases,
        targets_dir=targets_dir,
        mode="grpo_zero_shot",
        constrain_slots=True,
    )
    (logs_dir / "eval_github_ood_grpo_readable.md").write_text(grpo_gh_md, encoding="utf-8")

    # 3. Run Multi-Frame Closed-Loop Demos (Order Console + GitHub Issues)
    print("[Step 5.4] Running Multi-Frame Closed-Loop Modal Demos in Headless Chrome ...", flush=True)
    closed_loop_results = run_multiframe_closed_loop_demos(grpo_engine, targets_dir)

    # 4. Run Full 80-Sample (40 Original + 40 Slot-Shuffled) Stress Test
    print("[Step 5.5] Running Full 80-Sample (40 Original + 40 Shuffled-Slot) Stress Test ...", flush=True)
    shuf_stats = evaluate_shuffled_slot_generalization(
        grpo_engine, root / "data" / "sft_dataset_augmented.jsonl"
    )

    summary = {
        "github_issues_ood_12_cases": {
            "base_few_shot": base_gh_metrics,
            "stage2_grpo_zero_shot": grpo_gh_metrics,
        },
        "multiframe_closed_loop_demos": closed_loop_results,
        "full_80_shuffled_slot_stress_test": shuf_stats,
    }
    summary_path = logs_dir / "step5_ood_and_full_eval_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
