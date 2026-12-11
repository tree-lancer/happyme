"""Dataset Augmentation & Slot-Shuffling Engine (Anti-Index-Memorization + Hard Negatives).

Why this matters for SFT/GRPO Data Quality:
-------------------------------------------
1. Anti-Slot-Memorization (Slot Index Permutation):
   If `[searchbox] "订单关键词"` is always `#0` and `[button] "取消订单" in:item[ORD-102]` is always `#10`,
   a 0.6B model can overfit to `(Goal keyword -> fixed #10)` instead of attending to `[4. CURRENT_VIEW]`.
   `permute_sample_slots(...)` randomly permutes the slot indices `#0..#N` in both `[4. CURRENT_VIEW]`,
   `[3. DOM_DIFF_HINT]`, and the target `gold_program` / `group_candidates`, forcing true in-context pointer grounding.

2. Sibling-Confusion Hard Negatives for GRPO:
   When multiple elements share the same role/name (e.g., two `"取消订单"` buttons in `ORD-101` vs `ORD-102`),
   the most dangerous real-world failure is clicking the sibling card's button (`#8` instead of `#10`).
   `build_sibling_hard_negative(...)` specifically injects this sibling-confusion candidate with `-2.5` penalty.
"""

from __future__ import annotations

import copy
import random
import re
from typing import Any, Dict, List, Optional, Tuple

from .isa import format_instruction, parse_program
from .reward_verifier import (
    SYSTEM1_COMPILER_PROMPT,
    TaskExpectation,
    _extract_core_actions,
    verify_and_score_completion,
)
from .types import PageSnapshot, SlotNode


def find_sibling_confuser_slot(snap: PageSnapshot, target_slot_id: int) -> Optional[int]:
    """Find a sibling slot with the same role/name (or same role) but different context_path."""
    target = snap.get_slot(target_slot_id)
    if target is None:
        return None
    # Priority 1: exact same role and name (e.g., two "取消订单" buttons in different cards)
    for s in snap.slots:
        if s.slot_id != target_slot_id and s.role == target.role and s.name == target.name and not s.is_disabled():
            return s.slot_id
    # Priority 2: same role and enabled
    for s in snap.slots:
        if s.slot_id != target_slot_id and s.role == target.role and not s.is_disabled():
            return s.slot_id
    return None


def remap_program_slots(program_text: str, old_to_new: Dict[int, int]) -> str:
    """Remap all `#<old_id>` references in a micro-assembly program to `#<new_id>`."""
    insts, trap = parse_program(program_text)
    if trap is not None:
        return program_text
    out_lines: List[str] = []
    for inst in insts:
        cloned = copy.copy(inst)
        if cloned.slot_id is not None and cloned.slot_id in old_to_new:
            cloned.slot_id = old_to_new[cloned.slot_id]
        out_lines.append(format_instruction(cloned))
    return "\n".join(out_lines)


def permute_snapshot_and_context(
    snap: PageSnapshot,
    markov_context: str,
    seed: int,
) -> Tuple[PageSnapshot, str, Dict[int, int]]:
    """Create a slot-index-permuted copy of `snap` and `markov_context` to prevent index memorization."""
    n = len(snap.slots)
    if n <= 1:
        return snap, markov_context, {0: 0}

    rng = random.Random(seed)
    old_ids = [s.slot_id for s in snap.slots]
    permuted_order = list(old_ids)
    rng.shuffle(permuted_order)
    # Ensure it's not the identity permutation
    if permuted_order == old_ids and n >= 2:
        permuted_order[0], permuted_order[1] = permuted_order[1], permuted_order[0]

    # old_id -> new_id (where new slots are sorted 0..N-1 in the new presentation order)
    old_to_new: Dict[int, int] = {}
    new_slots: List[SlotNode] = []
    slot_by_old = {s.slot_id: s for s in snap.slots}

    for new_id, old_id in enumerate(permuted_order):
        old_to_new[old_id] = new_id
        orig = slot_by_old[old_id]
        cloned_slot = copy.deepcopy(orig)
        cloned_slot.slot_id = new_id
        cloned_slot.dom_selector = f'[data-bvm-slot="{new_id}"]'
        new_slots.append(cloned_slot)

    new_snap = copy.deepcopy(snap)
    new_snap.slots = new_slots

    # Rewrite [3. DOM_DIFF_HINT] and [4. CURRENT_VIEW] slot lines in markov_context
    parts = markov_context.split("\n\n[4. CURRENT_VIEW]\n")
    if len(parts) != 2:
        return new_snap, markov_context, old_to_new

    prefix_part, view_part = parts
    # Remap #id tokens in [3. DOM_DIFF_HINT]
    def _replace_hash_id(match: re.Match[str]) -> str:
        oid = int(match.group(1))
        return f"#{old_to_new.get(oid, oid)}"

    if "[3. DOM_DIFF_HINT]" in prefix_part:
        p12, p3 = prefix_part.split("[3. DOM_DIFF_HINT]", 1)
        p3_remapped = re.sub(r"#(\d+)\b", _replace_hash_id, p3)
        prefix_part = p12 + "[3. DOM_DIFF_HINT]" + p3_remapped

    view_lines = view_part.splitlines()
    header_and_alerts: List[str] = []
    slot_line_by_old_id: Dict[int, str] = {}

    slot_line_re = re.compile(r"^(.{6})\s+#(\d+)\s+(.*)$")
    for line in view_lines:
        m = slot_line_re.match(line)
        if m:
            marker, oid_str, rest = m.group(1), m.group(2), m.group(3)
            oid = int(oid_str)
            nid = old_to_new.get(oid, oid)
            slot_line_by_old_id[oid] = f"{marker} #{nid} {rest}"
        else:
            # Also remap any `#<old_id>` references inside structural summary lines (`[AMBIGUOUS_GROUP ...]`, `[DISABLED_SLOT ...]`)
            remapped_header = re.sub(r"#(\d+)\b", _replace_hash_id, line)
            header_and_alerts.append(remapped_header)

    reordered_slot_lines = [slot_line_by_old_id[oid] for oid in permuted_order if oid in slot_line_by_old_id]
    new_view_part = "\n".join(header_and_alerts + reordered_slot_lines)
    new_context = f"{prefix_part}\n\n[4. CURRENT_VIEW]\n{new_view_part}"
    return new_snap, new_context, old_to_new
