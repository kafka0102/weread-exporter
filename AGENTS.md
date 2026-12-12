# AGENTS.md — Agent 协作规则

本文件约束在本仓库内工作的 AI / 自动化 Agent。与 `CLAUDE.md`、`docs/standards/` 一并遵守；更具体的规范以 `docs/standards/` 为准。

## 网页操作 sleep 必须可配置

凡脚本中**涉及点击网页、跳转页面、等待页面渲染**的 `sleep` / 固定等待，不得只写死在代码字面量里让用户无法感知。统一通过项目根目录 **`.env`**（及 `env_config.py`）暴露为环境变量。

### 规则

1. **单一配置源**：新增或修改浏览器节奏时，在 `env_config.py` 增加/使用 `SLEEP_*` 常量，默认值与根目录 `.env` 保持一致。
2. **本地可调**：直接修改根目录 `.env`；`.env` 入库作为默认配置。进程环境变量优先于 `.env` 文件。
3. **CLI 可覆盖**：若已有命令行参数（如 `--sleep`、`--author-interval`），参数优先于 `.env` 默认值。
4. **文档同步**：增删 `SLEEP_*` 时同步更新 `.env`、本文件下表，以及 README 中相关说明。
5. **非网页等待例外**：纯 HTTP 下载重试、CPU 计算轮询等与「点网页」无关的等待，可不强行纳入；若与风控节奏相关，仍建议可配置。

### 当前 `SLEEP_*` 一览（单位：秒）

| 变量 | 默认 | 使用位置 | 含义 |
|------|------|----------|------|
| `SLEEP_LOGIN_SWITCH_PC` | 1 | `weread_session.py` | 点击登录按钮后等待弹层 |
| `SLEEP_LOGIN_AFTER_GOTO` | 3 | `weread_session.py` | 打开书架后选择器超时的兜底等待 |
| `SLEEP_LOGIN_POLL` | 2 | `weread_session.py` | 等待扫码登录的轮询间隔 |
| `SLEEP_SHELF_AFTER_LOAD` | 3 | `fetch_shelf.py` | 书架页 `goto` 后首屏等待 |
| `SLEEP_SHELF_SCROLL` | 3 | `fetch_shelf.py` | 每次慢滚动后的间隔（CLI `--sleep` 可覆盖） |
| `SLEEP_BOOK_DETAIL_INTERVAL` | **5** | `fetch_shelf.py` | 作者为空时，打开下一本详情前的间隔（CLI `--author-interval` 可覆盖） |
| `SLEEP_BOOK_DETAIL_LOAD` | 3 | `fetch_shelf.py` | 打开阅读器详情后等待加载 |
| `SLEEP_BOOK_DETAIL_CATALOG` | 1.5 | `fetch_shelf.py` | 详情页点开目录面板后的等待 |
| `SLEEP_READER_AFTER_LOAD` | 5 | `export_precise.py` | 阅读器打开后等待 |
| `SLEEP_READER_CATALOG_OPEN` | 1.5 | `export_precise.py` | 点击目录按钮后 |
| `SLEEP_READER_CATALOG_SCROLL` | 1 | `export_precise.py` | 目录滚到顶部后 |
| `SLEEP_READER_CATALOG_CLICK` | 3 | `export_precise.py` | 点击目录首章后 |
| `SLEEP_READER_CATALOG_CLOSE` | 2 | `export_precise.py` | 关闭目录后 |
| `SLEEP_READER_AFTER_HOOK` | 0.5 | `export_precise.py` | 点击画布聚焦后 |
| `SLEEP_READER_PAGE_TURN` | 1 | `export_precise.py` | 翻页键后 |
| `SLEEP_READER_PAGE_RENDER` | 0.3 | `export_precise.py` | 抓取当前页前的短等待 |
| `SLEEP_READER_REOPEN` | 3 | `export_precise.py` | 会话重开前等待 |
| `SLEEP_READER_STABLE_POLL` | 0.5 | `export_precise.py` | 等待 Canvas 渲染稳定的轮询间隔 |
| `SLEEP_BOOK_INTERVAL` | **6** | `export_precise.py` | 批量导出相邻两本书之间的间隔 |
| `SLEEP_CHAPTER_PER_2K_CHARS` | **0.5** | `export_precise.py` | 章完成后每两千字等待秒数 |
| `SLEEP_CHAPTER_MIN` | **0.3** | `export_precise.py` | 章间动态等待下限 |
| `SLEEP_CHAPTER_MAX` | **1** | `export_precise.py` | 章间动态等待上限 |

