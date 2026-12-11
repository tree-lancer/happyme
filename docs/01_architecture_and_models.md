# 01. 核心架构设计与基座小模型选型

## 1. 核心问题与系统定位

传统端到端小模型跑 Web Agent 存在三大死穴：
1. **前端框架 DOM 噪音极大**：React/Vue/Tailwind 的嵌套 `<div>` 与动态类名吞噬小模型脆弱的 Attention。
2. **多步历史快照引发指针漂移（Pointer Drift）**：Frame 1 的 `#8` 是「取消订单」，Frame 2 弹窗打开后 `#8` 变成了别的按钮；把多帧快照塞进 Context 会导致小模型张冠李戴。
3. **遇到缺失或歧义目标时强行瞎猜（Hallucinated Click）**：0.6B/0.8B 模型默认具有强烈的顺从倾向（Sycophancy），找不到按钮时会随便挑一个 `#id` 点下去，造成误删订单、误提交等不可逆破坏。

### 解决方案：System 1（小模型微汇编编译器） + Browser Micro-VM（确定性状态机）

```text
User Goal ──► [Browser Micro-VM 状态机]
                 ├─ 1. 注入探针提取当前页标准化 AXTree 槽位 (#0..#N)
                 ├─ 2. 计算与上一帧的结构差分 [3. DOM_DIFF_HINT]
                 ├─ 3. 连同语义账本 [2. VM_LEDGER] 编译为 4段式马尔可夫上下文
                 ▼
         [端侧小模型 Qwen3-0.6B / Qwen3.5-0.8B] (受动态 EBNF 语法约束)
                 │  输出 1~6 条确定性微汇编指令
                 ▼
         ┌───────────────────────────────────────────────────────────┐
         │ 分支 A：正常微指令序列                                      │
         │   OP_ASSERT_EXISTS #10 "取消订单"                          │
         │   OP_CLICK #10                                            │
         │   ──► 状态机校验前置断言、通过 data-bvm-slot 精确执行、记入账本 │
         ├───────────────────────────────────────────────────────────┤
         │ 分支 B：主动陷阱中断 (System 2 Escalation)                  │
         │   OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 存在2笔同名待发货订单" │
         │   ──► 状态机立即挂起 (VMStatus.TRAPPED)，上交大模型或询问用户  │
         └───────────────────────────────────────────────────────────┘
```

---

## 2. 基座小模型选型核查（`Qwen3-0.6B` vs `Qwen3.5-0.8B` vs `Qwen2.5-0.5B`）

经核查 HuggingFace 与 ModelScope 官方仓库 `config.json`：

| 参数维度 | `Qwen/Qwen3-0.6B` | `Qwen/Qwen3.5-0.8B` | `Qwen/Qwen2.5-0.5B-Instruct` |
| :--- | :--- | :--- | :--- |
| **`model_type`** | `qwen3` (`Qwen3ForCausalLM`) | `qwen3_5` (`Qwen3_5ForConditionalGeneration`) | `qwen2` (`Qwen2ForCausalLM`) |
| **注意力结构** | 28 层 **纯 Full Attention** (`GQA 16Q/8KV`, `head_dim=128`) | 24 层 **混合注意力**：每 4 层为 `3 × linear_attention + 1 × full_attention`，外加 1 层 MTP 与 12 层原生 Vision Tower | 24 层纯 Full Attention |
| **`hidden_size` / `intermediate_size`** | `1024` / `3072` | `1024` / `3584` | `896` / `4864` |
| **`vocab_size`** | `151,936` | `248,320` | `151,936` |
| **BF16 权重大小** | `1,503,300,328 B` (~1.50 GB) | `1,746,942,600 B` (~1.75 GB) | ~0.99 GB |

### 工程选型结论
1. **主力纯文本微汇编底座：`Qwen/Qwen3-0.6B`**
   - 28 层全部是标准 Full Attention，在将自然语言目标对齐到 `#0..#N` 离散指针槽位（Pointer Grounding）时注意力检索最锐利，且完全兼容标准 `transformers`、`trl`（SFT/GRPO）、`peft` 与 `llama.cpp`/`mlx-lm` GBNF 受限解码。
2. **多模态与线性复杂度对照底座：`Qwen/Qwen3.5-0.8B`**
   - 采用 3:1 Linear Attention（Mamba-like SSM 状态）+ Full Attention 混合架构，并内置 12 层视觉编码器。当后续遇到纯 `<canvas>` 或无无障碍标签的图标按钮时，可直接激活其视觉塔补齐感知。
3. **存储路径**：两款模型均通过 `scripts/download_models.py`（ModelScope 国内高速 CDN + SHA256 強校验）落地在 `./models/`。
