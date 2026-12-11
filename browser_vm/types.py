"""Core data structures for Browser Micro-VM."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple


# Slot names the perception layer synthesizes when a control exposes no human-authored label.
# They describe an affordance ("an icon button exists here"), never a user-recognisable target,
# so they are excluded from ambiguity reporting and from goal-matching heuristics.
GENERIC_SLOT_NAMES = frozenset({"图标按钮", "按钮", "输入框", "搜索框", "下拉选择"})


class TrapType(str, Enum):
    """Types of deterministic state-machine traps (interrupts to System 2)."""

    NONE = "NONE"
    # Model-initiated explicit escalation when target is missing, ambiguous, or requires System 2 reasoning
    MODEL_ESCALATE = "TRAP_MODEL_ESCALATE"
    # Pre-condition assertion failure before action execution
    ASSERTION_FAILED = "TRAP_ASSERTION_FAILED"
    # Out-of-bounds or non-existent slot reference (#id not in current PageSnapshot)
    INVALID_SLOT_REF = "TRAP_INVALID_SLOT_REF"
    # Target element is disabled, hidden, or detached
    ELEMENT_NOT_INTERACTABLE = "TRAP_ELEMENT_NOT_INTERACTABLE"
    # Syntax or operand error in generated micro-assembly
    ILLEGAL_INSTRUCTION = "TRAP_ILLEGAL_INSTRUCTION"
    # Runtime browser/Playwright exception during action execution
    EXECUTION_ERROR = "TRAP_EXECUTION_ERROR"
    # A value was typed into a control whose form submits on Enter but the program never committed it
    # (no OP_PRESS_KEY Enter, no click on a control of the same form, no explicit `commit=` operand).
    UNCOMMITTED_INPUT = "TRAP_UNCOMMITTED_INPUT"
    # Text input targeted a control that is not editable at all (icon button, link, or a fake search
    # field that only opens a dialog). Clicking is the generic way to reveal the real control.
    ELEMENT_NOT_EDITABLE = "TRAP_ELEMENT_NOT_EDITABLE"
    # Instruction referenced a register (`$NAME`) that has no value bound in the VM register file
    UNDEFINED_REGISTER = "TRAP_UNDEFINED_REGISTER"


class VMStatus(str, Enum):
    """Lifecycle status of the Browser Micro-VM."""

    READY = "READY"
    RUNNING = "RUNNING"
    HALTED_DONE = "HALTED_DONE"
    TRAPPED = "TRAPPED"


@dataclass(frozen=True)
class BoundingBox:
    """Normalized geometry in viewport coordinates."""

    x: int
    y: int
    w: int
    h: int

    @property
    def center(self) -> Tuple[int, int]:
        return (self.x + self.w // 2, self.y + self.h // 2)

    def to_compact_str(self) -> str:
        return f"@({self.x},{self.y},{self.w}x{self.h})"


@dataclass
class SlotNode:
    """A normalized interactive or semantic element extracted from the browser AXTree/DOM."""

    slot_id: int  # 0..N sequential index within the current snapshot
    role: str  # Standardized ARIA/AX role: button, textbox, link, combobox, checkbox, tab, etc.
    name: str  # Accessible name / label / visible text (normalized)
    value: str = ""  # Current input value or selected option text
    placeholder: str = ""
    states: List[str] = field(default_factory=list)  # e.g. ["focused", "checked", "expanded", "disabled", "required"]
    bbox: Optional[BoundingBox] = None
    dom_selector: str = ""  # Internal deterministic locator for Playwright execution
    backend_key: str = ""  # Stable semantic fingerprint across frames for DOM_DIFF_HINT
    tag_name: str = ""
    context_path: str = ""  # Enclosing landmark/dialog/heading context (e.g. "dialog[删除确认]" or "form[登录]")
    container_key: str = ""  # Stable fingerprint of the nearest structural container (dialog/region/list/form/...)
    # --- Capability flags: facts read off the DOM itself, never off site copy or the user's wording ---
    editable: bool = False  # Accepts text input (input/textarea/contenteditable/textbox role)
    input_type: str = ""  # Raw HTML `type` attribute for input elements (text/search/number/...)
    form_owner: str = ""  # Stable key of the owning <form>, "" when the control belongs to no form
    submits_on_enter: bool = False  # Per HTML implicit-submission rules Enter would commit this control's value
    in_dialog: bool = False  # Lives inside a currently visible dialog/modal layer

    def is_disabled(self) -> bool:
        return "disabled" in self.states or "readonly" in self.states

    def to_view_line(self, marker: str = " ") -> str:
        """Format as a compact, deterministic single-line entry for [4. CURRENT_VIEW]."""
        state_str = f" [{','.join(self.states)}]" if self.states else ""
        val_str = f' val="{self.value}"' if self.value else ""
        ph_str = f' hint="{self.placeholder}"' if (self.placeholder and not self.value) else ""
        ctx_str = f" in:{self.context_path}" if self.context_path else ""
        bbox_str = f" {self.bbox.to_compact_str()}" if self.bbox else ""
        return f'{marker} #{self.slot_id} [{self.role}] "{self.name}"{val_str}{ph_str}{state_str}{ctx_str}{bbox_str}'


@dataclass
class PageSnapshot:
    """Single-frame normalized perception snapshot."""

    frame_id: int
    url: str
    title: str
    viewport: Tuple[int, int]
    scroll_y: int
    max_scroll_y: int
    slots: List[SlotNode] = field(default_factory=list)
    active_Modal_or_dialog: Optional[str] = None
    active_dialog_signature: str = ""  # Normalized text digest of the top-most dialog; changes when a wizard advances
    alerts_or_toasts: List[str] = field(default_factory=list)

    def get_Duplicate_button_summary(self) -> List[str]:
        """Detect structurally ambiguous controls: same (role, name) siblings inside ONE shared container.

        Deliberately ignores repeated controls spread across different list items (`item[...]`) — that is list
        repetition (a scrollable table of identical "查看详情" buttons), not a disambiguation hazard for the model.
        """
        from collections import defaultdict

        groups: Dict[Tuple[str, str, str], List[SlotNode]] = defaultdict(list)
        for s in self.slots:
            if s.role in ("button", "link", "menuitem") and not s.is_disabled():
                groups[(s.role, s.name, s.container_key)].append(s)
        hints: List[str] = []
        for (role, name, _container_key), nodes in groups.items():
            if not name.strip() or name in GENERIC_SLOT_NAMES:
                continue
            if not 2 <= len(nodes) <= 4:
                continue
            # Require identical context path: same container + same item scope = truly indistinguishable twins
            if len({n.context_path for n in nodes}) != 1:
                continue
            ids_str = ", ".join(f"#{n.slot_id}" for n in nodes)
            hints.append(f'AMBIGUOUS_GROUP [{role}] "{name}" -> {len(nodes)} instances: {ids_str}')
        return hints

    def get_disabled_summary(self) -> List[str]:
        """List disabled slots explicitly so 0.6B models do not miss [disabled] state."""
        return [
            f'DISABLED_SLOT #{s.slot_id} [{s.role}] "{s.name}"'
            for s in self.slots
            if s.is_disabled()
        ]

    def get_slot(self, slot_id: int) -> Optional[SlotNode]:
        if 0 <= slot_id < len(self.slots):
            slot = self.slots[slot_id]
            if slot.slot_id == slot_id:
                return slot
        for s in self.slots:
            if s.slot_id == slot_id:
                return s
        return None


@dataclass
class DomDiffResult:
    """Structured diff between frame t-1 and frame t."""

    url_changed: bool
    old_url: str
    new_url: str
    modal_opened: Optional[str] = None
    modal_closed: Optional[str] = None
    added_slots: List[SlotNode] = field(default_factory=list)
    new_container_slots: List[SlotNode] = field(default_factory=list)  # slots living in a structural container that did not exist before
    removed_keys: List[str] = field(default_factory=list)
    modified_slots: List[Tuple[SlotNode, str]] = field(default_factory=list)  # (new_slot, change_desc)
    new_toasts: List[str] = field(default_factory=list)

    @property
    def added_slot_ids(self) -> set[int]:
        return {s.slot_id for s in self.added_slots}

    @property
    def new_container_slot_ids(self) -> set[int]:
        return {s.slot_id for s in self.new_container_slots}

    @property
    def modified_slot_ids(self) -> set[int]:
        return {s.slot_id for s, _ in self.modified_slots}

    def to_hint_block(self) -> str:
        """Render [3. DOM_DIFF_HINT] for the Markov context window."""
        lines: List[str] = []
        if self.url_changed:
            lines.append(f"- NAVIGATED: {self.old_url} -> {self.new_url}")
        if self.modal_opened:
            lines.append(f'- MODAL_OPENED: "{self.modal_opened}" (focus shifted to modal)')
        if self.modal_closed:
            lines.append(f'- MODAL_CLOSED: "{self.modal_closed}"')
        for toast in self.new_toasts:
            lines.append(f'- TOAST/ALERT: "{toast}"')
        if self.added_slots:
            preview = ", ".join(
                f'#{s.slot_id} [{s.role}] "{s.name}"' for s in self.added_slots[:8]
            )
            more = f" (+{len(self.added_slots) - 8} more)" if len(self.added_slots) > 8 else ""
            lines.append(f"- ADDED_SLOTS ({len(self.added_slots)}): {preview}{more}")
        if self.modified_slots:
            preview = ", ".join(
                f'#{s.slot_id} "{s.name}" ({desc})' for s, desc in self.modified_slots[:6]
            )
            lines.append(f"- CHANGED_SLOTS ({len(self.modified_slots)}): {preview}")
        if self.removed_keys:
            lines.append(f"- REMOVED_ELEMENTS ({len(self.removed_keys)}): {', '.join(self.removed_keys[:5])}")
        if not lines:
            return "- NO_STRUCTURAL_CHANGE (page static since last step)"
        return "\n".join(lines)


@dataclass
class MicroInstruction:
    """Parsed Browser Micro-Assembly instruction."""

    opcode: str
    slot_id: Optional[int] = None
    arg_str: Optional[str] = None
    arg_str2: Optional[str] = None
    arg_int: Optional[int] = None
    commit: Optional[str] = None  # OP_TYPE / OP_CLEAR_AND_TYPE: "enter" | "click" | "none"
    raw_line: str = ""


@dataclass
class TrapSignal:
    """Interrupt payload emitted when VM traps to System 2."""

    trap_type: TrapType
    reason: str
    failed_instruction: Optional[str] = None
    frame_id: int = 0
    # Deterministic follow-up instruction that resolves this trap, when one exists.
    # The driver (not the VM) decides whether to apply it.
    repair: Optional[str] = None
    # Burst to run after applying `repair`: the repair followed by whatever the program still had to
    # execute. Without this, a repaired trap swallows the original intent (e.g. the halt the model
    # asked for after typing a search query).
    resume_program: Optional[str] = None


@dataclass
class LedgerEntry:
    """Semantic imprint of a completed instruction in [2. VM_LEDGER].

    Crucially records the semantic identity of the target element (role + name + context),
    NOT just the transient `#slot_id`, because `#slot_id` is re-indexed on every frame.
    """

    step_idx: int
    frame_id: int
    opcode: str
    semantic_target: str  # e.g. '[textbox "搜索商品" in:header]'
    arg_summary: str
    outcome: str  # e.g. "OK (val='iPhone 16')" or "TRAP_ASSERTION_FAILED"

    def to_ledger_line(self) -> str:
        target_part = f" -> {self.semantic_target}" if self.semantic_target else ""
        arg_part = f" ({self.arg_summary})" if self.arg_summary else ""
        return f"  [{self.step_idx:02d}@F{self.frame_id}] {self.opcode}{target_part}{arg_part} => {self.outcome}"


@dataclass
class StepExecutionResult:
    """Result of executing a single instruction or a multi-instruction block."""

    status: VMStatus
    executed_count: int
    ledger_entries: List[LedgerEntry]
    trap: Optional[TrapSignal] = None
    snapshot: Optional[PageSnapshot] = None
    dom_diff: Optional[DomDiffResult] = None
    compiled_context: str = ""
    registers: Dict[str, Any] = field(default_factory=dict)
