"""Real-Web Task Harness: run goals against live sites, verified by declarative success predicates.

Why predicates instead of gold programs:
- A live page's slot numbering and copy change between visits, so "exact gold program" scoring
  cannot be used off-line from mocks. What is stable is the *outcome*: the URL moved to the search
  route, a named control appeared, an input became editable, a dialog closed, a named text showed up.
- Predicates keep the harness honest: nothing about a site is hardcoded into the VM, and the same
  task file can be replayed later (headed or headless, login or not) without editing gold data.

A task is: page URL -> natural-language goal -> success predicate. Rollout is the same driver loop
used by the cockpit: GoalSpec binds registers, traps carrying a repair are applied explicitly, and
`OP_HALT_DONE` is accepted only when the halt predicate holds.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .goal_spec import GoalSpec
from .types import PageSnapshot, TrapSignal, TrapType, VMStatus
from .vm import BrowserMicroVM


@dataclass
class SuccessCheck:
    """Declarative post-condition. Evaluated on the frame the run ended in."""

    kind: str  # "url_contains" | "url_matches" | "slot_named" | "title_contains"
    #           | "editable_appeared" | "text_visible"
    value: str = ""
    # `editable_appeared` compares the final frame against the frame the task started in.
    baseline_editable: int = 0


@dataclass
class RealTask:
    task_id: str
    site: str  # category label, e.g. "video" / "forum" / "blog" / "product"
    start_url: str
    goal: str
    success: SuccessCheck
    max_frames: int = 4
    max_new_tokens: int = 192
    note: str = ""


@dataclass
class TaskResult:
    task_id: str
    site: str
    start_url: str
    goal: str
    passed: bool
    reason: str
    final_url: str = ""
    frames: List[Dict[str, Any]] = field(default_factory=list)
    elapsed_s: float = 0.0


def check_success(check: SuccessCheck, snap: Optional[PageSnapshot], url: str = "") -> Tuple[bool, str]:
    if snap is None:
        return False, "no snapshot"
    if check.kind == "url_contains":
        ok = check.value.lower() in (snap.url or url).lower()
        return ok, f"url {'contains' if ok else 'does not contain'} {check.value!r} ({snap.url})"
    if check.kind == "url_matches":
        final = snap.url or url
        ok = re.search(check.value, final) is not None
        return ok, f"url {'matches' if ok else 'does not match'} {check.value!r} ({final})"
    if check.kind == "slot_named":
        ok = any(check.value.lower() in s.name.lower() for s in snap.slots)
        return ok, f"slot named {check.value!r} {'found' if ok else 'not found'}"
    if check.kind == "title_contains":
        ok = check.value.lower() in (snap.title or "").lower()
        return ok, f"title {'contains' if ok else 'does not contain'} {check.value!r} ({snap.title})"
    if check.kind == "editable_appeared":
        n = sum(1 for s in snap.slots if s.editable)
        ok = n > check.baseline_editable
        return ok, f"editable controls {check.baseline_editable} -> {n}"
    if check.kind == "text_visible":
        hay = " ".join([snap.title, *snap.alerts_or_toasts, *(s.name for s in snap.slots)]).lower()
        ok = check.value.lower() in hay
        return ok, f"text {check.value!r} {'visible' if ok else 'not visible'}"
    return False, f"unknown success kind {check.kind!r}"


def _can_retry(trap: Optional[TrapSignal], frame_step: int, max_frames: int) -> bool:
    """Whether the next frame may retry after this trap.

    A trap that left the page untouched (failed guard, bad slot id, unparseable program) is a
    fault the ledger now describes, and the next frame is where that description pays off.
    `OP_TRAP_ESCALATE` is the model's own decision, so retrying would only nag it.
    """
    if trap is None or trap.trap_type == TrapType.MODEL_ESCALATE:
        return False
    return frame_step < max_frames


def run_real_task(
    task: RealTask,
    page: Any,
    engine: Any,
    screenshot_dir: Optional[Any] = None,
) -> TaskResult:
    """Drive one task on an already-navigated page and verify it by predicate."""
    t0 = time.perf_counter()
    frames: List[Dict[str, Any]] = []

    spec = GoalSpec.compile(task.goal, max_frames=task.max_frames)
    vm = BrowserMicroVM(page=page, goal=task.goal)
    vm.observe()
    spec.bind(vm.registers)
    start_url = vm.curr_snapshot.url if vm.curr_snapshot else task.start_url
    task.success.baseline_editable = (
        sum(1 for s in vm.curr_snapshot.slots if s.editable) if vm.curr_snapshot else 0
    )

    halt_reason = ""
    prev_program = ""
    for frame_step in range(1, task.max_frames + 1):
        assert vm.curr_snapshot is not None
        snap = vm.curr_snapshot
        ctx = vm.compile_markov_context()
        gen = engine.compile(
            markov_context=ctx,
            max_slot_id=max(0, len(snap.slots) - 1),
            mode="grpo_zero_shot",
            constrain_slots=True,
            max_new_tokens=task.max_new_tokens,
        )
        program_text, lat_ms = gen.text, gen.latency_ms
        res = vm.execute_program(program_text)

        repair_used = None
        if res.status == VMStatus.TRAPPED and res.trap is not None:
            # `resume_program` carries the repair plus whatever the program still owed us; a trap
            # whose repair has no tail (e.g. a pure precondition fix) only exposes `repair`.
            repair_used = res.trap.resume_program or res.trap.repair
            if repair_used:
                if vm.ledger and vm.ledger[-1].outcome == res.trap.trap_type.value:
                    vm.ledger.pop()
                    vm.step_idx = max(0, vm.step_idx - 1)
                res = vm.execute_program(repair_used)

        frames.append(
            {
                "frame": frame_step,
                "program": program_text,
                "repair": repair_used,
                "status": res.status.value,
                "trap": f"{res.trap.trap_type.value}: {res.trap.reason}" if res.trap else None,
                "ledger": [e.to_ledger_line().strip() for e in res.ledger_entries],
                "url": vm.curr_snapshot.url if vm.curr_snapshot else "",
                "latency_ms": round(lat_ms, 1),
                "new_tokens": gen.new_tokens,
                # Distinguishes "the model wrote broken assembly" from "we cut it off".
                "truncated": gen.hit_token_limit,
            }
        )

        if res.status == VMStatus.HALTED_DONE:
            verdict = spec.halt.evaluate(
                frame_step=frame_step,
                diff=res.dom_diff,
                snapshot=res.snapshot,
                initial_url=start_url,
            )
            if not verdict.accepted:
                vm.resume_after_deferred_halt(verdict.reason)
                halt_reason = f"halt deferred: {verdict.reason}"
                continue
            # The task's own post-condition outranks the model's claim of being done: on a live
            # site "done" is a factual statement about the page, not a matter of the model's mood.
            met, why = check_success(task.success, res.snapshot, vm.page.url)
            if not met and frame_step < task.max_frames:
                vm.resume_after_deferred_halt(f"task predicate unmet: {why}")
                halt_reason = f"halt deferred: {why}"
                continue
            halt_reason = "halted"
            break
        if res.status == VMStatus.TRAPPED:
            halt_reason = f"trapped: {res.trap.trap_type.value if res.trap else 'unknown'}"
            if not _can_retry(res.trap, frame_step, task.max_frames):
                break
            if program_text == prev_program:
                # A trap that mutated nothing leaves the frame identical, so an identical program
                # is guaranteed to fail the same way; spending the rest of the budget proves it.
                halt_reason += " (identical program repeated)"
                break
            prev_program = program_text
            continue
        halt_reason = "frame budget"

    final_snap = vm.curr_snapshot
    passed, reason = check_success(task.success, final_snap, vm.page.url)
    out = TaskResult(
        task_id=task.task_id,
        site=task.site,
        start_url=start_url,
        goal=task.goal,
        passed=passed,
        reason=f"{reason} | {halt_reason}",
        final_url=(final_snap.url if final_snap else ""),
        frames=frames,
        elapsed_s=round(time.perf_counter() - t0, 1),
    )
    if screenshot_dir is not None:
        try:
            page.screenshot(path=str(screenshot_dir / f"{task.task_id}.png"))
        except Exception:
            pass
    return out

