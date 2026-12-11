# Real-Web Evaluation (live sites, predicate-verified)

- tasks: **3**  passed: **3**  pass rate: **100.00%**  mean: 3.57s/task

| task | site | result | final url | detail |
|---|---|---|---|---|
| `bilibili_search` | video/bilibili | ✅ | `https://search.bilibili.com/all?keyword=%E5%BD%B1%E8%A7%86%E` | url matches 'search\\.bilibili\\.com' (https://search.bilibili.com/all?keyword=%E5%BD%B1%E8%A7%86%E9%A3%93%E9% |
| `ruanyifeng_open_post` | blog/ruanyifeng | ✅ | `https://www.ruanyifeng.com/blog/2026/10/weekly-issue-416.htm` | url matches '/blog/\\d{4}/\\d{2}/' (https://www.ruanyifeng.com/blog/2026/10/weekly-issue-416.html) | halted |
| `github_search` | dev/github | ✅ | `https://github.com/search?q=xerj&type=repositories` | url contains 'q=' (https://github.com/search?q=xerj&type=repositories) | halted |

## bilibili_search — 搜索「影视飓风」
- start: `https://www.bilibili.com/`
- end: `https://search.bilibili.com/all?keyword=%E5%BD%B1%E8%A7%86%E9%A3%93%E9%A3%8E&from_source=web_search&spm_id_from=333.1007&search_source=5` (2.7s)
- frame 1 [HALTED_DONE] 1087.9ms / 28 tok
  - `OP_ASSERT_EXISTS #8 "搜索框"`
  - `OP_CLEAR_AND_TYPE #8 "影视飓风"`
  - `OP_HALT_DONE "已完成搜索"`
  - driver repair: `OP_PRESS_KEY "Enter"
OP_HALT_DONE "已完成搜索"`

## ruanyifeng_open_post — 点击最新的一篇文章，进入正文页
- start: `https://www.ruanyifeng.com/blog/index.html`
- end: `https://www.ruanyifeng.com/blog/2026/10/weekly-issue-416.html` (2.4s)
- frame 1 [HALTED_DONE] 981.5ms / 41 tok
  - `OP_ASSERT_EXISTS #13 "科技爱好者周刊（第 416 期）：编程已经面目全非"`
  - `OP_CLICK #13`
  - `OP_HALT_DONE "已打开文章"`

## github_search — 在搜索框输入「xerj」并提交搜索
- start: `https://github.com/`
- end: `https://github.com/search?q=xerj&type=repositories` (5.6s)
- frame 1 [HALTED_DONE] 1395.9ms / 32 tok
  - `OP_ASSERT_EXISTS #7 "Search or jump to, type / to search"`
  - `OP_CLICK #7`
  - `OP_HALT_DONE "已搜索 xerj"`
- frame 2 [HALTED_DONE] 1598.1ms / 37 tok
  - `OP_ASSERT_EXISTS #112 "Search or jump to"`
  - `OP_CLEAR_AND_TYPE #112 "xerj"`
  - `OP_HALT_DONE "已搜索 xerj"`
  - driver repair: `OP_PRESS_KEY "Enter"
OP_HALT_DONE "已搜索 xerj"`
