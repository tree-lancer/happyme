"""Browser Micro-VM (System 1 Deterministic Execution Engine + AXTree Perception)."""

from .types import (
    SlotNode,
    PageSnapshot,
    DomDiffResult,
    LedgerEntry,
    MicroInstruction,
    TrapSignal,
    TrapType,
    VMStatus,
    StepExecutionResult,
)
from .isa import (
    OPCODES,
    parse_program,
    format_instruction,
    validate_program_syntax,
)
from .ax_extractor import (
    AXTreeExtractor,
    normalize_ax_snapshot,
)
from .dom_diff import compute_dom_diff
from .vm import BrowserMicroVM
from .reward_verifier import (
    SYSTEM1_COMPILER_PROMPT,
    TaskExpectation,
    RewardBreakdown,
    verify_and_score_completion,
)
from .data_gen import generate_sft_and_grpo_datasets

__all__ = [
    "SlotNode",
    "PageSnapshot",
    "DomDiffResult",
    "LedgerEntry",
    "MicroInstruction",
    "TrapSignal",
    "TrapType",
    "VMStatus",
    "StepExecutionResult",
    "OPCODES",
    "parse_program",
    "format_instruction",
    "validate_program_syntax",
    "AXTreeExtractor",
    "normalize_ax_snapshot",
    "compute_dom_diff",
    "BrowserMicroVM",
    "SYSTEM1_COMPILER_PROMPT",
    "TaskExpectation",
    "RewardBreakdown",
    "verify_and_score_completion",
    "generate_sft_and_grpo_datasets",
]
