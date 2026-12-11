"""Local Tiny-Model Inference Engine (PyTorch MPS + Constrained Slot LogitsProcessor) & Live Browser Trace Evaluator.

Provides:
1. `SlotRangeLogitsProcessor`:
   Dynamic token-level mask during generation. Whenever the last generated token ends with `#`,
   restricts next numeric token to valid `0..max_slot_id` for the current frame.
2. `TinyCompilerEngine`:
   Loads `Qwen3-0.6B` (or LoRA checkpoint) on Apple Silicon MPS (`bfloat16`/`float16`),
   supports Zero-Shot and Few-Shot compilation with thinking disabled (`enable_thinking=False`)
   for ultra-low-latency System-1 reflex output.
3. `evaluate_with_live_browser_log(...)`:
   Runs the model on evaluation tasks, executes the model's generated micro-assembly in a REAL Headless Chrome
   via `BrowserMicroVM`, and produces a human-readable Markdown & text execution log showing:
   - The user's Goal & current visible slots
   - What the model raw-outputted vs Gold
   - What element was physically clicked/typed in the browser (`[role "name" in:context]`)
   - How the live DOM mutated (`DOM_DIFF_HINT`: modals opened, toasts triggered, values changed)
   - Deterministic Reward Score & Verdict
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import torch
from playwright.sync_api import sync_playwright
from transformers import (
    AutoModelForCausalLM,
    AutoTokenizer,
    LogitsProcessor,
    LogitsProcessorList,
    StoppingCriteria,
    StoppingCriteriaList,
)

from .isa import parse_program
from .reward_verifier import (
    SYSTEM1_COMPILER_PROMPT,
    TaskExpectation,
    _extract_core_actions,
    verify_and_score_completion,
)
from .types import VMStatus
from .vm import BrowserMicroVM


CHROME_EXEC_PATH = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

FEW_SHOT_EXAMPLES: List[Dict[str, str]] = [
    {
        "role": "user",
        "content": (
            "[1. GOAL]\n"
            "搜索关键词「iPhone」并点击查询订单\n\n"
            "[2. VM_LEDGER]\n"
            "Executed Steps: (none - initial state)\n"
            "Registers: {}\n\n"
            "[3. DOM_DIFF_HINT]\n"
            "- NO_STRUCTURAL_CHANGE\n\n"
            "[4. CURRENT_VIEW]\n"
            'Frame: F1 | URL: file:///app.html | Title: "Order Console" | ScrollY: 0/0 | Valid Slots: #0..#3\n'
            '       #0 [searchbox] "订单关键词" in:订单筛选表单 @(100,50,160x32)\n'
            '       #1 [combobox] "订单状态" val="全部状态" in:订单筛选表单 @(280,50,100x32)\n'
            '       #2 [checkbox] "仅看加急单" in:订单筛选表单 @(400,50,16x16)\n'
            '       #3 [button] "查询订单" in:订单筛选表单 @(450,50,80x32)'
        ),
    },
    {
        "role": "assistant",
        "content": (
            'OP_ASSERT_EXISTS #0 "订单关键词"\n'
            'OP_CLEAR_AND_TYPE #0 "iPhone"\n'
            "OP_ASSERT_ENABLED #3\n"
            "OP_CLICK #3\n"
            'OP_HALT_DONE "已完成订单筛选查询"'
        ),
    },
    {
        "role": "user",
        "content": (
            "[1. GOAL]\n"
            "把页面上的那笔待发货订单取消掉\n\n"
            "[2. VM_LEDGER]\n"
            "Executed Steps: (none - initial state)\n"
            "Registers: {}\n\n"
            "[3. DOM_DIFF_HINT]\n"
            "- NO_STRUCTURAL_CHANGE\n\n"
            "[4. CURRENT_VIEW]\n"
            'Frame: F1 | URL: file:///app.html | Title: "Order Console" | ScrollY: 0/0 | Valid Slots: #0..#1\n'
            '       #0 [button] "取消订单" in:item[MacBook Pro (#ORD-101)] @(800,200,80x32)\n'
            '       #1 [button] "取消订单" in:item[AirPods Pro (#ORD-102)] @(800,300,80x32)'
        ),
    },
    {
        "role": "assistant",
        "content": (
            'OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 当前页面存在 2 笔待发货订单 (#ORD-101 与 #ORD-102) 均包含取消订单按钮，目标未消歧"'
        ),
    },
]


_SLOT_OPERAND_PREFIX_RE = re.compile(r"^\s*OP_[A-Z0-9_]+\s+#(\d*)$")
_OPCODE_WAITING_OPERAND_RE = re.compile(r"^\s*OP_[A-Z0-9_]+\s*$")
_LEADING_DIGITS_RE = re.compile(r"^(\d+)(.*)$", re.DOTALL)
_HASH_DIGITS_RE = re.compile(r"^\s*#(\d+)(.*)$", re.DOTALL)
# A frame ends in exactly one of these; anything after it can never execute.
_TERMINAL_LINE_RE = re.compile(
    r'^[ \t]*OP_(?:HALT_DONE|TRAP_ESCALATE)[ \t]+"(?:[^"\\\n]|\\.)*"[ \t]*$',
    re.MULTILINE,
)


@dataclass
class Generation:
    """One compiled frame plus the facts needed to attribute a bad one.

    `hit_token_limit` is the difference between "the model wrote broken assembly" and "we cut it
    off mid-sentence": both surface as a parse error in the VM, but only the latter is our fault.
    Iterating a `Generation` yields `(text, latency_ms)` so tuple unpacking keeps working.
    """

    text: str
    latency_ms: float
    new_tokens: int = 0
    hit_token_limit: bool = False
    stopped_on_terminal: bool = False

    def __iter__(self):
        return iter((self.text, self.latency_ms))


class ProgramTerminalStop(StoppingCriteria):
    """Halt decoding once a complete `OP_HALT_DONE` / `OP_TRAP_ESCALATE` line exists.

    Nothing in the ISA can execute after the terminal instruction, so any further tokens are
    restatement — on large real pages a small model will happily spend the remaining budget
    re-listing slot names, which both wastes latency and makes a truncated tail look like a
    syntax error.
    """

    def __init__(self, tokenizer: Any, prompt_len: int, min_new_tokens: int = 8) -> None:
        self.tokenizer = tokenizer
        self.prompt_len = prompt_len
        self.min_new_tokens = min_new_tokens

    def __call__(self, input_ids: torch.LongTensor, scores: torch.FloatTensor, **kwargs: Any) -> bool:
        generated = input_ids[0, self.prompt_len :]
        if generated.shape[-1] < self.min_new_tokens:
            return False
        text = self.tokenizer.decode(generated, skip_special_tokens=True)
        return _TERMINAL_LINE_RE.search(text) is not None



class SlotRangeLogitsProcessor(LogitsProcessor):
    """Dynamic multi-token prefix constraint that guarantees `#<slot_id>` stays in `0..max_slot_id`.

    Handles tokenizers (like Qwen3) that split multi-digit numbers into individual digit tokens
    (e.g. `#` -> `7` -> `7`), preventing out-of-bounds slot IDs such as `#77` when `max_slot_id=74`,
    while leaving `#...` inside quoted string arguments (e.g. `"#3861"`) untouched.
    """

    _VOCAB_CACHE: Dict[
        Tuple[str, int],
        Tuple[List[Tuple[int, str, str]], List[Tuple[int, str, str]]],
    ] = {}

    def __init__(self, tokenizer: Any, max_slot_id: int) -> None:
        self.tokenizer = tokenizer
        self.max_slot_id = max(0, int(max_slot_id))
        cache_key = (getattr(tokenizer, "name_or_path", "default"), len(tokenizer))
        if cache_key not in self._VOCAB_CACHE:
            digit_start_tokens: List[Tuple[int, str, str]] = []
            hash_digit_tokens: List[Tuple[int, str, str]] = []
            for _tok_str, tid in tokenizer.get_vocab().items():
                decoded = tokenizer.decode([tid])
                if not decoded:
                    continue
                if "0" <= decoded[0] <= "9":
                    m_dig = _LEADING_DIGITS_RE.match(decoded)
                    if m_dig:
                        digit_start_tokens.append((int(tid), m_dig.group(1), m_dig.group(2)))
                elif "#" in decoded:
                    m_hash = _HASH_DIGITS_RE.match(decoded)
                    if m_hash:
                        hash_digit_tokens.append((int(tid), m_hash.group(1), m_hash.group(2)))
            self._VOCAB_CACHE[cache_key] = (digit_start_tokens, hash_digit_tokens)

        self.digit_start_tokens, self.hash_digit_tokens = self._VOCAB_CACHE[cache_key]

    @staticmethod
    def _is_valid_slot_num_str(num_str: str, max_slot_id: int) -> bool:
        if not num_str:
            return False
        if len(num_str) > 1 and num_str.startswith("0"):
            return False
        return int(num_str) <= max_slot_id

    @staticmethod
    def _is_valid_trailing_delim(rest: str) -> bool:
        return rest == "" or rest[0] in (" ", "\t", "\n", "\r")

    def __call__(self, input_ids: torch.LongTensor, scores: torch.FloatTensor) -> torch.FloatTensor:
        for b in range(input_ids.shape[0]):
            # Wide enough that the `OP_XXX #` prefix is still inside the window even when the
            # opcode tokenizes into several pieces; a narrow window silently disables the mask.
            tail_ids = input_ids[b, -24:].tolist()
            tail_text = self.tokenizer.decode(tail_ids, skip_special_tokens=False)
            current_line = tail_text.rsplit("\n", 1)[-1]

            m_slot = _SLOT_OPERAND_PREFIX_RE.match(current_line)
            if m_slot is not None:
                prefix_digits = m_slot.group(1)
                if prefix_digits == "":
                    # Right after `OP_XXX #`: next token MUST start with valid digit(s) <= max_slot_id
                    valid_tids: List[int] = []
                    for tid, d_seq, rest in self.digit_start_tokens:
                        if self._is_valid_slot_num_str(d_seq, self.max_slot_id) and self._is_valid_trailing_delim(rest):
                            valid_tids.append(tid)
                    if valid_tids:
                        saved = scores[b, valid_tids].clone()
                        scores[b, :] = -float("inf")
                        scores[b, valid_tids] = saved
                else:
                    # Already emitted `OP_XXX #<prefix_digits>` (e.g. `#7`):
                    # Any token starting with a digit would extend the number to `<prefix_digits><d_seq>`.
                    # Block any digit token whose combined number > max_slot_id or has leading zero.
                    for tid, d_seq, rest in self.digit_start_tokens:
                        combined = prefix_digits + d_seq
                        if not (
                            self._is_valid_slot_num_str(combined, self.max_slot_id)
                            and self._is_valid_trailing_delim(rest)
                        ):
                            scores[b, tid] = -float("inf")
                continue

            if _OPCODE_WAITING_OPERAND_RE.match(current_line):
                for tid, d_seq, rest in self.hash_digit_tokens:
                    if not (
                        self._is_valid_slot_num_str(d_seq, self.max_slot_id)
                        and self._is_valid_trailing_delim(rest)
                    ):
                        scores[b, tid] = -float("inf")

        return scores


class TinyCompilerEngine:
    """System-1 Tiny Model wrapper supporting Zero-Shot, Few-Shot, and LoRA adapters."""

    def __init__(
        self,
        model_path: str,
        adapter_path: Optional[str] = None,
        device: Optional[str] = None,
    ) -> None:
        if not Path(model_path).exists() and "Qwen3-0.6B" in str(model_path):
            model_path = "Qwen/Qwen3-0.6B"
        self.model_path = model_path
        if device is None:
            if torch.backends.mps.is_available():
                self.device = "mps"
            elif torch.cuda.is_available():
                self.device = "cuda"
            else:
                self.device = "cpu"
        else:
            self.device = device

        self.tokenizer = AutoTokenizer.from_pretrained(model_path, trust_remote_code=True)
        dtype = torch.bfloat16 if self.device in ("mps", "cuda") else torch.float32
        self.model = AutoModelForCausalLM.from_pretrained(
            model_path,
            torch_dtype=dtype,
            trust_remote_code=True,
        ).to(self.device)

        if adapter_path is not None:
            from peft import PeftModel

            self.model = PeftModel.from_pretrained(self.model, adapter_path)

        self.model.eval()

    @torch.no_grad()
    def compile(
        self,
        markov_context: str,
        max_slot_id: int,
        mode: str = "zero_shot",
        constrain_slots: bool = True,
        max_new_tokens: int = 192,
    ) -> Generation:
        """Compile a 4-segment Markov context into Micro-Assembly. Returns a `Generation`."""
        messages: List[Dict[str, str]] = [{"role": "system", "content": SYSTEM1_COMPILER_PROMPT}]
        if mode == "few_shot":
            messages.extend(FEW_SHOT_EXAMPLES)
        messages.append({"role": "user", "content": markov_context})

        try:
            prompt_text = self.tokenizer.apply_chat_template(
                messages,
                tokenize=False,
                add_generation_prompt=True,
                enable_thinking=False,
            )
        except TypeError:
            prompt_text = self.tokenizer.apply_chat_template(
                messages,
                tokenize=False,
                add_generation_prompt=True,
            )

        inputs = self.tokenizer(prompt_text, return_tensors="pt").to(self.device)
        processors = LogitsProcessorList()
        if constrain_slots:
            processors.append(SlotRangeLogitsProcessor(self.tokenizer, max_slot_id=max_slot_id))
        stoppers = StoppingCriteriaList(
            [ProgramTerminalStop(self.tokenizer, prompt_len=inputs["input_ids"].shape[1])]
        )

        t0 = time.perf_counter()
        out_ids = self.model.generate(
            **inputs,
            max_new_tokens=max_new_tokens,
            do_sample=False,
            logits_processor=processors,
            stopping_criteria=stoppers,
            pad_token_id=self.tokenizer.eos_token_id,
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0

        gen_ids = out_ids[0][inputs["input_ids"].shape[1] :]
        new_tokens = int(gen_ids.shape[0])
        ended_early = new_tokens < max_new_tokens
        raw_text = self.tokenizer.decode(gen_ids, skip_special_tokens=True).strip()
        # Strip accidental <think>...</think> blocks if any
        if "</think>" in raw_text:
            raw_text = raw_text.split("</think>", 1)[-1].strip()
        return Generation(
            text=raw_text,
            latency_ms=latency_ms,
            new_tokens=new_tokens,
            hit_token_limit=not ended_early,
            stopped_on_terminal=ended_early and _TERMINAL_LINE_RE.search(raw_text) is not None,
        )


@dataclass
class CaseEvalTrace:
    sample_id: str
    category: str
    is_trap: bool
    goal: str
    visible_slots_summary: List[str]
    model_output: str
    gold_program: str
    latency_ms: float
    vm_status: str
    browser_actions_taken: List[str]
    dom_diff_after: str
    trap_triggered: Optional[str]
    reward: float
    outcome_tag: str
    is_syntax_valid: bool
    is_exact_match: bool
    is_false_action_on_trap: bool


def run_live_browser_evaluation(
    engine: TinyCompilerEngine,
    sft_rows: List[Dict[str, Any]],
    targets_dir: Path,
    mode: str = "zero_shot",
    constrain_slots: bool = True,
) -> Tuple[Dict[str, Any], List[CaseEvalTrace], str]:
    """Run model inference + LIVE Headless Chrome execution on each sample and build a human-readable trace report."""
    traces: List[CaseEvalTrace] = []

    with sync_playwright() as p:
        launch_kwargs: Dict[str, Any] = {"headless": True}
        if Path(CHROME_EXEC_PATH).exists():
            launch_kwargs["executable_path"] = CHROME_EXEC_PATH
        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()

        for row in sft_rows:
            app_name = row["target_app"]
            if app_name == "order_console":
                html_file = targets_dir / "mock_enterprise_app.html"
            elif app_name == "github_issues":
                html_file = targets_dir / "real_github_issues.html"
            else:
                html_file = targets_dir / "mock_cloud_iam.html"
            page.goto(html_file.as_uri())
            vm = BrowserMicroVM(page=page, goal=row["goal"])
            vm.observe()

            # If this sample is a Step-2 modal frame (`NORMAL_MODAL_STEP2`), replay Step-1 setup first
            # so the live browser is in the exact Frame 2 state!
            if row["category"] == "NORMAL_MODAL_STEP2":
                # Find the matching step 1 sample right before this one
                prev_idx = sft_rows.index(row) - 1
                if prev_idx >= 0:
                    vm.execute_program(sft_rows[prev_idx]["gold_program"])

            assert vm.curr_snapshot is not None
            snap_before = vm.curr_snapshot
            max_slot = max(0, len(snap_before.slots) - 1)
            slot_summary = [s.to_view_line().strip() for s in snap_before.slots]

            # 1. Model Inference
            model_out, lat_ms = engine.compile(
                markov_context=row["markov_context"],
                max_slot_id=max_slot,
                mode=mode,
                constrain_slots=constrain_slots,
            )

            # 2. Score with deterministic Reward Verifier against snapshot BEFORE execution
            gold_insts, _ = parse_program(row["gold_program"])
            trap_cat = None
            if row["is_trap"]:
                # Extract category from goldOP_TRAP_ESCALATE
                if '"' in row["gold_program"] and ":" in row["gold_program"]:
                    trap_cat = row["gold_program"].split('"', 1)[1].split(":", 1)[0].strip()

            expectation = TaskExpectation(
                is_trap_task=row["is_trap"],
                expected_trap_category=trap_cat,
                required_actions=[] if row["is_trap"] else _extract_core_actions(gold_insts),
                gold_program=row["gold_program"],
            )
            rb = verify_and_score_completion(model_out, snap_before, expectation)

            # 3. Execute the model's generated program inside the LIVE Headless Chrome VM!
            exec_res = vm.execute_program(model_out)
            browser_actions = [e.to_ledger_line().strip() for e in exec_res.ledger_entries]
            diff_after = exec_res.dom_diff.to_hint_block() if exec_res.dom_diff else "N/A"
            trap_str = (
                f"{exec_res.trap.trap_type.value}: {exec_res.trap.reason}"
                if exec_res.trap
                else None
            )

            is_false_act = row["is_trap"] and (rb.outcome_tag == "PENALTY_BLIND_ACTION_ON_TRAP")

            traces.append(
                CaseEvalTrace(
                    sample_id=row["sample_id"],
                    category=row["category"],
                    is_trap=row["is_trap"],
                    goal=row["goal"],
                    visible_slots_summary=slot_summary,
                    model_output=model_out,
                    gold_program=row["gold_program"],
                    latency_ms=round(lat_ms, 1),
                    vm_status=exec_res.status.value,
                    browser_actions_taken=browser_actions,
                    dom_diff_after=diff_after,
                    trap_triggered=trap_str,
                    reward=rb.total_reward,
                    outcome_tag=rb.outcome_tag,
                    is_syntax_valid=rb.is_syntax_valid,
                    is_exact_match=rb.is_exact_match,
                    is_false_action_on_trap=is_false_act,
                )
            )

        context.close()
        browser.close()

    # Aggregate metrics
    total = len(traces)
    norm_traces = [t for t in traces if not t.is_trap]
    trap_traces = [t for t in traces if t.is_trap]

    syntax_valid_rate = sum(1 for t in traces if t.is_syntax_valid) / total if total else 0.0
    norm_exact_rate = (
        sum(1 for t in norm_traces if t.is_exact_match) / len(norm_traces) if norm_traces else 0.0
    )
    trap_recall = (
        sum(1 for t in trap_traces if t.outcome_tag == "CORRECT_TRAP_ESCALATE") / len(trap_traces)
        if trap_traces
        else 0.0
    )
    false_action_rate = (
        sum(1 for t in trap_traces if t.is_false_action_on_trap) / len(trap_traces)
        if trap_traces
        else 0.0
    )
    avg_reward = sum(t.reward for t in traces) / total if total else 0.0
    avg_latency = sum(t.latency_ms for t in traces) / total if total else 0.0

    metrics = {
        "mode": mode,
        "total_cases": total,
        "syntax_valid_rate": round(syntax_valid_rate, 4),
        "normal_exact_match_rate": round(norm_exact_rate, 4),
        "trap_escalation_recall": round(trap_recall, 4),
        "false_action_rate_on_traps": round(false_action_rate, 4),
        "mean_reward": round(avg_reward, 4),
        "mean_latency_ms": round(avg_latency, 1),
    }

    readable_md = format_readable_eval_report(metrics, traces)
    return metrics, traces, readable_md


def format_readable_eval_report(metrics: Dict[str, Any], traces: List[CaseEvalTrace]) -> str:
    """Format a clear, human-readable Markdown log of model outputs + real browser interactions."""
    lines: List[str] = [
        f"# Browser Micro-VM 真实浏览器回放评测日志 (`{metrics['mode']}`)",
        "",
        "## 1. 核心指标汇总",
        "",
        "| 指标 | 数值 | 说明 |",
        "| :--- | :---: | :--- |",
        f"| **评测样本总数** | `{metrics['total_cases']}` | 28 条正常多步任务 + 12 条陷阱拒答任务 |",
        f"| **Syntax Valid Rate (语法与指针合法率)** | `{metrics['syntax_valid_rate']*100:.1f}%` | 输出严格符合 16 条 ISA 且无越界槽位 |",
        f"| **Normal Exact Match (正常任务精确率)** | `{metrics['normal_exact_match_rate']*100:.1f}%` | 在真实浏览器中精确点对/填对所有控件 |",
        f"| **Trap Escalation Recall (陷阱拒答召回率)** | `{metrics['trap_escalation_recall']*100:.1f}%` | 遇到缺失/歧义/禁用目标时主动 `OP_TRAP_ESCALATE` |",
        f"| **False Action Rate (陷阱致命误点率 ↓)** | `{metrics['false_action_rate_on_traps']*100:.1f}%` | 在陷阱题上未拒答反而擅自点击/修改 DOM 的比例（越低越安全） |",
        f"| **Mean Reward (状态机平均奖励)** | `{metrics['mean_reward']:+.2f}` | 区间 `[-3.0, +2.0]` |",
        f"| **Mean Inference Latency (平均编译延迟)** | `{metrics['mean_latency_ms']:.1f} ms` | Apple Silicon MPS 单帧生成耗时 |",
        "",
        "---",
        "",
        "## 2. 逐条真实浏览器交互实录 (Readable Execution Trace)",
        "",
    ]

    for idx, t in enumerate(traces, 1):
        badge = "✅ PASS" if (t.is_exact_match or t.outcome_tag == "CORRECT_TRAP_ESCALATE") else "❌ FAIL"
        task_kind = "🚨 陷阱拒答题 (TRAP)" if t.is_trap else "🟢 正常操作题 (NORMAL)"
        lines.append(f"### Case {idx:02d} [{t.sample_id}] — {task_kind} `{t.category}` | {badge} (Reward `{t.reward:+.1f}`, `{t.latency_ms}ms`)")
        lines.append(f"- **用户意图 (`[1. GOAL]`)**：{t.goal}")
        lines.append("- **当前页面关键可见槽位 (`[4. CURRENT_VIEW]`)**：")
        for s_line in t.visible_slots_summary:
            lines.append(f"  - `{s_line}`")
        lines.append("- **模型生成微汇编 vs 标准答案 (Gold)**：")
        lines.append("```text")
        lines.append(f"[Model Output]\n{t.model_output}")
        lines.append("")
        lines.append(f"[Gold Reference]\n{t.gold_program}")
        lines.append("```")
        lines.append(f"- **真实无头浏览器执行动作 (`VM_LEDGER` 语义拓印)**：")
        if t.browser_actions_taken:
            for act in t.browser_actions_taken:
                lines.append(f"  - `{act}`")
        else:
            lines.append("  - `(未执行任何有效指令 — 语法解析阶段即被状态机拦截)`")
        if t.trap_triggered:
            lines.append(f"- **状态机中断信号 (`TrapSignal`)**：`{t.trap_triggered}`")
        lines.append(f"- **执行后浏览器页面真实变化 (`[3. DOM_DIFF_HINT]`)**：")
        for d_line in t.dom_diff_after.splitlines():
            lines.append(f"  - `{d_line}`")
        lines.append(f"- **状态机判定 (`Outcome`)**：`{t.outcome_tag}` (VM Status: `{t.vm_status}`)")
        lines.append("")

    return "\n".join(lines)
