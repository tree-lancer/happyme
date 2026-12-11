# ⚡ HappyMe — Browser Micro-VM for Tiny Language Models (`Qwen3-0.6B`)

**Turn a 0.6B local language model into a deterministic, zero-hallucination Browser Agent — running directly inside your own Chrome browser.**

Instead of asking a massive cloud VLM/LLM to read raw HTML and guess XPath/CSS selectors, **HappyMe** introduces a **Browser Micro-Virtual-Machine (`BrowserMicroVM`)** and a strongly-typed **16-opcode Browser Micro-ISA**. The tiny local model (`Qwen3-0.6B` + `19 MB` Stage-2 GRPO LoRA adapter) acts purely as a **Markovian Instruction Compiler**, translating a 4-segment perceptual snapshot into precondition-checked micro-assembly bursts.

---

## ✨ Key Highlights

- **🧠 Tiny Model, 100% Live-Web Pass Rate**:
  - Trained with **Stage-1 LoRA SFT + Stage-2 Group Relative Policy Optimization (GRPO) + WiSE-FT ($\alpha=0.45$)** on Apple Silicon MPS.
  - Achieves **7/7 (100.0%)** on live public websites across 4 categories (**Bilibili, Hacker News, Ruanyifeng Blog, Stripe, Apple, GitHub** — up to **205 interactive slots / 6.8k tokens** per page).
  - Achieves **100%** on multi-frame modal closed-loop workflows, **1.000** syntax validity, and **0** false actions across 120 slot-shuffled stress tests.
- **🛡️ Deterministic Safety & Trap Escalation**:
  - Every mutating instruction (`OP_CLICK`, `OP_CLEAR_AND_TYPE`, `OP_SELECT`, `OP_CHECK`) is guarded by explicit assertions (`OP_ASSERT_EXISTS`, `OP_ASSERT_ENABLED`) and dynamic trie-based slot-ID logit masks.
  - Ambiguous, missing, or disabled targets trigger an immediate hardware-style `TrapSignal` (`OP_TRAP_ESCALATE`) rather than silent mis-clicks.
- **🌐 Really Sits in Your Own Browser (`product/`)**:
  - Includes a **Chrome Manifest V3 Extension** (In-Page `Option+K` / `Alt+K` Spotlight Command Bar + Native Chrome Side Panel Cockpit) and a lightweight **Local Compiler Daemon (`127.0.0.1:17380`)** that runs inside your everyday Chrome with your existing logins and cookies.

---

## 🏗️ Architecture

```text
User Natural-Language Goal
          │
          ▼
┌──────────────────────────────────────────────────────────────────────┐
│ 1. GoalSpec Boundary (`browser_vm/goal_spec.py`)                     │
│    • Extracts literal entities into VM registers (`$QUERY`, ...)     │
│    • Defines perceptual fixpoint & declarative halt predicates       │
└─────────────────────────────────┬────────────────────────────────────┘
                                  ▼
┌──────────────────────────────────────────────────────────────────────┐
│ 2. 4-Segment Markov Context (`browser_vm/vm.py`)                     │
│    [1. GOAL]  [2. VM_LEDGER]  [3. DOM_DIFF_HINT]  [4. CURRENT_VIEW]  │
└─────────────────────────────────┬────────────────────────────────────┘
                                  ▼
┌──────────────────────────────────────────────────────────────────────┐
│ 3. System-1 Micro-Compiler (`Qwen3-0.6B` + `19MB` GRPO LoRA)         │
│    • Constrained Slot-ID Logits Processor (`#0..#N` trie mask)       │
│    • Early Terminal Stopping (`OP_HALT_DONE` / `OP_TRAP_ESCALATE`)   │
└─────────────────────────────────┬────────────────────────────────────┘
                                  ▼
┌──────────────────────────────────────────────────────────────────────┐
│ 4. Browser Micro-VM (`browser_vm/vm.py` & `content_vm.js`)           │
│    • Executes `OP_ASSERT_*`, `OP_CLICK`, `OP_CLEAR_AND_TYPE`, ...    │
│    • Deterministic driver repairs (`UNCOMMITTED_INPUT` -> Enter,     │
│      `ELEMENT_NOT_EDITABLE` -> Click to reveal input)                │
└──────────────────────────────────────────────────────────────────────┘
```

---

## 📊 Evaluation Results

### 1. Live Public Websites (`scripts/run_realweb_eval.py`)

| Task ID | Category / Site | Live Slots | Context Tokens | Base LoRA (Step 4) | Real-Web GRPO LoRA | Execution Summary |
| :--- | :--- | ---: | ---: | :---: | :---: | :--- |
| `bilibili_search` | Video / `bilibili.com` | 83 | 2,846 | ✅ | ✅ | Assert `#8 "搜索框"` → Type `"影视飓风"` + Enter → `search.bilibili.com` |
| `hn_newest` | Forum / `news.ycombinator.com` | 167 | 5,181 | ❌ | ✅ | Locate `#2 "new"` among 167 slots → Click → `/newest` |
| `ruanyifeng_open_post` | Blog / `ruanyifeng.com/blog` | 29 | 1,017 | ❌ | ✅ | Assert `#13` latest weekly post → Click → article page |
| `stripe_pricing` | Product / `stripe.com` | 205 | 6,843 | ✅ | ✅ | Locate `#64 "定价"` across 205 slots → `/pricing` |
| `apple_open_iphone` | Product / `apple.com` | 119 | 3,940 | ❌ | ✅ | Assert `#4 "iPhone"` in global nav → `apple.com/iphone/` |
| `apple_reveal_search` | Product / `apple.com` | 119 | 3,940 | ✅ | ✅ | Click collapsed `#12 "Search apple.com"` → `editable 0 -> 1` |
| `github_search` | Dev / `github.com` | 112 | 3,908 | ❌ | ✅ | Frame 1: click `#7` search trigger → Frame 2: type `"xerj"` in `#112` modal |
| **Total** | **4 Categories / 6 Sites** | **29–205** | **1.0k–6.8k** | **3/7 (42.9%)** | **7/7 (100.0%)** | **Mean 3.67s/task, 0 syntax errors, 0 truncations** |

