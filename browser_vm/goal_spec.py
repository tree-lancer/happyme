"""Goal Specification: the ONE place where a natural-language goal is interpreted.

Design contract
---------------
The Browser Micro-VM is a pure interpreter over (slot table, micro-assembly). It must never
look at the user's wording — otherwise every new site needs another `if "搜索" in goal` patch.
So all goal-dependent decisions are collapsed here, at the driver boundary, and produce two
declarative artefacts:

1. `params`   — entity bindings extracted from the goal, bound into the VM register file.
                The model then emits `OP_CLEAR_AND_TYPE #8 "$QUERY"` and the operand is expanded
                at execution time, so a truncated literal is impossible by construction.
2. `success`  — a *halt predicate*. `OP_HALT_DONE` is a request to stop, not proof of success;
                the driver accepts it only when this predicate holds. Progress is measured as
                a fixpoint over perception (the page stopped changing), never by matching button
                copy such as "下一步" / "Next".

This module is language-aware on purpose, and it is the only one that is. Everything it knows
about phrasing is expressed as an explicit table with unit tests, so it can be extended for new
locales without touching the runtime.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .types import DomDiffResult, PageSnapshot


# ---------------------------------------------------------------------------
# 1. Parameter extraction
# ---------------------------------------------------------------------------

# Verbs whose DIRECT OBJECT is the value to type. Order matters: longest match first.
_TRANSFER_VERBS = (
    "搜索",
    "搜一下",
    "查找",
    "查询",
    "输入",
    "填写",
    "填入",
    "检索",
    "过滤",
    "筛选",
    "search for",
    "search",
    "find",
    "filter",
    "type",
    "enter",
)

# Explicit quotes always win over verb-object heuristics, in both CJK and ASCII forms.
_QUOTE_PAIRS = (("「", "」"), ("『", "』"), ("“", "”"), ("‘", "’"), ('"', '"'), ("'", "'"), ("【", "】"), ("《", "》"))

# Characters that terminate an unquoted entity ("搜索影视飓风并点击X" -> "影视飓风").
_ENTITY_STOP_CHARS = "，,。;；、|并然后接再用来把将其"
_ENTITY_STOP_WORDS = ("然后", "接着", "并点击", "并回车", "之后", " and ", " then ")

MAX_ENTITY_LEN = 64


def _strip_clause(text: str) -> str:
    """Trim trailing connective/instruction tail off an unquoted entity."""
    cut = len(text)
    for ch in _ENTITY_STOP_CHARS:
        pos = text.find(ch)
        if pos != -1:
            cut = min(cut, pos)
    for word in _ENTITY_STOP_WORDS:
        pos = text.lower().find(word)
        if pos != -1:
            cut = min(cut, pos)
    return text[:cut].strip(" \t\"'。.，,")


def extract_entities(goal: str) -> List[str]:
    """All quoted spans in the goal, in order of appearance."""
    found: List[tuple[int, str]] = []
    for open_q, close_q in _QUOTE_PAIRS:
        start = 0
        while True:
            i = goal.find(open_q, start)
            if i == -1:
                break
            j = goal.find(close_q, i + len(open_q))
            if j == -1:
                break
            span = goal[i + len(open_q): j].strip()
            if span:
                found.append((i, span))
            start = j + len(close_q)
    found.sort(key=lambda p: p[0])
    return [s for _, s in found]


def extract_verb_object(goal: str) -> Optional[str]:
    """The direct object of a transfer verb ("搜索影视飓风" -> "影视飓风"), unquoted."""
    lowered = goal.lower()
    best: Optional[tuple] = None  # ((position, -verb_len), candidate)
    for verb in _TRANSFER_VERBS:
        pos = lowered.find(verb)
        if pos == -1:
            continue
        end = pos + len(verb)
        # ASCII verbs must end on a word boundary: "type" must not match "typewriter".
        if verb.isascii() and end < len(lowered) and lowered[end].isalnum():
            continue
        tail = goal[end:]
        # Skip an optional separator/politeness run ("一下", "：", spaces, "了").
        tail = tail.lstrip("：: 　的了")
        if tail.startswith("一下"):
            tail = tail[2:]
        candidate = _strip_clause(tail)
        if not candidate or len(candidate) > MAX_ENTITY_LEN:
            continue
        key = (pos, -len(verb))
        if best is None or key < best[0]:
            best = (key, candidate)
    return best[1] if best else None


def build_params(goal: str) -> Dict[str, str]:
    """Bind goal entities into the VM register file.

    Register names are stable (`$QUERY`, `$QUERY2`, ...) and positional, so the compiler prompt
    can reference them without knowing anything about the site.
    """
    params: Dict[str, str] = {}
    entities = extract_entities(goal)
    if not entities:
        verb_obj = extract_verb_object(goal)
        if verb_obj:
            entities = [verb_obj]
    for i, ent in enumerate(entities):
        params["QUERY" if i == 0 else f"QUERY{i + 1}"] = ent
    return params


# ---------------------------------------------------------------------------
# 2. Halt predicate
# ---------------------------------------------------------------------------


@dataclass
class HaltVerdict:
    accepted: bool
    reason: str


@dataclass
class HaltSpec:
    """Declarative stop condition evaluated by the driver after `OP_HALT_DONE`.

    `max_extra_frames` is how many further frames we allow when the page is still changing:
    a wizard advances the dialog, a search navigates, a modal closes — each of those produces a
    non-empty perception delta. Requiring the delta to reach a fixpoint is what "finish the whole
    flow" means, without ever inspecting button labels. `0` means "trust the first halt" (single
    -frame tasks: the caller asked for one action and got it).
    """

    max_extra_frames: int = 0
    require_url_change: bool = False

    def evaluate(
        self,
        frame_step: int,
        diff: Optional[DomDiffResult],
        snapshot: Optional[PageSnapshot],
        initial_url: str = "",
    ) -> HaltVerdict:
        if self.require_url_change and snapshot is not None and snapshot.url == initial_url:
            return HaltVerdict(False, "expected navigation, URL unchanged")
        if diff is not None and diff.modal_opened and frame_step <= max(1, self.max_extra_frames):
            return HaltVerdict(False, f"modal opened ({diff.modal_opened}), continuing")
        if frame_step > self.max_extra_frames:
            return HaltVerdict(True, f"halt budget exhausted ({self.max_extra_frames} extra frames)")
        if diff is None or not _perception_changed(diff):
            return HaltVerdict(True, "perception stable (fixpoint reached)")
        return HaltVerdict(
            False,
            f"perception still changing ({_change_summary(diff)}), continuing",
        )


def _perception_changed(diff: DomDiffResult) -> bool:
    return bool(
        diff.url_changed
        or diff.modal_opened
        or diff.modal_closed
        or diff.added_slots
        or diff.modified_slots
        or diff.new_toasts
    )


def _change_summary(diff: DomDiffResult) -> str:
    bits: List[str] = []
    if diff.url_changed:
        bits.append("url")
    if diff.modal_opened:
        bits.append("modal_opened")
    if diff.modal_closed:
        bits.append("modal_closed")
    if diff.added_slots:
        bits.append(f"+{len(diff.added_slots)} slots")
    if diff.modified_slots:
        bits.append(f"~{len(diff.modified_slots)} slots")
    if diff.new_toasts:
        bits.append("toast")
    return ", ".join(bits) or "none"


# Multi-step intent: the user asked for a whole flow rather than a single action.
# This is the ONLY phrasing table that influences halting, and it only tunes a frame budget.
_FLOW_INTENT = (
    "教程",
    "引导",
    "向导",
    "全部",
    "所有",
    "整个",
    "完成",
    "做完",
    "走完",
    "到底",
    "一直",
    "连续",
    "每一步",
    "tutorial",
    "tour",
    "wizard",
    "onboarding",
    "all steps",
    "every step",
    "finish",
    "whole flow",
)


@dataclass
class GoalSpec:
    """Everything the runtime needs to know about a goal, resolved once at the boundary."""

    raw: str
    params: Dict[str, str] = field(default_factory=dict)
    halt: HaltSpec = field(default_factory=HaltSpec)
    multi_step: bool = False

    @classmethod
    def compile(cls, goal: str, max_frames: int = 12) -> "GoalSpec":
        lowered = (goal or "").lower()
        multi_step = any(k in lowered for k in _FLOW_INTENT)
        return cls(
            raw=goal,
            params=build_params(goal or ""),
            halt=HaltSpec(max_extra_frames=max_frames if multi_step else 0),
            multi_step=multi_step,
        )

    def bind(self, registers: Dict[str, object]) -> None:
        """Publish goal parameters into the VM register file (instructions reference `$NAME`)."""
        for k, v in self.params.items():
            registers[k] = v
