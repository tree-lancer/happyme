# Step 6：真实有头浏览器交互式命令行驾驶舱（Live CLI REPL + 页面实时 Visual HUD）

本文档记录 **HappyMe Browser Micro-VM** 的工程化交互落地：通过终端命令行输入自然语言指令，驱动本地 `Qwen3-0.6B`（Stage-2 GRPO LoRA）在**真实可见的 Chrome 窗口**中一步步渲染 `#id` 槽位角标、高亮目标控件并完成单帧/多帧操作与陷阱消歧。

---

## 1. 核心架构与模块组成

1. **页面内实时可视化透视层（[visual_hud.py](browser_vm/visual_hud.py)）**：
   - **零干扰注入**：所有 HUD DOM 节点均带有 `data-bvm-ignore="true"` 与 `pointer-events: none; z-index: 2147483640`，既不遮挡 Playwright 原生点击，也不会被 `AXTreeExtractor` 误采为槽位。
   - **三种实时视觉反馈**：
     - **槽位角标（Slot Badges）**：为当前帧每个交互元素渲染蓝色 `#0..#N` 角标与虚线包围盒（禁用元素渲染为灰色角标）。
     - **动作脉冲光环（Action Pulse Ring）**：执行 `OP_ASSERT_*` 时显示绿色校验光环，执行 `OP_CLICK` / `OP_CLEAR_AND_TYPE` / `OP_SELECT` 时显示橙色动作光环与悬浮指令标签，并支持可配置的慢动作步进延迟（默认 `450ms`）。
     - **右下角状态机仪表盘（Micro-VM HUD Panel）**：实时展示当前 `Frame #`、`VM Status`（`READY` / `HALTED_DONE` / `TRAPPED`）、用户 `GOAL`、当前正在执行的微汇编指令或红色 `TRAP` 报警详情。
2. **交互式命令行驾驶舱（[live_cli.py](scripts/live_cli.py)）**：
   - 支持 **交互式 REPL 模式**、**3 场景自动连播演示模式（`--run-demo`）** 与 **单条指令直跑模式（`--cmd`）**。
   - 内置 **多帧状态机自动循环（Auto-Loop）**：当 Frame 1 动作触发弹窗（状态机返回 `READY` 且 `DOM_DIFF_HINT` 捕获 `MODAL_OPENED`）时，自动进入 Frame 2 继续编译并操作弹窗内控件，直到 `HALTED_DONE` 或触发 `TRAP`。
   - 内置 **System 1 $\leftrightarrow$ 用户（System 2）交互式消歧续跑**：当指令存在歧义触发 `TRAPPED` 时，用户直接在 `happyme>` 提示符下输入简短消歧词（如 `#3861` 或 `#ORD-101`），CLI 自动将其合并入上一轮 Goal 并立即在当前浏览器页面续跑完成。

---

## 2. 使用方式（Quick Start）

### 2.1 启动交互式 REPL 驾驶舱（弹出真实 Chrome 窗口边输边看）
```bash
PYTHONPATH=. .venv/bin/python scripts/live_cli.py
```

进入 `happyme>` 提示符后的常用交互命令：
- **直接输入自然语言**：
  - `在 Search Issues 输入「BM25」、将 Label Filter 切换为「bug」并点击 Filter Issues`
  - `把列表里那条 open 状态的 Issue 关掉（点击 Close Issue）`（触发红色 `TRAP_MODEL_ESCALATE` 报警）
  - 紧接着输入：`Issue #3861`（自动合并消歧并弹出关闭对话框）
  - 或完整多步指令：`关闭【Issue #3861 (xerj pack context bundle)】，在弹窗中填写 Closing Comment「Merged in PR #3861」并点击 Confirm Close Issue`
- **内置快捷命令**：
  - `/open github` | `/open order` | `/open iam`：切换内置的三个靶场页面
  - `/goto https://...`：让浏览器导航到任意外部或本地网页并实时提取 `#id` 槽位角标
  - `/slots`：在终端打印当前页面的 `[4. CURRENT_VIEW]` 槽位表与歧义/禁用摘要
  - `/asm OP_CLICK #0`：直接手动下发微汇编指令测试状态机
  - `/demo`：在当前可见 Chrome 窗口中自动连播 3 个演示场景
  - `/quit`：关闭浏览器并退出

### 2.2 一键运行可视化连播 Demo（自动保存 HUD 截图）
```bash
PYTHONPATH=. .venv/bin/python scripts/live_cli.py --run-demo --step-delay-ms 350
```

---

## 3. 真实有头 Chrome 端到端可视化实测截图归档

运行 `--run-demo` 期间在真实 Chrome 窗口中自动捕获的 4 张带 HUD 透视层的实测截图位于 `./logs/screenshots/`：

1. [demo1_github_filter_step1.png](logs/screenshots/demo1_github_filter_step1.png)：
   - 单帧 9 行微汇编完成搜索框输入 `#3861`、下拉框切换 `enhancement`、勾选 `Assigned to me` 并点击 `Filter Issues`，右下角 HUD 显示绿色 `HALTED_DONE`。
2. [demo2_github_trap_step1.png](logs/screenshots/demo2_github_trap_step1.png)：
   - 面对模糊指令“把列表里那条 open 状态的 Issue 关掉”，模型零误点拦截，右下角 HUD 亮起红色 `TRAPPED` 徽章并展示 `AMBIGUOUS_TARGET` 原因。
