"""Contracts introduced by the goal-agnostic refactor.

Three seams are pinned here:
1. Perception exposes *capabilities* derived from DOM/HTML semantics (form ownership,
   implicit submission) instead of matching site copy.
2. The ISA carries an explicit `commit=` operand, and an uncommitted value on a submit-on-Enter
   control is a deterministic trap with a repair instruction — not a silent Enter press.
3. `goal_spec` turns natural language into registers and a halt predicate once, at the boundary,
   so the VM never reads the goal on an execution path.
"""

from __future__ import annotations

from pathlib import Path
from typing import Generator

import pytest
from playwright.sync_api import Page, sync_playwright

from browser_vm import BrowserMicroVM, TrapType, VMStatus
from browser_vm.goal_spec import GoalSpec, HaltSpec, build_params, extract_entities
from browser_vm.isa import format_instruction, parse_program
from browser_vm.types import DomDiffResult, SlotNode


TARGET_HTML = Path(__file__).resolve().parent.parent / "targets" / "mock_enterprise_app.html"
CHROME_EXEC_PATH = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


@pytest.fixture(scope="module")
def browser_page() -> Generator[Page, None, None]:
    with sync_playwright() as p:
        launch_kwargs = {"headless": True}
        if Path(CHROME_EXEC_PATH).exists():
            launch_kwargs["executable_path"] = CHROME_EXEC_PATH
        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()
        yield page
        context.close()
        browser.close()


def _fresh_vm(page: Page, goal: str = "") -> BrowserMicroVM:
    page.goto(TARGET_HTML.as_uri())
    vm = BrowserMicroVM(page=page, goal=goal)
    vm.observe()
    return vm


# ---------------------------------------------------------------------------
# Seam 1: capability flags
# ---------------------------------------------------------------------------


def test_capability_flags_come_from_dom_semantics(browser_page: Page) -> None:
    vm = _fresh_vm(browser_page)
    snap = vm.curr_snapshot
    assert snap is not None

    keyword = next(s for s in snap.slots if "订单关键词" in s.name)
    assert keyword.editable
    assert keyword.input_type == "search"
    # <form> owns a submit button, so Enter implicitly submits this control.
    assert keyword.form_owner.startswith("form")
    assert keyword.submits_on_enter

    # Plain text input inside a modal, no surrounding form: Enter would NOT submit.
    cancel = next(
        s for s in snap.slots if s.name == "取消订单" and "MacBook Pro" in s.context_path
    )
    vm.execute_program(f"OP_CLICK #{cancel.slot_id}")
    snap2 = vm.curr_snapshot
    assert snap2 is not None
    reason = next(s for s in snap2.slots if "取消原因" in s.name)
    assert reason.editable
    assert reason.in_dialog
    assert not reason.submits_on_enter


# ---------------------------------------------------------------------------
# Seam 2: commit operand + uncommitted-input trap
# ---------------------------------------------------------------------------


def test_commit_operand_parses_and_round_trips() -> None:
    insts, trap = parse_program('OP_CLEAR_AND_TYPE #3 "影视飓风" commit=enter')
    assert trap is None
    assert insts[0].commit == "enter"
    assert format_instruction(insts[0]) == 'OP_CLEAR_AND_TYPE #3 "影视飓风" commit=enter'

    _, bad = parse_program('OP_TYPE #3 "x" commit=maybe')
    assert bad is not None
    assert bad.trap_type == TrapType.ILLEGAL_INSTRUCTION


def test_typed_but_uncommitted_input_traps_instead_of_pressing_enter(browser_page: Page) -> None:
    vm = _fresh_vm(browser_page)
    snap = vm.curr_snapshot
    assert snap is not None
    kw = next(s for s in snap.slots if "订单关键词" in s.name).slot_id

    res = vm.execute_program(f'OP_CLEAR_AND_TYPE #{kw} "MacBook"\nOP_HALT_DONE "done"')
    assert res.status == VMStatus.TRAPPED
    assert res.trap is not None
    assert res.trap.trap_type == TrapType.UNCOMMITTED_INPUT
    assert res.trap.repair == 'OP_PRESS_KEY "Enter"'
    # The value stayed typed; nothing was submitted behind the model's back.
    assert vm.curr_snapshot is not None
    assert not any("已完成筛选" in t for t in vm.curr_snapshot.alerts_or_toasts)


def test_explicit_commit_enter_submits(browser_page: Page) -> None:
    vm = _fresh_vm(browser_page)
    snap = vm.curr_snapshot
    assert snap is not None
    kw = next(s for s in snap.slots if "订单关键词" in s.name).slot_id

    res = vm.execute_program(f'OP_CLEAR_AND_TYPE #{kw} "MacBook" commit=enter\nOP_HALT_DONE "done"')
    assert res.status == VMStatus.HALTED_DONE
    assert res.trap is None
    assert res.dom_diff is not None
    assert any("已完成筛选: MacBook" in t for t in res.dom_diff.new_toasts)


def test_submit_click_in_same_form_discharges_pending_commit(browser_page: Page) -> None:
    vm = _fresh_vm(browser_page)
    snap = vm.curr_snapshot
    assert snap is not None
    kw = next(s for s in snap.slots if "订单关键词" in s.name).slot_id
    submit = next(s for s in snap.slots if "查询订单" in s.name).slot_id

    res = vm.execute_program(
        f'OP_CLEAR_AND_TYPE #{kw} "MacBook"\nOP_CLICK #{submit}\nOP_HALT_DONE "done"'
    )
    assert res.status == VMStatus.HALTED_DONE
    assert res.trap is None


