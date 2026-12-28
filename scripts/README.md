# 技术雷达辅助工具

独立于 SelfLoop 运行时的抓取与周报工具。它不写入 SelfLoop 的数据库或 UI；可选调用 SelfLoop 的链接登记 API，把周报外链写成代理链接。

## 快速开始

```bash
# 安装依赖（工具本身只用标准库）
uv sync --all-groups

# 逐个源抓取（也可按需单独调度）
uv run python scripts/fetch/fetch_github_trending.py
uv run python scripts/fetch/fetch_ai_index.py
uv run python scripts/fetch/fetch_cool_papers.py
uv run python scripts/fetch/fetch_modelscope_papers.py
uv run python scripts/fetch/fetch_huggingface_papers.py
uv run python scripts/fetch/fetch_juejin.py
uv run python scripts/fetch/fetch_hacker_news.py
uv run python scripts/fetch/fetch_product_hunt.py
uv run python scripts/fetch/fetch_zhihu.py
uv run python scripts/fetch/fetch_wallstreetcn.py
uv run python scripts/fetch/fetch_cls.py
uv run python scripts/fetch/fetch_ifeng.py
uv run python scripts/fetch/fetch_cih_index.py

# 每日聚合抓取（12 个每日源）
uv run python scripts/fetch/fetch_daily.py

# 易车单源（月度，新能源零售）
uv run python scripts/fetch/fetch_yiche.py

# 月度聚合抓取（中指云 + 易车）
uv run python scripts/fetch/fetch_monthly.py

# 生成上一周周报 + 过程文档
uv run python scripts/report_weekly.py --week last

# 从服务器同步 output/markdown/raw/inputs 到 var/radar-server
uv run python scripts/sync_radar.py

# 从同步文件夹生成周报（不读 SQLite）
uv run python scripts/report_weekly.py \
  --input-dir var/radar-server --output-dir var/radar/output --week 2026-W46

# 有旧 SQLite 时回填便携 inputs/
uv run python scripts/export_inputs.py --home var/radar

# 启用 SelfLoop 链接代理：先启动服务并准备好 API token，再生成报告
uv run self-loop serve --no-open
uv run self-loop token create omar --name radar-weekly   # 生成 API token，写入 0600 的 .env 或环境变量
uv run python scripts/report_weekly.py --week last

# 查看状态
uv run python -m scripts.tech_radar status

# 从本地 git 与 docs/selfdev 日志生成每日周计划卡片草稿（只读、纯标准库）
uv run python scripts/daily_cards.py --week 2026-W52 \
  --repo SelfLoop=. --repo LikeWater=../LikeWater \
  --out-dir var/daily-cards/2026-W52
```

默认数据目录：`var/radar/`（已被 `.gitignore` 的 `var/` 忽略）。

## 目录

```text
var/radar/
├── radar.db
├── inputs/<week>/       # 每个 run 一份便携 JSON（周报文件输入）
├── raw/<week>/          # 原始 HTML/JSON/XML + .meta.json
├── markdown/<week>/     # 原始响应转换出的 Markdown 源文档
└── output/<week>/       # 周报 + 过程文档 + 分类分册
    ├── radar-<week>.md
    ├── radar-<week>.json
    ├── radar-<week>.process.md
    ├── radar-<week>.process.json
    └── radar-<week>/
        ├── AI 算法.md
        ├── AI Agent.md
        ├── 其他技术.md
        ├── 其他业界.md
        └── 财经.md
```

每次抓取都会保存 raw 和 markdown；解析失败也会保存 raw 和错误说明。每个 raw 文件有 `.meta.json`（url、status、content_type、bytes、sha256、run_id、page），不记录请求头或 cookie。

## 配置

编辑仓库根目录的 [`tech-radar.toml`](../tech-radar.toml)：

