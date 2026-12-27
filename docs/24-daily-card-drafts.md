# 24 · 每日周计划卡片草稿（daily_cards）

> 状态：✅ 已实现（issue #42）· 独立脚本 [`scripts/daily_cards.py`](../scripts/daily_cards.py)

## 1. 定位

`scripts/daily_cards.py` 从本地 git 提交历史与 `docs/selfdev/YYYY-MM-DD.md` 夜间开发日志，自动生成按天分组的周计划卡片**草稿**（Markdown + JSON），便于人工审阅后粘贴到 SelfLoop `/planner` 卡片。

- **纯标准库**：不导入 SelfLoop 运行时、不连数据库、不联网、不读 `.env`/token 或其他敏感文件。
- **只读**：不修改任何 git 仓库、不写入 SelfLoop 卡片或数据库；`git` 仅以 argv 列表 + 超时调用，不使用 `shell=True`。
- **确定性**：同一输入（仓库状态、日期、参数）生成同一输出；无随机数、无当前时间（`--week this/last` 仅用于解析日期）。
- **不调用 LLM**：完全基于本地 git 与开发日志的规则提取。

## 2. 用法

```bash
# 当前周（默认 this），自动发现当前仓库 + 同级 ../LikeWater
uv run python scripts/daily_cards.py

# 指定 ISO 周与两个仓库，写出 cards.md / cards.json
uv run python scripts/daily_cards.py \
  --week 2026-W52 \
  --repo SelfLoop=. --repo LikeWater=../LikeWater \
  --out-dir var/daily-cards/2026-W52

# 上一周（last），只看 JSON 到 stdout（不打印预览）
uv run python scripts/daily_cards.py --week last --json

# 按天/区间查询，预览不写文件
uv run python scripts/daily_cards.py --date 2026-12-27 --no-write
uv run python scripts/daily_cards.py --from 2026-12-21 --to 2026-12-27 --no-write

# 只保留本人提交，追加短 SHA / issue 引用，限制 bullet 数与卡片长度
uv run python scripts/daily_cards.py --week 2026-W52 \
  --author-email me@example.com --with-refs --max-bullets 4 --max-chars 900
```

默认输出目录为 `var/daily-cards/<week>/`（`var/` 已在 `.gitignore` 中，运行产物不提交）。

## 3. 参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--repo NAME=PATH` | 自动发现 | 可重复；默认当前 git 仓库根目录 + 同级 `../LikeWater`（存在时） |
| `--week YYYY-Www\|last\|this` | `this` | ISO 周（周一到周日）；`last` 为上一 ISO 周 |
| `--date YYYY-MM-DD` | — | 单日 |
| `--from YYYY-MM-DD` / `--to YYYY-MM-DD` | — | 闭区间；两者同时提供 |
| `--timezone TZ` | `Asia/Shanghai` | 提交时间换算本地日期所用时区（IANA 名） |
| `--author-email EMAIL` | 全部 | 只保留该作者邮箱的提交（大小写不敏感） |
| `--max-bullets N` | `5` | 每个仓库每天最多 bullet 条数 |
| `--max-chars N` | `1200` | 单张卡片正文长度上限（字符） |
| `--with-refs` | 关 | 在 bullet 末尾追加短 SHA / issue 引用（默认不显示任何 SHA） |
| `--tag TAG` | `work` | 卡片 tag |
| `--out-dir DIR` | `var/daily-cards/<week>/` | 写入 `cards.md` 与 `cards.json`；拒绝 `..` 路径穿越与符号链接目标 |
| `--json` | 关 | 只向 stdout 输出 JSON（文件仍按 `--out-dir` 写出，除非 `--no-write`） |
| `--no-write` | 关 | 只预览，不写任何文件 |

`--week` / `--date` / `--from`+`--to` 互斥；参数错误或路径穿越时退出码 `2` 并在 stderr 说明。

## 4. 归属与合并规则

### 4.1 Git 提交

- 使用 `git -C <repo> log --no-merges --since=... --until=... --date=iso-strict --pretty=...` 读取本地提交；`--since/--until` 以所选时区前后各多取 2 天，再按**所选时区**换算为本地日期分组（覆盖 UTC 与 +08:00 的日期边界）。
- merge 提交跳过；提交按本地时间升序、SHA 升序稳定排序。
- `--author-email` 按提交作者邮箱过滤。

### 4.2 开发日志

