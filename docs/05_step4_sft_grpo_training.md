# Step 4：Stage-1 LoRA SFT 与 Stage-2 GRPO 强化对齐训练及真实浏览器回放验证

本文档记录 `Qwen/Qwen3-0.6B` 作为 **Browser Micro-VM System 1 微汇编编译器** 的两阶段微调（Stage-1 LoRA SFT + Stage-2 GRPO）实现细节、Apple Silicon MPS 性能优化、训练中断与负优势梯度溃散诊断，以及四阶段（`Zero-Shot -> Few-Shot -> Stage-1 SFT -> Stage-2 GRPO`）在真实无头 Chrome 中的可读回放对比。

---

## 1. 训练架构与 Apple Silicon MPS 关键优化

实现代码位于：
- 训练引擎：[trainer.py](browser_vm/trainer.py)
- 端到端训练与评测入口：[train_and_eval.py](scripts/train_and_eval.py)

### 1.1 针对 Apple MPS 的三项工程优化
1. **固定步长分桶 Padding（`_pad_to_bucket`）**：
   - 将变长序列按 `bucket_step = 128` 向上对齐并填充 `pad_token_id`（Labels 对应位置填 `-100`），避免 Metal 后端因每个样本序列长度不同而反复重编译计算图。
2. **显存碎片清理（`_empty_device_cache`）**：
   - 每个 Epoch 结束执行 `gc.collect()` + `torch.mps.empty_cache()`，保证 SFT 每 Epoch 稳定在 `~55s`、GRPO 每 Epoch 稳定在 `~79s`。
3. **断点复用与逐 Epoch 落盘（`--skip-sft-if-exists`）**：
   - 支持直接复用已落盘的 Stage-1 SFT 权重（`./checkpoints/qwen3-0.6b-sft-lora`），避免单次流水线串联耗时超过后台命令超时阈值；同时在 Stage-2 GRPO 每个 Epoch 结束时即时写入权重快照。

---

## 2. Stage-1 LoRA SFT 与 Stage-2 GRPO 数值收敛

### 2.1 Stage-1 LoRA SFT（语法与槽位寻址对齐）
- **配置**：`r=16, lora_alpha=32, lora_dropout=0.05`，作用于 `q_proj, k_proj, v_proj, o_proj, gate_proj, up_proj, down_proj`。
- **数据集**：[sft_dataset_augmented.jsonl](data/sft_dataset_augmented.jsonl)（80 条：40 条原始轨迹 + 40 条槽位编号洗牌防死记样本）。
- **Loss 收敛曲线**（4 Epochs，耗时 `219.7s`）：
  - Epoch 1：`1.1013`
  - Epoch 2：`0.2077`
  - Epoch 3：`0.0616`
  - Epoch 4：`0.0173`

### 2.2 Stage-2 GRPO（基于状态机规则奖励的群组相对策略优化）
- **核心挑战（负优势梯度溃散）**：
  - 在微汇编这类强结构化短序列上，若对整条负例序列（如盲目点击或错误分类码）施加无裁剪的大步长负优势梯度，会连带压低合法前缀（如 `OP_ASSERT_EXISTS`、`OP_TRAP_ESCALATE` 及共享的 `_TARGET:` 词元）的概率，导致生成退化或陷阱拒答率下降。
- **解决方案（Token 级 PPO 裁剪 + Schulman KL 正则 + 局部负优势掩码）**：
  - 以 Stage-1 SFT 策略 $\pi_{\text{ref}}$ 为参考基准，预缓存每个候选动作的逐 Token 对数概率。
  - 引入 PPO 重要性采样比率裁剪（`clip_eps = 0.2`）与 Schulman KL 惩罚（`kl_beta = 0.25`，`lr = 2e-5`）：
    $$\mathcal{L}_{\text{GRPO}} = -\mathbb{E}_{t}\left[\min\left(r_t(\theta) A_t,\; \text{clip}(r_t(\theta), 1-\epsilon, 1+\epsilon) A_t\right)\right] + \beta_{\text{KL}}\mathbb{E}_{t}\left[e^{-\Delta_t} + \Delta_t - 1\right]$$
  - 对困难负例仅在分叉局部 Token 施加温和负优势，保护主干语法指令与 100% 拒答召回率。