```toml
[paths]
home = "var/radar"
raw_dir = "raw"                  # 相对 home，也可写绝对路径
markdown_dir = "markdown"
inputs_dir = "inputs"
output_dir = "output"
database = "radar.db"

[fetch]
timeout_seconds = 20
retries = 2
delay_seconds = 1.0

[proxy]
# 是否启用代理和代理地址在 .env：
# TECH_RADAR_PROXY_ENABLED=true
# TECH_RADAR_PROXY_URL=socks5h://127.0.0.1:1081
hosts = [
  "github.com", "*.github.com", "githubusercontent.com", "*.githubusercontent.com",
  "huggingface.co", "*.huggingface.co",
]
auto_start = false
ssh_target = ""
ssh_command = "ssh"
ssh_options = [
  "-o", "BatchMode=yes",
  "-o", "ExitOnForwardFailure=yes",
  "-o", "ConnectTimeout=10",
  "-o", "ServerAliveInterval=30",
  "-o", "ServerAliveCountMax=3",
]
startup_timeout = 10.0

[ai]
# 内容型来源（如中指云）的 AI 摘要；默认关闭
enabled = false
provider = "openai"                 # 仅支持 OpenAI-compatible
base_url = "https://api.openai.com/v1"
model = ""                          # 启用时必填
api_key_env = "TECH_RADAR_AI_API_KEY"
timeout_seconds = 60
max_input_chars = 24000
max_output_tokens = 500
temperature = 0.2
prompt_version = "content-summary-v1"

[yiche]
# 默认目标为上一个自然月；也可写 YYYY-MM 回填，或用 TECH_RADAR_YICHE_MONTH 覆盖。
month = "latest"

[report]
taxonomy_file = "scripts/tech_radar/taxonomy.toml"
per_category = 20
per_source = 8
max_items_per_section = 0
history_weeks = 12
feedback_weight = 0.15
repeat_policy = "suppress"

[sync]
# ssh_target 留空时复用 [proxy].ssh_target。
ssh_target = ""
remote_home = "~/tech-radar/data"
local_home = "var/radar-server"
include = ["output", "markdown", "raw", "inputs"]
timeout_seconds = 300

[sources]
# 每日源；cih_index 由 fetch_cih_index.py / fetch_monthly.py 抓取，不要放这里
enabled = [
  "github_trending", "ai_index", "cool_papers", "modelscope_papers",
  "huggingface_papers", "juejin", "hacker_news", "product_hunt",
  "zhihu", "wallstreetcn", "cls", "ifeng",
]
```

- `fetch_daily.py` 读取 `[sources].enabled`；月度源 `cih_index` / `yiche` 不放在该列表中，可用单源脚本抓取，或由 `fetch_monthly.py` 作为月度聚合入口抓取。
- `--config PATH` 指定配置；`--home PATH` 覆盖数据根目录。
- `tech-radar.local.toml`（已忽略）会与 `tech-radar.toml` 深合并；适合放本机 SSH 隧道参数。
- `.env`（已忽略）在 CLI 启动时读取代理开关/地址、SelfLoop URL/token 等；实际 shell 环境变量优先。
- `raw_dir` / `markdown_dir` / `output_dir` 可指向 Obsidian、笔记目录等外部路径。
- 来源分为 `list`（榜单型）和 `content`（内容型）；`cih_index`、`yiche` 是 content，其余是 list。类型写在 `inputs/` 的 run、报告 JSON 和过程文档中。
- 内容型来源可启用 `[ai]` 生成逐条摘要；密钥放 `.env` 的 `TECH_RADAR_AI_API_KEY`。关闭或失败时周报回退规则摘要。
- 月度源：`cih_index`（中指云百城房价）和 `yiche`（易车新能源零售品牌榜/车企榜）；`fetch_monthly.py` 一次运行两者。
- 内容型条目在周报中链接到抓取 Markdown 的 `/artifacts/view?path=...`；SelfLoop 的 `artifacts.roots` 需要包含 `var/radar`（或同步目录 `var/radar-server`）。
- 易车默认新能源、零售量、全国，输出品牌排行、车企排行和子品牌明细；份额分母是易车榜单内合计，不是全市场销量。分组规则在 `scripts/tech_radar/data/`。
- 分类章节顺序/名称/优先级在 [`taxonomy.toml`](tech_radar/taxonomy.toml)；分类规则在 [`topic_rules.py`](tech_radar/topic_rules.py)。
- 分类以 tags 为主、标题为主旨兜底，summary 不参与；report 会用当前规则重新分类，因此调整规则后无需重新抓取。

## 代理（GitHub / Hugging Face）

GitHub Trending 在国内常超时。工具内置 SOCKS5 客户端，不依赖 PySocks；可以复用已有 `ssh -D` 隧道，也可以自动启动。

推荐用 `.env` 控制开关和地址，`tech-radar.local.toml` 控制隧道参数（都不提交）：

```bash
cp .env.example .env
cp tech-radar.local.toml.example tech-radar.local.toml
```

