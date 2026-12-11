"""End-to-End Headless Browser Tests for Browser Micro-VM (System-1 Engine + AXTree + DOM_DIFF + Traps)."""

from __future__ import annotations

from pathlib import Path
from typing import Generator
import pytest
from playwright.sync_api import Page, sync_playwright

from browser_vm import (
    BrowserMicroVM,
    TrapType,
    VMStatus,
    parse_program,
    validate_program_syntax,
)
from browser_vm.isa import build_ebnf_grammar_for_snapshot


TARGET_HTML = Path(__file__).resolve().parent.parent / "targets" / "mock_enterprise_app.html"
CHROME_EXEC_PATH = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


@pytest.fixture(scope="module")
def browser_page() -> Generator[Page, None, None]:
    with sync_playwright() as p:
        launch_kwargs = {"headless": True}
        if Path(CHROME_EXEC_PATH).exists():
            launch_kwargs["executable_path"] = CHROME_EXEC_PATH
        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        yield page
        context.close()
        browser.close()


def _load_fresh_target(page: Page) -> BrowserMicroVM:
    page.goto(TARGET_HTML.as_uri())
    vm = BrowserMicroVM(page=page, goal="初始化测试")
    vm.observe()
    return vm


def test_1_axtree_extraction_and_framework_normalization(browser_page: Page) -> None:
    """Verify AXTreeExtractor normalizes native inputs, custom React-like div[role=button], disabled states, and item context."""
    vm = _load_fresh_target(browser_page)
    snap = vm.curr_snapshot
    assert snap is not None
    assert len(snap.slots) >= 10

    # Verify custom div[role=button] ("同步库存状态") is normalized identically to a native button
    sync_slots = [s for s in snap.slots if "同步库存状态" in s.name]
    assert len(sync_slots) == 1
    assert sync_slots[0].role == "button"

    # Verify disabled button ("导出本月发票") has "disabled" state
    export_slots = [s for s in snap.slots if "导出本月发票" in s.name]
    assert len(export_slots) == 1
    assert export_slots[0].is_disabled()

    # Verify card context disambiguates the two "取消订单" buttons
    cancel_slots = [s for s in snap.slots if s.name == "取消订单"]
    assert len(cancel_slots) == 2
    contexts = {s.context_path for s in cancel_slots}
    assert any("MacBook Pro" in c for c in contexts)
    assert any("AirPods Pro" in c for c in contexts)


def test_2_multi_op_execution_and_markov_context(browser_page: Page) -> None:
    """Verify multi-instruction burst execution, register read, DOM_DIFF_HINT, and semantic VM_LEDGER."""
    vm = _load_fresh_target(browser_page)
    vm.set_goal("搜索 MacBook 待发货加急订单并读取结果计数到寄存器")
    snap = vm.curr_snapshot
    assert snap is not None

    kw_slot = next(s for s in snap.slots if "订单关键词" in s.name).slot_id
    sel_slot = next(s for s in snap.slots if "订单状态" in s.name).slot_id
    chk_slot = next(s for s in snap.slots if "仅看加急单" in s.name).slot_id
    btn_slot = next(s for s in snap.slots if "查询订单" in s.name).slot_id
    cnt_slot = next(s for s in snap.slots if "当前展示" in s.name).slot_id

    program = f"""
    OP_ASSERT_EXISTS #{kw_slot} "订单关键词"
    OP_CLEAR_AND_TYPE #{kw_slot} "MacBook"
    OP_ASSERT_VALUE #{kw_slot} "MacBook"
    OP_SELECT #{sel_slot} "待发货"
    OP_CHECK #{chk_slot}
    OP_CLICK #{btn_slot}
    """
    res = vm.execute_program(program)
    assert res.status == VMStatus.READY
    assert res.trap is None
    assert res.executed_count == 6

    # Check DOM_DIFF_HINT captured the toast alert and modified inputs
    assert res.dom_diff is not None
    assert any("已完成筛选: MacBook" in t for t in res.dom_diff.new_toasts)
    assert "[3. DOM_DIFF_HINT]" in res.compiled_context
    assert "TOAST/ALERT" in res.compiled_context

    # Step 2: Read updated status into VM register and halt
    snap2 = vm.curr_snapshot
    assert snap2 is not None
    cnt_slot_f2 = next(s for s in snap2.slots if "筛选结果" in s.name).slot_id
    prog2 = f"""
    OP_READ_REGISTER #{cnt_slot_f2} "filter_summary"
    OP_HALT_DONE "已完成加急待发货 MacBook 订单筛选"
    """
    res2 = vm.execute_program(prog2)
    assert res2.status == VMStatus.HALTED_DONE
    assert "MacBook" in res2.registers.get("filter_summary", "")
    assert "filter_summary=" in res2.compiled_context


