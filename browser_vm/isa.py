"""Browser Micro-Assembly Instruction Set Architecture (ISA), Parser & CFG Grammar Validator.

Instruction Set (16 Deterministic Opcodes across 4 Categories):
----------------------------------------------------------------
Category A — Pre-condition Assertions (Guardrails before mutation):
  1. OP_ASSERT_EXISTS #id ["expected_name_substr"]
  2. OP_ASSERT_ENABLED #id
  3. OP_ASSERT_VALUE #id "expected_val"
  4. OP_ASSERT_URL "url_substr"

Category B — Pointer & Value Mutation (DOM/Browser Actions):
  5. OP_CLICK #id
  6. OP_TYPE #id "text" [commit=enter|click|none]
  7. OP_CLEAR_AND_TYPE #id "text" [commit=enter|click|none]
  8. OP_SELECT #id "option_text"
  9. OP_CHECK #id
 10. OP_UNCHECK #id
 11. OP_PRESS_KEY "key_name"          (e.g. "Enter", "Escape", "Tab")
 12. OP_SCROLL "direction" <pixels>   (direction: "down" | "up")

Category C — Register & State Inspection:
 13. OP_READ_REGISTER #id "reg_name"  (stores slot text/value into VM register R[reg_name])
 14. OP_WAIT_MS <milliseconds>

Category D — Control Flow & System-2 Interrupt (Trap):
 15. OP_HALT_DONE ["summary"]
 16. OP_TRAP_ESCALATE "reason"
"""

from __future__ import annotations

import re
import shlex
from typing import Dict, List, Optional, Set, Tuple

from .types import MicroInstruction, TrapSignal, TrapType


OPCODES: Dict[str, Dict[str, object]] = {
    # Category A: Assertions
    "OP_ASSERT_EXISTS": {"needs_slot": True, "optional_str": True, "category": "ASSERT"},
    "OP_ASSERT_ENABLED": {"needs_slot": True, "category": "ASSERT"},
    "OP_ASSERT_VALUE": {"needs_slot": True, "needs_str": True, "category": "ASSERT"},
    "OP_ASSERT_URL": {"needs_slot": False, "needs_str": True, "category": "ASSERT"},
    # Category B: Actions
    "OP_CLICK": {"needs_slot": True, "category": "ACTION"},
    "OP_TYPE": {"needs_slot": True, "needs_str": True, "optional_commit": True, "category": "ACTION"},
    "OP_CLEAR_AND_TYPE": {"needs_slot": True, "needs_str": True, "optional_commit": True, "category": "ACTION"},
    "OP_SELECT": {"needs_slot": True, "needs_str": True, "category": "ACTION"},
    "OP_CHECK": {"needs_slot": True, "category": "ACTION"},
    "OP_UNCHECK": {"needs_slot": True, "category": "ACTION"},
    "OP_PRESS_KEY": {"needs_slot": False, "needs_str": True, "category": "ACTION"},
    "OP_SCROLL": {"needs_slot": False, "needs_str": True, "needs_int": True, "category": "ACTION"},
    # Category C: Registers & Timing
    "OP_READ_REGISTER": {"needs_slot": True, "needs_str": True, "category": "REGISTER"},
    "OP_WAIT_MS": {"needs_slot": False, "needs_int": True, "category": "TIMING"},
    # Category D: Control Flow & Traps
    "OP_HALT_DONE": {"needs_slot": False, "optional_str": True, "category": "CONTROL"},
    "OP_TRAP_ESCALATE": {"needs_slot": False, "needs_str": True, "category": "TRAP"},
}

SLOT_TOKEN_RE = re.compile(r"^#(\d+)$")

# How a typed value gets committed to the page. `enter` presses Enter after typing,
# `click` means the program supplies the submit click itself, `none` means the control
# holds its value without submitting (live filter, search-as-you-type).
COMMIT_KINDS = ("enter", "click", "none")

# `OP_XXX [#id] <first operand...>` — lets the parser inspect the *source* form of the operand,
# because `shlex` has already stripped any quoting by the time we look at tokens.
_RAW_OPERAND_RE = re.compile(r"^\s*OP_[A-Z0-9_]+\s+(?:#\d+\s+)?(.*)$", re.DOTALL)
_REGISTER_REF_RE = re.compile(r"^\$[A-Z][A-Z0-9_]*")


def _string_operand_is_legal(raw: str) -> bool:
    """A string operand must be written as `"..."` or as a `$REGISTER` reference.

    Without this rule, anything copied verbatim out of `[2. VM_LEDGER]` — whose entries render as
    `OP_HALT_DONE (summary="...") => OK` — parses as a string operand and "succeeds", turning a
    model failure (echoing the ledger instead of compiling) into a silent false positive.
    """
    m = _RAW_OPERAND_RE.match(raw)
    if m is None:
        return False
    tail = m.group(1).lstrip()
    return tail.startswith('"') or _REGISTER_REF_RE.match(tail) is not None