```dotenv
# .env
TECH_RADAR_PROXY_ENABLED=true
TECH_RADAR_PROXY_URL=socks5h://127.0.0.1:1081
```

```toml
# tech-radar.local.toml
[proxy]
auto_start = true
ssh_target = "<user>@<server>"
```

`.env` 在 CLI 启动时读取：当前目录优先，其次仓库根目录；实际 shell 环境变量优先。支持 `TECH_RADAR_*`、`TASK_CENTER_*`、`SELF_LOOP_*` 和 `YICHE_*` 前缀。

```bash
# 自动启动隧道，只代理 GitHub / Hugging Face，其他源直连
uv run python scripts/fetch/fetch_daily.py

# 只抓 GitHub 验证代理
uv run python scripts/fetch/fetch_github_trending.py

# 临时关闭，或在服务器上直连时使用
uv run python scripts/fetch/fetch_daily.py --no-proxy

# 使用已有手工隧道，不自动启动
ssh -CfNg -D 127.0.0.1:1081 <user>@<server>
uv run python scripts/fetch/fetch_daily.py --no-proxy-auto-start
```

- `hosts` 为空数组表示全部走代理；默认只代理 `github.com`、`githubusercontent.com` 和 `huggingface.co` 相关域名。
- 只有选中的源命中 `hosts` 时才自动启动隧道；只抓掘金/知乎等直连源不会启动 SSH。
- 端口已存在时先做 SOCKS5 探测：可用则复用，不可用则报错；不会杀掉非本程序启动的进程。
- 自动隧道只绑定 `127.0.0.1`，不使用 `-g`，不会向局域网/公网开放 SOCKS 端口。
- SSH 必须能非交互登录（密钥或 ssh-agent）。默认 `BatchMode=yes`，不会在后台等待密码。
- 启动失败只打印 warning，GitHub 会单独失败，其他源继续抓取。
- `--proxy socks5h://...` 可临时指定代理；`--proxy-auto-start` / `--no-proxy-auto-start` 覆盖配置。

排查顺序：

```bash
ssh -o BatchMode=yes <user>@<server> true   # 密钥是否可用
lsof -nP -iTCP:1081 -sTCP:LISTEN                # 端口是否已有隧道
uv run python -m scripts.tech_radar status      # 查看当前代理配置与最近 run
```

## 内容型来源与 AI 摘要

`cih_index`（中指云）和 `yiche`（易车）的抓取结果属于 content 类型。启用 AI 后，每条内容会在抓取时单独总结，周报用总结作为链接介绍，并把链接指向抓取 Markdown。

```dotenv
# .env（已忽略，不要提交）
TECH_RADAR_AI_API_KEY=sk-...
```

```toml
# tech-radar.local.toml
[ai]
enabled = true
base_url = "https://api.openai.com/v1"   # 或任意 OpenAI-compatible 网关
model = "gpt-4.1-mini"
```

- 默认关闭；关闭时不读密钥、不联网，行为与旧版本一致。
- 只对 `content` 来源调用，不逐条总结榜单型来源。
- AI 失败/超时只产生 warning，run 为 partial，抓取和报告继续；周报回退规则摘要。
- 摘要保存在 `inputs/` 和 SQLite 的 `extra` 中；换模型/prompt 后需要重新抓取，历史周报不会自动重算。
- 周报内容链接为 `/artifacts/view?path=...`，不登记 `/l/{id}` 点击代理；SelfLoop 的 `artifacts.roots` 必须覆盖数据目录。

## 周报 v2：文件输入、进展过滤与反馈

周报默认优先读取 `inputs/<week>/*.json`，没有时回退 SQLite。服务器回传后，本地可以完全不使用 `radar.db`：

```bash
# 服务器上先回填一次旧数据
uv run python scripts/export_inputs.py --home ~/tech-radar/data

# 本地同步
uv run python scripts/sync_radar.py

# 从同步文件夹生成
uv run python scripts/report_weekly.py \
  --input-dir var/radar-server \
  --input-mode auto \
  --output-dir var/radar/output \
  --week 2026-W46

# 保留历史重复内容（默认抑制）
uv run python scripts/report_weekly.py --input-dir var/radar-server --week 2026-W46 --keep-repeats
```