### 书架作者补全

- 列表阶段（DOM + shelf API）已能取到 `author` 的书：**不要**再打开详情。
- 仅当 `author` 为空时，才打开对应阅读器页补全作者。
- 相邻两本详情之间必须间隔 `SLEEP_BOOK_DETAIL_INTERVAL`（默认 5 秒），避免过快连点。
- 用户可用 `python fetch_shelf.py --known-streak 120 --no-enrich-author` 跳过补全；用 `--author-interval` 临时覆盖间隔。

### 书架提前停页阈值（`--known-streak`）

- 含义：**最多重复多少本**——自上而下连续这么多本已在本地 `shelf_books.txt` 即停止翻页；`0` 表示取全部（滚完整个书架）。
- **必须显式指定**：`python fetch_shelf.py` 不带该参数直接报错退出（同 `export_precise.py --prefer-largest-screen` 的约定）；建议值 `DEFAULT_KNOWN_STREAK = 120`。
- 唯一例外：`--enrich-only`（不滚书架、只补作者）无需该参数。
- 其它脚本调用 `fetch_shelf.py` 时（如 `repair_empty_chapters.py --refresh-shelf`）必须显式带上该参数。

### 阅读器视口

| 变量 | 默认 | 使用位置 | 含义 |
|------|------|----------|------|
| `READER_VIEWPORT_WIDTH` | **0（自动）** | `export_precise.py` | 阅读器视口宽；`0`=匹配目标单屏宽度 |
| `READER_VIEWPORT_HEIGHT` | **0（自动）** | `export_precise.py` | 阅读器视口高；`0`=匹配目标单屏高度 |
| `READER_VIEWPORT_MAX_WIDTH` | **1600** | `export_precise.py` | 自动宽度上限；`0`=不限制；显式宽高不受限 |
| `READER_VIEWPORT_MAX_HEIGHT` | **1000** | `export_precise.py` | 自动高度上限；`0`=不限制；显式宽高不受限 |
| `READER_FORCE_SINGLE_PAGE` | 0 | `export_precise.py` | 检测到双页时是否自动收窄视口强制单页 |
| `READER_PREFER_LARGEST_SCREEN` | **1（true）** | `env_config.py` 默认；`export_precise.py` **不读此默认** | 内部探测默认值；导出脚本必须用 CLI `--prefer-largest-screen` / `--no-prefer-largest-screen` 显式指定 |

默认自动匹配本机**目标单块屏幕**可用逻辑像素（macOS 用 `NSScreen.screens`，而不是虚拟桌面并集）。`export_precise.py` **必须**用 CLI 指定目标屏，**默认用 `--prefer-largest-screen`（面积最大的外接大屏）**：大屏单屏字数多、翻页次数少，章界更不容易被并章；确需笔记本内建屏时才用 `--no-prefer-largest-screen`（`CGDisplayIsBuiltin`；找不到内建屏则回退主屏，再回退面积最小屏）；**不传会报错提示需要输入参数**。`.env` 的 `READER_PREFER_LARGEST_SCREEN` 仅作为 `env_config` 内部默认（其它调用未传 `prefer_largest` 时）。有头模式还会把窗口 `left/top` 移到该目标屏。自动尺寸再按 `READER_VIEWPORT_MAX_*` 裁剪（默认 1600×1000），让微信读书窗口够大但不至于整屏铺满。也可写死正整数（如 `1440`）或 CLI `--reader-width` / `--reader-height` 覆盖。若检测到 ≥2 个正文 canvas，按 canvas 位置拆页抓取。只有 `READER_FORCE_SINGLE_PAGE=1` 或 CLI `--force-single-page` 时，才会逐步把宽度收到 720/640/560/480 并刷新；**若仍为双页，必须恢复原始宽视口**，避免窄 CSS 视口留在宽窗口中造成「左侧一条、右侧大片空白」。