def parse_instruction_line(line: str) -> Tuple[Optional[MicroInstruction], Optional[TrapSignal]]:
    """Parse a single line of micro-assembly into a MicroInstruction or return a TrapSignal."""
    raw = line.strip()
    if not raw or raw.startswith(";") or raw.startswith("//"):
        return None, None

    # Strip inline comments outside quotes if present
    try:
        tokens = shlex.split(raw, posix=True)
    except ValueError as exc:
        # Fallback for unescaped quotes inside OP_HALT_DONE / OP_TRAP_ESCALATE summary string
        first_parts = raw.split(None, 1)
        if len(first_parts) == 2 and first_parts[0].upper() in ("OP_HALT_DONE", "OP_TRAP_ESCALATE"):
            arg_raw = first_parts[1].strip()
            if arg_raw.startswith('"') and arg_raw.endswith('"') and len(arg_raw) >= 2:
                tokens = [first_parts[0], arg_raw[1:-1]]
            else:
                return None, TrapSignal(
                    trap_type=TrapType.ILLEGAL_INSTRUCTION,
                    reason=f"Lexical error in instruction '{raw}': {exc}",
                    failed_instruction=raw,
                )
        else:
            return None, TrapSignal(
                trap_type=TrapType.ILLEGAL_INSTRUCTION,
                reason=f"Lexical error in instruction '{raw}': {exc}",
                failed_instruction=raw,
            )

    if not tokens:
        return None, None

    opcode = tokens[0].upper()
    if opcode not in OPCODES:
        return None, TrapSignal(
            trap_type=TrapType.ILLEGAL_INSTRUCTION,
            reason=f"Unknown opcode '{opcode}'. Valid opcodes: {', '.join(sorted(OPCODES.keys()))}",
            failed_instruction=raw,
        )

    # Also handle OP_HALT_DONE / OP_TRAP_ESCALATE where shlex split inner unescaped quotes into extra tokens
    if opcode in ("OP_HALT_DONE", "OP_TRAP_ESCALATE") and len(tokens) > 2:
        first_parts = raw.split(None, 1)
        if len(first_parts) == 2:
            arg_raw = first_parts[1].strip()
            if arg_raw.startswith('"') and arg_raw.endswith('"') and len(arg_raw) >= 2:
                tokens = [opcode, arg_raw[1:-1]]

    spec = OPCODES[opcode]
    rest = tokens[1:]
    idx = 0
    slot_id: Optional[int] = None
    arg_str: Optional[str] = None
    arg_int: Optional[int] = None

    if spec.get("needs_slot"):
        if idx >= len(rest):
            return None, TrapSignal(
                trap_type=TrapType.ILLEGAL_INSTRUCTION,
                reason=f"{opcode} requires a slot operand like #0",
                failed_instruction=raw,
            )
        m = SLOT_TOKEN_RE.match(rest[idx])
        if not m:
            return None, TrapSignal(
                trap_type=TrapType.ILLEGAL_INSTRUCTION,
                reason=f"{opcode} expected slot token '#<int>', got '{rest[idx]}'",
                failed_instruction=raw,
            )
        slot_id = int(m.group(1))
        idx += 1

    if spec.get("needs_str"):
        if idx >= len(rest):
            return None, TrapSignal(
                trap_type=TrapType.ILLEGAL_INSTRUCTION,
                reason=f"{opcode} requires a string argument",
                failed_instruction=raw,
            )
        if not _string_operand_is_legal(raw):
            return None, TrapSignal(
                trap_type=TrapType.ILLEGAL_INSTRUCTION,
                reason=f"{opcode} expects a quoted string or a $REGISTER reference, got '{rest[idx]}'",
                failed_instruction=raw,
            )
        arg_str = rest[idx]
        idx += 1
    elif spec.get("optional_str"):
        if idx < len(rest):
            if not _string_operand_is_legal(raw):
                return None, TrapSignal(
                    trap_type=TrapType.ILLEGAL_INSTRUCTION,
                    reason=f"{opcode} expects a quoted string or a $REGISTER reference, got '{rest[idx]}'",
                    failed_instruction=raw,
                )
            arg_str = rest[idx]
            idx += 1

    commit: Optional[str] = None
    if spec.get("optional_commit") and idx < len(rest) and rest[idx].lower().startswith("commit="):
        commit = rest[idx].split("=", 1)[1].strip().lower()
        if commit not in COMMIT_KINDS:
            return None, TrapSignal(
                trap_type=TrapType.ILLEGAL_INSTRUCTION,
                reason=f"{opcode} commit= must be one of {'|'.join(COMMIT_KINDS)}, got '{commit}'",
                failed_instruction=raw,
            )
        idx += 1

    if spec.get("needs_int"):
        if idx >= len(rest):
            return None, TrapSignal(
                trap_type=TrapType.ILLEGAL_INSTRUCTION,
                reason=f"{opcode} requires an integer argument",
                failed_instruction=raw,
            )
        try:
            arg_int = int(rest[idx])
        except ValueError:
            return None, TrapSignal(
                trap_type=TrapType.ILLEGAL_INSTRUCTION,
                reason=f"{opcode} expected integer argument, got '{rest[idx]}'",
                failed_instruction=raw,
            )
        idx += 1

    if idx < len(rest):
        return None, TrapSignal(
            trap_type=TrapType.ILLEGAL_INSTRUCTION,
            reason=f"Unexpected extra arguments in '{raw}': {rest[idx:]}",
            failed_instruction=raw,
        )

    return (
        MicroInstruction(
            opcode=opcode,
            slot_id=slot_id,
            arg_str=arg_str,
            arg_int=arg_int,
            commit=commit,
            raw_line=raw,
        ),
        None,
    )