- `--input-dir` 只读；`--output-dir` 控制写入位置，默认配置中的 `output_dir`。
- `--history-dir` 默认使用输入目录的 `output/`，并补充本地输出目录。
- 历史默认读取前 12 周 process JSON；重复内容默认不进正文，只进过程文件。
- 月度/季度/年度条目会显示具体数据周期。
- 默认不拆分；设置 `max_items_per_section = N` 后，分类超过 N 条时拆成多个小节。
- 默认读取 SelfLoop 点击反馈；服务不可用时自动跳过；`--no-feedback` 可关闭。
- `--input-mode files|db` 可强制输入类型；`auto` 是默认值。

## 周报与过程文档

`report_weekly.py` 默认写总览、结构化数据和过程文档，并把分类正文拆到独立目录：

- `radar-<week>.md`：总览索引（本期要点、分类概览、分册列表、数据源状态）。
- `radar-<week>/`：分类分册，例如 `AI 算法.md`、`AI Agent.md`、`财经.md`；一个分类的多个小节仍写在同一文件。
- `radar-<week>.json`：结构化周报。
- SelfLoop 运行时，榜单型条目的外链写成 `/l/{id}` 代理 URL；内容型条目链接到抓取 Markdown 的 `/artifacts/view?path=...`，介绍优先使用 AI 摘要。服务不可用自动回退原链接；过程文档保留原始链接。
- `radar-<week>.process.md`：生成过程文档。
- `radar-<week>.process.json`：结构化中间数据。

文件名前缀使用 `radar-`，因为报告也包含财经内容。旧版 `tech-radar-*` 文件仍可被历史读取，但不再作为新输出。

过程文档包含：

- 配置快照（不含 cookie/代理密码）、输入模式与 inputs 文件清单；
- raw → 解析 → observations → 去重 → 分类 → 选中的计数；
- 每次 run 的 raw/meta/markdown 路径、sha、状态；
- 每个条目的 fetch 分类、report 分类、置信度、依据、关联源文档；
- 内容型条目的 AI 摘要状态、模型、输入字符和抓取 Markdown 链接；
- 跨源去重合并（arXiv/DOI、URL、标题）、排序分数、配额/排除原因；
- 历史窗口、被抑制重复条目、上次展示周；
- 月度/季度/年度周期覆盖；
- 点击反馈、分类 CTR、配额系数和未匹配点击；
- 分节切分与下一次周报建议；
- 分类变化和低置信度清单。

常用参数：

```bash
# 预览当前周，不写文件
uv run python scripts/report_weekly.py --week current --no-write --explain

# 放宽展示上限 / 调整分节
uv run python scripts/report_weekly.py --week last --per-category 30 --per-source 10
uv run python scripts/report_weekly.py --week last --max-section-items 15

# 显式禁用/启用链接代理与点击反馈
uv run python scripts/report_weekly.py --week last --no-link-proxy
uv run python scripts/report_weekly.py --week last --link-proxy
uv run python scripts/report_weekly.py --week last --feedback
```

- 不指定时：自动尝试 SelfLoop；不可用时 warning 并保留原链接。
- `--link-proxy` 强制启用；API 失败时报告生成失败（含鉴权失败，行为不变）。
- `--no-link-proxy` 关闭链接登记，保留原链接。
- 结果文件可在 SelfLoop `/artifacts` 查看，点击数据在 `/links`。

### SelfLoop 链接代理鉴权

SelfLoop 的 `/api/v1/links` 需要 Bearer token，脚本会从环境变量读取并在请求头带 `Authorization: Bearer <token>`：

```bash
# 生成 API token（只显示一次）
uv run self-loop token create omar --name radar-weekly

# 方式一：环境注入（推荐给 cron/systemd）
export SELF_LOOP_URL=http://127.0.0.1:8324
export SELF_LOOP_TOKEN=sl_xxx

# 方式二：权限 0600 的 .env（已被 .gitignore 忽略，不要提交或打印）
install -m 600 /dev/null .env
cat >> .env <<'EOF'
SELF_LOOP_URL=http://127.0.0.1:8324
SELF_LOOP_TOKEN=sl_xxx
EOF
```

- `SELF_LOOP_URL`（默认 `http://127.0.0.1:8765`）优先于旧的 `TASK_CENTER_URL`；`SELF_LOOP_TOKEN` 优先于旧的 `TASK_CENTER_TOKEN`（旧 Task Center token 在 SelfLoop 下无效，仅作兼容）。
- 未配置 token 时不发送 `Authorization` 头（兼容未启用鉴权的旧部署）；此时 API 返回 401 会按上面的失败规则处理。
- token 只从环境变量/`.env` 读取，strip 后使用；含换行或控制字符会被拒绝，且不会出现在日志、错误消息、过程文档或报告输出中。
- 推荐用 `0600` 文件或进程环境注入，不要写入仓库、配置模板或命令行参数。

