"""Interactive CLI Demo for Browser Micro-VM: Prints the 4-Segment Markov Context & Step Transitions."""

from __future__ import annotations

from pathlib import Path
from playwright.sync_api import sync_playwright

from browser_vm import BrowserMicroVM

TARGET_HTML = Path(__file__).resolve().parent.parent / "targets" / "mock_enterprise_app.html"
CHROME_EXEC_PATH = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def run_demo() -> None:
    with sync_playwright() as p:
        launch_kwargs = {"headless": True}
        if Path(CHROME_EXEC_PATH).exists():
            launch_kwargs["executable_path"] = CHROME_EXEC_PATH
        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.goto(TARGET_HTML.as_uri())

        vm = BrowserMicroVM(
            page=page,
            goal="取消 AirPods Pro 2代 (#ORD-102) 订单，在确认弹窗填写原因「型号选错」，并提交确认",
        )
        vm.observe()

        print("=" * 88)
        print("STEP 0 — INITIAL 4-SEGMENT MARKOV CONTEXT (Before any action)")
        print("=" * 88)
        print(vm.compile_markov_context())

        # Step 1: Click cancel on ORD-102
        snap1 = vm.curr_snapshot
        assert snap1 is not None
        cancel_btn = next(
            s for s in snap1.slots if s.name == "取消订单" and "AirPods Pro" in s.context_path
        )
        prog1 = f"""
        OP_ASSERT_EXISTS #{cancel_btn.slot_id} "取消订单"
        OP_CLICK #{cancel_btn.slot_id}
        """
        res1 = vm.execute_program(prog1)

        print("\n" + "=" * 88)
        print(f"STEP 1 — AFTER `{prog1.strip().replace(chr(10), ' ; ')}` (Status: {res1.status.value})")
        print("=" * 88)
        print(res1.compiled_context)

        # Step 2: Fill modal reason and confirm
        snap2 = vm.curr_snapshot
        assert snap2 is not None
        reason_input = next(s for s in snap2.slots if "取消原因" in s.name)
        confirm_btn = next(
            s for s in snap2.slots if s.name == "确认取消" and "dialog" in s.context_path
        )
        prog2 = f"""
        OP_ASSERT_EXISTS #{reason_input.slot_id} "取消原因"
        OP_CLEAR_AND_TYPE #{reason_input.slot_id} "型号选错"
        OP_CLICK #{confirm_btn.slot_id}
        OP_HALT_DONE "已完成 AirPods Pro 2代 (#ORD-102) 订单取消"
        """
        res2 = vm.execute_program(prog2)

        print("\n" + "=" * 88)
        print(f"STEP 2 — AFTER MODAL CONFIRMATION (Status: {res2.status.value})")
        print("=" * 88)
        print(res2.compiled_context)

        context.close()
        browser.close()


if __name__ == "__main__":
    run_demo()