# ---------------------------------------------------------------------------
# Seam 2b: registers in operands
# ---------------------------------------------------------------------------


def test_register_operand_expansion(browser_page: Page) -> None:
    vm = _fresh_vm(browser_page)
    snap = vm.curr_snapshot
    assert snap is not None
    kw = next(s for s in snap.slots if "订单关键词" in s.name).slot_id
    vm.registers.update(build_params("搜索影视飓风"))

    res = vm.execute_program(f'OP_CLEAR_AND_TYPE #{kw} "$QUERY"')
    assert res.trap is None
    assert vm.curr_snapshot is not None
    assert vm.curr_snapshot.get_slot(kw).value == "影视飓风"


def test_unbound_register_traps(browser_page: Page) -> None:
    vm = _fresh_vm(browser_page)
    snap = vm.curr_snapshot
    assert snap is not None
    kw = next(s for s in snap.slots if "订单关键词" in s.name).slot_id

    res = vm.execute_program(f'OP_CLEAR_AND_TYPE #{kw} "$MISSING"')
    assert res.status == VMStatus.TRAPPED
    assert res.trap is not None
    assert res.trap.trap_type == TrapType.UNDEFINED_REGISTER


# ---------------------------------------------------------------------------
# Seam 3: goal_spec
# ---------------------------------------------------------------------------


def test_entities_prefer_explicit_quotes() -> None:
    assert extract_entities("搜索影视飓风") == []
    assert build_params("搜索影视飓风") == {"QUERY": "影视飓风"}
    assert build_params("在 Search Issues 输入「xerj pack」并点击 Filter Issues") == {"QUERY": "xerj pack"}
    assert build_params("搜索「影视飓风」并点击第一个结果")["QUERY"] == "影视飓风"


def test_verb_object_stops_at_connectives() -> None:
    assert build_params("搜索影视飓风并点击第一个视频") == {"QUERY": "影视飓风"}
    assert build_params("search for BM25 then click Filter")["QUERY"] == "BM25"


def test_multiple_entities_bind_positional_registers() -> None:
    params = build_params("取消【MacBook Pro 16寸 (ORD-101)】订单，在确认弹窗填写取消原因「客户要求改配 64G 内存」")
    assert params["QUERY"].startswith("MacBook Pro")
    assert params["QUERY2"] == "客户要求改配 64G 内存"


def _diff(**kwargs: object) -> DomDiffResult:
    base = dict(url_changed=False, old_url="a", new_url="a")
    base.update(kwargs)
    return DomDiffResult(**base)  # type: ignore[arg-type]


def test_halt_requires_perception_fixpoint_for_flow_goals() -> None:
    spec = GoalSpec.compile("走完整个新手引导教程，直到最后一步")
    assert spec.multi_step
    assert spec.halt.max_extra_frames > 0

    changing = _diff(added_slots=[SlotNode(slot_id=1, role="button", name="继续")])
    verdict = spec.halt.evaluate(frame_step=1, diff=changing, snapshot=None)
    assert not verdict.accepted and "still changing" in verdict.reason

    stable = _diff()
    assert spec.halt.evaluate(frame_step=1, diff=stable, snapshot=None).accepted


def test_single_action_goal_accepts_first_halt() -> None:
    spec = GoalSpec.compile("点击保存全局配置")
    assert not spec.multi_step
    assert spec.halt.max_extra_frames == 0
    changing = _diff(modal_closed="确认")
    assert spec.halt.evaluate(frame_step=1, diff=changing, snapshot=None).accepted


def test_halt_budget_is_bounded() -> None:
    spec = HaltSpec(max_extra_frames=2)
    changing = _diff(new_toasts=["t"])
    assert not spec.evaluate(frame_step=2, diff=changing, snapshot=None).accepted
    verdict = spec.evaluate(frame_step=3, diff=changing, snapshot=None)
    assert verdict.accepted and "budget exhausted" in verdict.reason


# ---------------------------------------------------------------------------
# 4. Generation-side contract: a string operand is quoted-or-register, and a frame
#    stops the decoder at its terminal instruction.
# ---------------------------------------------------------------------------


def test_string_operand_must_be_quoted_or_register() -> None:
    """`[2. VM_LEDGER]` renders entries as `OP_X ... => OK`; none of that may parse as a program."""
    from browser_vm.inference_eval import _TERMINAL_LINE_RE

    insts, trap = parse_program('OP_HALT_DONE (summary="Opened Apple product page")')
    assert not insts and trap is not None
    assert "quoted string" in trap.reason

    insts, trap = parse_program('OP_CLEAR_AND_TYPE #0 "xerj" commit=enter')
    assert trap is None and insts[0].arg_str == "xerj"

    # The register form is the one legitimate unquoted operand.
    insts, trap = parse_program("OP_CLEAR_AND_TYPE #0 $QUERY commit=enter")
    assert trap is None and insts[0].arg_str == "$QUERY"

    # A trailing result annotation is the same contamination, one operand later.
    insts, trap = parse_program('OP_CLICK #3 => OK')
    assert not insts and trap is not None

    assert _TERMINAL_LINE_RE.search('OP_CLICK #3\nOP_HALT_DONE "done"') is not None
    assert _TERMINAL_LINE_RE.search('OP_TRAP_ESCALATE "MISSING_TARGET: x"') is not None
    # Unterminated or still-open strings must NOT stop generation: the frame is incomplete.
    assert _TERMINAL_LINE_RE.search('OP_HALT_DONE "done') is None
    assert _TERMINAL_LINE_RE.search("OP_HALT_DONE ") is None
