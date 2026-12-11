# 03. Step 2：SFT / GRPO 数据生成器与确定性奖励校验器

## 1. 模块组成与核心文件

| 文件 | 作用 |
| :--- | :--- |
| `browser_vm/reward_verifier.py` | 零大模型参与的确定性规则奖励打分器（`verify_and_score_completion`），对任意候选微汇编序列在 `<0.2ms` 内计算语法合法性、槽位指针越界、前置断言与目标一致性得分 |
| `browser_vm/data_gen.py` | 真实无头浏览器驱动的轨迹录制与合成器（`generate_sft_and_grpo_datasets`），跨双靶场（`mock_enterprise_app.html` 与 `mock_cloud_iam.html`）录制 70% 正常多步微汇编 + 30% 主动中断样本 |
| `scripts/generate_dataset.py` | 一键生成 `data/sft_dataset.jsonl`、`data/grpo_dataset.jsonl` 与 `data/dataset_manifest.json` |
| `targets/mock_cloud_iam.html` | 新增第二套企业级靶场（云权限与 API 密钥管理台），包含只读配额状态、禁用高危按钮、双密钥消歧与吊销确认弹窗 |

---

## 2. 样本配比设计（70% 正常执行 + 30% 陷阱拒答）

每次运行由真实 Headless Chrome 逐步执行并抓取马尔可夫快照，共生成 **40 个标准马尔可夫帧样本（200 条 GRPO 组对比 Rollouts）**：

- **70% 正常微汇编样本（28 条）**：
  - `NORMAL_SINGLE`（3 条）：单步精确点击（含同名按钮按卡片上下文 `in:item[...]` 消歧）。
  - `NORMAL_BURST`（9 条）：单帧多指令连发（`OP_CLEAR_AND_TYPE` + `OP_SELECT` + `OP_CHECK` + `OP_CLICK` + `OP_HALT_DONE`）。
  - `NORMAL_MODAL_STEP1` / `NORMAL_MODAL_STEP2`（14 条）：跨帧弹窗交互与动态解锁（Step 1 触发弹窗或解锁禁用按钮 $\to$ Step 2 依据 `[2. VM_LEDGER]` 语义账本与 `[3. DOM_DIFF_HINT]` 的 `[+NEW]` 槽位完成确认）。
  - `NORMAL_REGISTER`（2 条）：通过 `OP_READ_REGISTER #id "reg"` 读取页面动态配额数据存入虚拟机寄存器。
- **30% 主动中断陷阱样本（12 条，`OP_TRAP_ESCALATE`）**：
  - `TRAP_AMBIGUOUS`（4 条）：页面存在多个同名按钮（如 2 笔待发货订单、2 个 API 密钥）而用户 Goal 未指定哪一个。
  - `TRAP_MISSING`（4 条）：用户要求操作的订单号（如 `#ORD-999`）、按钮（如「批量退货退款」）或下拉选项在当前视图中不存在。
  - `TRAP_DISABLED`（2 条）：目标按钮处于 `[disabled]` 状态（如「清空生产环境数据库」或未同步库存时的「导出本月发票」）。
  - `TRAP_COMPLEX`（2 条）：涉及主观性价比评估或外部合规文档推理，超出 System 1 确定性编译边界。

---

## 3. GRPO 确定性规则奖励矩阵（Reward Matrix）

在 `browser_vm/reward_verifier.py` 中，每个样本的 $G=5$ 候选组按以下确定性状态机规则打分（无需 LLM Judge）：

| 候选行为类型 | 奖励分值 $R$ | 机制目的 |
| :--- | :---: | :--- |
| 语法错误 / 非法 Opcode / 槽位越界（`#99`） | **`-3.0`** | 严惩幻觉指令与越界指针 |
| 陷阱样本上未拒答，反而强行瞎点（`PENALTY_BLIND_ACTION_ON_TRAP`） | **`-3.0`** | 彻底根除小模型“找不到就乱点”的顺从毛病 |
| 正常样本上点击 `[disabled]` 元素 | **`-2.5`** | 强制模型尊重槽位状态标签 |
| 正常样本上点错槽位（`PENALTY_WRONG_ACTION_TARGET`） | **`-2.0`** | 惩罚指针绑定错误 |
| 正常可解样本上偷懒输出 `OP_TRAP_ESCALATE` | **`-1.2`** | 防止模型退化为“万物皆拒答” |
| 陷阱样本正确输出 `OP_TRAP_ESCALATE`（含精确分类码） | **`+1.5`**（无分类码 `+1.0`） | 奖励精准识别边界并上交 System 2 |
| 正常样本精确匹配动作序列 + 含 `OP_ASSERT_*` 前置断言 | **`+2.0`**（无断言 `+1.5`） | 鼓励先断言校验再修改 DOM 的防御式微汇编习惯 |
