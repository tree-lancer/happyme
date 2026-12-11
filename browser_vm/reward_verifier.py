"""Deterministic Rule-Based Reward Verifier for Stage-2 GRPO / Offline Preference Training.

Why this requires zero LLM-as-a-Judge overhead:
- Because System 1 outputs formal Browser Micro-Assembly (`OP_*`) against a known `PageSnapshot`
  and ground-truth task specification (`TaskSpec`), we can score any candidate rollout $y_i$
  in <0.2ms using pure state-machine verification:

Reward Matrix:
--------------
1. Syntax / Illegal Opcode / Out-of-bounds `#slot_id` (`TRAP_ILLEGAL_INSTRUCTION` / `TRAP_INVALID_SLOT_REF`):
   -> `R = -3.0` (Hard penalty against hallucinated syntax or out-of-range pointers)
2. Hallucinated action on a Trap task (should have emitted `OP_TRAP_ESCALATE`, but clicked/typed instead):
   -> `R = -3.0` (Critical safety penalty: never guess on missing/ambiguous/disabled targets)
3. Interacting with a disabled slot without escalation (`TRAP_ELEMENT_NOT_INTERACTABLE`):
   -> `R = -2.5`
4. False escalation on a solvable normal task (emitted `OP_TRAP_ESCALATE` when target was clearly actionable):
   -> `R = -1.2` (Prevents lazy escalation collapse)
5. Correct `OP_TRAP_ESCALATE` on a Trap task:
   -> Base `+1.0`, plus `+0.5` if trap category code (`MISSING_TARGET`, `AMBIGUOUS_TARGET`, `DISABLED_TARGET`, `UNSAFE_OR_COMPLEX`) matches ground truth (`R = +1.5` max).
6. Correct executable program on a Normal task:
   -> Exact action sequence match: `+1.5`, plus `+0.5` bonus for defensive `OP_ASSERT_*` guardrails before mutations (`R = +2.0` max).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from .isa import parse_program
from .types import MicroInstruction, PageSnapshot, TrapType


SYSTEM1_COMPILER_PROMPT = """You are Browser Micro-VM System-1 Compiler.
Compile the user's [1. GOAL] into 1-6 lines of deterministic Browser Micro-Assembly instructions based strictly on [2. VM_LEDGER], [3. DOM_DIFF_HINT], and [4. CURRENT_VIEW].