def parse_program(program_text: str) -> Tuple[List[MicroInstruction], Optional[TrapSignal]]:
    """Parse a multi-line micro-assembly program block."""
    instructions: List[MicroInstruction] = []
    # Strip optional markdown code fences if emitted by an LLM
    cleaned_lines: List[str] = []
    for line in program_text.splitlines():
        s = line.strip()
        if s.startswith("```"):
            continue
        cleaned_lines.append(line)

    for line in cleaned_lines:
        inst, trap = parse_instruction_line(line)
        if trap is not None:
            return instructions, trap
        if inst is not None:
            instructions.append(inst)

    if not instructions:
        return [], TrapSignal(
            trap_type=TrapType.ILLEGAL_INSTRUCTION,
            reason="Empty micro-assembly program",
            failed_instruction=program_text.strip(),
        )
    return instructions, None


def format_instruction(inst: MicroInstruction) -> str:
    """Format a MicroInstruction back into canonical micro-assembly text."""
    parts = [inst.opcode]
    if inst.slot_id is not None:
        parts.append(f"#{inst.slot_id}")
    if inst.arg_str is not None:
        escaped = inst.arg_str.replace("\\", "\\\\").replace('"', '\\"')
        parts.append(f'"{escaped}"')
    if inst.arg_int is not None:
        parts.append(str(inst.arg_int))
    if inst.commit:
        parts.append(f"commit={inst.commit}")
    return " ".join(parts)


def validate_program_syntax(
    program_text: str, valid_slot_ids: Optional[Set[int]] = None
) -> Tuple[bool, Optional[str]]:
    """Static syntax & pointer range check (used by CFG constrained decoding / RL reward verifier)."""
    insts, trap = parse_program(program_text)
    if trap is not None:
        return False, f"{trap.trap_type.value}: {trap.reason}"
    if valid_slot_ids is not None:
        for inst in insts:
            if inst.slot_id is not None and inst.slot_id not in valid_slot_ids:
                return (
                    False,
                    f"{TrapType.INVALID_SLOT_REF.value}: #{inst.slot_id} not in valid slots {sorted(valid_slot_ids)}",
                )
    return True, None


def build_ebnf_grammar_for_snapshot(max_slot_id: int) -> str:
    """Generate dynamic GBNF/EBNF grammar locking valid opcodes and current page slot range #0..#max_slot_id."""
    if max_slot_id < 0:
        slot_rule = 'slot ::= "#0"'
    else:
        slot_alternatives = " | ".join(f'"#{i}"' for i in range(max_slot_id + 1))
        slot_rule = f"slot ::= {slot_alternatives}"

    return f"""# Dynamic Browser Micro-VM Grammar (Frame Slots: 0..{max_slot_id})
root ::= line ("\\n" line)*
line ::= assert_inst | action_inst | reg_inst | control_inst
assert_inst ::= ("OP_ASSERT_EXISTS " slot (" " quoted_str)?) | ("OP_ASSERT_ENABLED " slot) | ("OP_ASSERT_VALUE " slot " " quoted_str) | ("OP_ASSERT_URL " quoted_str)
action_inst ::= ("OP_CLICK " slot) | ("OP_TYPE " slot " " quoted_str commit_suffix?) | ("OP_CLEAR_AND_TYPE " slot " " quoted_str commit_suffix?) | ("OP_SELECT " slot " " quoted_str) | ("OP_CHECK " slot) | ("OP_UNCHECK " slot) | ("OP_PRESS_KEY " quoted_str) | ("OP_SCROLL " direction " " integer)
reg_inst ::= ("OP_READ_REGISTER " slot " " quoted_str) | ("OP_WAIT_MS " integer)
control_inst ::= ("OP_HALT_DONE" (" " quoted_str)?) | ("OP_TRAP_ESCALATE " quoted_str)
{slot_rule}
direction ::= "\\"down\\"" | "\\"up\\""
quoted_str ::= "\\"" [^"\\n]* "\\""
commit_suffix ::= " commit=" ("\\"enter\\"" | "\\"click\\"" | "\\"none\\"")
integer ::= [0-9]+
"""