def test_3_modal_lifecycle_and_slot_drift_resilience(browser_page: Page) -> None:
    """Verify multi-frame interaction where clicking opens a modal, shifting #slot_ids, and VM_LEDGER preserves semantic identity."""
    vm = _load_fresh_target(browser_page)
    vm.set_goal("取消 AirPods Pro 2代 (#ORD-102) 订单并填写原因“买错了”")
    snap1 = vm.curr_snapshot
    assert snap1 is not None

    # Find the "取消订单" button specifically inside AirPods Pro card
    airpods_cancel = next(
        s for s in snap1.slots if s.name == "取消订单" and "AirPods Pro" in s.context_path
    )

    res1 = vm.execute_program(f"""
    OP_ASSERT_EXISTS #{airpods_cancel.slot_id} "取消订单"
    OP_CLICK #{airpods_cancel.slot_id}
    """)
    assert res1.status == VMStatus.READY
    assert res1.dom_diff is not None
    assert res1.dom_diff.modal_opened is not None
    assert "ORD-102" in res1.dom_diff.modal_opened
    assert len(res1.dom_diff.added_slots) >= 3  # modal input + modal buttons added

    # In Frame 2, locate the newly added modal input and confirm button
    snap2 = vm.curr_snapshot
    assert snap2 is not None
    reason_slot = next(s for s in snap2.slots if "取消原因" in s.name)
    confirm_slot = next(s for s in snap2.slots if s.name == "确认取消" and "dialog" in s.context_path)

    res2 = vm.execute_program(f"""
    OP_ASSERT_EXISTS #{reason_slot.slot_id} "取消原因"
    OP_CLEAR_AND_TYPE #{reason_slot.slot_id} "买错了"
    OP_CLICK #{confirm_slot.slot_id}
    OP_HALT_DONE "已确认取消 ORD-102"
    """)
    assert res2.status == VMStatus.HALTED_DONE
    assert res2.dom_diff is not None
    assert res2.dom_diff.modal_closed is not None
    assert any("订单 ORD-102 已成功取消" in t for t in res2.dom_diff.new_toasts)


def test_4_traps_and_guardrails(browser_page: Page) -> None:
    """Verify all deterministic Trap mechanisms: disabled element, out-of-bounds #id, failed assertion, and explicit OP_TRAP_ESCALATE."""
    vm = _load_fresh_target(browser_page)
    snap = vm.curr_snapshot
    assert snap is not None

    # 4a. Clicking a disabled button triggers TRAP_ELEMENT_NOT_INTERACTABLE
    disabled_slot = next(s for s in snap.slots if "导出本月发票" in s.name)
    res_disabled = vm.execute_program(f"OP_CLICK #{disabled_slot.slot_id}")
    assert res_disabled.status == VMStatus.TRAPPED
    assert res_disabled.trap is not None
    assert res_disabled.trap.trap_type == TrapType.ELEMENT_NOT_INTERACTABLE

    # 4b. Out-of-bounds slot triggers TRAP_INVALID_SLOT_REF
    res_oob = vm.execute_program("OP_CLICK #999")
    assert res_oob.status == VMStatus.TRAPPED
    assert res_oob.trap is not None
    assert res_oob.trap.trap_type == TrapType.INVALID_SLOT_REF

    # 4c. Pre-condition assertion mismatch prevents subsequent dangerous click
    res_assert = vm.execute_program(f"""
    OP_ASSERT_EXISTS #{disabled_slot.slot_id} "不存在的按钮名"
    OP_CLICK #0
    """)
    assert res_assert.status == VMStatus.TRAPPED
    assert res_assert.executed_count == 0
    assert res_assert.trap is not None
    assert res_assert.trap.trap_type == TrapType.ASSERTION_FAILED

    # 4d. Model-initiated explicit escalation on ambiguous/missing target
    res_esc = vm.execute_program(
        'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 页面存在2笔待发货订单(#ORD-101, #ORD-102)均有取消按钮，用户未指定取消哪一笔"'
    )
    assert res_esc.status == VMStatus.TRAPPED
    assert res_esc.trap is not None
    assert res_esc.trap.trap_type == TrapType.MODEL_ESCALATE
    assert "AMBIGUOUS_TARGET" in res_esc.trap.reason

    # 4e. Dynamic CFG/EBNF grammar & syntax validator check
    valid_ids = {s.slot_id for s in snap.slots}
    ok, err = validate_program_syntax("OP_CLICK #0", valid_slot_ids=valid_ids)
    assert ok and err is None
    ok_bad, err_bad = validate_program_syntax("OP_CLICK #999", valid_slot_ids=valid_ids)
    assert not ok_bad and "TRAP_INVALID_SLOT_REF" in (err_bad or "")
    ebnf = build_ebnf_grammar_for_snapshot(len(snap.slots) - 1)
    assert "OP_TRAP_ESCALATE" in ebnf
