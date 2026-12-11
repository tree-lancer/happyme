# 02. Step 1：浏览器感知层与微汇编虚拟机（Browser Micro-VM）

## 1. 模块职责与文件映射

Step 1 完成了小模型外围的**真实浏览器感知与确定性状态机闭环**，代码位于 `browser_vm/`：

| 文件 | 核心职责 |
| :--- | :--- |
| `browser_vm/types.py` | 定义 `SlotNode`、`PageSnapshot`、`DomDiffResult`、`LedgerEntry`、`MicroInstruction`、`TrapSignal`、`TrapType`、`VMStatus` 等强类型结构 |
| `browser_vm/ax_extractor.py` | 注入页面级 ARIA/DOM 探针，提取跨框架标准化的交互槽位 `#0..#N`、计算容器上下文路径 `context_path`、并在活体 DOM 挂载 `data-bvm-slot` 执行锚点 |
| `browser_vm/dom_diff.py` | 基于跨帧语义指纹 `backend_key` 计算 Frame $t-1 \to t$ 的增量差分（弹窗开关、Toast 提示、新增/修改/移除槽位） |
| `browser_vm/isa.py` | 16 条微汇编指令（4 大分类）词法/语法解析器、指针越界静态校验器、以及按当前帧槽位数动态生成的 EBNF/GBNF 受限语法 |
| `browser_vm/vm.py` | `BrowserMicroVM` 状态机核心：维护 4 段式马尔可夫上下文、执行前置断言与 Playwright 动作、管理寄存器与 `VM_LEDGER` 语义拓印账本 |

---

## 2. 跨框架感知层如何抹平 React / Vue / 原生 DOM

`ax_extractor.py` 中的 `_JS_EXTRACT_SLOTS` 在浏览器渲染帧内直接读取 `window.getComputedStyle`、`getBoundingClientRect` 与 WAI-ARIA 属性：
1. **角色归一化（Role Normalization）**：无论是 `<button>`、`<input type="submit">` 还是 React/Vue 常见的 `<div role="button" tabindex="0" onclick="...">`，统一归并为 `[button]`。
2. **无障碍名称计算（Accessible Name）**：按 `aria-label` $\to$ `aria-labelledby` $\to$ `<label for="...">` $\to$ 父级 `<label>` $\to$ `placeholder` $\to$ 文本内容优先级提取。
3. **局部上下文消歧路径（`context_path`）**：
   - 自动向上追溯所属卡片/表格行（`in:item[MacBook Pro 16寸 (#ORD-101)]`）或活动弹窗（`in:dialog[确认取消 ORD-102]`）或表单地标（`in:订单筛选表单`）。
   - 当页面同时存在多个同名按钮（例如多笔订单各自的「取消订单」，或背景页面的「取消」与弹窗内的「确认取消」）时，小模型仅靠单行槽位描述即可精确消歧或发现歧义。
4. **O(1) 确定性反查定位**：提取槽位 `#k` 时同步设置 `el.setAttribute('data-bvm-slot', k)`，Playwright 执行时直接调用 `page.locator('[data-bvm-slot="k"]')`，零 XPath 失效风险。

---

## 3. 四段式马尔可夫上下文（4-Segment Markov Context）

为了彻底消除多轮交互中的 `#id` 漂移，状态机在每一帧 $t$ 只向小模型提供以下 4 个固定段落：

1. **`[1. GOAL]`**：当前用户的自然语言意图。
2. **`[2. VM_LEDGER]`**：已执行动作的**语义拓印账本**与寄存器状态。
   - 记录格式：`[02@F1] OP_CLICK -> [button "取消订单" in:item[AirPods Pro 2代 (#ORD-102)]] => OK (clicked)`。
   - **关键设计**：账本擦除了过期的 `#10` 编号，只保留被操作元素的语义身份，防止模型在 Frame 2 继续引用旧编号。
3. **`[3. DOM_DIFF_HINT]`**：上一帧动作引发的页面增量变化（如 `MODAL_OPENED: "确认取消 ORD-102"`、`ADDED_SLOTS (4): #11..#14`、`TOAST/ALERT`）。
4. **`[4. CURRENT_VIEW]`**：当前帧唯一有效的槽位列表 `#0..#N`，新增槽位前缀标记 `[+NEW]`，值或状态变更槽位前缀标记 `[~MOD]`。

---

## 4. 16 条浏览器微汇编指令集（ISA）与 8 类 Trap 中断

### 指令集列表
- **Category A（前置断言）**：`OP_ASSERT_EXISTS #id ["substr"]`、`OP_ASSERT_ENABLED #id`、`OP_ASSERT_VALUE #id "val"`、`OP_ASSERT_URL "substr"`
- **Category B（DOM 动作）**：`OP_CLICK #id`、`OP_TYPE #id "text" [commit=enter|click|none]`、`OP_CLEAR_AND_TYPE #id "text" [commit=...]`、`OP_SELECT #id "opt"`、`OP_CHECK #id`、`OP_UNCHECK #id`、`OP_PRESS_KEY "key"`、`OP_SCROLL "dir" <px>`
- **操作数寄存器**：任意字符串操作数可写 `$QUERY`，在执行前由寄存器文件展开；未绑定时抛 `TRAP_UNDEFINED_REGISTER`，不会把字面量猜错地打到页面上。
- **Category C（寄存器与时序）**：`OP_READ_REGISTER #id "reg"`、`OP_WAIT_MS <ms>`
- **Category D（停机与主动中断）**：`OP_HALT_DONE ["summary"]`、`OP_TRAP_ESCALATE "reason"`

### 确定性中断类型（`TrapType`）
- `TRAP_MODEL_ESCALATE`：小模型主动识别出缺失目标、歧义目标、权限禁用或需高阶语义推理，输出 `OP_TRAP_ESCALATE "<CATEGORY>: <detail>"`。
- `TRAP_ASSERTION_FAILED`：`OP_ASSERT_*` 前置断言不满足，在发生真实点击/输入前安全熔断。
- `TRAP_INVALID_SLOT_REF`：引用的 `#id` 超出当前帧 `#0..#N` 范围。
- `TRAP_ELEMENT_NOT_INTERACTABLE`：试图操作 `[disabled]` 或 `[readonly]` 元素。
- `TRAP_ILLEGAL_INSTRUCTION`：未定义的 Opcode 或参数类型错误。
- `TRAP_EXECUTION_ERROR`：Playwright 底层执行超时或异常。
- `TRAP_UNCOMMITTED_INPUT`：向「回车即提交」的控件输入了值，但整个 burst 既没按 Enter 也没点同表单控件，值不会被页面采纳。Trap 带 `repair`（如 `OP_PRESS_KEY "Enter"`），由驱动循环显式修复并记账，VM 不替模型猜。
- `TRAP_UNDEFINED_REGISTER`：操作数引用了未绑定的寄存器。
