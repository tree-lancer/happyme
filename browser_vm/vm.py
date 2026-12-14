"""Browser Micro-VM Deterministic State Machine, 4-Segment Markov Context Compiler & Executor.

Architecture Overview:
----------------------
1. Maintains the 4-Segment Markov Context Window for the System-1 Tiny Model:
   [1. GOAL]          : User's intent / current sub-goal
   [2. VM_LEDGER]     : Append-only semantic action history + VM Registers (no stale #id pollution)
   [3. DOM_DIFF_HINT] : Delta between Frame t-1 and Frame t (new modals, added/modified slots, toasts)
   [4. CURRENT_VIEW]  : The ONLY active AXTree slot table (#0..#N), annotated with [+NEW] / [~MOD] markers

2. Executes Browser Micro-Assembly (16 Opcodes) against a live Playwright Page:
   - Enforces Pre-Condition Assertions (`OP_ASSERT_*`)
   - Performs pointer/value mutations via `data-bvm-slot` O(1) locators
   - Immediately raises a deterministic `TrapSignal` (`TRAP_MODEL_ESCALATE`, `TRAP_ASSERTION_FAILED`,
     `TRAP_INVALID_SLOT_REF`, `TRAP_ELEMENT_NOT_INTERACTABLE`, `TRAP_ILLEGAL_INSTRUCTION`,
     `TRAP_UNCOMMITTED_INPUT`, `TRAP_UNDEFINED_REGISTER`)
     on any violation so System 2 can take over safely.

3. Is goal-agnostic on purpose. Execution sees only (slot table, instructions); goal interpretation
   lives in `goal_spec` and instruction selection lives in the model. A trap may carry a `repair`
   instruction, which the *driver* applies — the VM never silently finishes what the program left undone.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple

from .ax_extractor import AXTreeExtractor
from .dom_diff import compute_dom_diff
from .isa import format_instruction, parse_program
from .types import (
    DomDiffResult,
    LedgerEntry,
    MicroInstruction,
    PageSnapshot,
    SlotNode,
    StepExecutionResult,
    TrapSignal,
    TrapType,
    VMStatus,
)
from .visual_hud import BrowserVisualHUD

# Upper bound on AMBIGUOUS_GROUP lines rendered per frame (context budget, not a relevance filter).
MAX_AMBIGUITY_HINTS = 8

# Register references inside instruction operands: `OP_CLEAR_AND_TYPE #8 "$QUERY"`.
REGISTER_REF_RE = re.compile(r"\$([A-Z][A-Z0-9_]*)")
COMMIT_KEYS = ("enter", "numpadenter", "tab")


class BrowserMicroVM:
    """Deterministic Browser Micro-VM (System-1 runtime).

    Pure interpreter over (PageSnapshot, micro-assembly): it knows nothing about the user's goal,
    the site's copy, or the task family. Goal interpretation lives in `goal_spec`, instruction
    selection lives in the model, and execution lives here.
    """

    def __init__(self, page: Any, goal: str = "", visual_hud: Optional[BrowserVisualHUD] = None) -> None:
        self.page = page
        self.goal = goal  # prompt/HUD display only; never read on an execution path
        self.visual_hud = visual_hud
        self.extractor = AXTreeExtractor()
        self.status: VMStatus = VMStatus.READY
        self.frame_id: int = 0
        self.step_idx: int = 0
        self.prev_snapshot: Optional[PageSnapshot] = None
        self.curr_snapshot: Optional[PageSnapshot] = None
        self.last_diff: Optional[DomDiffResult] = None
        self.ledger: List[LedgerEntry] = []
        self.registers: Dict[str, Any] = {}
        self.last_trap: Optional[TrapSignal] = None
        # key -> slot whose typed value still awaits an explicit commit (Enter / submit click)
        self._pending_commits: Dict[str, SlotNode] = {}

    def set_goal(self, goal: str) -> None:
        self.goal = goal

    def _follow_new_tab_if_opened(self, ctx_pages_before: List[Any]) -> Optional[str]:
        try:
            for _ in range(10):
                self.page.wait_for_timeout(120)
                ctx_pages_after = (
                    list(self.page.context.pages)
                    if hasattr(self.page, "context") and self.page.context is not None
                    else []
                )
                if len(ctx_pages_after) > len(ctx_pages_before):
                    new_tab = ctx_pages_after[-1]
                    new_tab.wait_for_load_state("domcontentloaded", timeout=3000)
                    self.page = new_tab
                    return new_tab.url
        except Exception:
            pass
        return None

    def reset_for_new_goal(self, goal: str, clear_ledger: bool = True) -> PageSnapshot:
        """Reset trap/halt state for a new user goal and refresh current perception."""
        self.goal = goal
        self.status = VMStatus.READY
        self.last_trap = None
        self._pending_commits.clear()
        if clear_ledger:
            self.ledger.clear()
            self.registers.clear()
            self.step_idx = 0
            self.prev_snapshot = None
        return self.observe()

    def resume_after_deferred_halt(self, reason: str) -> None:
        """Driver-side reversal of `OP_HALT_DONE` when the goal's halt predicate says "not yet".

        The VM does not decide whether a goal is met; it only records that the model asked to stop.
        When halting is deferred (e.g. a confirmation modal just opened), we strip the premature
        `OP_HALT_DONE` from the ledger so the next frame's Markov state matches the canonical
        Frame-1 -> Frame-2 transition.
        """
        if self.status != VMStatus.HALTED_DONE:
            return
        self.status = VMStatus.READY
        if self.ledger and self.ledger[-1].opcode == "OP_HALT_DONE":
            self.ledger.pop()

    def _build_resume_program(
        self, trap: TrapSignal, instructions: List[MicroInstruction], fault_idx: int
    ) -> Optional[str]:
        """Repair + everything the program still had to do, as one burst.

        The faulting instruction itself is retried only when the repair is a *precondition* for it
        (an uncommitted input is completed by Enter, then the halt still applies); when the repair
        instead *replaces* the faulting instruction by clicking a trigger to reveal an editable
        control, only the click is run in this frame so the next frame observes the revealed input.
        """
        repair = (trap.repair or "").strip()
        if not repair:
            return None
        if trap.trap_type == TrapType.ELEMENT_NOT_EDITABLE:
            return repair
        tail = [format_instruction(i) for i in instructions[fault_idx + 1:]]
        if trap.trap_type == TrapType.UNCOMMITTED_INPUT:
            tail = [format_instruction(instructions[fault_idx])] + tail
        return "\n".join([repair] + tail)

    def observe(self) -> PageSnapshot:
        """Capture a fresh AXTree PageSnapshot and update DOM_DIFF_HINT."""
        self.frame_id += 1
        self.prev_snapshot = self.curr_snapshot
        self.curr_snapshot = self.extractor.extract(self.page, frame_id=self.frame_id)
        self.last_diff = compute_dom_diff(self.prev_snapshot, self.curr_snapshot)
        if self.visual_hud is not None:
            trap_str = f"{self.last_trap.trap_type.value}: {self.last_trap.reason}" if self.last_trap else ""
            self.visual_hud.render_snapshot(
                page=self.page,
                snapshot=self.curr_snapshot,
                vm_status=self.status.value,
                goal=self.goal,
                trap_reason=trap_str,
            )
        return self.curr_snapshot

    def compile_markov_context(self) -> str:
        """Compile the fixed 4-segment Markov state representation for System-1 inference."""
        if self.curr_snapshot is None:
            self.observe()
        assert self.curr_snapshot is not None
        snap = self.curr_snapshot
        diff = self.last_diff or compute_dom_diff(self.prev_snapshot, snap)

        # Segment 1: GOAL
        seg_goal = f"[1. GOAL]\n{self.goal or '(unset)'}"

        # Segment 2: VM_LEDGER (Actions + Registers)
        ledger_lines: List[str] = []
        if self.ledger:
            ledger_lines.append("Executed Steps (semantic imprint):")
            for entry in self.ledger[-10:]:
                ledger_lines.append(entry.to_ledger_line())
        else:
            ledger_lines.append("Executed Steps: (none - initial state)")

        if self.registers:
            reg_str = ", ".join(f'{k}="{v}"' for k, v in self.registers.items())
            ledger_lines.append(f"Registers: {{{reg_str}}}")
        else:
            ledger_lines.append("Registers: {}")
        seg_ledger = "[2. VM_LEDGER]\n" + "\n".join(ledger_lines)

        # Segment 3: DOM_DIFF_HINT
        seg_diff = f"[3. DOM_DIFF_HINT]\n{diff.to_hint_block()}"

        # Segment 4: CURRENT_VIEW
        added_ids = diff.added_slot_ids
        mod_ids = diff.modified_slot_ids
        view_header = (
            f"Frame: F{snap.frame_id} | URL: {snap.url} | Title: \"{snap.title}\" | "
            f"ScrollY: {snap.scroll_y}/{snap.max_scroll_y} | Valid Slots: #0..#{max(0, len(snap.slots) - 1)}"
        )
        if snap.active_Modal_or_dialog:
            view_header += f' | ActiveModal: "{snap.active_Modal_or_dialog}"'

        slot_lines: List[str] = [view_header]
        if snap.alerts_or_toasts:
            for t in snap.alerts_or_toasts:
                slot_lines.append(f'  [ALERT/TOAST] "{t}"')
        # Ambiguity hints are a presentation budget, not a relevance filter: emit the structurally
        # ambiguous groups (already scoped per container) up to a fixed cap so a 200-slot page does
        # not drown the view. Deciding which of them matters is the model's job, not the VM's.
        for dup in snap.get_Duplicate_button_summary()[:MAX_AMBIGUITY_HINTS]:
            slot_lines.append(f"  [{dup}]")
        for dis in snap.get_disabled_summary():
            slot_lines.append(f"  [{dis}]")

        for slot in snap.slots:
            if slot.slot_id in added_ids:
                marker = "[+NEW]"
            elif slot.slot_id in mod_ids:
                marker = "[~MOD]"
            else:
                marker = "      "
            slot_lines.append(slot.to_view_line(marker=marker))

        seg_view = "[4. CURRENT_VIEW]\n" + "\n".join(slot_lines)
        return f"{seg_goal}\n\n{seg_ledger}\n\n{seg_diff}\n\n{seg_view}"

    def execute_program(self, program_text: str, auto_observe_after: bool = True) -> StepExecutionResult:
        """Parse and execute a multi-instruction micro-assembly block atomically up to trap or completion."""
        if self.curr_snapshot is None:
            self.observe()
        assert self.curr_snapshot is not None

        instructions, parse_trap = parse_program(program_text)
        if parse_trap is not None:
            parse_trap.frame_id = self.frame_id
            self.status = VMStatus.TRAPPED
            self.last_trap = parse_trap
            return StepExecutionResult(
                status=self.status,
                executed_count=0,
                ledger_entries=[],
                trap=parse_trap,
                snapshot=self.curr_snapshot,
                dom_diff=self.last_diff,
                compiled_context=self.compile_markov_context(),
                registers=dict(self.registers),
            )

        self.status = VMStatus.RUNNING
        new_entries: List[LedgerEntry] = []
        executed_count = 0
        mutated_dom = False
        self._pending_commits.clear()

        for inst_idx, inst in enumerate(instructions):
            if self.visual_hud is not None and self.curr_snapshot is not None:
                kind = "assert" if inst.opcode.startswith("OP_ASSERT_") else (
                    "trap" if inst.opcode == "OP_TRAP_ESCALATE" else "mutate"
                )
                self.visual_hud.highlight_slot_action(
                    page=self.page,
                    snapshot=self.curr_snapshot,
                    slot_id=inst.slot_id,
                    instruction_line=format_instruction(inst),
                    vm_status=self.status.value,
                    goal=self.goal,
                    kind=kind,
                )
            trap, entry, did_mutate = self._execute_single_instruction(inst)
            if entry is not None:
                self.ledger.append(entry)
                new_entries.append(entry)
            if did_mutate:
                mutated_dom = True

            if trap is not None:
                self.status = VMStatus.TRAPPED
                self.last_trap = trap
                if trap.repair:
                    trap.resume_program = self._build_resume_program(trap, instructions, inst_idx)
                if mutated_dom and auto_observe_after:
                    self.observe()
                elif self.visual_hud is not None and self.curr_snapshot is not None:
                    self.visual_hud.render_snapshot(
                        page=self.page,
                        snapshot=self.curr_snapshot,
                        vm_status=self.status.value,
                        goal=self.goal,
                        last_instruction=format_instruction(inst),
                        trap_reason=f"{trap.trap_type.value}: {trap.reason}",
                    )
                return StepExecutionResult(
                    status=self.status,
                    executed_count=executed_count,
                    ledger_entries=new_entries,
                    trap=trap,
                    snapshot=self.curr_snapshot,
                    dom_diff=self.last_diff,
                    compiled_context=self.compile_markov_context(),
                    registers=dict(self.registers),
                )

            executed_count += 1
            if self.status == VMStatus.HALTED_DONE:
                break

        if self.status == VMStatus.RUNNING:
            self.status = VMStatus.READY

        if (mutated_dom or auto_observe_after) and self.status != VMStatus.TRAPPED:
            self.observe()

        return StepExecutionResult(
            status=self.status,
            executed_count=executed_count,
            ledger_entries=new_entries,
            trap=None,
            snapshot=self.curr_snapshot,
            dom_diff=self.last_diff,
            compiled_context=self.compile_markov_context(),
            registers=dict(self.registers),
        )

    def _resolve_slot(
        self, inst: MicroInstruction, require_enabled: bool = False
    ) -> Tuple[Optional[SlotNode], Optional[TrapSignal]]:
        assert self.curr_snapshot is not None
        if inst.slot_id is None:
            return None, TrapSignal(
                trap_type=TrapType.ILLEGAL_INSTRUCTION,
                reason=f"{inst.opcode} missing slot operand",
                failed_instruction=format_instruction(inst),
                frame_id=self.frame_id,
            )
        slot = self.curr_snapshot.get_slot(inst.slot_id)
        if slot is None:
            max_id = len(self.curr_snapshot.slots) - 1
            return None, TrapSignal(
                trap_type=TrapType.INVALID_SLOT_REF,
                reason=f"Slot #{inst.slot_id} out of range (valid: #0..#{max_id})",
                failed_instruction=format_instruction(inst),
                frame_id=self.frame_id,
            )
        if require_enabled and slot.is_disabled():
            return slot, TrapSignal(
                trap_type=TrapType.ELEMENT_NOT_INTERACTABLE,
                reason=f'Slot #{slot.slot_id} ([{slot.role}] "{slot.name}") is disabled/readonly: {slot.states}',
                failed_instruction=format_instruction(inst),
                frame_id=self.frame_id,
            )
        return slot, None

    @staticmethod
    def _semantic_label(slot: Optional[SlotNode]) -> str:
        if slot is None:
            return ""
        ctx = f" in:{slot.context_path}" if slot.context_path else ""
        return f'[{slot.role} "{slot.name}"{ctx}]'

    def _resolve_operand(
        self, text: str, inst: MicroInstruction
    ) -> Tuple[str, Optional[TrapSignal]]:
        """Expand `$NAME` references against the register file.

        Goal entities are bound once by `goal_spec` and referenced symbolically, so a truncated or
        paraphrased literal can never reach the page: either the register exists or it traps.
        """
        missing: List[str] = []

        def _sub(match: "re.Match[str]") -> str:
            name = match.group(1)
            if name not in self.registers:
                missing.append(name)
                return match.group(0)
            return str(self.registers[name])

        resolved = REGISTER_REF_RE.sub(_sub, text)
        if missing:
            return text, TrapSignal(
                trap_type=TrapType.UNDEFINED_REGISTER,
                reason=(
                    f"Unbound register(s) {sorted(set(missing))} in operand \"{text}\"; "
                    f"bound: {sorted(self.registers) or 'none'}"
                ),
                failed_instruction=format_instruction(inst),
                frame_id=self.frame_id,
            )
        return resolved, None

    def _execute_single_instruction(
        self, inst: MicroInstruction
    ) -> Tuple[Optional[TrapSignal], Optional[LedgerEntry], bool]:
        """Execute one MicroInstruction. Returns (trap, ledger_entry, did_mutate_dom)."""
        assert self.curr_snapshot is not None

        # Operand registers are expanded before dispatch so every opcode sees a literal value.
        if inst.arg_str and "$" in inst.arg_str:
            resolved, reg_trap = self._resolve_operand(inst.arg_str, inst)
            if reg_trap is not None:
                return reg_trap, None, False
            inst = replace(inst, arg_str=resolved)

        op = inst.opcode
        self.step_idx += 1

        # --- Category D: Explicit Escalation & Halt ---
        if op == "OP_TRAP_ESCALATE":
            reason = inst.arg_str or "Unspecified escalation to System 2"
            trap = TrapSignal(
                trap_type=TrapType.MODEL_ESCALATE,
                reason=reason,
                failed_instruction=format_instruction(inst),
                frame_id=self.frame_id,
            )
            entry = LedgerEntry(
                step_idx=self.step_idx,
                frame_id=self.frame_id,
                opcode=op,
                semantic_target="System2",
                arg_summary=f'reason="{reason}"',
                outcome="TRAP_MODEL_ESCALATE",
            )
            return trap, entry, False

        if op == "OP_HALT_DONE":
            # A halt is a *request*: refuse it while a typed value on this page is still uncommitted,
            # because the resulting navigation would silently never happen. The repair is handed to the
            # driver rather than applied here — the VM does not decide the task is done.
            if self._pending_commits:
                pending = next(iter(self._pending_commits.values()))
                trap = TrapSignal(
                    trap_type=TrapType.UNCOMMITTED_INPUT,
                    reason=(
                        f'Typed value in #{pending.slot_id} ([{pending.role}] "{pending.name}") was never '
                        f"committed: this control submits on Enter, but the program neither pressed a key "
                        f"nor clicked a control of the same form ({pending.form_owner or 'no form'})"
                    ),
                    failed_instruction=format_instruction(inst),
                    frame_id=self.frame_id,
                    repair='OP_PRESS_KEY "Enter"',
                )
                entry = LedgerEntry(
                    step_idx=self.step_idx,
                    frame_id=self.frame_id,
                    opcode=op,
                    semantic_target=self._semantic_label(pending),
                    arg_summary="",
                    outcome=TrapType.UNCOMMITTED_INPUT.value,
                )
                return trap, entry, False

            summary = inst.arg_str or "Goal completed"
            self.status = VMStatus.HALTED_DONE
            entry = LedgerEntry(
                step_idx=self.step_idx,
                frame_id=self.frame_id,
                opcode=op,
                semantic_target="",
                arg_summary=f'summary="{summary}"',
                outcome="HALTED_DONE",
            )
            return None, entry, False

        # --- Category A: Pre-condition Assertions ---
        if op == "OP_ASSERT_EXISTS":
            slot, trap = self._resolve_slot(inst, require_enabled=False)
            if trap is not None:
                entry = LedgerEntry(
                    step_idx=self.step_idx,
                    frame_id=self.frame_id,
                    opcode=op,
                    semantic_target=f"#{inst.slot_id}",
                    arg_summary=inst.arg_str or "",
                    outcome=trap.trap_type.value,
                )
                return trap, entry, False
            assert slot is not None
            if inst.arg_str and inst.arg_str.lower() not in slot.name.lower():
                trap = TrapSignal(
                    trap_type=TrapType.ASSERTION_FAILED,
                    reason=(
                        f'Slot #{slot.slot_id} name "{slot.name}" does not match '
                        f'expected substring "{inst.arg_str}"'
                    ),
                    failed_instruction=format_instruction(inst),
                    frame_id=self.frame_id,
                )
                entry = LedgerEntry(
                    step_idx=self.step_idx,
                    frame_id=self.frame_id,
                    opcode=op,
                    semantic_target=self._semantic_label(slot),
                    arg_summary=f'expect="{inst.arg_str}"',
                    outcome="TRAP_ASSERTION_FAILED",
                )
                return trap, entry, False
            entry = LedgerEntry(
                step_idx=self.step_idx,
                frame_id=self.frame_id,
                opcode=op,
                semantic_target=self._semantic_label(slot),
                arg_summary=f'expect="{inst.arg_str}"' if inst.arg_str else "",
                outcome="OK",
            )
            return None, entry, False

        if op == "OP_ASSERT_ENABLED":
            slot, trap = self._resolve_slot(inst, require_enabled=False)
            if trap is not None:
                return trap, None, False
            assert slot is not None
            if slot.is_disabled():
                trap = TrapSignal(
                    trap_type=TrapType.ASSERTION_FAILED,
                    reason=f'Slot #{slot.slot_id} ("{slot.name}") is disabled: {slot.states}',
                    failed_instruction=format_instruction(inst),
                    frame_id=self.frame_id,
                )
                entry = LedgerEntry(
                    step_idx=self.step_idx,
                    frame_id=self.frame_id,
                    opcode=op,
                    semantic_target=self._semantic_label(slot),
                    arg_summary="",
                    outcome="TRAP_ASSERTION_FAILED (disabled)",
                )
                return trap, entry, False
            entry = LedgerEntry(
                step_idx=self.step_idx,
                frame_id=self.frame_id,
                opcode=op,
                semantic_target=self._semantic_label(slot),
                arg_summary="",
                outcome="OK (enabled)",
            )
            return None, entry, False

        if op == "OP_ASSERT_VALUE":
            slot, trap = self._resolve_slot(inst, require_enabled=False)
            if trap is not None:
                return trap, None, False
            assert slot is not None
            expected = inst.arg_str or ""
            if expected not in slot.value and expected != slot.value:
                trap = TrapSignal(
                    trap_type=TrapType.ASSERTION_FAILED,
                    reason=f'Slot #{slot.slot_id} value "{slot.value}" != expected "{expected}"',
                    failed_instruction=format_instruction(inst),
                    frame_id=self.frame_id,
                )
                entry = LedgerEntry(
                    step_idx=self.step_idx,
                    frame_id=self.frame_id,
                    opcode=op,
                    semantic_target=self._semantic_label(slot),
                    arg_summary=f'expect="{expected}"',
                    outcome=f'TRAP_ASSERTION_FAILED (actual="{slot.value}")',
                )
                return trap, entry, False
            entry = LedgerEntry(
                step_idx=self.step_idx,
                frame_id=self.frame_id,
                opcode=op,
                semantic_target=self._semantic_label(slot),
                arg_summary=f'expect="{expected}"',
                outcome="OK",
            )
            return None, entry, False

        if op == "OP_ASSERT_URL":
            expected_url = inst.arg_str or ""
            actual_url = self.page.url
            if expected_url not in actual_url:
                trap = TrapSignal(
                    trap_type=TrapType.ASSERTION_FAILED,
                    reason=f'Current URL "{actual_url}" does not contain "{expected_url}"',
                    failed_instruction=format_instruction(inst),
                    frame_id=self.frame_id,
                )
                entry = LedgerEntry(
                    step_idx=self.step_idx,
                    frame_id=self.frame_id,
                    opcode=op,
                    semantic_target="page.url",
                    arg_summary=f'expect="{expected_url}"',
                    outcome="TRAP_ASSERTION_FAILED",
                )
                return trap, entry, False
            entry = LedgerEntry(
                step_idx=self.step_idx,
                frame_id=self.frame_id,
                opcode=op,
                semantic_target="page.url",
                arg_summary=f'expect="{expected_url}"',
                outcome="OK",
            )
            return None, entry, False

        # --- Category C: Registers & Timing ---
        if op == "OP_READ_REGISTER":
            slot, trap = self._resolve_slot(inst, require_enabled=False)
            if trap is not None:
                return trap, None, False
            assert slot is not None
            reg_name = inst.arg_str or "R0"
            captured = slot.value if slot.value else slot.name
            self.registers[reg_name] = captured
            entry = LedgerEntry(
                step_idx=self.step_idx,
                frame_id=self.frame_id,
                opcode=op,
                semantic_target=self._semantic_label(slot),
                arg_summary=f"->{reg_name}",
                outcome=f'OK ({reg_name}="{captured}")',
            )
            return None, entry, False

        if op == "OP_WAIT_MS":
            ms = max(0, min(inst.arg_int or 100, 10000))
            self.page.wait_for_timeout(ms)
            entry = LedgerEntry(
                step_idx=self.step_idx,
                frame_id=self.frame_id,
                opcode=op,
                semantic_target="timer",
                arg_summary=f"{ms}ms",
                outcome="OK",
            )
            return None, entry, True

        # --- Category B: Browser Actions ---
        if op == "OP_PRESS_KEY":
            key_name = inst.arg_str or "Enter"
            ctx_pages_before = (
                list(self.page.context.pages)
                if hasattr(self.page, "context") and self.page.context is not None
                else []
            )
            try:
                self.page.keyboard.press(key_name)
            except Exception as exc:
                trap = TrapSignal(
                    trap_type=TrapType.EXECUTION_ERROR,
                    reason=f"Keyboard press '{key_name}' failed: {exc}",
                    failed_instruction=format_instruction(inst),
                    frame_id=self.frame_id,
                )
                return trap, None, False
            new_tab_url = self._follow_new_tab_if_opened(ctx_pages_before)
            if key_name.lower() in COMMIT_KEYS:
                self._pending_commits.clear()
            outcome_note = f"OK (pressed -> switched to new tab {new_tab_url})" if new_tab_url else "OK"
            entry = LedgerEntry(
                step_idx=self.step_idx,
                frame_id=self.frame_id,
                opcode=op,
                semantic_target="keyboard",
                arg_summary=f'key="{key_name}"',
                outcome=outcome_note,
            )
            return None, entry, True

        if op == "OP_SCROLL":
            direction = (inst.arg_str or "down").lower()
            pixels = abs(inst.arg_int or 300)
            delta_y = pixels if direction == "down" else -pixels
            self.page.evaluate(f"window.scrollBy(0, {delta_y})")
            entry = LedgerEntry(
                step_idx=self.step_idx,
                frame_id=self.frame_id,
                opcode=op,
                semantic_target="viewport",
                arg_summary=f"{direction} {pixels}px",
                outcome="OK",
            )
            return None, entry, True

        # Slot-targeted DOM mutations
        slot, trap = self._resolve_slot(inst, require_enabled=True)
        if trap is not None:
            entry = LedgerEntry(
                step_idx=self.step_idx,
                frame_id=self.frame_id,
                opcode=op,
                semantic_target=self._semantic_label(slot) or f"#{inst.slot_id}",
                arg_summary=inst.arg_str or "",
                outcome=trap.trap_type.value,
            )
            return trap, entry, False
        assert slot is not None
        locator = self.page.locator(slot.dom_selector).first

        try:
            if op == "OP_CLICK":
                ctx_pages_before = (
                    list(self.page.context.pages)
                    if hasattr(self.page, "context") and self.page.context is not None
                    else []
                )
                locator.click(timeout=2000)
                # A click inside the same form (or the same container) delivers the pending value.
                for key in list(self._pending_commits):
                    target = self._pending_commits[key]
                    if (target.form_owner and target.form_owner == slot.form_owner) or (
                        target.container_key and target.container_key == slot.container_key
                    ):
                        del self._pending_commits[key]
                new_tab_url = self._follow_new_tab_if_opened(ctx_pages_before)
                outcome_note = (
                    f"OK (clicked -> switched to new tab {new_tab_url})"
                    if new_tab_url
                    else "OK (clicked)"
                )
                entry = LedgerEntry(
                    step_idx=self.step_idx,
                    frame_id=self.frame_id,
                    opcode=op,
                    semantic_target=self._semantic_label(slot),
                    arg_summary="",
                    outcome=outcome_note,
                )
                return None, entry, True

            if op in ("OP_TYPE", "OP_CLEAR_AND_TYPE"):
                text = inst.arg_str or ""
                if not slot.editable and op == "OP_CLEAR_AND_TYPE":
                    # Real sites expose "search" as a button/dialog trigger; typing can only work after
                    # a click reveals the actual input. Capability says which case this is — no copy matching.
                    trap = TrapSignal(
                        trap_type=TrapType.ELEMENT_NOT_EDITABLE,
                        reason=(
                            f'#{slot.slot_id} ([{slot.role}] "{slot.name}") is not a text field; '
                            f"clicking it first is the only way to reach the editable control"
                        ),
                        failed_instruction=format_instruction(inst),
                        frame_id=self.frame_id,
                        repair=f"OP_CLICK #{slot.slot_id}",
                    )
                    entry = LedgerEntry(
                        step_idx=self.step_idx,
                        frame_id=self.frame_id,
                        opcode=op,
                        semantic_target=self._semantic_label(slot),
                        arg_summary=f'text="{text}"',
                        outcome=TrapType.ELEMENT_NOT_EDITABLE.value,
                    )
                    return trap, entry, False
                if op == "OP_CLEAR_AND_TYPE":
                    locator.fill(text, timeout=2000)
                else:
                    locator.click(timeout=2000)
                    locator.type(text, timeout=2000)
                # Refresh live value on the cached slot node so subsequent OP_ASSERT_VALUE
                # inside the same multi-instruction burst sees the updated value immediately
                slot.value = text
                commit_note = ""
                if inst.commit == "enter":
                    ctx_pages_before = (
                        list(self.page.context.pages)
                        if hasattr(self.page, "context") and self.page.context is not None
                        else []
                    )
                    self.page.keyboard.press("Enter")
                    new_tab_url = self._follow_new_tab_if_opened(ctx_pages_before)
                    self._pending_commits.pop(slot.form_owner or f"#{slot.slot_id}", None)
                    commit_note = (
                        f", committed=enter -> switched to new tab {new_tab_url}"
                        if new_tab_url
                        else ", committed=enter"
                    )
                elif slot.submits_on_enter:
                    if inst.commit == "none":
                        commit_note = ", held (commit=none)"
                    else:
                        # Enter would submit here; the program has not committed the value yet.
                        # Record the obligation and let OP_HALT_DONE / a submit click discharge it.
                        self._pending_commits[slot.form_owner or f"#{slot.slot_id}"] = slot
                        commit_note = ", uncommitted"
                entry = LedgerEntry(
                    step_idx=self.step_idx,
                    frame_id=self.frame_id,
                    opcode=op,
                    semantic_target=self._semantic_label(slot),
                    arg_summary=f'text="{text}"',
                    outcome=f'OK (val="{text}"{commit_note})',
                )
                return None, entry, True

            if op == "OP_SELECT":
                option_text = inst.arg_str or ""
                try:
                    locator.select_option(label=option_text, timeout=2000)
                except Exception:
                    locator.select_option(value=option_text, timeout=2000)
                slot.value = option_text
                entry = LedgerEntry(
                    step_idx=self.step_idx,
                    frame_id=self.frame_id,
                    opcode=op,
                    semantic_target=self._semantic_label(slot),
                    arg_summary=f'option="{option_text}"',
                    outcome=f'OK (selected="{option_text}")',
                )
                return None, entry, True

            if op == "OP_CHECK":
                locator.check(timeout=2000)
                if "checked" not in slot.states:
                    slot.states.append("checked")
                entry = LedgerEntry(
                    step_idx=self.step_idx,
                    frame_id=self.frame_id,
                    opcode=op,
                    semantic_target=self._semantic_label(slot),
                    arg_summary="",
                    outcome="OK (checked)",
                )
                return None, entry, True

            if op == "OP_UNCHECK":
                locator.uncheck(timeout=2000)
                if "checked" in slot.states:
                    slot.states.remove("checked")
                entry = LedgerEntry(
                    step_idx=self.step_idx,
                    frame_id=self.frame_id,
                    opcode=op,
                    semantic_target=self._semantic_label(slot),
                    arg_summary="",
                    outcome="OK (unchecked)",
                )
                return None, entry, True

        except Exception as exc:
            # Typing into something that is not a text field is a capability violation, not a crash:
            # a click is the generic way to reach the control such a slot hides behind it.
            if op in ("OP_TYPE", "OP_CLEAR_AND_TYPE") and not slot.editable:
                trap = TrapSignal(
                    trap_type=TrapType.ELEMENT_NOT_EDITABLE,
                    reason=(
                        f'#{slot.slot_id} ([{slot.role}] "{slot.name}") is not a text field '
                        f"(editable=False); click it first to reach the editable control"
                    ),
                    failed_instruction=format_instruction(inst),
                    frame_id=self.frame_id,
                    repair=f"OP_CLICK #{slot.slot_id}",
                )
            else:
                trap = TrapSignal(
                    trap_type=TrapType.EXECUTION_ERROR,
                    reason=f"Playwright execution error on {self._semantic_label(slot)}: {exc}",
                    failed_instruction=format_instruction(inst),
                    frame_id=self.frame_id,
                )
            entry = LedgerEntry(
                step_idx=self.step_idx,
                frame_id=self.frame_id,
                opcode=op,
                semantic_target=self._semantic_label(slot),
                arg_summary=inst.arg_str or "",
                outcome=trap.trap_type.value,
            )
            return trap, entry, False

        trap = TrapSignal(
            trap_type=TrapType.ILLEGAL_INSTRUCTION,
            reason=f"Unhandled opcode {op}",
            failed_instruction=format_instruction(inst),
            frame_id=self.frame_id,
        )
        return trap, None, False
