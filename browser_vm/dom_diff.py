"""DOM Diff Calculator between Frame t-1 and Frame t.

Computes [3. DOM_DIFF_HINT] so the tiny System-1 model immediately sees:
- Newly opened modals/dialogs or newly rendered dropdown/search results (`[+NEW]`)
- Mutated input values, checkbox states, or disabled->enabled transitions (`[~MOD]`)
- Disappeared elements or closed modals
without ever needing to compare two full AXTree snapshots in its attention window.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from .types import DomDiffResult, PageSnapshot, SlotNode


def compute_dom_diff(
    prev: Optional[PageSnapshot], curr: PageSnapshot
) -> DomDiffResult:
    """Compute semantic diff between `prev` snapshot (frame t-1) and `curr` snapshot (frame t)."""
    if prev is None:
        return DomDiffResult(
            url_changed=False,
            old_url=curr.url,
            new_url=curr.url,
            modal_opened=curr.active_Modal_or_dialog,
            modal_closed=None,
            added_slots=[],
            removed_keys=[],
            modified_slots=[],
            new_toasts=list(curr.alerts_or_toasts),
        )

    url_changed = prev.url != curr.url
    modal_opened: Optional[str] = None
    modal_closed: Optional[str] = None

    if prev.active_Modal_or_dialog != curr.active_Modal_or_dialog:
        if curr.active_Modal_or_dialog:
            modal_opened = curr.active_Modal_or_dialog
        if prev.active_Modal_or_dialog and not curr.active_Modal_or_dialog:
            modal_closed = prev.active_Modal_or_dialog

    prev_by_key: Dict[str, List[SlotNode]] = {}
    for s in prev.slots:
        prev_by_key.setdefault(s.backend_key, []).append(s)

    curr_by_key: Dict[str, List[SlotNode]] = {}
    for s in curr.slots:
        curr_by_key.setdefault(s.backend_key, []).append(s)

    added_slots: List[SlotNode] = []
    modified_slots: List[Tuple[SlotNode, str]] = []
    removed_keys: List[str] = []

    for key, curr_list in curr_by_key.items():
        prev_list = prev_by_key.get(key, [])
        for idx, curr_slot in enumerate(curr_list):
            if idx >= len(prev_list):
                added_slots.append(curr_slot)
            else:
                prev_slot = prev_list[idx]
                changes: List[str] = []
                if prev_slot.value != curr_slot.value:
                    changes.append(f"val: '{prev_slot.value}'->'{curr_slot.value}'")
                prev_states = set(prev_slot.states) - {"focused"}
                curr_states = set(curr_slot.states) - {"focused"}
                if prev_states != curr_states:
                    added_st = sorted(curr_states - prev_states)
                    rem_st = sorted(prev_states - curr_states)
                    if added_st:
                        changes.append(f"+state:{','.join(added_st)}")
                    if rem_st:
                        changes.append(f"-state:{','.join(rem_st)}")
                if changes:
                    modified_slots.append((curr_slot, "; ".join(changes)))

    for key, prev_list in prev_by_key.items():
        curr_list = curr_by_key.get(key, [])
        if len(curr_list) < len(prev_list):
            sample = prev_list[0]
            removed_keys.append(f'[{sample.role}] "{sample.name}"')

    prev_toasts = set(prev.alerts_or_toasts)
    new_toasts = [t for t in curr.alerts_or_toasts if t not in prev_toasts]

    return DomDiffResult(
        url_changed=url_changed,
        old_url=prev.url,
        new_url=curr.url,
        modal_opened=modal_opened,
        modal_closed=modal_closed,
        added_slots=added_slots,
        removed_keys=removed_keys,
        modified_slots=modified_slots,
        new_toasts=new_toasts,
    )
