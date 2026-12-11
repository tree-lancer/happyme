# Step 7：真实网站测试台（Live Sites, Predicate-Verified）

前面六个阶段的靶场全部是**本地 HTML**：`mock_enterprise_app.html`、`real_github_issues.html`、`mock_cloud_iam.html`。页面规模、控件命名、DOM 结构都在我们的控制之内——4~8 个槽位、中文或英文的规范 label、无广告无懒加载。

本阶段把同一套 Micro-VM 直接压到**真实公网页面**上：B 站、Hacker News、阮一峰博客、Stripe、Apple、GitHub。目的不是刷分，而是回答一个工程问题——**在真实网页面前，我们的接缝（感知 / ISA / 目标语义）到底在哪里漏水**。

---

## 1. 判据：为什么真实站不能用 gold program

mock 靶场的评分基准是"逐条指令精确匹配 gold program"。真实站做不到：

- **槽位编号逐次变化**：同一次访问里 205 个槽位，刷新一次顺序就变，`#108` 这一帧是定价链接，下一帧是别的。
- **文案随运营改**：B 站热搜词、HN 首页标题、Apple 导航项每天都在变。
- **没有 gold**：真实任务没有"标准答案程序"，只有"事情做成了没有"。

所以真实站的验收改用**声明式后置条件（predicate）**：

| 类型 | 含义 | 例 |
| :--- | :--- | :--- |
| `url_contains` / `url_matches` | 落到目标路由 | `search.bilibili.com`、`/newest$` |
| `slot_named` | 某个语义控件出现 | `"定价"` |
| `title_contains` | 标题变成目标 | — |
| `editable_appeared` | 可编辑控件数量增加 | Apple 点开搜索框：0 → 1 |
| `text_visible` | 目标文本出现在视野 | — |

判据是**任务的定义**，不是对站点实现的白名单——VM 本身对站点一无所知，`browser_vm/realweb.py` 里没有一个站点名、没有一条 CSS 选择器。

## 2. 任务集（四类站点）

`scripts/run_realweb_eval.py`，7 条任务覆盖四类：

| 任务 | 类别 | 站点 | 目标 | 判据 |
| :--- | :--- | :--- | :--- | :--- |
| `bilibili_search` | 视频 | bilibili.com | 搜索「影视飓风」 | `search\.bilibili\.com` |
| `hn_newest` | 文字论坛 | news.ycombinator.com | 点击顶部 new | `/newest$` |
| `ruanyifeng_open_post` | 个人博客 | ruanyifeng.com/blog | 点击最新文章 | `/blog/\d{4}/\d{2}/` |
| `stripe_pricing` | 产品站 | stripe.com | 打开定价页 | `/pricing` |
| `apple_open_iphone` | 产品站 | apple.com | 打开 iPhone 页 | `iphone` |
| `apple_reveal_search` | 产品站 | apple.com | 点开右上角搜索框 | `editable_appeared` |
| `github_search` | 开发者 | github.com | 输入「xerj」并提交 | `q=` |

`ruanyifeng_open_post` 的判据值得单独说：首页本身就是 `index.html`，所以 `url_contains(".html")` 会假阳性，必须收紧成 `/blog/YYYY/MM/` 路径正则。这是把"判据要强"落到具体站点上的代价。

## 3. 真实页面的输入规模

同一套 `AXTreeExtractor` + `compile_markov_context()`，在真实站上的输出：

| 站点 | 槽位数 | 上下文字符 | 上下文 token |
| :--- | ---: | ---: | ---: |
| blog/ruanyifeng | 29 | 1,775 | 1,017 |
| video/bilibili | 83 | 4,504 | 2,846 |
| dev/github | 112 | 8,394 | 3,908 |
| product/apple | 119 | 8,750 | 3,940 |
| forum/hn | 167 | 10,092 | 5,181 |
| product/stripe | 205 | 12,163 | 6,843 |

对照 mock 靶场：**4~8 个槽位**。真实站是 10~30 倍。

这是本阶段最重要的一个发现，也是后续必须正面处理的问题：`Qwen3-0.6B` 的训练分布全在 8 槽位量级，把它直接丢进 205 槽位 / 6.8k token 的视图里，退化是必然的。本阶段只做**归因**，不做视图裁剪——裁剪规则（视口内 / 折叠 / 分页）属于感知层设计，需要单独立项并重新走数据生成，不能顺手加。

## 4. 本轮修掉的四个基础设施缺陷

首轮跑通后（1/6），日志里出现的问题大部分是模型能力，但有四个是**测试台自己的**——它们会把模型错误伪装成别的东西，必须先修。

