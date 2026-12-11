# HappyMe — In-Browser Micro-VM Agent (`product/`)

让 **Qwen3-0.6B + Stage-2 GRPO LoRA** 微虚拟机真正驻留在**你自己的日常 Chrome 浏览器**里（零 Playwright 沙盒隔离、保留你的登录态/Cookie、支持任意标签页随叫随到）。

---

## 1. 产品形态与架构（Why this form?）

要做到 **“Really sits in my own browser, 输入指令即刻在当前页执行”**，产品拆分为极简的两层：

```
┌───────────────────────────────────────────────────────────────────────────┐
│  Your Daily Google Chrome Browser (Manifest V3 Extension)                 │
│                                                                           │
│  ┌────────────────────────────────────┐  ┌─────────────────────────────┐  │
│  │ 1. In-Page Spotlight Bar (⌥K/Alt+K)│  │ 2. Chrome Native Side Panel │  │
│  │    & Bottom-Right Floating Pill    │  │    (Full VM Ledger & Slots) │  │
│  └─────────────────┬──────────────────┘  └──────────────┬──────────────┘  │
│                    └─────────────────┬──────────────────┘                 │
│                                      ▼                                    │
│  ┌─────────────────────────────────────────────────────────────────────┐  │
│  │ 3. In-Page Content VM (`content_vm.js`)                             │  │
│  │    • Canonical AXTree Slot Extractor (`#0..#N` + `data-bvm-slot`)   │  │
│  │    • Native DOM Micro-ISA Executor (`OP_ASSERT_*`, `OP_CLICK`,      │  │
│  │      `OP_CLEAR_AND_TYPE`, `OP_SELECT`, `OP_PRESS_KEY`, `OP_HALT`)   │  │
│  │    • Live Visual HUD (`#slot` badges + action spotlight boxes)      │  │
│  └───────────────────────────────────┬─────────────────────────────────┘  │
└──────────────────────────────────────┼────────────────────────────────────┘
                                       │ HTTP JSON (`127.0.0.1:17380`)
                                       ▼
┌───────────────────────────────────────────────────────────────────────────┐
│  4. Local Compiler Daemon (`product/daemon/server.py`)                    │
│     • Keeps `Qwen3-0.6B + Stage-2 GRPO LoRA` hot in Apple MPS VRAM        │
│     • Single Source of Truth: reuses `browser_vm` (`normalize_ax_snapshot`│
│       `compute_dom_diff`, `GoalSpec`, `compile_markov_context`, `isa.py`) │
└───────────────────────────────────────────────────────────────────────────┘
```

### 目录结构
```text
product/
├── README.md                        # 产品架构与使用指南
├── bin/
│   ├── happyme-daemon               # 本地 Qwen3-0.6B 守护进程管理 CLI (start|stop|status|logs)
│   └── happyme-launch-browser       # 一键拉起守护进程并打开预装扩展的 Chrome 窗口
├── daemon/
│   └── server.py                    # 本地常驻推理服务 (127.0.0.1:17380)
└── chrome-extension/                # Chrome Manifest V3 扩展包（可直接加载到任何 Chrome）
    ├── manifest.json
    ├── background.js                # 跨页面导航多帧状态机 & 守护进程桥接
    ├── content_vm.js                # 页内 AXTree 感知器 + Micro-VM 执行器 + HUD + ⌥K 悬浮命令栏
    ├── sidepanel.html               # Chrome 右侧常驻驾驶舱 UI
    └── sidepanel.js                 # 侧边栏交互逻辑
```

---

## 2. How-To：两种体验方式

### 方式一：装进你正在用的日常 Chrome（保留所有登录态与书签）

1. **启动本地 0.6B 编译守护进程**（后台常驻，占用约 1.2 GB 显存）：
   ```bash
   ./product/bin/happyme-daemon start
   ```
2. **在你的 Chrome 中加载扩展**：
   - 在你的 Chrome 地址栏输入 `chrome://extensions/` 并回车；
   - 打开右上角的 **「开发者模式（Developer mode）」**；
   - 点击左上角 **「加载已解压的扩展程序（Load unpacked）」**；
   - 选择目录：`./product/chrome-extension`。
3. **在任意网页唤起并执行**：
   - **页内悬浮命令栏**：在任何网页（如已打开的 B 站、GitHub、HN、阮一峰博客、Stripe、Apple）按下快捷键 **`Option + K`**（Windows/Linux 为 `Alt + K`），或点击网页右下角的 **`⚡ HappyMe VM`** 胶囊按钮，输入自然语言指令回车即可！
   - **右侧常驻驾驶舱（Side Panel）**：点击 Chrome 右上角扩展图标打开侧边栏，实时查看当前页所有 `#slot` 槽位、编译出的微汇编指令、VM 账本以及一键体验预设站点。

---

### 方式二：一行命令全自动拉起（免手动加载扩展）

如果你想直接弹起一个已经自动挂载好该扩展的真实 Chrome 窗口：
```bash
./product/bin/happyme-launch-browser https://www.bilibili.com
```
窗口打开后，直接点击网页右下角的 **`⚡ HappyMe VM`** 胶囊（或按 `Option + K`），输入：
- 在 B 站输入：`搜索「影视飓风」`
- 在 GitHub 输入：`在搜索框输入「xerj」并提交搜索`
- 在 Hacker News 输入：`点击顶部导航的 new，查看最新提交`
- 在 阮一峰博客 输入：`点击最新的一篇文章，进入正文页`
- 在 Apple 输入：`打开 iPhone 产品页` 或 `点击右上角的搜索按钮，把搜索框展开`

---

## 3. 守护进程常用管理命令

```bash
# 查看守护进程健康状态与编译次数
./product/bin/happyme-daemon status

# 实时查看守护进程推理日志
./product/bin/happyme-daemon logs

# 停止后台守护进程
./product/bin/happyme-daemon stop
```
