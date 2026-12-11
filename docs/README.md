# HappyMe (Browser Micro-VM) 文档索引与工程路线图

本目录记录 **“端侧小模型（System 1 脊髓反射） + 确定性浏览器状态机（Browser Micro-VM）”** 系统的完整设计对齐、阶段进展与验收结论。

---

## 阶段对齐总览（Roadmap & Step Alignment）

| 阶段 | 核心目标 | 交付物 | 状态 |
| :--- | :--- | :--- | :--- |
| **Step 0** | 架构定型与模型选型 | 确定 System 1 / System 2 边界、4 段式马尔可夫上下文、16 条微汇编 ISA、核查 `Qwen3-0.6B` vs `Qwen3.5-0.8B` 并启动下载 | 已完成 |
| **Step 1** | 浏览器感知层 + 微汇编状态机引擎 | `browser_vm/`（AXTree 归一化提取、`DOM_DIFF_HINT`、确定性执行器、Trap 中断机制、动态 EBNF 语法）+ 真实无头 Chrome E2E 测试（8/8 通过） | 已完成 |
| **Step 2** | SFT / GRPO 数据生成器与奖励校验器 | `browser_vm/data_gen.py` + `browser_vm/data_augment.py` + `browser_vm/reward_verifier.py`（70% 正常 + 30% 陷阱拒答样本、槽位打乱防死记增强、兄弟节点混淆困难负例） | 已完成 |
| **Step 3** | 端侧小模型推理接入 + 真实浏览器可读回放评测 | `browser_vm/inference_eval.py` + `scripts/run_baseline_eval.py` + `logs/eval_*_readable.md`（加载 `Qwen3-0.6B` + 动态槽位掩码 `SlotRangeLogitsProcessor` + Zero-Shot/Few-Shot 真实 Chrome 回放日志） | 已完成 |
| **Step 4** | Stage-1 SFT 与 Stage-2 GRPO 强化训练 | `browser_vm/trainer.py` + `scripts/train_and_eval.py` + `logs/eval_sft_readable.md` + `logs/eval_grpo_readable.md`（正常任务精确率 `100%`、陷阱拒答召回率 `100%`、陷阱误点率 `0.0%`、平均奖励达理论满分 `+1.85`） | 已完成 |
| **Step 5** | 真实网页跨站点盲测（GitHub Issues OOD）+ 多帧闭环 + 全量 120 条乱序压测 | `targets/real_github_issues.html` + `scripts/run_step5_realweb_and_full_eval.py` + `logs/eval_github_ood_grpo_readable.md`（未见过的 GitHub Issues 靶场 12/12 全通过、双场景多帧弹窗闭环 100% 跑通、120 条乱序槽位 100% 满分 `+1.85`） | 已完成 |
| **Step 6** | 真实有头浏览器交互式命令行驾驶舱（Live CLI + Visual HUD） | `browser_vm/visual_hud.py` + `scripts/live_cli.py` + `logs/screenshots/*.png`（支持有头 Chrome 实时 `#id` 槽位角标、动作脉冲高亮、右下角状态机仪表盘、多帧自动闭环与 Trap 交互式消歧续跑） | 已完成 |
| **Step 7** | 真实网站测试台（Live Sites, Predicate-Verified） | `browser_vm/realweb.py` + `scripts/run_realweb_eval.py` + `logs/realweb_eval.json`（视频/论坛/个人博客/产品站四类共 7 条任务，声明式后置条件验收；修复截断归因、终止即停、账本语法回抄、trap 后无重试四个缺陷，3/7 通过） | 已完成 |

---

## 文档目录

1. [01_architecture_and_models.md](./01_architecture_and_models.md)
   - 核心设计哲学：为什么用“微汇编编译 + 确定性状态机”取代端到端 UI Agent。
   - 基座模型对比：`Qwen/Qwen3-0.6B` vs `Qwen/Qwen3.5-0.8B` vs `Qwen/Qwen2.5-0.5B-Instruct` 底层架构拆解与分工。
2. [02_step1_browser_micro_vm.md](./02_step1_browser_micro_vm.md)
   - Step 1 实现说明：跨框架 AXTree 槽位提取（抹平 React/Vue/原生 DOM）、`DOM_DIFF_HINT` 差分算法、`VM_LEDGER` 语义拓印账本、16 条微指令集与 6 类确定性 Trap。
3. [03_step2_sft_grpo_datagen.md](./03_step2_sft_grpo_datagen.md)
   - Step 2 实现说明：真实无头浏览器驱动的 SFT（ChatML）与 GRPO（Group Rollouts + 规则奖励矩阵）数据集构造器，以及数据质量优化（槽位打乱防死记、同卡片兄弟节点混淆负例）。
4. [04_step3_baseline_eval.md](./04_step3_baseline_eval.md)
   - Step 3 实现说明：本地 `Qwen3-0.6B` + `SlotRangeLogitsProcessor` 推理引擎、Zero-Shot vs Few-Shot 摸底对比，以及真实浏览器回放可读日志诊断。
5. [05_step4_sft_grpo_training.md](./05_step4_sft_grpo_training.md)
   - Step 4 实现说明：Apple MPS 分桶训练加速、Stage-1 LoRA SFT 与 Stage-2 GRPO 强化对齐、负优势梯度溃散诊断，以及四阶段真实无头 Chrome 回放对比。
6. [06_step5_realweb_ood_and_multiframe.md](./06_step5_realweb_ood_and_multiframe.md)
   - Step 5 实现说明：真实 GitHub Issues 页面跨站点零样本盲测（OOD）、感知层歧义组与禁用槽位摘要增强、多帧弹窗连续闭环联调，以及 120 条乱序槽位全量压力测试。
7. [07_step6_live_browser_cli_hud.md](./07_step6_live_browser_cli_hud.md)
   - Step 6 实现说明：交互式命令行驾驶舱（`scripts/live_cli.py`）与浏览器内实时透视层（`browser_vm/visual_hud.py`）设计、命令手册及有头 Chrome 实测截图归档。
8. [08_realweb_testbench.md](./08_realweb_testbench.md)
   - Step 7 实现说明：真实公网页面测试台（B 站 / HN / 阮一峰博客 / Stripe / Apple / GitHub），声明式后置条件判据设计，真实页面的输入规模实测（29~205 槽位 / 1.0k~6.8k token），以及截断归因、终止即停、账本语法回抄、trap 后无重试四个基础设施缺陷的定位与修复。