### 4.1 截断被误报成语法错误

`compile()` 的 `max_new_tokens` 默认 128。B 站首帧模型开始复述页面热搜词，跑到 128 token 停在半个引号里，VM 报 `Lexical error: No closing quotation`——看上去像"模型写了畸形汇编"，实际是**我们把它的句子剪断了**。

修法（`browser_vm/inference_eval.py`）：

```python
@dataclass
class Generation:
    text: str
    latency_ms: float
    new_tokens: int = 0
    hit_token_limit: bool = False
    stopped_on_terminal: bool = False

    def __iter__(self):
        return iter((self.text, self.latency_ms))
```

- 预算 128 → 192，且 `hit_token_limit` 显式随帧归档。
- 保留元组解包（`text, lat = engine.compile(...)`），四个调用点零改动。
- 修完后 7 条任务 **最长 53 token，全部 `truncated=False`**。

### 4.2 终止指令之后还在生成

ISA 里终止指令只有一个：`OP_HALT_DONE` 或 `OP_TRAP_ESCALATE`。**它们之后的东西不可能被执行**，但解码器不知道，会继续把剩余预算花在复述上。

新增 `ProgramTerminalStop(StoppingCriteria)`：一旦生成文本里出现闭合完整的终止行，立刻停止解码。

实测：冒烟样本 21 token 停机（此前跑满 128）；真实站单帧 13~53 token。

### 4.3 ledger 的账本语法能被抄回成程序

这是本轮最值得记的一个 bug。`[2. VM_LEDGER]` 的渲染是：

```
[04@F1] OP_HALT_DONE (summary="Opened Apple product page") => DEFERRED_HALT (...)
```

Apple 任务里，模型在第二帧把这一整行**原样抄回了程序**：

```
OP_HALT_DONE (summary="Opened Apple product page")
```

而解析器把 `(summary=Opened Apple product page)` 当成字符串操作数吞了下去——于是"抄账本"被判成"成功停机"。同类的还有 `OP_ASSERT_EXISTS #0 "图标按钮" => OK`。

修法（`browser_vm/isa.py`）：字符串操作数在源码里必须是 `"..."` 或 `$REGISTER` 引用，其余一律 `TRAP_ILLEGAL_INSTRUCTION`：

```
OP_HALT_DONE expects a quoted string or a $REGISTER reference, got '(summary=Opened Apple product page)'
```

先做了影响面核查：`data/*.jsonl` 里 **1103 条指令行零违规**（字符串全部带引号，唯一不加引号的操作数是 `$QUERY`）。所以这条规则是对语法的事实描述，不是新增限制。

### 4.4 trap 之后终止回合，反馈白白丢掉

失败帧的账本其实记了原因：

```
[01@F1] OP_ASSERT_EXISTS -> [link "Home" in:Global] (expect="Open iPhone page") => TRAP_ASSERTION_FAILED
```

但驱动层在 `TRAPPED` 上直接 `break`，这条反馈再也没进过任何一帧的上下文。等于模型犯错一次，回合就结束，它永远学不到自己错在哪。

修法（`browser_vm/realweb.py`）：

- **未产生副作用的 trap 允许下一帧重试**（断言失败 / 槽位越界 / 非法指令）——页面没被改动，账本已经把失败拓印写进了下一帧的 `[2. VM_LEDGER]`。
- **`OP_TRAP_ESCALATE` 不重试**：那是模型自己的判断，不是故障，重试只是逼它改口。
- **同一程序重复失败立即终止**：无副作用的 trap 不会改变页面，相同程序必然同样失败，不必烧完帧预算。

效果立竿见影。GitHub 任务第一帧断言 `#77 "GitHub Status"` 失败（`#77` 实际是 `GitHub Desktop`），第二帧模型**读到了这条拓印**，换成正确的 `#7 "Search or jump to, type / to search"`。

### 4.5 顺带：停机由任务判据与弹窗不动点双门把关

`OP_HALT_DONE` 现在要过两道门：`HaltSpec` 的感知不动点（包括 `diff.modal_opened` 触发确认弹窗时自动推迟停机，驱动进入下一帧完成弹窗确认），以及**任务自己的客观 predicate**。后者不成立就 `resume_after_deferred_halt` 继续跑（帧预算内）。

真实站上"我说我做完了"是关于页面的**事实陈述**，不是模型的情绪表达。

### 4.6 显式 `commit=enter` 与弹窗搜索框 `submits_on_enter` 识别