- 读取每个仓库 `docs/selfdev/YYYY-MM-DD.md`（含所选区间前后一天，用于跨零点归属）。
- 解析「完成 issue」类 Markdown 表格：要求同时含 `Issue`（`#编号`）、`任务/描述`、`提交/commit` 列，可选 `结果/返工` 列；`#编号` 行提取 issue 引用、描述、SHA 与返工结果。
- 解析「概述/要点」小节 bullet 作为日志要点；跳过含花费/费用/预算/tokens/`$` 的条目。
- 日志中出现的 7–40 位 commit SHA（反引号内或含数字的十六进制串）映射到**该日志日期**。

### 4.3 归属与去重

1. 日志引用的提交（SHA 前缀匹配本地提交）归属到日志日期，**优先于提交时间日期**；若提交日期与日志日期不同，该天 `warnings` 记录 `cross_midnight: ...`。
2. 被日志引用的提交不再作为单独 bullet 输出，只通过日志 issue 描述呈现。
3. 同仓同日：日志 issue 条目优先，其次该日概述要点，最后补充未被日志引用的提交（每条提交一行）。
4. commit subject 清理：去掉 `feat(scope):` / `fix!:` 等前缀、`(via ...)`、尾部的 `; save X data` 与 `(issue #N)` / `(#N)` 引用；过长截断。
5. 日志 issue 描述过长截断（160 字符）；含「返工/首次/未完成/阻塞/失败/耗尽」的结果说明精简后附在描述后（去掉 `$金额`）。
6. 每仓每天最多 `--max-bullets` 条；没有内容的仓库不进入正文，但仍在 `sources`、`title` 中出现。
7. 无提交且无日志的一天正文为占位 `- 无提交记录`。

### 4.4 告警（`warnings`）

| 前缀 | 含义 |
| --- | --- |
| `missing_repo:` | 仓库路径不存在 |
| `git_timeout:` / `git_error:` | git 调用超时或失败（仅告警，不中断） |
| `missing_devlog:` | 该仓库该日无 `docs/selfdev/YYYY-MM-DD.md` |
| `no_commits:` | 该仓库该日无提交记录；或整天无任何内容 |
| `cross_midnight:` | 提交时间日期与开发日志归属日期不同（按日志归属） |

### 4.5 长度上限

卡片正文按项目分组（`### SelfLoop` / `### LikeWater`）渲染。超过 `--max-chars` 时：优先从 bullet 最多的项目裁剪条目、再缩短最长 bullet，最后按字符截断；**不会整块丢弃项目**；截断后末尾附 `（详见开发日志/git）`。正文整体长度不超过 `--max-chars`。

## 5. 输出格式

### 5.1 `cards.md`

标题 `# 每日周计划卡片草稿 · <week>` + 时区/仓库/天数摘要；每天一节：

```markdown
## 2026-12-27（周日）

- date: 2026-12-27
- weekday: 周日
- week: 2026-W52
- tag: work
- title: 12月27日（周日）SelfLoop / LikeWater 开发记录
- sources: SelfLoop: <完整 SHA 列表>；LikeWater: （无）
- warnings: （无）

### SelfLoop
- 登录接口与验收测试
```

`sources` 中保留完整 SHA（仅草稿元数据，用于审阅；卡片正文不含长 SHA）。`title` 默认列出所有配置的仓库名。

### 5.2 `cards.json`

```json
{
  "week": "2026-W52",
  "timezone": "Asia/Shanghai",
  "repos": ["SelfLoop", "LikeWater"],
  "days": [
    {
      "date": "2026-12-27",
      "weekday": "周日",
      "title": "12月27日（周日）SelfLoop / LikeWater 开发记录",
      "tag": "work",
      "content": "### SelfLoop\n- ...",
      "sources": {"SelfLoop": ["<sha>"], "LikeWater": []},
      "warnings": []
    }
  ]
}
```

- 顶层字段固定顺序：`week`、`timezone`、`repos`、`days`。
- 每天字段固定顺序：`date`、`weekday`、`title`、`tag`、`content`、`sources`、`warnings`。
- `sources` 的键包含所有配置的仓库（即使为空列表），SHA 去重并升序排序。
- `warnings` 去重且保持稳定顺序。

## 6. 限制

- 只读取本地已提交历史与工作区中的 `docs/selfdev/*.md`；未提交改动、远端分支和 issue 平台状态不参与。
- 日志表格识别依赖 `Issue` / `任务` / `提交` 列名；其他格式的日志只提取概述要点与 SHA 引用。
- 同一仓库多个提交只做逐条补充或日志条目映射，不做语义级主题聚类；LLM 摘要不在本工具范围。
- 被日志引用的提交若不在本地 `git log` 窗口（例如历史被 rebase/amend），只保留日志描述，`sources` 中记录原日志 SHA 文本。
- 草稿不会自动写入 SelfLoop `/planner`；如需导入卡片请另开 issue。
- 运行产物默认落在 `var/`（已忽略），不要提交到仓库。