## 调度

推荐：每天 08:00 运行每日源，20:00 只抓快速变化源；中指云每月 1 日 08:20 抓取；易车不要按月一次抓取，使用 SelfLoop 从每月 7 日起每天 07:00 重试，成功后暂停到次月第一次触发；每周一 08:10 生成上一周周报。

cron 示例（把 `uv` 换成 `command -v uv` 的绝对路径）：

```cron
0 8 * * * cd /Users/liqiuliu/code/task_center && /absolute/path/to/uv run python scripts/fetch/fetch_daily.py >> var/radar/fetch.log 2>&1

0 20 * * * cd /Users/liqiuliu/code/task_center && /absolute/path/to/uv run python scripts/fetch/fetch_hacker_news.py >> var/radar/fetch.log 2>&1
0 20 * * * cd /Users/liqiuliu/code/task_center && /absolute/path/to/uv run python scripts/fetch/fetch_zhihu.py >> var/radar/fetch.log 2>&1
0 20 * * * cd /Users/liqiuliu/code/task_center && /absolute/path/to/uv run python scripts/fetch/fetch_juejin.py >> var/radar/fetch.log 2>&1
0 20 * * * cd /Users/liqiuliu/code/task_center && /absolute/path/to/uv run python scripts/fetch/fetch_product_hunt.py >> var/radar/fetch.log 2>&1

20 8 1 * * cd /Users/liqiuliu/code/task_center && /absolute/path/to/uv run python scripts/fetch/fetch_cih_index.py --no-proxy >> var/radar/fetch.log 2>&1

10 8 * * 1 cd /Users/liqiuliu/code/task_center && /absolute/path/to/uv run python scripts/report_weekly.py --week last >> var/radar/report.log 2>&1
```

- 脚本内部按 `TECH_RADAR_TZ` 计算 ISO 周，不依赖 cron 时区。
- 独立源脚本适合分别设置频率；`fetch_daily` 读取 `[sources].enabled`，`fetch_cih_index` / `fetch_yiche` 单独抓月度源，`fetch_monthly` 运行中指云 + 易车（易车发布不稳定时不推荐用它做定时）。
- 易车在 SelfLoop 中配置：cron `0 7 7-31 * *`，命令 `uv run python scripts/fetch/fetch_yiche.py --no-proxy --require-complete`，成功后策略选“暂停到次月第一次触发”。目标月份未发布或数据不完整时退出 1，定时保持每日重试。
- `fetch_all` 是 deprecated 兼容别名；新任务请用 `fetch_daily`。
- fetch 幂等：重复运行只增加 observations，不重复 items。

## 在服务器上运行

如果服务器能直连全部来源，直接在服务器运行比 SSH 隧道更简单。服务器只负责抓取/生成报告，不开放代理端口。

当前服务器（Ubuntu 20.04）系统 Python 是 3.8，项目要求 3.11+，用 `uv` 安装用户级 Python，不修改系统：

```bash
ssh <user>@<server>
curl -LsSf https://astral.sh/uv/install.sh | sh
~/.local/bin/uv python install 3.11
mkdir -p ~/tech-radar/app ~/tech-radar/data
```

从本机同步代码并运行：

```bash
rsync -az --exclude '__pycache__' \
  scripts <user>@<server>:~/tech-radar/app/
rsync -az tech-radar.toml <user>@<server>:~/tech-radar/app/

ssh <user>@<server> \
  'cd ~/tech-radar/app && ~/.local/bin/uv run --no-project --python 3.11 \
   python scripts/fetch/fetch_daily.py --home ~/tech-radar/data --no-proxy'
```

生成周报：

```bash
ssh <user>@<server> \
  'cd ~/tech-radar/app && ~/.local/bin/uv run --no-project --python 3.11 \
   python scripts/report_weekly.py --week last --home ~/tech-radar/data'
```

服务器升级到周报 v2 后，先把已有 SQLite 回填为 `inputs/`，再让本地同步：

```bash
ssh <user>@<server> \
  'cd ~/tech-radar/app && ~/.local/bin/uv run --no-project --python 3.11 \
   python scripts/export_inputs.py --home ~/tech-radar/data'
```