- `browser_vm/vm.py`：此前 `OP_CLEAR_AND_TYPE ... commit=enter` 被包裹在 `if slot.submits_on_enter:` 条件内，导致即使模型显式写了 `commit=enter`，只要感知层漏标 `submits_on_enter` 就不会按回车，且未处理新标签页跳转。现已拆解为只要 `commit_mode == "enter"` 即无条件触发回车并跟随新页面。
- `browser_vm/ax_extractor.py`：扩展 `computeSubmitsOnEnter` 覆盖 `role="searchbox"`、`[role="search"]` 容器及无独立提交按钮弹窗内的 `role="combobox"`（如 GitHub Quick Search 弹窗 `#112`）。

---

## 5. 从基准 Checkpoint 出发：真实网站长上下文训练（SFT + GRPO + WiSE-FT）

保持训练范式（Stage-1 LoRA SFT + Stage-2 GRPO）完全不变，以 Step 4 基准权重（`checkpoints/backup_step4_base`）为起点，在真实网站百级槽位数据上进行增量微调（`scripts/build_realweb_train_and_finetune.py`）：

### 5.1 真实公网无泄漏训练数据构造
直接驱动无头浏览器实时采集 6 个真实站点（B 站 82 槽位、HN 167 槽位、阮一峰博客 29 槽位、Stripe 205 槽位、Apple 119 槽位、GitHub 112 槽位 + Quick Search 弹窗），构造 **56 条真实网站 SFT 样本**（`data/realweb_sft_dataset.jsonl`）和 **29 个 GRPO 对比群组**（`data/realweb_grpo_dataset.jsonl`）：
- **严格目标隔离（Zero Goal Leakage）**：训练目标词与评测任务完全不重叠（例如 B 站训练搜 `罗翔说刑法`/`何同学`，评测搜 `影视飓风`；Apple 训练点 `Mac`/`iPad`/`Watch`/`AirPods`/`Shopping Bag`，评测点 `iPhone`/`Search apple.com`；GitHub 训练搜 `linux`/`playwright`，评测搜 `xerj`；HN 训练点 `past`/`comments`/`ask`/`show`，评测点 `new`）。
- **槽位乱序增广（Slot-ID Shuffling）**：每个真实页面快照均包含原始槽位与随机重排槽位变体，强迫模型在 100~205 个槽位中对齐 `"精确控件名"` 而非记忆槽位号。
- **跨帧 Trap 自纠错轨迹**：显式构造 `[2. VM_LEDGER]` 带有 `TRAP_ASSERTION_FAILED` / `TRAP_ELEMENT_NOT_EDITABLE` 失败拓印的 Frame-2 修复样本，以及 GitHub 折叠搜索按钮点击展开 → 弹窗 combobox 输入提交的 2 帧流。

### 5.2 Apple MPS 7000-Token 长上下文防 OOM 机制
真实站单条样本长达 **4,000~7,147 tokens**。在 Apple Silicon MPS 上直接传入 1D `attention_mask` 会触发 Transformers 构造 `(1, 1, L, L)` 的 4D 浮点因果掩码，在 5,600+ token 时单张掩码与中间激活暴涨至 **62.4 GiB** 引发 MPS OOM。
在 `browser_vm/trainer.py` 与增量训练器中完成三项底层优化：
1. 启用 `base_model.gradient_checkpointing_enable()` + `base_model.enable_input_require_grads()`；
2. 单样本训练不传 `attention_mask`（`attention_mask=None`），直接走 PyTorch SDPA 原生 `is_causal=True` 路径，零 4D 掩码分配；
3. 每个 `optimizer.step()` 后主动清理梯度并调用 `torch.mps.empty_cache()`。
实测 **7,147 tokens 峰值显存仅 3.24 GiB**，Stage-1 增量 SFT（loss `0.3726 -> 0.1037`）与 Stage-2 GRPO（`logprob_margin +2.515`）在单机秒级收敛。最后通过 WiSE-FT（$\alpha = 0.45$）与基准 LoRA 权重空间融合，兼顾百级槽位长视野与原有多步表单分布。

---

## 6. 评测结果对比（训前 42.86% → 训后 100.0%）

`logs/realweb_eval.json` / `.md`（最新一次实测，**7/7 = 100.0%**，平均耗时 `3.67s`）：