### 实现入口

- 读取与默认值：`env_config.py`
- 项目配置：`.env`（入库）

## Skills（Claude Code / Codex 共用）

仓库内置 skill 同步放在两处，内容保持一致：

| 位置 | 用途 |
|------|------|
| `.claude/skills/<name>/SKILL.md` | Claude Code 自动发现 |
| `.agents/skills/<name>/SKILL.md` | Codex 自动发现（仓库 skill root） |

| 触发场景 | skill 文件 |
|----------|-----------|
| 书架书去重：运行 `python dedupe_shelf_books.py`，按 forbid ID / `~/data/weixin` 下一层全部类型目录的已下载 ID / **归一化主书名**（去装饰括号与副标题，**保留期刊期数**，**不比作者**）把 `shelf_books` 分到 `dup_books` / `new_books` | `.agents/skills/dedupe-shelf-books/SKILL.md`（同 `.claude/skills/dedupe-shelf-books/SKILL.md`） |
| 已下载电子书体检：运行 `python detect_merged_chapters.py`，找出**单章占比异常偏高 / 正文被合并进单一章节 / 多章无正文**的书并给出分级清单（≤2 章的书豁免） | `.agents/skills/detect-merged-chapters/SKILL.md`（同 `.claude/skills/detect-merged-chapters/SKILL.md`） |
| 磁盘空间清理：运行 `python disk_usage_audit.py scan`，按缓存、软件、卸载遗留、代码仓库分级给出可清理项；用户确认 ID 后再运行 `cleanup`，默认移入废纸篓 | `.agents/skills/disk-cleanup-advisor/SKILL.md`（同 `.claude/skills/disk-cleanup-advisor/SKILL.md`） |

当用户说"书架去重 / 找重复书 / 找新书 / 生成 dup_books、new_books / 剔除已下载"等，读上述 skill 并按其流程执行。

当用户说"章节字数异常 / 单章占比过高 / 内容都合并到一章 / 章节为空 / 体检已下载电子书"等，读 `detect-merged-chapters` skill 并按其流程执行。

当用户说"磁盘空间不足 / 分析磁盘占用 / 找可删文件 / 清理缓存或旧代码"等，读 `disk-cleanup-advisor` skill 并按其流程执行。

## 修改完成后必须自动提交

Agent 在本仓库**每完成一次可独立交付的修改**后，必须主动创建本地 commit，**无需等待用户再说「提交」**。

### 何时提交

- 功能 / 修复 / 重构 / 文档 / 配置等任务达到可验收状态时，立即提交。
- 同一轮对话中有多个可独立交付的改动时，优先拆成多次小提交，而不是攒成一次大提交。
- 仅探索、只读分析、或改动尚未完成时不要提交。
- 用户明确说「先别提交 / 不要提交」时，本次对话内暂停自动提交，直到用户再次要求提交或取消该限制。

### 必须遵守

- 提交范围、验证、分支策略、message 格式一律遵循 `CLAUDE.md` 与 `docs/standards/git-workflow.md`。
- 只 stage 当前任务直接相关的文件；不要夹带无关改动。
- 提交前做与改动相关的最小验证；提交前后各检查一次工作区。
- 中文 Conventional Commits：`type: 简要描述`（禁止 scope）。
- 默认只做本地 commit；**不** `push` / `merge` / `rebase` / `tag` / 改写历史，除非用户明确要求。

### 成功标准

- 产生了对应 commit，且当前任务相关文件均已纳入提交。
- 工作区中不再残留本次任务相关的未提交改动。
- 向用户简要回报 commit hash 与标题即可。

## 其它

- Git 提交规范见 `CLAUDE.md` 与 `docs/standards/git-workflow.md`。
- 领域术语见根目录 `CONTEXT.md`。