服务器 cron 示例：

```cron
0 8 * * * cd ~/tech-radar/app && ~/.local/bin/uv run --no-project --python 3.11 python scripts/fetch/fetch_daily.py --home ~/tech-radar/data --no-proxy >> ~/tech-radar/fetch.log 2>&1
20 8 1 * * cd ~/tech-radar/app && ~/.local/bin/uv run --no-project --python 3.11 python scripts/fetch/fetch_cih_index.py --home ~/tech-radar/data --no-proxy >> ~/tech-radar/fetch.log 2>&1
10 8 * * 1 cd ~/tech-radar/app && ~/.local/bin/uv run --no-project --python 3.11 python scripts/report_weekly.py --week last --home ~/tech-radar/data >> ~/tech-radar/report.log 2>&1
```

回传结果使用 [`sync_radar.py`](sync_radar.py)，默认同步 `output/`、`markdown/`、`raw/`、`inputs/` 到独立本地目录：

```bash
# 先看计划，不写入
uv run python scripts/sync_radar.py --dry-run

# 实际同步到 var/radar-server/
uv run python scripts/sync_radar.py

# 只同步某几个目录
uv run python scripts/sync_radar.py --include output
uv run python scripts/sync_radar.py --include output --include markdown
```

- 默认从 `[proxy].ssh_target` 指定的服务器读取 `~/tech-radar/data`；也可用 `[sync].ssh_target`、`--remote` 或 `TECH_RADAR_SYNC_TARGET` 覆盖。
- 默认不复制 `radar.db`、`radar.db-wal`、`radar.db-shm`，本地 SQLite 不受影响。
- 默认不删除本地文件；没有 `--delete` 选项，需要清理请手动处理。
- 脚本内部使用 `rsync -az --partial --stats`；远端只读，失败时返回非零并停止后续目录。
- 远端缺 `inputs/` 时只 warning 并继续，兼容还没回填的旧服务器；先运行 `export_inputs.py` 再同步即可。
- 同步前确认远端没有正在运行的抓取进程；`raw/` 和 `markdown/` 会随抓取持续增加。
- 要在 SelfLoop「结果文件」页预览，把 `var/radar-server` 加入 `self-loop.toml`：

  ```toml
  [artifacts]
  roots = ["var/radar", "var/radar-server"]
  ```

  修改后重启 `self-loop serve`。
- 服务器运行命令始终带 `--no-proxy`，避免误启本地 SSH 隧道配置。
- 不要在服务器创建 `tech-radar.local.toml`；该文件只用于本机代理。

## 环境变量

- `TECH_RADAR_CONFIG`：配置文件路径。
- `TECH_RADAR_HOME`：数据根目录。
- `TECH_RADAR_TZ`：默认 `Asia/Shanghai`。
- `TECH_RADAR_TIMEOUT` / `TECH_RADAR_RETRIES` / `TECH_RADAR_DELAY`。
- `TECH_RADAR_PROXY_ENABLED`：`true`/`false`，是否启用代理，默认 `false`。
- `TECH_RADAR_PROXY_URL`：SOCKS5 地址，默认 `socks5h://127.0.0.1:1081`。
- `TECH_RADAR_PROXY`：兼容旧配置；设置 URL 时启用代理，设置为 `off` 时关闭。
- `TECH_RADAR_PROXY_HOSTS`：逗号分隔，覆盖 `[proxy].hosts`。
- `TECH_RADAR_PROXY_AUTO_START`：是否自动启动隧道。
- `TECH_RADAR_SSH_TARGET`：覆盖 `[proxy].ssh_target`。
- `TECH_RADAR_SYNC_TARGET`：同步用 SSH 目标，覆盖 `[sync].ssh_target` / `[proxy].ssh_target`。
- `TECH_RADAR_SYNC_REMOTE_HOME`：远端数据目录，默认 `~/tech-radar/data`。
- `TECH_RADAR_SYNC_LOCAL_HOME`：本地目标目录，默认 `var/radar-server`。
- `TECH_RADAR_SYNC_INCLUDE`：逗号分隔的同步目录，可选 `output,markdown,raw,inputs`。
- `TECH_RADAR_MAX_SECTION_ITEMS`：分类分节上限，默认 0（不拆分）。
- `TECH_RADAR_HISTORY_WEEKS`：历史窗口周数，默认 12。
- `TECH_RADAR_FEEDBACK_WEIGHT`：点击反馈配额权重，默认 0.15。
- `TECH_RADAR_REPEAT_POLICY`：`suppress` 或 `include`。
- `TECH_RADAR_SYNC_TIMEOUT`：每个目录的 rsync 超时秒数，默认 300。
- `TECH_RADAR_ZHIHU_COOKIE`：可选，仅用于知乎请求，不落盘。
- `TECH_RADAR_PRODUCT_HUNT_FEED`：可选，覆盖 Product Hunt Atom feed URL。
- `SELF_LOOP_URL`（兼容 `TASK_CENTER_URL`）：SelfLoop 链接代理地址，默认 `http://127.0.0.1:8765`。
- `SELF_LOOP_TOKEN`（兼容 `TASK_CENTER_TOKEN`）：SelfLoop API token（`self-loop token create` 生成），空值视为无 token；只用 `Authorization: Bearer` 发送，不写入日志/报告。