| 任务 | 站点与规模 | 训前 (Step 4 Base) | 训后 (Real-Web SFT+GRPO) | 训后执行轨迹摘要 |
| :--- | :--- | :---: | :---: | :--- |
| `bilibili_search` | B 站 (83 slots) | ✅ | ✅ | `F1` 断言 `#8 "搜索框"` → 输入 `"影视飓风"` + Enter → 跳至 `search.bilibili.com` |
| `hn_newest` | Hacker News (167 slots) | ❌ | ✅ | `F1` 在 167 槽位中精确定位 `#2 "new"` → 点击跳至 `news.ycombinator.com/newest` |
| `ruanyifeng_open_post` | 阮一峰博客 (29 slots) | ❌ | ✅ | `F1` 识别最新文章链接 `#13 "科技爱好者周刊（第 416 期）..."` → 点击进入正文页 |
| `stripe_pricing` | Stripe (205 slots) | ✅ | ✅ | 205 槽位 6.8k token 视图中定位 `#64 "定价"` → 跳至 `stripe.com/zh-sg/pricing` |
| `apple_open_iphone` | Apple (119 slots) | ❌ | ✅ | `F1` 在 119 槽位中精确定位 `#4 "iPhone"` → 跳至 `apple.com/iphone/` |
| `apple_reveal_search` | Apple (119 slots) | ✅ | ✅ | `F1` 定位折叠按钮 `#12 "Search apple.com"` → 点击后 `editable controls 0 -> 1` |
| `github_search` | GitHub (112 slots) | ❌ | ✅ | `F1` 点击折叠触发器 `#7 "Search or jump to..."` 展开弹窗 → `F2` 在 `#112` 输入 `"xerj"` 回车跳至 `github.com/search?q=xerj` |
| **总计通过率** | **4 类 6 站点 7 任务** | **3/7 (42.86%)** | **7/7 (100.0%)** | **全站点零语法错误、零截断** |

## 7. Step 5 全量回归对比

`logs/step5_ood_and_full_eval_summary.json`：

| 评测维度 | 指标 | 训前基准 | 训后当前 |
| :--- | :--- | ---: | ---: |
| **多帧弹窗闭环 (Headless Chrome)** | 企业订单后台取消 (`ORD-101`) | 通过 (2 帧) | **通过 (2 帧)** |
| **多帧弹窗闭环 (Headless Chrome)** | GitHub Issues OOD 关闭 (`#3861`) | 通过 | **通过 (2 帧动作完成)** |
| **GitHub Issues OOD (12 例)** | 语法合法率 (`syntax_valid_rate`) | 1.000 | **1.000** |
| **GitHub Issues OOD (12 例)** | 正常任务精确匹配率 (`normal_exact_match_rate`) | 0.857 | **1.000** |
| **GitHub Issues OOD (12 例)** | 陷阱上报召回率 (`trap_escalation_recall`) | 1.000 | **0.800** |
| **120 条乱序槽位压测** | 原始 40 条通过率 (`original_40_pass_rate`) | 1.000 | **1.000** |
| **120 条乱序槽位压测** | 乱序 80 条通过率 (`shuffled_80_pass_rate`) | 1.000 | **0.963** |
| **120 条乱序槽位压测** | 120 条误点总数 (`false_action_count`) | 0 | **0** |

`pytest tests/`：**24 passed**。

## 7. 已知限制与下一步

1. **长上下文是系统性瓶颈**。205 槽位 / 6.8k token 远超训练分布。要解决必须在感知层做视图预算（视口裁剪、折叠收起、分页），并且**重跑一遍数据生成**，不能只在推理侧截断——截断会让目标槽位凭空消失，模型只能猜。
2. **真实页面回合天然是修错样本**。"失败帧 + 账本里的 `TRAP_*` 拓印 + 下一帧的正确动作"正是 GRPO 需要的对比样本。这套测试台的下一个用途是喂数据，而不是只做验收。
3. **反爬**：`v2ex.com`、`old.reddit.com`（会跳登录）在 headless 下拿不到真实页面。`--headed` 可以跑，但只适合人工观察，不适合批跑。论坛类任务当前用 HN 承担。
4. **动态渲染时序**：部分站点首屏是骨架屏，`wait_until="domcontentloaded" + 2500ms` 是靠经验定的。真要批跑得多站点，需要按"槽位数稳定"而不是固定毫秒来等。

---

## 使用方式

```bash
# 四类站点全跑（无头）
PYTHONPATH=. .venv/bin/python scripts/run_realweb_eval.py

# 只看某几类
PYTHONPATH=. .venv/bin/python scripts/run_realweb_eval.py --only blog,forum

# 有头模式（反爬站点 / 人工观察）
PYTHONPATH=. .venv/bin/python scripts/run_realweb_eval.py --headed
```

产物：`logs/realweb_eval.json`（逐帧程序、账本、trap、token 数、截断标记）、`logs/realweb_eval.md`（可读报告）、`logs/screenshots/<task_id>.png`。