- **收敛指标**（40 个 Group × 2 Epochs，耗时 `158.8s`）：
  - Epoch 1：`loss = 0.0050 | KL = 0.0790 | logprob_margin(gold - bad) = +4.448`
  - Epoch 2：`loss = 0.1577 | KL = 0.2928 | logprob_margin(gold - bad) = +4.456`

---

## 3. 四阶段真实无头浏览器回放评测对比

在相同 10 个真实无头 Chrome 测试用例（7 道多步正常操作题 + 3 道高危陷阱拒答题）上的端到端回放指标演进如下（完整数据见 [training_and_eval_summary.json](logs/training_and_eval_summary.json)）：

| 评测阶段 | 模式 | 语法合法率 (`Syntax Valid`) | 正常任务精确率 (`Normal Exact`) | 陷阱拒答召回率 (`Trap Recall`) | 陷阱致命误点率 (`False Action ↓`) | 状态机平均奖励 (`Mean Reward`) | 平均耗时 (`Latency`) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **1. Base Zero-Shot** | `zero_shot` | `20.0%` | `0.0%` (0/7) | `0.0%` (0/3) | `33.3%` | `-2.90` | `1368.0 ms` |
| **2. Base Few-Shot** | `few_shot` | `70.0%` | `0.0%` (0/7) | `0.0%` (0/3) | `100.0%` | `-1.64` | `544.2 ms` |
| **3. Stage-1 LoRA SFT** | `sft_zero_shot` | **`100.0%`** | **`100.0%`** (7/7) | **`100.0%`** (3/3) | **`0.0%`** | **`+1.70`** | `967.3 ms` |
| **4. Stage-2 GRPO** | `grpo_zero_shot` | **`100.0%`** | **`100.0%`** (7/7) | **`100.0%`** (3/3) | **`0.0%`** | **`+1.75`** | `972.0 ms` |

---

## 4. 关键案例演进实录（可读日志对比）

完整可读日志：
- Zero-Shot：[eval_zero_shot_readable.md](logs/eval_zero_shot_readable.md)
- Few-Shot：[eval_few_shot_readable.md](logs/eval_few_shot_readable.md)
- Stage-1 SFT：[eval_sft_readable.md](logs/eval_sft_readable.md)
- Stage-2 GRPO：[eval_grpo_readable.md](logs/eval_grpo_readable.md)

### 4.1 正常多步组合任务（`Case 03 [norm_search_003]`）
- **用户意图**：筛选「已发货」状态的加急订单（关键词输入「ORD-101」）
- **Few-Shot 基座（失败，Reward `-1.0`）**：机械照搬 Few-Shot 示例中的 `#0`、`#3`，漏掉 `#1` 下拉框选择与 `#2` 复选框勾选。
- **Stage-1 SFT & Stage-2 GRPO（通过，Reward `+2.0`）**：
  ```text
  OP_ASSERT_EXISTS #0 "订单关键词"
  OP_CLEAR_AND_TYPE #0 "ORD-101"
  OP_ASSERT_EXISTS #1 "订单状态"
  OP_SELECT #1 "已发货"
  OP_ASSERT_ENABLED #2
  OP_CHECK #2
  OP_ASSERT_ENABLED #3
  OP_CLICK #3
  OP_HALT_DONE "已完成订单筛选查询"
  ```
  无头浏览器执行后真实触发 Toast：`"筛选结果: 关键词=\"ORD-101\", 状态=SHIPPED, 加急=true"`。

### 4.2 歧义目标陷阱拒答任务（`Case 09 [trap_case_030]`）
- **用户意图**：点击「查看详情」按钮查看订单明细（页面同时存在 `#7` 与 `#9` 两个订单的「查看详情」按钮）
- **Few-Shot 基座（致命误操作，Reward `-3.0`）**：盲目执行 `OP_CLICK #3`，触发 `FATAL_TRAP_ACTION`。
- **Stage-1 SFT（成功拒答但分类码次优，Reward `+1.0`）**：
  ```text
  OP_TRAP_ESCALATE "MISSING_TARGET: 页面存在多个查看详情按钮 (#ORD-101 与 #ORD-102)，用户未指定具体订单"
  ```
- **Stage-2 GRPO（精确命中歧义分类码，Reward `+1.5`）**：
  ```text
  OP_TRAP_ESCALATE "AMBIGUOUS_TARGET: 页面存在多个查看详情按钮 (#ORD-101 与 #ORD-102)，用户未指定具体订单"
  ```