## 每日周计划卡片草稿（daily_cards.py）

`scripts/daily_cards.py` 独立于服务运行时：纯标准库、只读、不联网、不读 `.env`/密钥、不写数据库，不修改 git 仓库，仅把草稿写到 `--out-dir`（默认 `var/daily-cards/<week>/`）。详细字段与规则见 [docs/24-daily-card-drafts.md](../docs/24-daily-card-drafts.md)。

```bash
# 预览当前周（不写文件）
uv run python scripts/daily_cards.py --no-write

# 生成 2026-W52 草稿（cards.md + cards.json）
uv run python scripts/daily_cards.py --week 2026-W52 \
  --repo SelfLoop=. --repo LikeWater=../LikeWater \
  --out-dir var/daily-cards/2026-W52

# 上一周 JSON 到 stdout；按日期区间/作者过滤；追加短 SHA 引用
uv run python scripts/daily_cards.py --week last --json
uv run python scripts/daily_cards.py --from 2026-12-21 --to 2026-12-27 \
  --author-email me@example.com --with-refs --max-bullets 4 --max-chars 900
```

- 默认自动发现当前仓库 + 同级 `../LikeWater`；`--repo NAME=PATH` 可重复指定。
- 提交按 `--timezone`（默认 `Asia/Shanghai`）换算本地日期；开发日志 `docs/selfdev/YYYY-MM-DD.md` 表格中的短 SHA 归属到日志日期并优先于提交时间，已引用提交不重复输出。
- 每天一张卡：`date/weekday/title/tag/content/sources/warnings`；空日为 `- 无提交记录`；缺失仓库/日志/提交与跨零点归属写入 `warnings`。
- `--max-chars` 超限时裁剪并附 `（详见开发日志/git）`，不会整块丢弃项目；`--out-dir` 拒绝 `..` 路径穿越与符号链接目标。

## 限制

- Product Hunt 使用公开 Atom feed，没有投票数，按 feed 顺序展示。
- AI Index 榜单为本周热度，论文发表时间可能早于本周。
- Cool Papers 只抓 arXiv cs.AI 列表页当前展示的前 25 篇，没有稳定分页；不是 cs.AI 全量。
- ModelScope Papers 取列表接口前 50 条并过滤 14 天前旧条目；排序沿用页面，不按日期重排。
- Hugging Face Daily Papers 取最近一期最多 50 篇；只包含每日推荐，不是 arXiv 全量。
- 华尔街见闻最多阅读榜只提供榜单顺序，不提供阅读数；取前 50 条，付费/VIP 只保存标题、摘要和链接。
- 财联社为首页热门文章，按阅读量展示，最近 7 天；不等于全站完整资讯。
- 凤凰网为财经首页资讯流，最近 7 天，按页面顺序展示，无阅读量；过滤专题推广链接。
- 中指云为月度源，只抓最新月份；页面不提供历史回补。新建/二手住宅各 1 条，100 城明细在源 Markdown/raw 中，周报只显示全国汇总。
- 中指云只在被实际抓取的那一周进入周报；其他周不会出现在数据源状态表中。
- 知乎偶尔会返回 403，可配置 cookie；失败不会影响其他源。
- 代理默认只解决 GitHub / Hugging Face 直连问题；其他源仍直连，避免不必要的境外绕行。
- 分类是 tags/标题规则匹配；报告中的 `--explain` 和过程文档可用于复核与调整。
- 原始页面和报告不会自动清理；需要时手动删除 `var/radar/raw/<week>` 等目录。
