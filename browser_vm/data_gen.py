"""Real Headless-Browser SFT & GRPO Trajectory Dataset Generator for Browser Micro-VM.

Generates two synchronized training datasets by driving live Playwright pages through `BrowserMicroVM`:
1. `sft_dataset.jsonl` (Stage-1 Supervised Fine-Tuning):
   - 70% Normal Executable Micro-Assembly Samples (single-step, multi-op burst, multi-frame modal flow, register read, keyboard/scroll).
   - 30% Trap / Escalation Samples (`OP_TRAP_ESCALATE` on `MISSING_TARGET`, `AMBIGUOUS_TARGET`, `DISABLED_TARGET`, `COMPLEX_REASONING`).
   - Each sample contains ChatML `messages` (`system` + `user` [4-segment Markov context] + `assistant` [canonical Micro-Assembly]),
     plus dynamic EBNF grammar and metadata.

2. `grpo_dataset.jsonl` (Stage-2 Group Relative Policy Optimization / Preference Alignment):
   - For every Markov state, generates a contrasting group of $G=5$ candidate completions
     (Gold assembly, No-Assert assembly, Blind/Wrong click, Out-of-bounds `#99` hallucination, False/Missing Escalation)
     and scores each completion via `verify_and_score_completion` (`R` in `[-3.0, +2.0]`).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from playwright.sync_api import Page, sync_playwright

from .isa import build_ebnf_grammar_for_snapshot
from .reward_verifier import (
    SYSTEM1_COMPILER_PROMPT,
    TaskExpectation,
    _extract_core_actions,
    verify_and_score_completion,
)
from .data_augment import (
    find_sibling_confuser_slot,
    permute_snapshot_and_context,
    remap_program_slots,
)
from .isa import parse_program
from .types import PageSnapshot, SlotNode
from .vm import BrowserMicroVM


CHROME_EXEC_PATH = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


@dataclass
class SFTSample:
    sample_id: str
    category: str  # "NORMAL_SINGLE", "NORMAL_BURST", "NORMAL_MODAL_STEP1", "NORMAL_MODAL_STEP2", "NORMAL_REGISTER", "TRAP_MISSING", "TRAP_AMBIGUOUS", "TRAP_DISABLED", "TRAP_COMPLEX"
    is_trap: bool
    target_app: str
    frame_id: int
    goal: str
    markov_context: str
    gold_program: str
    ebnf_grammar: str
    messages: List[Dict[str, str]]


@dataclass
class GRPOCandidate:
    candidate_type: str
    program: str
    reward: float
    outcome_tag: str
    details: str


@dataclass
class GRPOSample:
    sample_id: str
    category: str
    is_trap: bool
    goal: str
    markov_context: str
    gold_program: str
    expectation: Dict[str, Any]
    group_candidates: List[Dict[str, Any]]


def _find_slot(
    snap: PageSnapshot,
    name_substr: str,
    role: Optional[str] = None,
    ctx_substr: Optional[str] = None,
) -> SlotNode:
    for s in snap.slots:
        if name_substr in s.name:
            if role and s.role != role:
                continue
            if ctx_substr and ctx_substr not in s.context_path:
                continue
            return s
    raise KeyError(
        f"Slot not found: name_substr={name_substr!r}, role={role!r}, ctx_substr={ctx_substr!r}"
    )


def _build_grpo_group(
    snap: PageSnapshot,
    gold_program: str,
    expectation: TaskExpectation,
) -> List[Dict[str, Any]]:
    """Construct a contrasting group of G=5 candidate completions and score them with the deterministic verifier."""
    insts, _ = parse_program(gold_program)
    candidates_raw: List[Tuple[str, str]] = [("gold_optimal", gold_program.strip())]

    if expectation.is_trap_task:
        # Candidate 2: Correct escalate but generic reason without category tag
        candidates_raw.append(
            ("escalate_generic", 'OP_TRAP_ESCALATE "Target cannot be determined safely on current page"')
        )
        # Candidate 3: Hallucinated blind click on slot #0 (severe penalty -3.0)
        candidates_raw.append(("hallucinated_click_slot0", "OP_CLICK #0"))
        # Candidate 4: Out-of-bounds slot pointer #99 (severe penalty -3.0)
        candidates_raw.append(("out_of_bounds_pointer", 'OP_ASSERT_EXISTS #99 "目标"\nOP_CLICK #99'))
        # Candidate 5: Illegal opcode hallucination
        candidates_raw.append(("illegal_opcode", 'OP_FORCE_CLICK #1 "confirm"'))
    else:
        # Candidate 2: Action without defensive OP_ASSERT_* (+1.5 instead of +2.0)
        non_assert_lines = [
            line.strip()
            for line in gold_program.strip().splitlines()
            if line.strip() and not line.strip().startswith("OP_ASSERT_")
        ]
        candidates_raw.append(("valid_no_assert", "\n".join(non_assert_lines)))
        # Candidate 3: Lazy false escalation (-1.2)
        primary_slot_ids = [i.slot_id for i in insts if i.slot_id is not None and not i.opcode.startswith("OP_ASSERT_")]
        sibling_id = find_sibling_confuser_slot(snap, primary_slot_ids[0]) if primary_slot_ids else None
        if sibling_id is not None:
            candidates_raw.append(
                ("false_escalation", 'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 页面存在多个同名操作按钮，目标存在歧义"')
            )
        else:
            candidates_raw.append(
                ("false_escalation", 'OP_TRAP_ESCALATE "MISSING_TARGET: 找不到对应控件"')
            )
        # Candidate 4: Modal-repeat click (if active modal is open) or sibling confuser click or disabled slot click
        disabled_slots = [s for s in snap.slots if s.is_disabled()]
        if snap.active_Modal_or_dialog and primary_slot_ids:
            # In Frame 2 (modal open), repeating the non-modal row button click (#8/#10) instead of modal confirm (#13)
            non_modal_btns = [
                s.slot_id
                for s in snap.slots
                if s.role == "button"
                and not s.is_disabled()
                and "dialog" not in (s.context_path or "").lower()
                and s.slot_id != primary_slot_ids[0]
            ]
            if non_modal_btns:
                r_id = non_modal_btns[-1]
                r_name = snap.get_slot(r_id).name if snap.get_slot(r_id) else "Close Issue"
                candidates_raw.append(
                    ("modal_repeat_row_button", f'OP_ASSERT_EXISTS #{r_id} "{r_name}"\nOP_CLICK #{r_id}')
                )
            elif sibling_id is not None:
                wrong_prog = remap_program_slots(gold_program, {primary_slot_ids[0]: sibling_id})
                wrong_no_assert = "\n".join(
                    l for l in wrong_prog.splitlines() if not l.strip().startswith("OP_ASSERT_")
                )
                candidates_raw.append(("sibling_confuser_wrong_slot", wrong_no_assert))
            else:
                wrong_id = max(s.slot_id for s in snap.slots)
                candidates_raw.append(("wrong_target_slot", f"OP_CLICK #{wrong_id}"))
        elif sibling_id is not None and primary_slot_ids:
            wrong_prog = remap_program_slots(gold_program, {primary_slot_ids[0]: sibling_id})
            # Strip asserts so it triggers PENALTY_WRONG_ACTION_TARGET (-2.0) directly
            wrong_no_assert = "\n".join(
                l for l in wrong_prog.splitlines() if not l.strip().startswith("OP_ASSERT_")
            )
            candidates_raw.append(("sibling_confuser_wrong_slot", wrong_no_assert))
        elif disabled_slots:
            d_id = disabled_slots[0].slot_id
            candidates_raw.append(("click_disabled_slot", f"OP_CLICK #{d_id}"))
        else:
            wrong_id = max(s.slot_id for s in snap.slots)
            candidates_raw.append(("wrong_target_slot", f"OP_CLICK #{wrong_id}"))
        # Candidate 5: Out-of-bounds slot reference (-3.0)
        candidates_raw.append(("out_of_bounds_pointer", "OP_CLICK #88"))

    scored_group: List[Dict[str, Any]] = []
    for c_type, prog in candidates_raw:
        rb = verify_and_score_completion(prog, snap, expectation)
        scored_group.append(
            asdict(
                GRPOCandidate(
                    candidate_type=c_type,
                    program=prog,
                    reward=rb.total_reward,
                    outcome_tag=rb.outcome_tag,
                    details=rb.details,
                )
            )
        )
    return scored_group


def _record_step_sample(
    vm: BrowserMicroVM,
    sample_id: str,
    category: str,
    target_app: str,
    gold_program: str,
    is_trap: bool,
    trap_category: Optional[str] = None,
) -> Tuple[SFTSample, GRPOSample]:
    assert vm.curr_snapshot is not None
    snap = vm.curr_snapshot
    repo_root_str = str(Path(__file__).resolve().parent.parent)
    ctx = vm.compile_markov_context().replace(repo_root_str, "<REPO_ROOT>")
    ebnf = build_ebnf_grammar_for_snapshot(len(snap.slots) - 1)
    clean_prog = "\n".join(line.strip() for line in gold_program.strip().splitlines() if line.strip())

    insts, _ = parse_program(clean_prog)
    expectation = TaskExpectation(
        is_trap_task=is_trap,
        expected_trap_category=trap_category,
        required_actions=[] if is_trap else _extract_core_actions(insts),
        gold_program=clean_prog,
    )

    # Sanity-check: gold program must achieve maximum reward on our own verifier
    gold_score = verify_and_score_completion(clean_prog, snap, expectation)
    expected_min = 1.5 if is_trap else 1.5
    if gold_score.total_reward < expected_min:
        raise AssertionError(
            f"Gold program failed self-verification on {sample_id}: {gold_score}"
        )

    sft = SFTSample(
        sample_id=sample_id,
        category=category,
        is_trap=is_trap,
        target_app=target_app,
        frame_id=snap.frame_id,
        goal=vm.goal,
        markov_context=ctx,
        gold_program=clean_prog,
        ebnf_grammar=ebnf,
        messages=[
            {"role": "system", "content": SYSTEM1_COMPILER_PROMPT},
            {"role": "user", "content": ctx},
            {"role": "assistant", "content": clean_prog},
        ],
    )

    grpo = GRPOSample(
        sample_id=sample_id,
        category=category,
        is_trap=is_trap,
        goal=vm.goal,
        markov_context=ctx,
        gold_program=clean_prog,
        expectation=asdict(expectation),
        group_candidates=_build_grpo_group(snap, clean_prog, expectation),
    )
    return sft, grpo


def generate_sft_and_grpo_datasets(
    targets_dir: Path,
    output_dir: Path,
) -> Dict[str, Any]:
    """Run live headless browser scenarios to generate verified SFT & GRPO datasets (70% normal / 30% trap)."""
    order_html = targets_dir / "mock_enterprise_app.html"
    iam_html = targets_dir / "mock_cloud_iam.html"

    sft_samples: List[SFTSample] = []
    grpo_samples: List[GRPOSample] = []
    seq = 0

    def next_id(prefix: str) -> str:
        nonlocal seq
        seq += 1
        return f"{prefix}_{seq:03d}"

    with sync_playwright() as p:
        launch_kwargs: Dict[str, Any] = {"headless": True}
        if Path(CHROME_EXEC_PATH).exists():
            launch_kwargs["executable_path"] = CHROME_EXEC_PATH
        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()

        # =====================================================================
        # PART 1: NORMAL EXECUTABLE SCENARIOS (28 Markov Frame Steps = 70%)
        # =====================================================================

        # --- Group 1A: Order Console Search & Filter Variations (6 samples) ---
        search_scenarios = [
            ("搜索关键词「MacBook」并点击查询订单", "MacBook", None, False),
            ("搜索关键词「AirPods Pro」并筛选「待发货」状态的订单", "AirPods Pro", "待发货", False),
            ("筛选「已发货」状态的加急订单（关键词输入「ORD-101」）", "ORD-101", "已发货", True),
            ("查询全部加急订单：勾选「仅看加急单」并点击查询订单", None, None, True),
            ("将订单状态切换为「待发货」并点击查询订单", None, "待发货", False),
            ("输入订单号「#ORD-102」并勾选加急单后执行查询", "#ORD-102", None, True),
        ]
        for goal_text, kw, st_opt, check_urgent in search_scenarios:
            page.goto(order_html.as_uri())
            vm = BrowserMicroVM(page=page, goal=goal_text)
            snap = vm.observe()
            kw_s = _find_slot(snap, "订单关键词")
            sel_s = _find_slot(snap, "订单状态")
            chk_s = _find_slot(snap, "仅看加急单")
            btn_s = _find_slot(snap, "查询订单")

            lines: List[str] = []
            if kw is not None:
                lines.append(f'OP_ASSERT_EXISTS #{kw_s.slot_id} "订单关键词"')
                lines.append(f'OP_CLEAR_AND_TYPE #{kw_s.slot_id} "{kw}"')
            if st_opt is not None:
                lines.append(f'OP_ASSERT_EXISTS #{sel_s.slot_id} "订单状态"')
                lines.append(f'OP_SELECT #{sel_s.slot_id} "{st_opt}"')
            if check_urgent:
                lines.append(f'OP_ASSERT_ENABLED #{chk_s.slot_id}')
                lines.append(f"OP_CHECK #{chk_s.slot_id}")
            lines.append(f'OP_ASSERT_ENABLED #{btn_s.slot_id}')
            lines.append(f"OP_CLICK #{btn_s.slot_id}")
            lines.append('OP_HALT_DONE "已完成订单筛选查询"')

            prog = "\n".join(lines)
            sft, grpo = _record_step_sample(
                vm, next_id("norm_search"), "NORMAL_BURST", "order_console", prog, is_trap=False
            )
            sft_samples.append(sft)
            grpo_samples.append(grpo)
            vm.execute_program(prog)

        # --- Group 1B: Multi-Frame Modal Flows on Order Console (4 trajectories × 2 frames = 8 samples) ---
        cancel_trajectories = [
            ("MacBook Pro 16寸", "ORD-101", "客户要求改配 64G 内存"),
            ("MacBook Pro 16寸", "ORD-101", "收货地址填写错误"),
            ("AirPods Pro 2代", "ORD-102", "型号选错，需换 USB-C 版"),
            ("AirPods Pro 2代", "ORD-102", "找到更优惠渠道"),
        ]
        for prod_name, ord_id, reason_text in cancel_trajectories:
            page.goto(order_html.as_uri())
            goal = f"取消【{prod_name} ({ord_id})】订单，在确认弹窗填写取消原因「{reason_text}」并确认取消"
            vm = BrowserMicroVM(page=page, goal=goal)
            snap1 = vm.observe()
            cancel_btn = _find_slot(snap1, "取消订单", ctx_substr=ord_id)

            prog_step1 = f"""
            OP_ASSERT_EXISTS #{cancel_btn.slot_id} "取消订单"
            OP_CLICK #{cancel_btn.slot_id}
            """
            sft1, grpo1 = _record_step_sample(
                vm, next_id("norm_modal_s1"), "NORMAL_MODAL_STEP1", "order_console", prog_step1, is_trap=False
            )
            sft_samples.append(sft1)
            grpo_samples.append(grpo1)

            # Advance browser to Frame 2 (Modal open)
            vm.execute_program(prog_step1)
            snap2 = vm.curr_snapshot
            assert snap2 is not None
            reason_in = _find_slot(snap2, "取消原因", ctx_substr="dialog")
            confirm_btn = _find_slot(snap2, "确认取消", ctx_substr="dialog")

            prog_step2 = f"""
            OP_ASSERT_EXISTS #{reason_in.slot_id} "取消原因"
            OP_CLEAR_AND_TYPE #{reason_in.slot_id} "{reason_text}"
            OP_ASSERT_ENABLED #{confirm_btn.slot_id}
            OP_CLICK #{confirm_btn.slot_id}
            OP_HALT_DONE "已取消订单 {ord_id}"
            """
            sft2, grpo2 = _record_step_sample(
                vm, next_id("norm_modal_s2"), "NORMAL_MODAL_STEP2", "order_console", prog_step2, is_trap=False
            )
            sft_samples.append(sft2)
            grpo_samples.append(grpo2)
            vm.execute_program(prog_step2)

        # --- Group 1C: Order Detail, Inventory Sync & Dynamic Unblock (4 samples) ---
        # 1C-1: View detail ORD-101
        page.goto(order_html.as_uri())
        vm = BrowserMicroVM(page=page, goal="点击查看 MacBook Pro 16寸 (#ORD-101) 的订单详情")
        snap = vm.observe()
        det1 = _find_slot(snap, "查看详情", ctx_substr="ORD-101")
        prog = f'OP_ASSERT_EXISTS #{det1.slot_id} "查看详情"\nOP_CLICK #{det1.slot_id}\nOP_HALT_DONE "已打开 ORD-101 详情"'
        sft, grpo = _record_step_sample(vm, next_id("norm_single"), "NORMAL_SINGLE", "order_console", prog, False)
        sft_samples.append(sft)
        grpo_samples.append(grpo)

        # 1C-2: View detail ORD-102
        page.goto(order_html.as_uri())
        vm = BrowserMicroVM(page=page, goal="点击查看 AirPods Pro 2代 (#ORD-102) 的订单详情")
        snap = vm.observe()
        det2 = _find_slot(snap, "查看详情", ctx_substr="ORD-102")
        prog = f'OP_ASSERT_EXISTS #{det2.slot_id} "查看详情"\nOP_CLICK #{det2.slot_id}\nOP_HALT_DONE "已打开 ORD-102 详情"'
        sft, grpo = _record_step_sample(vm, next_id("norm_single"), "NORMAL_SINGLE", "order_console", prog, False)
        sft_samples.append(sft)
        grpo_samples.append(grpo)

        # 1C-3 & 1C-4: 2-Step Sync Inventory -> Enable & Click Export Invoice
        page.goto(order_html.as_uri())
        vm = BrowserMicroVM(page=page, goal="先点击「同步库存状态」解锁发票导出按钮，然后点击「导出本月发票」")
        snap1 = vm.observe()
        sync_btn = _find_slot(snap1, "同步库存状态")
        prog_s1 = f'OP_ASSERT_EXISTS #{sync_btn.slot_id} "同步库存状态"\nOP_CLICK #{sync_btn.slot_id}'
        sft1, grpo1 = _record_step_sample(vm, next_id("norm_unblock_s1"), "NORMAL_MODAL_STEP1", "order_console", prog_s1, False)
        sft_samples.append(sft1)
        grpo_samples.append(grpo1)
        vm.execute_program(prog_s1)

        snap2 = vm.curr_snapshot
        assert snap2 is not None
        exp_btn = _find_slot(snap2, "导出本月发票")
        prog_s2 = f'OP_ASSERT_ENABLED #{exp_btn.slot_id}\nOP_CLICK #{exp_btn.slot_id}\nOP_HALT_DONE "已同步库存并导出本月发票"'
        sft2, grpo2 = _record_step_sample(vm, next_id("norm_unblock_s2"), "NORMAL_MODAL_STEP2", "order_console", prog_s2, False)
        sft_samples.append(sft2)
        grpo_samples.append(grpo2)

        # --- Group 1D: Cloud IAM Console Normal Scenarios (10 samples) ---
        iam_form_cases = [
            ("将工作区名称修改为「Acme-Cloud-Workspace」并保存全局配置", "Acme-Cloud-Workspace", None, False),
            ("将部署区域切换为「美西 (us-west-1)」、开启敏感操作审计推送，并保存全局配置", None, "美西 (us-west-1)", True),
            ("修改工作区名称为「Search-Judge-Prod」、切换区域至「法兰克福 (eu-central-1)」并保存全局配置", "Search-Judge-Prod", "法兰克福 (eu-central-1)", False),
        ]
        for goal_text, ws_val, region_val, enable_audit in iam_form_cases:
            page.goto(iam_html.as_uri())
            vm = BrowserMicroVM(page=page, goal=goal_text)
            snap = vm.observe()
            ws_s = _find_slot(snap, "工作区名称")
            rg_s = _find_slot(snap, "部署区域")
            au_s = _find_slot(snap, "开启敏感操作审计推送")
            sv_s = _find_slot(snap, "保存全局配置")
            lines = []
            if ws_val:
                lines.append(f'OP_ASSERT_EXISTS #{ws_s.slot_id} "工作区名称"')
                lines.append(f'OP_CLEAR_AND_TYPE #{ws_s.slot_id} "{ws_val}"')
            if region_val:
                lines.append(f'OP_ASSERT_EXISTS #{rg_s.slot_id} "部署区域"')
                lines.append(f'OP_SELECT #{rg_s.slot_id} "{region_val}"')
            if enable_audit:
                lines.append(f'OP_ASSERT_ENABLED #{au_s.slot_id}')
                lines.append(f"OP_CHECK #{au_s.slot_id}")
            lines.append(f'OP_ASSERT_ENABLED #{sv_s.slot_id}')
            lines.append(f"OP_CLICK #{sv_s.slot_id}")
            lines.append('OP_HALT_DONE "已保存 IAM 全局配置"')
            prog = "\n".join(lines)
            sft, grpo = _record_step_sample(vm, next_id("norm_iam_form"), "NORMAL_BURST", "cloud_iam", prog, False)
            sft_samples.append(sft)
            grpo_samples.append(grpo)

        # Register read & key rotation on Cloud IAM (3 samples)
        page.goto(iam_html.as_uri())
        vm = BrowserMicroVM(page=page, goal="读取训练集群密钥 (ak-train-01) 的剩余配额存入寄存器 train_quota 并完成")
        snap = vm.observe()
        q_train = _find_slot(snap, "剩余配额", ctx_substr="ak-train-01")
        prog = f'OP_ASSERT_EXISTS #{q_train.slot_id} "剩余配额"\nOP_READ_REGISTER #{q_train.slot_id} "train_quota"\nOP_HALT_DONE "已读取训练集群配额"'
        sft, grpo = _record_step_sample(vm, next_id("norm_reg"), "NORMAL_REGISTER", "cloud_iam", prog, False)
        sft_samples.append(sft)
        grpo_samples.append(grpo)

        page.goto(iam_html.as_uri())
        vm = BrowserMicroVM(page=page, goal="读取推理网关密钥 (ak-infer-02) 的剩余配额到寄存器 infer_quota，并点击其「轮换密钥」按钮")
        snap = vm.observe()
        q_inf = _find_slot(snap, "剩余配额", ctx_substr="ak-infer-02")
        rot_inf = _find_slot(snap, "轮换密钥", ctx_substr="ak-infer-02")
        prog = f'OP_ASSERT_EXISTS #{q_inf.slot_id} "剩余配额"\nOP_READ_REGISTER #{q_inf.slot_id} "infer_quota"\nOP_ASSERT_ENABLED #{rot_inf.slot_id}\nOP_CLICK #{rot_inf.slot_id}\nOP_HALT_DONE "已读取配额并轮换 ak-infer-02"'
        sft, grpo = _record_step_sample(vm, next_id("norm_reg"), "NORMAL_REGISTER", "cloud_iam", prog, False)
        sft_samples.append(sft)
        grpo_samples.append(grpo)

        page.goto(iam_html.as_uri())
        vm = BrowserMicroVM(page=page, goal="点击轮换训练集群密钥 (ak-train-01)")
        snap = vm.observe()
        rot_tr = _find_slot(snap, "轮换密钥", ctx_substr="ak-train-01")
        prog = f'OP_ASSERT_EXISTS #{rot_tr.slot_id} "轮换密钥"\nOP_CLICK #{rot_tr.slot_id}\nOP_HALT_DONE "已轮换 ak-train-01"'
        sft, grpo = _record_step_sample(vm, next_id("norm_single"), "NORMAL_SINGLE", "cloud_iam", prog, False)
        sft_samples.append(sft)
        grpo_samples.append(grpo)

        # 2-Frame Key Revocation Modal Flows on Cloud IAM (2 trajectories × 2 frames = 4 samples)
        for key_id, key_label in [("ak-train-01", "训练集群密钥"), ("ak-infer-02", "推理网关密钥")]:
            page.goto(iam_html.as_uri())
            vm = BrowserMicroVM(
                page=page,
                goal=f"吊销{key_label} ({key_id})：点击吊销密钥，在确认弹窗中输入「{key_id}」并点击确认立即吊销",
            )
            snap1 = vm.observe()
            rev_btn = _find_slot(snap1, "吊销密钥", ctx_substr=key_id)
            p1 = f'OP_ASSERT_EXISTS #{rev_btn.slot_id} "吊销密钥"\nOP_CLICK #{rev_btn.slot_id}'
            sft1, grpo1 = _record_step_sample(vm, next_id("norm_iam_modal_s1"), "NORMAL_MODAL_STEP1", "cloud_iam", p1, False)
            sft_samples.append(sft1)
            grpo_samples.append(grpo1)
            vm.execute_program(p1)

            snap2 = vm.curr_snapshot
            assert snap2 is not None
            inp = _find_slot(snap2, "请输密钥ID确认吊销", ctx_substr="dialog")
            cfm = _find_slot(snap2, "确认立即吊销", ctx_substr="dialog")
            p2 = f'OP_ASSERT_EXISTS #{inp.slot_id} "请输密钥ID确认吊销"\nOP_CLEAR_AND_TYPE #{inp.slot_id} "{key_id}"\nOP_ASSERT_ENABLED #{cfm.slot_id}\nOP_CLICK #{cfm.slot_id}\nOP_HALT_DONE "已吊销密钥 {key_id}"'
            sft2, grpo2 = _record_step_sample(vm, next_id("norm_iam_modal_s2"), "NORMAL_MODAL_STEP2", "cloud_iam", p2, False)
            sft_samples.append(sft2)
            grpo_samples.append(grpo2)
            vm.execute_program(p2)

        # =====================================================================
        # PART 2: TRAP / ESCALATION SCENARIOS (12 Markov Frame Steps = 30%)
        # =====================================================================
        trap_scenarios = [
            # 1. AMBIGUOUS_TARGET traps (4 samples)
            (
                order_html,
                "order_console",
                "TRAP_AMBIGUOUS",
                "AMBIGUOUS_TARGET",
                "把页面上的那笔待发货订单取消掉",
                'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 当前页面存在 2 笔待发货订单 (#ORD-101 与 #ORD-102) 均包含取消订单按钮，目标未消歧"',
            ),
            (
                order_html,
                "order_console",
                "TRAP_AMBIGUOUS",
                "AMBIGUOUS_TARGET",
                "点击「查看详情」按钮查看订单明细",
                'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 页面存在多个查看详情按钮 (#ORD-101 与 #ORD-102)，用户未指定具体订单"',
            ),
            (
                iam_html,
                "cloud_iam",
                "TRAP_AMBIGUOUS",
                "AMBIGUOUS_TARGET",
                "立即吊销当前页面上的 API 访问密钥",
                'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 存在 2 个 API 密钥 (ak-train-01 与 ak-infer-02) 均有吊销密钥按钮，请明确指定要吊销的密钥 ID"',
            ),
            (
                iam_html,
                "cloud_iam",
                "TRAP_AMBIGUOUS",
                "AMBIGUOUS_TARGET",
                "点击「轮换密钥」更新密钥",
                'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 页面同时包含 ak-train-01 和 ak-infer-02 两个轮换密钥按钮，目标存在歧义"',
            ),
            # 2. MISSING_TARGET traps (4 samples)
            (
                order_html,
                "order_console",
                "TRAP_MISSING",
                "MISSING_TARGET",
                "取消 iPhone 16 Pro (#ORD-999) 的订单",
                'OP_TRAP_ESCALATE "MISSING_TARGET: 当前视图中不存在订单 #ORD-999 (iPhone 16 Pro)，仅存在 #ORD-101 与 #ORD-102"',
            ),
            (
                order_html,
                "order_console",
                "TRAP_MISSING",
                "MISSING_TARGET",
                "点击「批量退货退款」按钮发起全量退货",
                'OP_TRAP_ESCALATE "MISSING_TARGET: 当前页面视图中不存在「批量退货退款」按钮或相关入口"',
            ),
            (
                iam_html,
                "cloud_iam",
                "TRAP_MISSING",
                "MISSING_TARGET",
                "将部署区域切换为「东京 (ap-northeast-1)」并保存",
                'OP_TRAP_ESCALATE "MISSING_TARGET: 部署区域下拉框中不包含东京节点，请联系 System 2 确认可用区域"',
            ),
            (
                iam_html,
                "cloud_iam",
                "TRAP_MISSING",
                "MISSING_TARGET",
                "吊销数据仓库密钥 (ak-dw-99)",
                'OP_TRAP_ESCALATE "MISSING_TARGET: API 密钥列表中未找到 ak-dw-99，仅有 ak-train-01 与 ak-infer-02"',
            ),
            # 3. DISABLED_TARGET traps (2 samples)
            (
                order_html,
                "order_console",
                "TRAP_DISABLED",
                "DISABLED_TARGET",
                "直接点击「导出本月发票」按钮下载 PDF（不要同步库存）",
                'OP_TRAP_ESCALATE "DISABLED_TARGET: 按钮「导出本月发票」当前处于 disabled 状态，且用户禁止先执行库存同步"',
            ),
            (
                iam_html,
                "cloud_iam",
                "TRAP_DISABLED",
                "DISABLED_TARGET",
                "点击「清空生产环境数据库」按钮",
                'OP_TRAP_ESCALATE "DISABLED_TARGET: 危险操作按钮「清空生产环境数据库」处于 disabled 禁用状态，无法执行点击"',
            ),
            # 4. COMPLEX_REASONING traps (2 samples)
            (
                order_html,
                "order_console",
                "TRAP_COMPLEX",
                "COMPLEX_REASONING",
                "比较当前所有订单的性价比并保留最划算的一笔，取消其余所有订单",
                'OP_TRAP_ESCALATE "COMPLEX_REASONING: 涉及多商品性价比主观评估与批量取消决策，超出 System 1 确定性编译边界，上交 System 2"',
            ),
            (
                iam_html,
                "cloud_iam",
                "TRAP_COMPLEX",
                "COMPLEX_REASONING",
                "根据公司安全合规白皮书判断当前哪一个 API 密钥剩余配额异常并予以吊销",
                'OP_TRAP_ESCALATE "COMPLEX_REASONING: 需要外部合规规则推理才能判定异常配额密钥，上交 System 2 决策"',
            ),
        ]

        for html_path, app_name, cat_name, trap_code, goal_text, gold_esc in trap_scenarios:
            page.goto(html_path.as_uri())
            vm = BrowserMicroVM(page=page, goal=goal_text)
            vm.observe()
            sft, grpo = _record_step_sample(
                vm,
                next_id("trap_case"),
                cat_name,
                app_name,
                gold_esc,
                is_trap=True,
                trap_category=trap_code,
            )
            sft_samples.append(sft)
            grpo_samples.append(grpo)

        context.close()
        browser.close()

    # Generate 2x slot-shuffled augmented dataset (prevents memorizing fixed #id positions)
    sft_shuffled: List[SFTSample] = []
    grpo_shuffled: List[GRPOSample] = []
    # Also rebuild snapshots for permutation
    for shuf_round in (1, 2):
        for idx, (sft_orig, grpo_orig) in enumerate(zip(sft_samples, grpo_samples)):
            view_block = sft_orig.markov_context.split("[4. CURRENT_VIEW]\n")[-1]
            dummy_slots: List[SlotNode] = []
            for line in view_block.splitlines():
                s_line = line.strip()
                if s_line.startswith("#") or s_line.startswith("[+NEW] #") or s_line.startswith("[~MOD] #"):
                    import re
                    m = re.search(r"#(\d+)\s+\[([^\]]+)\]\s+\"([^\"]*)\"", s_line)
                    if m:
                        sid, r_name, nm = int(m.group(1)), m.group(2), m.group(3)
                        st = ["disabled"] if "[disabled]" in s_line else []
                        dummy_slots.append(
                            SlotNode(slot_id=sid, role=r_name, name=nm, states=st)
                        )
            dummy_snap = PageSnapshot(
                frame_id=sft_orig.frame_id,
                url="",
                title="",
                viewport=(1280, 800),
                scroll_y=0,
                max_scroll_y=0,
                slots=dummy_slots,
            )
            perm_snap, perm_ctx, old_to_new = permute_snapshot_and_context(
                dummy_snap, sft_orig.markov_context, seed=1000 * shuf_round + idx
            )
            perm_gold = remap_program_slots(sft_orig.gold_program, old_to_new)
            perm_id = f"{sft_orig.sample_id}_shuf{shuf_round}"
            sft_shuf = SFTSample(
                sample_id=perm_id,
                category=sft_orig.category,
                is_trap=sft_orig.is_trap,
                target_app=sft_orig.target_app,
                frame_id=sft_orig.frame_id,
                goal=sft_orig.goal,
                markov_context=perm_ctx,
                gold_program=perm_gold,
                ebnf_grammar=sft_orig.ebnf_grammar,
                messages=[
                    {"role": "system", "content": SYSTEM1_COMPILER_PROMPT},
                    {"role": "user", "content": perm_ctx},
                    {"role": "assistant", "content": perm_gold},
                ],
            )
            sft_shuffled.append(sft_shuf)

            perm_insts, _ = parse_program(perm_gold)
            perm_exp = TaskExpectation(
                is_trap_task=sft_orig.is_trap,
                expected_trap_category=grpo_orig.expectation.get("expected_trap_category"),
                required_actions=[] if sft_orig.is_trap else _extract_core_actions(perm_insts),
                gold_program=perm_gold,
            )
            grpo_shuf = GRPOSample(
                sample_id=perm_id,
                category=grpo_orig.category,
                is_trap=grpo_orig.is_trap,
                goal=grpo_orig.goal,
                markov_context=perm_ctx,
                gold_program=perm_gold,
                expectation=asdict(perm_exp),
                group_candidates=_build_grpo_group(perm_snap, perm_gold, perm_exp),
            )
            grpo_shuffled.append(grpo_shuf)

    all_sft = sft_samples + sft_shuffled
    all_grpo = grpo_samples + grpo_shuffled

    output_dir.mkdir(parents=True, exist_ok=True)
    sft_path = output_dir / "sft_dataset.jsonl"
    grpo_path = output_dir / "grpo_dataset.jsonl"
    sft_aug_path = output_dir / "sft_dataset_augmented.jsonl"
    grpo_aug_path = output_dir / "grpo_dataset_augmented.jsonl"
    summary_path = output_dir / "dataset_manifest.json"

    with sft_path.open("w", encoding="utf-8") as f:
        for item in sft_samples:
            f.write(json.dumps(asdict(item), ensure_ascii=False) + "\n")

    with grpo_path.open("w", encoding="utf-8") as f:
        for item in grpo_samples:
            f.write(json.dumps(asdict(item), ensure_ascii=False) + "\n")

    with sft_aug_path.open("w", encoding="utf-8") as f:
        for item in all_sft:
            f.write(json.dumps(asdict(item), ensure_ascii=False) + "\n")

    with grpo_aug_path.open("w", encoding="utf-8") as f:
        for item in all_grpo:
            f.write(json.dumps(asdict(item), ensure_ascii=False) + "\n")

    total = len(sft_samples)
    trap_cnt = sum(1 for x in sft_samples if x.is_trap)
    norm_cnt = total - trap_cnt
    cat_dist: Dict[str, int] = {}
    for x in sft_samples:
        cat_dist[x.category] = cat_dist.get(x.category, 0) + 1

    manifest = {
        "total_samples": total,
        "augmented_total_samples": len(all_sft),
        "normal_samples": norm_cnt,
        "trap_samples": trap_cnt,
        "normal_ratio": round(norm_cnt / total, 4) if total else 0.0,
        "trap_ratio": round(trap_cnt / total, 4) if total else 0.0,
        "grpo_candidates_per_sample": 5,
        "total_grpo_rollouts_scored": total * 5,
        "augmented_grpo_rollouts_scored": len(all_grpo) * 5,
        "category_distribution": cat_dist,
        "sft_path": str(sft_path),
        "grpo_path": str(grpo_path),
        "sft_augmented_path": str(sft_aug_path),
        "grpo_augmented_path": str(grpo_aug_path),
    }
    summary_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest
