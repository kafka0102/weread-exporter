---
name: disk-cleanup-advisor
description: 分析本机磁盘占用并生成可确认的清理清单，重点识别缓存、长期未用软件、卸载遗留和闲置开源代码/构建产物；扫描只读，用户确认后才执行删除。触发：磁盘空间不足、分析磁盘占用、找可删文件、清理缓存/旧软件/开源代码、释放 Mac 空间。仅处理本机容量清理，不用于云端对象存储成本分析。
---

# Skill: 磁盘清理顾问

优先运行根目录脚本 `disk_usage_audit.py`，不要临时手写 `du` / `find` 后直接删除。

## 完整流程

1. **只读扫描**：先跑扫描，展示磁盘余量与高收益候选。
2. **分类解释**：按缓存、卸载遗留、长期未用 App、代码构建缓存、Git 仓库等归类。
3. **风险排序**：先给 `safe`，再给 `low` / `medium` / `high`；每项带稳定 ID、路径、大小和依据。
4. **等待确认**：只把用户明确选中的 ID 交给清理步骤。`safe` 表示内容可重建，不代表无需确认删除动作。
5. **受控执行**：默认移入 `~/.Trash/disk-cleanup-*`；只有用户确认“立即永久删除”时才使用永久删除开关。
6. **结果核对**：报告实际处理/拒绝/失败项，并告诉用户废纸篓是否仍需清空。

```bash
python disk_usage_audit.py scan
python disk_usage_audit.py scan --repo-root ~/workspace --include-old-files
python disk_usage_audit.py scan --repo-root ~/workspace --min-cache-size 20 --repo-depth 8
```

默认报告：

- `.scratch/disk-audit/latest.json`：完整、机器可读，清理步骤只认其中的 ID。
- `.scratch/disk-audit/latest.md`：按 P0—P3 排列的人工审阅清单。

扫描本身不删除、不移动文件。若用户只问“现在哪里占空间”，到扫描与建议为止，不执行清理。

## 风险口径

| 等级 | 含义 | 典型对象 | Agent 行为 |
|---|---|---|---|
| `safe` | 不丢用户内容，通常自动重建 | pip/uv/npm/Playwright/Homebrew/Xcode 缓存，`.venv`、`.gradle`、`__pycache__` | 标为“推荐删除”，等用户确认 ID |
| `low` | 可重建，但有下载/编译成本 | 普通陈旧缓存、`node_modules`、`build`、`dist` | 关闭相关工具后确认清理 |
| `medium` | 可能带配置、登录态或离线数据 | 长期未用 App、活跃应用缓存、干净且可重新 clone 的旧仓库 | 逐项确认 |
| `high` | 可能丢本地独有内容 | 脏仓库、未推送提交、stash、无远端仓库、卸载遗留、桌面/下载旧文件 | 先核对、备份或移入废纸篓 |

`uninstall-leftover` 默认列为高风险：目录名没有匹配到 `/Applications` 或
`~/Applications` 同名 App，也可能属于 CLI、插件、后台服务或共享运行时。不要仅凭
“App 不在 Applications 里”判断可永久删除。

## 重点：开源代码仓库

代码仓库按以下顺序处理：

1. 优先清理仓库内的构建/依赖缓存，不先建议删除整个仓库。
2. 查看报告中的 `dirty`、`ahead`、`remotes`、`upstream`、`stashes`：
   - 有任何本地改动、未推送提交、stash、无远端或无 upstream → `high`，禁止直接删除。
   - 工作区干净且有可同步远端 → `medium`，仍需用户确认版本/分支都能丢弃。
3. 用户犹豫时先建议 `git bundle create <archive>.bundle --all` 或移入废纸篓，
   不要直接 `rm -rf`。
4. 即使仓库被判 `medium`，删除整个仓库还必须显式传 `--allow-code-repo`。

## 清理命令

先对用户确认的 ID 做 dry-run：

```bash
python disk_usage_audit.py cleanup \
  --report .scratch/disk-audit/latest.json \
  --select <ID> --select <ID>
```

确认输出无误后，默认移入废纸篓：

```bash
python disk_usage_audit.py cleanup \
  --report .scratch/disk-audit/latest.json \
  --select <ID> --select <ID> \
  --execute
```

用户明确要求立即永久释放时，才可以在上述命令增加：

```bash
--action delete --allow-permanent-delete
```

清理整个 Git 仓库还需要 `--allow-code-repo`；清理 `high` 条目还需要
`--allow-high-risk`。这些开关不是形式要求：缺少任一项时脚本会拒绝执行。

不要：

- 用 `rm -rf ~/Library/Caches/*`、`find ~ -delete` 等宽泛命令代替报告 ID。
- 删除 `browser_profile`、Cookies、Keychains、Mobile Documents、`.ssh` 等敏感路径。
- 把候选大小之和当成保证释放量；APFS 共享块、硬链接和重叠条目会影响最终数值。
- 未经用户再次确认就清空废纸篓。默认清理只把目标移到
  `~/.Trash/disk-cleanup-<时间戳>/`。

## 输出要求

给用户的清单至少包含：总磁盘余量、各类别汇总、每项 `ID / 大小 / 路径 / 风险 / 依据`。
优先展示体积大且可快速重建的项，但不要隐藏 `high` 风险项。

如果用户要求“直接清理无风险项”，先列出拟选的 `safe` ID 和总量，得到明确确认后再执行；
不要把“列出无风险建议”等同于“授权永久删除”。

## 相关代码

- 扫描与清理：`disk_usage_audit.py`
- 单测：`tests/test_disk_usage_audit.py`
- 报告目录：`.scratch/disk-audit/`（已 gitignore）

规则或清理边界变化时，同时修改 `.agents/skills/disk-cleanup-advisor/SKILL.md` 与
`.claude/skills/disk-cleanup-advisor/SKILL.md`，保持两份一致。