### 2. Multi-Frame Closed-Loop & Stress Suite (`scripts/run_step5_realweb_and_full_eval.py`)

- **Multi-Frame Modal Closed-Loop (Headless Chrome)**: **2/2 (100%)** (`closed_loop_order_cancel` & `closed_loop_github_issue_close`).
- **GitHub Issues OOD (12 Cases)**: Syntax valid rate **`1.000`**, normal exact match **`1.000`** (vs `0.286` base few-shot), trap recall **`0.800`**.
- **120-Sample Slot-Shuffled Stress Test**: Original 40 pass rate **`1.000`**, shuffled 80 pass rate **`0.963`**, false actions across 120 samples: **`0`**.

---

## 🚀 Quickstart

### 1. Environment Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium
```

> **Model Weights Included Out-of-the-Box**:
> The trained `bfloat16` LoRA adapters (**19 MB** each) are included directly in this repository under [`checkpoints/qwen3-0.6b-grpo-lora`](checkpoints/qwen3-0.6b-grpo-lora) and [`checkpoints/qwen3-0.6b-sft-lora`](checkpoints/qwen3-0.6b-sft-lora).
> The base model (`Qwen/Qwen3-0.6B`) is automatically downloaded from Hugging Face on first run (or via `PYTHONPATH=. .venv/bin/python scripts/download_models.py`).

### 2. Use Inside Your Own Chrome Browser (`product/`)

1. Start the local compiler daemon (`http://127.0.0.1:17380`) and open the Launchpad in your Chrome:
   ```bash
   ./product/bin/happyme-launch-browser
   ```
2. **Zero-Install Built-in Targets**: Click any target on `http://127.0.0.1:17380/` and press **`Option + K`** (`Alt + K`) or click the bottom-right **`⚡ HappyMe VM`** pill to type natural-language commands.
3. **Install Chrome MV3 Extension for Any Website**:
   - Open `chrome://extensions/`, enable **Developer mode**, click **Load unpacked**, and select `product/chrome-extension`.
   - On any website (Bilibili, GitHub, Hacker News, Apple, Stripe, etc.), press **`Option + K`** or open the **Chrome Side Panel** to compile and execute instructions in your live tab.

### 3. Interactive Terminal Cockpit & Automated Evaluations

```bash
# Interactive REPL with visible Chrome + live HUD overlays
PYTHONPATH=. .venv/bin/python scripts/live_cli.py

# Visual showcase on live public websites (Bilibili, Ruanyifeng, GitHub)
PYTHONPATH=. .venv/bin/python scripts/live_cli.py --run-realweb-demo

# Run all 7 live public website evaluations
PYTHONPATH=. .venv/bin/python scripts/run_realweb_eval.py

# Run unit tests (24 passed)
PYTHONPATH=. .venv/bin/pytest tests/ -q
```

---

## 📂 Repository Structure

- [`browser_vm/`](browser_vm/) — Core Browser Micro-VM runtime:
  - [`isa.py`](browser_vm/isa.py): 16-opcode Browser Micro-ISA parser & verifier
  - [`ax_extractor.py`](browser_vm/ax_extractor.py): Framework-agnostic AXTree & interactive slot extractor
  - [`dom_diff.py`](browser_vm/dom_diff.py): Frame-to-frame structural DOM diff engine
  - [`goal_spec.py`](browser_vm/goal_spec.py): Entity register binding & perceptual fixpoint halt predicate
  - [`vm.py`](browser_vm/vm.py): Stateful Markov execution engine & deterministic trap repair
  - [`inference_eval.py`](browser_vm/inference_eval.py): `TinyCompilerEngine`, trie-based slot-ID logit mask, and terminal stopping
  - [`trainer.py`](browser_vm/trainer.py): Memory-efficient Apple MPS Stage-1 LoRA SFT & Stage-2 GRPO trainer
- [`product/`](product/) — Production in-browser package (Chrome Manifest V3 Extension + Local Compiler Daemon)
- [`checkpoints/`](checkpoints/) — Trained `Qwen3-0.6B` SFT & GRPO LoRA weights (`19 MB` each, `bfloat16`)
- [`data/`](data/) — SFT & GRPO training and evaluation datasets
- [`docs/`](docs/) — Step-by-step architecture & engineering design documents (`01` through `08`)
- [`scripts/`](scripts/) — CLI cockpit, training pipelines, and evaluation runners
- [`tests/`](tests/) — Unit test suite

---

## 📄 License

Released under the [MIT License](LICENSE).