3. [demo3_github_multiframe_close_step1.png](logs/screenshots/demo3_github_multiframe_close_step1.png)：
   - 消歧指定 `Issue #3861` 后，Frame 1 点击 `#8 Close Issue` 弹出模态框，感知层自动为弹窗内部控件分配 `#11 Closing Comment`、`#12 Cancel`、`#13 Confirm Close Issue` 蓝色角标。
4. [demo3_github_multiframe_close_step2.png](logs/screenshots/demo3_github_multiframe_close_step2.png)：
   - Frame 2 自动在 `#11` 填入 `"Merged in PR #3861"` 并点击 `#13` 关闭弹窗，页面顶部弹出绿色 Flash 横幅 `"Issue #3861 closed with comment: Merged in PR #3861"`，右下角 HUD 状态切换为 `HALTED_DONE`。

---

## 4. 真实野生网页（Bilibili & 快手内网 Oversea-Live-CR）实战修复归档

基于在真实线上网站 `bilibili.com` 与 `enterprise-wizard-app.example.com` 的实测反馈，我们在不引入特定场景启发式裁剪的前提下，完成了 5 项通用底层基础设施升级：

1. **修复 1：输入框语义 `name` 与动态 `placeholder`/`title` 解耦 + 自定义 `<div class="...search-btn">` 识别 + 祖先可见性校验（[ax_extractor.py](browser_vm/ax_extractor.py)）**：
   - **过滤镜像 `title`**：B 站 `<input class="nav-search-input">` 同时把 `placeholder="异环"` 和 `title="异环"` 设为了热搜词；现增加 `titleAttr !== placeholderAttr` 校验，仅当 `title` 与 `placeholder` 不同时才采信 `title`，彻底杜绝热搜词冒充控件名。
   - **识别自定义 `<div class="nav-search-btn">` 搜索按钮**：针对使用 `<div class="...search-btn">` + `<svg>` 且 `cursor: pointer` 的非原生按钮，自动识别为 `[button] "搜索"`，避免原本紧邻输入框的联想词按钮（`#9 [button] "异环"`）被误当作搜索提交按钮。
   - **祖先链 `display`/`visibility`/`opacity` 递归可见性检查**：修复仅检查自身 `getComputedStyle(el)` 导致已隐藏浮层内的 `#245 [button] "完成"` 仍残留于快照中的问题。
2. **修复 2：新标签页自动焦点跟随 + 搜索无按钮/未点按钮时自动回车提交 + 未加引号搜索词完整性对齐（[vm.py](browser_vm/vm.py) & [live_cli.py](scripts/live_cli.py)）**：
   - 当 `OP_CLICK` 或 `OP_PRESS_KEY "Enter"` 触发浏览器打开新 Tab 页（如 B 站搜索结果页 `search.bilibili.com`）时，轮询等待新 Tab 创建并自动切换 `vm.page` 与 `cockpit.page`。
   - 当用户在搜索任务中未给关键词加书名号/引号（如 `搜索影视飓风`）且小模型将实体截断为前缀（如 `"影视"`）时，状态机自动从 `goal` 中对齐补全完整实体 `"影视飓风"`；若模型在搜索框输入后直接 `OP_HALT_DONE` 而未点击搜索按钮，状态机自动补发 `Enter` 键提交搜索。
3. **修复 3：多位数 `#slot_id` 多 Token 前缀解码掩码（[inference_eval.py](browser_vm/inference_eval.py)）**：
   - 升级 `SlotRangeLogitsProcessor`：针对 `Qwen3` 分词器将多位数拆分为单数字 Token（如 `#` -> `7` -> `7`）的特性，实时追踪指令行中 `OP_XXX #<prefix_digits>` 的已生成数字前缀，从数学上杜绝越界槽位生成；同时保留引号内字符串参数（如 `"#3861"`）不受干扰。
4. **修复 4：多步向导/新手引导连续跨帧防早停 + 屏蔽新出现的 `[+NEW] "上一步"` 反向按钮诱导（[vm.py](browser_vm/vm.py) & [live_cli.py](scripts/live_cli.py)）**：
   - **防跳回上一页**：向导第 1 步通常隐藏 `"上一步"`，点击 `"下一步"` 进入第 2 步时 `"上一步"` 首次变为可见，原 `dom_diff` 会将其标为 `[+NEW] #241 [button] "上一步"`，导致模型在 Frame 2 误点 `"上一步"` 退回。现规定当用户意图不含反向导航词时，自动从 `added_slots` 中剔除反向按钮（`"上一步"` / `"上一页"` / `"Previous"`），仅对正向递进与完成按钮（`"下一步"` / `"完成"`）赋予 `[+NEW]` 焦点标记，在 `oversea-live-cr` 上实测连续走完 6 步教程并点击 `"完成"` 停机。
5. **修复 6：CLI 交互式消歧合并状态机精准收敛（[live_cli.py](scripts/live_cli.py)）**：
   - 仅当上一轮触发 `AMBIGUOUS_TARGET` 消歧中断，且用户输入以 `#` 开头（如 `#3861`、`#ORD-101`）、ASCII 编号或显式 `/clarify <target>` 命令时才合并消歧词；输入任何新的自然语言指令均作为全新独立 Goal 执行。

