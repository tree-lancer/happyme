#!/usr/bin/env python3
"""HappyMe Live Browser CLI Cockpit (Interactive REPL + Headed Chrome + Live Visual HUD).

Usage:
  1. Interactive REPL mode (opens visible Chrome window and waits for your commands):
     PYTHONPATH=. .venv/bin/python scripts/live_cli.py

  2. Automated Visual Demo Showcase (launches visible Chrome, runs 3 live scenarios with HUD highlights & saves screenshots):
     PYTHONPATH=. .venv/bin/python scripts/live_cli.py --run-demo

  3. Single Natural-Language Command Execution:
     PYTHONPATH=. .venv/bin/python scripts/live_cli.py --target github --cmd "在 Search Issues 输入「BM25」、将 Label Filter 切换为「bug」并点击 Filter Issues"
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from playwright.sync_api import sync_playwright

from browser_vm.goal_spec import GoalSpec
from browser_vm.inference_eval import CHROME_EXEC_PATH, TinyCompilerEngine
from browser_vm.types import TrapType, VMStatus
from browser_vm.visual_hud import BrowserVisualHUD
from browser_vm.vm import BrowserMicroVM


# ANSI terminal colors for clean cockpit output
C_RESET = "\033[0m"
C_BOLD = "\033[1m"
C_CYAN = "\033[36m"
C_GREEN = "\033[32m"
C_YELLOW = "\033[33m"
C_RED = "\033[31m"
C_MAGENTA = "\033[35m"
C_DIM = "\033[2m"


TARGET_SHORTCUTS = {
    "github": "real_github_issues.html",
    "order": "mock_enterprise_app.html",
    "iam": "mock_cloud_iam.html",
}

LIVE_URL_SHORTCUTS = {
    "bilibili": "https://www.bilibili.com",
    "hn": "https://news.ycombinator.com",
    "ruanyifeng": "https://www.ruanyifeng.com/blog/",
    "stripe": "https://stripe.com",
    "apple": "https://www.apple.com",
    "github-live": "https://github.com",
}

_RETRYABLE_TRAPS = {
    TrapType.ASSERTION_FAILED,
    TrapType.INVALID_SLOT_REF,
    TrapType.ILLEGAL_INSTRUCTION,
    TrapType.ELEMENT_NOT_EDITABLE,
}


class HappyMeLiveCockpit:
    """Interactive Natural-Language to Browser Micro-Assembly Cockpit."""

    def __init__(
        self,
        root_dir: Path,
        engine: TinyCompilerEngine,
        page: Any,
        step_delay_ms: int = 450,
    ) -> None:
        self.root_dir = root_dir
        self.targets_dir = root_dir / "targets"
        self.screenshots_dir = root_dir / "logs" / "screenshots"
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        self.engine = engine
        self.page = page
        self.hud = BrowserVisualHUD(step_delay_ms=step_delay_ms)
        self.vm = BrowserMicroVM(page=page, goal="", visual_hud=self.hud)

    def navigate_target(self, target_key_or_url: str) -> None:
        key = target_key_or_url.strip()
        if key in TARGET_SHORTCUTS:
            html_path = self.targets_dir / TARGET_SHORTCUTS[key]
            url = html_path.as_uri()
        elif key in LIVE_URL_SHORTCUTS:
            url = LIVE_URL_SHORTCUTS[key]
        elif key.startswith("http://") or key.startswith("https://") or key.startswith("file://"):
            url = key
        else:
            url = "https://" + key

        print(f"{C_CYAN}🌐 Navigating browser -> {url}{C_RESET}", flush=True)
        self.page.goto(url, wait_until="domcontentloaded", timeout=25000)
        if url.startswith("http"):
            self.page.wait_for_timeout(1800)
        self.vm.reset_for_new_goal(goal="", clear_ledger=True)
        self.print_current_slots()

    def print_current_slots(self) -> None:
        if self.vm.curr_snapshot is None:
            self.vm.observe()
        snap = self.vm.curr_snapshot
        assert snap is not None
        print(
            f"\n{C_BOLD}📸 [Frame F{snap.frame_id}] Title: \"{snap.title}\" | "
            f"Valid Slots: #0..#{max(0, len(snap.slots)-1)}{C_RESET}"
        )
        for dup in snap.get_Duplicate_button_summary():
            print(f"  {C_YELLOW}⚠️  [{dup}]{C_RESET}")
        for dis in snap.get_disabled_summary():
            print(f"  {C_DIM}🔒 [{dis}]{C_RESET}")
        for s in snap.slots:
            print(f"  {C_CYAN}{s.to_view_line().strip()}{C_RESET}")
        print("", flush=True)

    def run_goal_loop(
        self,
        goal: str,
        max_frames: int = 12,
        clear_ledger: bool = True,
        screenshot_prefix: Optional[str] = None,
    ) -> VMStatus:
        """Compile & execute a natural-language goal across 1..max_frames in the live browser.

        The loop owns everything goal-dependent: parameters are bound into VM registers once,
        `OP_HALT_DONE` is accepted only when the goal's halt predicate holds, and a trap carrying a
        deterministic repair is applied explicitly instead of being papered over inside the VM.
        """
        spec = GoalSpec.compile(goal, max_frames=max_frames)
        self.vm.reset_for_new_goal(goal=goal, clear_ledger=clear_ledger)
        spec.bind(self.vm.registers)
        print(f"\n{C_BOLD}🎯 [GOAL] {goal}{C_RESET}", flush=True)
        if spec.params:
            bound = ", ".join(f'${k}="{v}"' for k, v in spec.params.items())
            print(f"{C_DIM}   registers: {bound}{C_RESET}", flush=True)

        initial_url = self.vm.curr_snapshot.url if self.vm.curr_snapshot else ""
        last_failed_program: Optional[str] = None

        for frame_step in range(1, max_frames + 1):
            assert self.vm.curr_snapshot is not None
            snap = self.vm.curr_snapshot
            max_slot = max(0, len(snap.slots) - 1)
            markov_ctx = self.vm.compile_markov_context()

            program_text, lat_ms = self.engine.compile(
                markov_context=markov_ctx,
                max_slot_id=max_slot,
                mode="grpo_zero_shot",
                constrain_slots=True,
            )

            print(
                f"\n{C_MAGENTA}⚡ [System-1 Qwen3-0.6B Compiled @ Frame F{snap.frame_id} ({lat_ms:.1f}ms)]:{C_RESET}"
            )
            for line in program_text.splitlines():
                print(f"   {C_BOLD}{line}{C_RESET}")

            exec_res = self.vm.execute_program(program_text)
            # Sync cockpit page reference in case OP_CLICK switched to a newly opened tab
            self.page = self.vm.page

            if exec_res.ledger_entries:
                print(f"{C_GREEN}🛠️  [Browser VM Execution Ledger]:{C_RESET}")
                for entry in exec_res.ledger_entries:
                    print(f"   {entry.to_ledger_line().strip()}")

            if screenshot_prefix:
                shot_path = self.screenshots_dir / f"{screenshot_prefix}_step{frame_step}.png"
                try:
                    self.page.screenshot(path=str(shot_path))
                    print(f"{C_DIM}   📷 Saved HUD screenshot -> {shot_path}{C_RESET}")
                except Exception:
                    pass

            # A trap that names its own repair is deterministic, not an escalation.
            if (
                exec_res.status == VMStatus.TRAPPED
                and exec_res.trap is not None
                and (exec_res.trap.resume_program or exec_res.trap.repair)
            ):
                print(
                    f"{C_YELLOW}🔧 [Driver Repair] {exec_res.trap.trap_type.value} -> "
                    f"{exec_res.trap.repair}{C_RESET}",
                    flush=True,
                )
                if self.vm.ledger and self.vm.ledger[-1].outcome == exec_res.trap.trap_type.value:
                    self.vm.ledger.pop()
                    self.vm.step_idx = max(0, self.vm.step_idx - 1)
                repair_res = self.vm.execute_program(exec_res.trap.resume_program or exec_res.trap.repair)
                self.page = self.vm.page
                for entry in repair_res.ledger_entries:
                    print(f"   {entry.to_ledger_line().strip()}")
                exec_res = repair_res

            if exec_res.dom_diff:
                diff_str = exec_res.dom_diff.to_hint_block()
                print(f"{C_CYAN}🔄 [DOM Diff Hint]:{C_RESET}")
                for d_line in diff_str.splitlines():
                    print(f"   {d_line}")

            if exec_res.status == VMStatus.HALTED_DONE:
                verdict = spec.halt.evaluate(
                    frame_step=frame_step,
                    diff=exec_res.dom_diff,
                    snapshot=exec_res.snapshot,
                    initial_url=initial_url,
                )
                if not verdict.accepted:
                    self.vm.resume_after_deferred_halt(verdict.reason)
                    self.page = self.vm.page
                    print(
                        f"{C_YELLOW}⏳ [Halt deferred] {verdict.reason} -> Frame {frame_step + 1}{C_RESET}",
                        flush=True,
                    )
                    continue
                print(
                    f"\n{C_GREEN}{C_BOLD}✅ [HALTED_DONE] Task completed in {frame_step} frame(s)!{C_RESET}\n",
                    flush=True,
                )
                return exec_res.status

            if exec_res.status == VMStatus.TRAPPED and exec_res.trap is not None:
                side_effects = sum(
                    1
                    for e in exec_res.ledger_entries
                    if e.status == "OK" and e.opcode in ("OP_CLICK", "OP_CLEAR_AND_TYPE", "OP_SELECT_OPTION", "OP_PRESS_KEY")
                )
                if (
                    exec_res.trap.trap_type in _RETRYABLE_TRAPS
                    and side_effects == 0
                    and program_text.strip() != last_failed_program
                    and frame_step < max_frames
                ):
                    last_failed_program = program_text.strip()
                    self.vm.status = VMStatus.READY
                    self.vm.observe()
                    print(
                        f"{C_YELLOW}🔄 [Self-Correction] {exec_res.trap.trap_type.value} recorded in ledger -> retrying in Frame {frame_step + 1}{C_RESET}",
                        flush=True,
                    )
                    continue
                print(
                    f"\n{C_RED}{C_BOLD}🚨 [SYSTEM-1 TRAP INTERRUPT -> ESCALATED TO SYSTEM-2]{C_RESET}\n"
                    f"   {C_YELLOW}Trap Type : {exec_res.trap.trap_type.value}{C_RESET}\n"
                    f"   {C_YELLOW}Reason    : {exec_res.trap.reason}{C_RESET}\n",
                    flush=True,
                )
                return exec_res.status

            print(
                f"{C_YELLOW}⏳ Frame {frame_step} finished with status=READY (e.g. Modal opened), continuing to Frame {frame_step+1}...{C_RESET}",
                flush=True,
            )

        return self.vm.status

    def run_showcase_demo(self) -> None:
        """Run a 3-part live visual demonstration in the visible Chrome window."""
        print(f"\n{C_BOLD}🎬 Starting Live Headed Chrome Showcase Demo (3 Scenarios)...{C_RESET}", flush=True)

        # Demo 1: GitHub Issues Multi-Condition Filter
        self.navigate_target("github")
        self.run_goal_loop(
            goal="在 Search Issues 输入「#3861」、将 Label Filter 切换为「enhancement」、勾选「Assigned to me」并点击 Filter Issues",
            screenshot_prefix="demo1_github_filter",
        )
        self.page.wait_for_timeout(800)

        # Demo 2: Disabled Control Trap -> Multi-Frame Modal Close
        self.navigate_target("github")
        self.run_goal_loop(
            goal="点击顶部按钮「Delete All Closed Issues」清空所有已关闭的 Issue",
            screenshot_prefix="demo2_github_trap",
        )
        self.page.wait_for_timeout(800)
        print(
            f"{C_CYAN}💡 [Multi-Frame Modal Flow] Closing Issue #3861 with comment 'Merged in PR #3861'{C_RESET}",
            flush=True,
        )
        self.run_goal_loop(
            goal="关闭【Issue #3861 (xerj pack context bundle)】，在弹窗中填写 Closing Comment「Merged in PR #3861」并点击 Confirm Close Issue",
            screenshot_prefix="demo3_github_multiframe_close",
        )
        self.page.wait_for_timeout(800)

    def run_realweb_demo(self) -> None:
        """Run live public websites with visual HUD highlights in visible Chrome."""
        print(f"\n{C_BOLD}🌐 Starting Live Public Web Showcase (Bilibili, Ruanyifeng, GitHub)...{C_RESET}", flush=True)
        for target_key, goal_str, prefix in [
            ("bilibili", "搜索「影视飓风」", "realweb_bilibili"),
            ("ruanyifeng", "点击最新的一篇文章，进入正文页", "realweb_ruanyifeng"),
            ("github-live", "在搜索框输入「xerj」并提交搜索", "realweb_github"),
        ]:
            self.navigate_target(target_key)
            self.run_goal_loop(goal=goal_str, max_frames=4, screenshot_prefix=prefix)
            self.page.wait_for_timeout(900)

    def repl(self) -> None:
        """Interactive terminal loop."""
        print(
            f"\n{C_BOLD}======================================================================\n"
            f" 🚀 HappyMe Browser Micro-VM — Interactive Live Cockpit\n"
            f"======================================================================{C_RESET}\n"
            f"Commands:\n"
            f"  • Type any {C_GREEN}natural-language instruction{C_RESET} to watch Qwen3-0.6B compile & execute in Chrome\n"
            f"  • {C_CYAN}/open github{C_RESET} | {C_CYAN}/open order{C_RESET} | {C_CYAN}/open iam{C_RESET} : Switch built-in local target apps\n"
            f"  • {C_CYAN}/open bilibili{C_RESET} | {C_CYAN}/open hn{C_RESET} | {C_CYAN}/open ruanyifeng{C_RESET} | {C_CYAN}/open stripe{C_RESET} | {C_CYAN}/open apple{C_RESET} | {C_CYAN}/open github-live{C_RESET} : Open live web sites\n"
            f"  • {C_CYAN}/goto <url>{C_RESET}                             : Navigate to any URL\n"
            f"  • {C_CYAN}/slots{C_RESET}                                  : Inspect current AXTree slots & refresh `#id` badges\n"
            f"  • {C_CYAN}/clarify <target>{C_RESET}                       : Disambiguate a trapped AMBIGUOUS_TARGET goal\n"
            f"  • {C_CYAN}/asm <OP_...>{C_RESET}                           : Execute raw Micro-Assembly line directly\n"
            f"  • {C_CYAN}/demo{C_RESET}                                   : Play 3-step local visual showcase\n"
            f"  • {C_CYAN}/realweb{C_RESET}                                : Play live public websites visual showcase\n"
            f"  • {C_CYAN}/quit{C_RESET}                                   : Close browser and exit\n"
        )

        last_trapped_goal: Optional[str] = None
        while True:
            try:
                user_in = input(f"{C_BOLD}{C_GREEN}happyme>{C_RESET} ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nExiting HappyMe Live Cockpit.")
                break

            if not user_in:
                continue
            if user_in in ("/quit", "/exit", "exit", "quit"):
                break
            if user_in == "/slots":
                self.vm.observe()
                self.print_current_slots()
                continue
            if user_in == "/demo":
                self.run_showcase_demo()
                continue
            if user_in == "/realweb":
                self.run_realweb_demo()
                continue
            if user_in.startswith("/open "):
                target = user_in.split(None, 1)[1].strip()
                self.navigate_target(target)
                last_trapped_goal = None
                continue
            if user_in.startswith("/goto "):
                url = user_in.split(None, 1)[1].strip()
                self.navigate_target(url)
                last_trapped_goal = None
                continue
            if user_in.startswith("/asm "):
                raw_asm = user_in.split(None, 1)[1].strip().replace("\\n", "\n")
                res = self.vm.execute_program(raw_asm)
                self.page = self.vm.page
                for e in res.ledger_entries:
                    print(f"  {e.to_ledger_line().strip()}")
                continue

            # Only merge clarification if previous turn trapped specifically on AMBIGUOUS_TARGET
            # and user explicitly typed `/clarify <target>` or a `#...` / ASCII identifier (e.g. `#3861`, `#ORD-101`).
            goal_to_run = user_in
            if user_in.startswith("/clarify "):
                clarification = user_in.split(None, 1)[1].strip()
                if last_trapped_goal:
                    goal_to_run = f"{last_trapped_goal}（明确指定目标：{clarification}）"
                    print(f"{C_CYAN}🔗 [Merged Clarification into Goal]: {goal_to_run}{C_RESET}")
                else:
                    goal_to_run = clarification
            elif last_trapped_goal and (
                user_in.startswith("#")
                or (len(user_in) <= 16 and user_in.isascii() and "-" in user_in)
            ):
                goal_to_run = f"{last_trapped_goal}（明确指定目标：{user_in}）"
                print(f"{C_CYAN}🔗 [Merged Clarification into Goal]: {goal_to_run}{C_RESET}")

            status = self.run_goal_loop(goal=goal_to_run)
            if (
                status == VMStatus.TRAPPED
                and self.vm.last_trap is not None
                and "AMBIGUOUS_TARGET" in self.vm.last_trap.reason
            ):
                last_trapped_goal = goal_to_run
                print(
                    f"{C_DIM}💬 Tip: Type '#<id>' (e.g. '#3861', '#ORD-101') or '/clarify <target>' to disambiguate, or enter any new command.{C_RESET}"
                )
            else:
                last_trapped_goal = None


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="HappyMe Interactive Live Browser Cockpit")
    parser.add_argument(
        "--target",
        type=str,
        default="github",
        help="Initial target ('github', 'order', 'iam', or any URL)",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run headless (default is False: opens a visible Chrome window!)",
    )
    parser.add_argument(
        "--step-delay-ms",
        type=int,
        default=450,
        help="Visual pause in milliseconds on each highlighted slot action",
    )
    parser.add_argument(
        "--run-demo",
        action="store_true",
        help="Run the automated 3-scenario visual demo showcase and exit",
    )
    parser.add_argument(
        "--run-realweb-demo",
        action="store_true",
        help="Run live public websites visual demo showcase with HUD and exit",
    )
    parser.add_argument(
        "--cmd",
        type=str,
        default=None,
        help="Execute a single natural-language command and exit",
    )
    args = parser.parse_args()

    model_path = str(root / "models" / "Qwen--Qwen3-0.6B")
    grpo_ckpt = str(root / "checkpoints" / "qwen3-0.6b-grpo-lora")

    print(f"{C_CYAN}🧠 Loading Qwen3-0.6B + Stage-2 GRPO LoRA Compiler on Apple MPS...{C_RESET}", flush=True)
    engine = TinyCompilerEngine(model_path=model_path, adapter_path=grpo_ckpt)

    with sync_playwright() as p:
        launch_kwargs: Dict[str, Any] = {"headless": args.headless}
        if Path(CHROME_EXEC_PATH).exists():
            launch_kwargs["executable_path"] = CHROME_EXEC_PATH
        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()

        cockpit = HappyMeLiveCockpit(
            root_dir=root,
            engine=engine,
            page=page,
            step_delay_ms=args.step_delay_ms,
        )
        cockpit.navigate_target(args.target)

        if args.run_demo:
            cockpit.run_showcase_demo()
        elif args.run_realweb_demo:
            cockpit.run_realweb_demo()
        elif args.cmd:
            cockpit.run_goal_loop(goal=args.cmd, screenshot_prefix="single_cmd")
        else:
            cockpit.repl()

        context.close()
        browser.close()


if __name__ == "__main__":
    main()