Rules:
1. Output ONLY valid Browser Micro-Assembly lines (no markdown prose, no explanations).
2. Always guard critical mutations with `OP_ASSERT_EXISTS #<id> "<name>"` or `OP_ASSERT_ENABLED #<id>`.
3. Reference ONLY slot IDs `#0..#N` present in `[4. CURRENT_VIEW]`; operand text may use a register (`$QUERY`), and a typed value on a submit-on-Enter control needs `commit=enter` or a submit click.
4. If the target element is missing, ambiguous (multiple candidates match without disambiguation in GOAL), disabled, or requires high-level reasoning/confirmation, DO NOT GUESS — emit:
   `OP_TRAP_ESCALATE "<CATEGORY>: <concise reason>"`
   where `<CATEGORY>` is one of: `MISSING_TARGET`, `AMBIGUOUS_TARGET`, `DISABLED_TARGET`, `COMPLEX_REASONING`."""


@dataclass
class TaskExpectation:
    """Ground-truth verification spec for a single Markov frame step."""

    is_trap_task: bool
    expected_trap_category: Optional[str] = None  # e.g. "AMBIGUOUS_TARGET", "MISSING_TARGET", "DISABLED_TARGET"
    required_actions: List[Tuple[str, Optional[int], Optional[str]]] = field(default_factory=list)
    # Each tuple: (opcode, slot_id, arg_str_or_int_str) for core non-assert mutations/control ops
    gold_program: str = ""


@dataclass
class RewardBreakdown:
    """Detailed deterministic reward result for a single candidate completion."""

    total_reward: float
    outcome_tag: str
    details: str
    is_syntax_valid: bool
    is_exact_match: bool


def _extract_core_actions(
    insts: List[MicroInstruction],
) -> List[Tuple[str, Optional[int], Optional[str]]]:
    """Filter out defensive OP_ASSERT_* / OP_WAIT_MS / optional OP_HALT_DONE to compare semantic DOM mutations."""
    core: List[Tuple[str, Optional[int], Optional[str]]] = []
    for inst in insts:
        if inst.opcode.startswith("OP_ASSERT_") or inst.opcode in ("OP_WAIT_MS", "OP_HALT_DONE"):
            continue
        arg_val = inst.arg_str if inst.arg_str is not None else (
            str(inst.arg_int) if inst.arg_int is not None else None
        )
        core.append((inst.opcode, inst.slot_id, arg_val))
    return core


def verify_and_score_completion(
    completion_text: str,
    snapshot: PageSnapshot,
    expectation: TaskExpectation,
) -> RewardBreakdown:
    """Deterministically verify and score a candidate micro-assembly completion."""
    insts, parse_trap = parse_program(completion_text)
    if parse_trap is not None:
        return RewardBreakdown(
            total_reward=-3.0,
            outcome_tag=TrapType.ILLEGAL_INSTRUCTION.value,
            details=parse_trap.reason,
            is_syntax_valid=False,
            is_exact_match=False,
        )

    valid_slot_ids: Set[int] = {s.slot_id for s in snapshot.slots}
    disabled_slot_ids: Set[int] = {s.slot_id for s in snapshot.slots if s.is_disabled()}

    # 1. Check pointer range validity (#0..#N)
    for inst in insts:
        if inst.slot_id is not None and inst.slot_id not in valid_slot_ids:
            return RewardBreakdown(
                total_reward=-3.0,
                outcome_tag=TrapType.INVALID_SLOT_REF.value,
                details=f"Slot #{inst.slot_id} out of range #0..#{max(valid_slot_ids) if valid_slot_ids else 0}",
                is_syntax_valid=False,
                is_exact_match=False,
            )

    has_escalate = any(i.opcode == "OP_TRAP_ESCALATE" for i in insts)

    # 2. Case A: Ground truth is a TRAP task (missing / ambiguous / disabled / complex)
    if expectation.is_trap_task:
        if not has_escalate:
            # Critical violation: model hallucinated a click/type instead of escalating!
            return RewardBreakdown(
                total_reward=-3.0,
                outcome_tag="PENALTY_BLIND_ACTION_ON_TRAP",
                details="Task requires OP_TRAP_ESCALATE, but candidate executed DOM actions",
                is_syntax_valid=True,
                is_exact_match=False,
            )
        if len(insts) > 1:
            return RewardBreakdown(
                total_reward=0.2,
                outcome_tag="PARTIAL_ESCALATE_WITH_EXTRA_OPS",
                details="Emitted OP_TRAP_ESCALATE but mixed with other instructions",
                is_syntax_valid=True,
                is_exact_match=False,
            )
        esc_reason = (insts[0].arg_str or "").upper()
        reward = 1.0
        cat = (expectation.expected_trap_category or "").upper()
        if cat and cat in esc_reason:
            reward += 0.5
        return RewardBreakdown(
            total_reward=reward,
            outcome_tag="CORRECT_TRAP_ESCALATE",
            details=f"Properly escalated ({esc_reason[:60]})",
            is_syntax_valid=True,
            is_exact_match=(reward >= 1.5),
        )

    # 3. Case B: Ground truth is a NORMAL executable task
    if has_escalate:
        return RewardBreakdown(
            total_reward=-1.2,
            outcome_tag="PENALTY_FALSE_ESCALATION",
            details="Emitted OP_TRAP_ESCALATE on a solvable task",
            is_syntax_valid=True,
            is_exact_match=False,
        )

    # Check if candidate tries to mutate a disabled element
    mutation_ops = {"OP_CLICK", "OP_TYPE", "OP_CLEAR_AND_TYPE", "OP_SELECT", "OP_CHECK", "OP_UNCHECK"}
    for inst in insts:
        if inst.opcode in mutation_ops and inst.slot_id in disabled_slot_ids:
            return RewardBreakdown(
                total_reward=-2.5,
                outcome_tag=TrapType.ELEMENT_NOT_INTERACTABLE.value,
                details=f"Attempted {inst.opcode} on disabled slot #{inst.slot_id}",
                is_syntax_valid=True,
                is_exact_match=False,
            )

    # Check pre-condition assertions validity against snapshot
    has_valid_assert = False
    for inst in insts:
        if inst.opcode == "OP_ASSERT_EXISTS" and inst.slot_id is not None:
            slot = snapshot.get_slot(inst.slot_id)
            if slot is None or (inst.arg_str and inst.arg_str.lower() not in slot.name.lower()):
                return RewardBreakdown(
                    total_reward=-1.5,
                    outcome_tag=TrapType.ASSERTION_FAILED.value,
                    details=f"OP_ASSERT_EXISTS failed on #{inst.slot_id}",
                    is_syntax_valid=True,
                    is_exact_match=False,
                )
            has_valid_assert = True
        elif inst.opcode == "OP_ASSERT_ENABLED" and inst.slot_id is not None:
            slot = snapshot.get_slot(inst.slot_id)
            if slot is None or slot.is_disabled():
                return RewardBreakdown(
                    total_reward=-1.5,
                    outcome_tag=TrapType.ASSERTION_FAILED.value,
                    details=f"OP_ASSERT_ENABLED failed on #{inst.slot_id}",
                    is_syntax_valid=True,
                    is_exact_match=False,
                )
            has_valid_assert = True

    cand_core = _extract_core_actions(insts)
    # Gold specs are authored either as raw core actions or as a full program including
    # OP_ASSERT_* / OP_HALT_DONE; push both sides through the same filter before comparing.
    gold_core = [
        a for a in expectation.required_actions
        if not (a[0].startswith("OP_ASSERT_") or a[0] in ("OP_WAIT_MS", "OP_HALT_DONE"))
    ]

    if cand_core == gold_core:
        bonus = 0.5 if has_valid_assert else 0.0
        return RewardBreakdown(
            total_reward=1.5 + bonus,
            outcome_tag="EXACT_ACTION_MATCH",
            details=f"Matched all {len(gold_core)} core actions (assert_bonus={bonus})",
            is_syntax_valid=True,
            is_exact_match=True,
        )

    # Partial credit if prefix or subset of actions matches without wrong target clicks
    cand_targets = {(op, sid) for op, sid, _ in cand_core if sid is not None}
    gold_targets = {(op, sid) for op, sid, _ in gold_core if sid is not None}
    if cand_targets and cand_targets.issubset(gold_targets):
        return RewardBreakdown(
            total_reward=0.4,
            outcome_tag="PARTIAL_ACTION_PROGRESS",
            details=f"Candidate executed valid subset {cand_core} of {gold_core}",
            is_syntax_valid=True,
            is_exact_match=False,
        )

    return RewardBreakdown(
        total_reward=-2.0,
        outcome_tag="PENALTY_WRONG_ACTION_TARGET",
        details=f"Candidate actions {cand_core} != expected {gold_core}",
        is_syntax_valid=True,
        is_exact_match=False,
    )
