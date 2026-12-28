# 13 技术雷达：抓取、文件归档与周报

> 状态：✅ 已实现（含 SSH SOCKS5 代理、Task Center 链接代理、内容型来源 AI 摘要）。本文档描述 `scripts/tech_radar` 独立辅助工具；它不是 Task Center 服务进程的一部分，但周报生成可选调用 Task Center 链接登记 API，结果文件也可由 Task Center v0.2.2 的 `/results`、`/artifacts` 只读查看。

## 1. 目标

把本周的技术动态从多个公开来源抓取到本地，按五个分类汇总为中文周报，并保留完整的原始文件、Markdown 源文档和生成过程文档，便于复查和调整。

抓取源分两种类型，类型由 `SourceMeta.fetch_type` 声明：

- **list（榜单型）**：页面/API 主要是多条链接、标题和简介；周报链接指向原始网页或 Task Center 链接代理。
- **content（内容型）**：重点是抓取到的完整内容；周报链接指向抓取结果 Markdown，可选 AI 摘要作为链接介绍。当前有 `cih_index`（中指云）和 `yiche`（易车销量榜）。

固定分类：

1. AI 算法方面最新进展
2. AI Agent 方面最新进展
3. 其他技术方面最新进展
4. 其他业界方面最新进展
5. 财经

分类章节、分类元数据与 rules 由仓库根 `radar.toml` 单文件定义（见 §7.1）；旧的 `scripts/tech_radar/taxonomy.toml` 仍可读取并映射到同一结构。增加分类只需修改配置文件，report 会自动生成章节。

## 2. 非目标

- 不作为 Task Center 任务运行，也不写入 Task Center 的 SQLite；只通过显式 HTTP API 登记报告链接，结果文件由 Task Center 只读查看。
- 不在脚本内实现常驻调度器；使用 cron/launchd。
- 默认不调用 LLM；内容型来源可选 OpenAI-compatible AI 摘要，默认关闭，失败时回退规则摘要。不做 AI 分类或语义去重。
- 不做登录态绕过、Cloudflare 绕过或全文抓取；list 源只保存标题、短摘要和链接，content 源保存解析后的正文 Markdown。
- 不做语义去重；按 arXiv/DOI 内容标识、规范化 URL、规范化标题去重；不同强标识不按标题合并。

## 3. 目录与脚本

```text
scripts/
├── fetch/                         # 每个源一个独立抓取脚本
│   ├── fetch_github_trending.py
│   ├── fetch_ai_index.py
│   ├── fetch_cool_papers.py
│   ├── fetch_modelscope_papers.py
│   ├── fetch_huggingface_papers.py
│   ├── fetch_juejin.py
│   ├── fetch_hacker_news.py
│   ├── fetch_product_hunt.py
│   ├── fetch_zhihu.py
│   ├── fetch_wallstreetcn.py
│   ├── fetch_cls.py
│   ├── fetch_ifeng.py
│   ├── fetch_cih_index.py
│   ├── fetch_yiche.py
│   ├── fetch_daily.py
│   ├── fetch_monthly.py
│   └── fetch_all.py              # deprecated 兼容别名
├── report_weekly.py               # 生成周报 + 过程文档
├── export_inputs.py               # 从 SQLite 回填便携 inputs/
├── sync_radar.py                  # 从服务器同步结果文件
└── tech_radar/
    ├── cli.py / source_cli.py / report_cli.py
    ├── config.py                  # tech-radar.toml + local 覆盖
    ├── proxy.py                   # SOCKS5 客户端、SSH 隧道
    ├── taxonomy.py                # radar.toml（含旧 taxonomy.toml）加载/校验
    ├── topic_rules.py / classify.py  # 内置机制默认 + 配置化 tags/keywords 分类算法
    ├── http.py / artifacts.py     # 请求、raw/meta/markdown 落盘
    ├── storage.py                 # 独立 SQLite
    ├── pipeline.py                # 抓取编排
    ├── ai.py                      # 内容型来源的 OpenAI-compatible 摘要
    ├── yiche.py                   # 易车签名、分页与车企/品牌聚合
    ├── report.py                  # 聚合与 trace
    ├── report_links.py            # 内容型条目 -> 抓取 Markdown 链接
    ├── report_input.py            # inputs/ 读取与文件/DB 选择
    ├── report_export.py           # SQLite -> inputs/
    ├── report_history.py          # 历史周报与进展判定
    ├── feedback.py                # 点击反馈
    ├── rewrite.py                 # 可选 AI 分节重写接口
    ├── render_summary.py
    ├── render_process.py
    ├── data/                      # 易车车企/子品牌归属规则
    └── sources/                   # 14 个源（12 每日 + 2 月度）的解析与 Markdown 渲染
```

## 4. 配置

主配置 `tech-radar.toml`：

```toml
[paths]
home = "var/radar"
raw_dir = "raw"
markdown_dir = "markdown"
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

[report]
# 分类与分类规则配置文件（默认 radar.toml；旧键 taxonomy_file 仍兼容）
rules_file = "radar.toml"
per_category = 20
per_source = 8

[sources]
# 每日源；月度源 cih_index / yiche 由 fetch_monthly.py 抓取。
enabled = [
  "github_trending",
  "ai_index",
  "cool_papers",
  "modelscope_papers",
  "huggingface_papers",
  "juejin",
  "hacker_news",
  "product_hunt",
  "zhihu",
  "wallstreetcn",
  "cls",
  "ifeng",
]
```

- `fetch_daily.py` 是每日聚合入口，只读取 `[sources].enabled`。
- `fetch_cih_index.py` / `fetch_yiche.py` 是月度源的单源入口；`fetch_monthly.py` 运行 `cih_index` + `yiche`，都不依赖该列表。
- 把 `cih_index` / `yiche` 写入 `[sources].enabled` 会报配置错误。
- `fetch_all.py` 仅保留为兼容别名，新脚本/定时任务请使用 `fetch_daily.py`。

路径解析：

- `home` 相对配置文件所在目录；没有配置文件时相对仓库根目录。
- `raw_dir`、`markdown_dir`、`output_dir`、`database` 相对 `home`，也可写绝对路径。
- `--home` 覆盖 `home`，相对子路径随新 home 解析。
- 配置优先级：`--config` > `TECH_RADAR_CONFIG` > 当前目录 `tech-radar.local.toml` + `tech-radar.toml` > 仓库根目录同名文件 > 内置默认值。
- 显式 `--config` / `TECH_RADAR_CONFIG` 只读单个文件；同目录的 `tech-radar.local.toml` 会与 `tech-radar.toml` 深合并，适合放本机 SSH 隧道参数，且已被 `.gitignore` 忽略。
- `.env`（已忽略）在 CLI 启动时加载，适合放代理开关/地址和 SelfLoop URL/token；实际 shell 环境变量优先。

### 4.1 代理与 SSH 隧道

GitHub / Hugging Face 无法直连时，在 `.env` 开启代理，在 `tech-radar.local.toml` 配置自动隧道：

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

- `.env` 在 CLI 启动时读取：当前目录优先，其次仓库根目录；实际 shell 环境变量优先。只加载 `TECH_RADAR_*`、`TASK_CENTER_*`、`SELF_LOOP_*` 和 `YICHE_*` 前缀。
- `TECH_RADAR_PROXY_ENABLED` 控制是否启用；`TECH_RADAR_PROXY_URL` 控制地址；TOML 中不再接受 `enabled`/`url`。
- SOCKS5 客户端只使用标准库，支持 `socks5://`/`socks5h://`，可选用户名/密码；域名由远端解析。
- 只代理 `hosts` 匹配的域名，默认 GitHub 和 Hugging Face；其他源直连。`hosts = []` 表示全部代理。
- `auto_start=true` 时，只有选中的源命中代理域名才启动隧道；只抓直连源不会启动 SSH。
- `auto_start=true` 时，`execute_fetch` 检查端口：已有可用 SOCKS5 则复用且不终止；没有则启动 `ssh -C -N -D 127.0.0.1:<port>`，命令结束后只清理自己启动的进程。
- 隧道只绑定 `127.0.0.1`，不使用 `-g`；`BatchMode=yes`，要求密钥或 ssh-agent，不会在后台等待密码。
- 启动失败只输出 warning，不阻塞其他源；GitHub 单独失败并保留错误 markdown。
- `--proxy URL`、`--no-proxy`、`--proxy-auto-start` / `--no-proxy-auto-start` 可临时覆盖。
- 环境变量：`TECH_RADAR_PROXY_ENABLED`、`TECH_RADAR_PROXY_URL`、`TECH_RADAR_PROXY_HOSTS`、`TECH_RADAR_PROXY_AUTO_START`、`TECH_RADAR_SSH_TARGET`；`TECH_RADAR_PROXY` 仅作为旧配置兼容。

代理配置中的密码不进入过程文档；过程文档只记录 `safe_url`、hosts、是否自动隧道和 SSH target。

AI 摘要配置：

```toml
[ai]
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
```

- 默认关闭；关闭时不读密钥、不联网，行为与旧版本一致。
- 只对 `fetch_type = "content"` 的来源调用；榜单型来源不逐条调用 AI。
- 密钥只从 `api_key_env` 指向的环境变量读取。`.env` 默认加载 `TECH_RADAR_*`/`YICHE_*`，推荐使用 `TECH_RADAR_AI_API_KEY`；密钥不写入数据库、报告、过程文档或日志。
- 环境变量覆盖：`TECH_RADAR_AI_ENABLED`、`TECH_RADAR_AI_BASE_URL`、`TECH_RADAR_AI_MODEL`、`TECH_RADAR_AI_API_KEY_ENV`、`TECH_RADAR_AI_TIMEOUT`、`TECH_RADAR_AI_MAX_INPUT_CHARS`、`TECH_RADAR_AI_MAX_OUTPUT_TOKENS`。
- 启用时要求 `provider = "openai"`、合法的 `http(s)` base URL、非空 model 和有效数值范围；密钥缺失在构建 summarizer 时转为抓取 warning，不让报告命令不可用。

易车配置：

```toml
[yiche]
# 默认抓取上一个自然月；也可写 YYYY-MM 回填
month = "latest"
```

- `TECH_RADAR_YICHE_MONTH` 覆盖 `[yiche].month`。
- 易车签名密钥来自公开前端 JS；密钥轮换时可用 `YICHE_PC_SECRET` / `YICHE_PC_CID` 覆盖，不写入配置或日志。
- 易车默认口径：新能源、零售量、全国；不暴露为周报分类配置。
- `month = "latest"` 时目标是服务器时区的上一个自然月；目标月份未出现在易车月份 API 时按失败处理，不做“抓到任意旧月份就算成功”。

### 7.1 分类与分类规则配置（radar.toml）

分类章节与分类规则集中在仓库根 `radar.toml`（与 `tech-radar.toml` 同级），`[categories.<key>]` 的声明顺序就是周报章节顺序：

```toml
[scoring]
tag = 3.0        # 标签命中分数（默认 3.0）
keyword = 1.0    # 标题关键词权重（相对 1.0；1.0 等价强标题词 3.0 分）

[categories.ai_agent]
label = "AI Agent 方面最新进展"
description = "智能体、Agent 框架、工具调用、MCP 与自主任务"
priority = 100                     # 同分排序，越大越靠前
tags = ["agent", "智能体", "mcp"]  # 精确标签名（大小写敏感），命中得 scoring.tag 分
keywords = ["多智能体", "工作流"]  # 标题关键词，命中得 3.0×scoring.keyword 分

[source_defaults]
ai_index = "ai_algorithm"          # 标签/标题都不足时按来源兜底
github_trending = "other_tech"

[fallback]
category = "other_industry"        # 未知来源/无信号最终兜底
```

- **分类字段**：`label`（必填非空字符串）、`description`（字符串）、`priority`（整数）、`tags`（字符串数组）、`keywords`（字符串数组）。空数组允许；不允许非字符串、空字符串或重复条目。
- **硬性校验**：分类 key 不能重复（TOML 重复键解析报错并提示），`source_defaults` 的来源必须是已知抓取源且目标分类存在，`fallback.category` 必须存在，`scoring.tag`/`scoring.keyword` 必须为正的有限数字；非法配置直接报错不静默。
- **`[scoring]` / `[source_defaults]` / `[fallback]` 可省略**：缺省时使用内置默认（`tag=3.0`、`keyword=1.0`、内置来源默认与 `other_industry` 兜底）。
- **内置机制词不暴露**：`AI`/`人工智能` 弱权重、模型名前缀匹配、Agent 标签提示/排除词、Product Hunt 统一归其他业界、AI Index 默认归 AI 算法、标题额外加分等仍是内置默认逻辑，不需要用户配置。
- **加载优先级**：`--taxonomy`/`--rules` 命令行 > 环境变量 `TECH_RADAR_RULES`（兼容旧 `TECH_RADAR_TAXONOMY`）> `tech-radar.toml [report].rules_file`（兼容旧 `taxonomy_file`）> 仓库根 `radar.toml`。
- **兼容旧 taxonomy**：旧 `scripts/tech_radar/taxonomy.toml`（`[[categories]]` 数组格式）仍可加载，分类章节取该文件，规则回退到内置默认；旧自定义文件里的 `[[categories.keywords]]`、`[source_priors.*]`、`threshold` 仍被忽略。插件 `radar` 的 `config_schema.rules_file`（设置中心「配置」Tab）指向上述规则文件。
- **新增分类**：在 `radar.toml` 增加 `[categories.<new>]` 块（`label` 必填），把标签写入 `tags`、标题词写入 `keywords`；report 自动生成章节。


## 5. 文件归档

```text
var/radar/
├── radar.db
├── raw/2026-W46/
│   ├── 20261115T104500-github_trending-<runid>.html
│   ├── 20261115T104500-github_trending-<runid>.meta.json
│   ├── 20261115T105000-ai_index-page1-<runid>.json
│   └── ...
├── markdown/2026-W46/
│   ├── 20261115T104500-github_trending-<runid>.md
│   └── 20261115T105000-ai_index-<runid>.md
└── output/2026-W46/
    ├── radar-2026-W46.md
    ├── radar-2026-W46.json
    ├── radar-2026-W46.process.md
    ├── radar-2026-W46.process.json
    └── radar-2026-W46/
        ├── AI 算法.md
        ├── AI Agent.md
        ├── 其他技术.md
        ├── 其他业界.md
        └── 财经.md
```

周报使用 `radar-` 前缀，因为内容同时包含技术和财经分类；旧版 `tech-radar-*` 文件仍可被历史读取，但新报告不再写入该前缀。

- raw 保存每次 HTTP 响应原始字节；HTML 源为 `.html`，JSON API 为 `.json`，Atom 为 `.xml`。
- 每个 raw 文件旁有 `.meta.json`：source、url、status、content_type、fetched_at、bytes、sha256、run_id、page；不记录请求头/cookie。
- markdown 按一次源运行生成一个文件，内容是该次响应解析后的归一化 Markdown 文档。
- HTML 不做逐标签整页转换，而是从原始 HTML 提取正文条目生成 Markdown；原始 HTML 完整保留用于审计。
- 解析失败时仍写错误 markdown，保证 raw/markdown 成对。
- 所有写入采用临时文件 + `os.replace`。

## 6. 抓取源

| key | 类型 | 脚本 | 接口 | 分数 |
| --- | --- | --- | --- | --- |
| `github_trending` | list | `fetch/fetch_github_trending.py` | `https://github.com/trending?since=weekly` | 本周新增 stars |
| `ai_index` | list | `fetch/fetch_ai_index.py` | `POST https://index.shlab.org.cn/api/v2/paper/list`，`sort_cycle=week` | 本周热度 |
| `cool_papers` | list | `fetch/fetch_cool_papers.py` | `https://papers.cool/arxiv/cs.AI` | 页面榜单顺序（无投票数） |
| `modelscope_papers` | list | `fetch/fetch_modelscope_papers.py` | `https://modelscope.cn/api/v1/papers` | 影响力分（ImpactScore） |
| `huggingface_papers` | list | `fetch/fetch_huggingface_papers.py` | `https://huggingface.co/api/daily_papers` | 社区点赞（upvotes） |
| `juejin` | list | `fetch/fetch_juejin.py` | `https://api.juejin.cn/content_api/v1/content/article_rank?category_id=1&type=hot` | 热榜热度 |
| `hacker_news` | list | `fetch/fetch_hacker_news.py` | HN Algolia Search API，本周 story，`points>20` | points |
| `product_hunt` | list | `fetch/fetch_product_hunt.py` | `https://www.producthunt.com/feed` Atom | feed 顺序（无投票数） |
| `zhihu` | list | `fetch/fetch_zhihu.py` | `https://api.zhihu.com/topstory/hot-lists/total?limit=50` | 热榜热度 |
| `wallstreetcn` | list | `fetch/fetch_wallstreetcn.py` | `https://wallstreetcn.com/news/most-read`，读取 `api-one-wscn.awtmt.com` 的 `content/information-flow` | 最多阅读榜顺序（无阅读数） |
| `cls` | list | `fetch/fetch_cls.py` | `https://www.cls.cn/` 的 `__NEXT_DATA__.hotArticleData` | 阅读量 |
| `ifeng` | list | `fetch/fetch_ifeng.py` | `https://finance.ifeng.com/` 的 `allData.newsData` | 资讯流顺序（无阅读量） |
| `cih_index` | content | `fetch/fetch_cih_index.py`（月度聚合：`fetch_monthly.py`） | `https://www.cih-index.com/data/index/newHouse.html`、`esfHouse.html`，解析页面 `window.__INITIAL_STATE__` | 月度；全国百城汇总，2 条/月 |
| `yiche` | content | `fetch/fetch_yiche.py`（7 日起每日重试） | 易车月份、品牌榜、车型明细 API；前端签名 | 月度；新能源零售；目标月份发布后抓取；品牌榜 + 车企/子品牌份额 |

- Product Hunt HTML 榜单有 Cloudflare 挑战，不绕过；使用公开 Atom feed。
- 知乎可选 `TECH_RADAR_ZHIHU_COOKIE`；不打印、不落盘。
- 华尔街见闻页面是 SPA，抓取公开 JSON API；只取前 50 条，不翻页、不抓正文。
- 财联社抓取首页热门文章，按阅读量展示，不等于全站完整资讯；最近 7 天。
- 凤凰网抓取财经首页资讯流，过滤 `/c/special/` 专题推广链接；最近 7 天，无阅读量。
- 中指云页面为服务端渲染，从 `window.__INITIAL_STATE__` 读取最新月份；新建住宅和二手住宅各生成 1 个条目，100 城明细保存在源 Markdown/raw 中。
- 中指云是月度源，不进入 `fetch_daily`；页面只展示最新月份，错过抓取无法补抓历史月份。
- 易车是月度源，不进入 `fetch_daily`；`month="latest"` 以服务器时区的上一个自然月为目标，月份 API 未出现目标月份则失败重试；`[yiche].month` 可指定 `YYYY-MM` 回填；份额分母为榜单内合计。
- GitHub 可按 §4.1 走 SSH SOCKS5；其他源默认直连。
- Cool Papers 抓取 arXiv cs.AI 列表页当前展示的前 25 篇；页面没有稳定分页接口，不保证全量。
- ModelScope Papers 调用公开列表 API（`PageNumber`/`PageSize`），取前 50 条并过滤 14 天前的旧条目；按页面顺序，不自行重排。
- Hugging Face Daily Papers 调用公开 `daily_papers` API，取最近一期最多 50 篇；接口只返回每日推荐，不是 arXiv 全量。
- Hugging Face 在国内通常需要代理；默认代理 hosts 已包含 `huggingface.co`，未配置代理时该源失败但不会阻塞其他源。
- 单源失败不影响其他源；GitHub/Cool Papers 解析 0 个 article 视为页面结构变化。

### 6.1 内容型来源与 AI 摘要

- `SourceMeta.fetch_type = "content"` 的来源，抓取结果 Markdown 是周报条目的内容入口；`cih_index` 的百城明细就在该文件中。
- 抓取成功后，对每条内容单独渲染一份单条文档，去掉抓取文档头（raw 路径等元信息）后调用 AI，生成 80–160 字中文摘要。
- 摘要写入条目 `extra`：`ai_summary`、`ai_summary_status`、`ai_summary_model`、`ai_summary_generated_at`、`ai_summary_input_chars`、`ai_summary_prompt_version`；失败时另有截断的 `ai_summary_error`。
- AI 输入按 `[ai].max_input_chars` 截断；输出按 600 字符截断。模型不改写原始 `item.summary`，避免历史重复判定因措辞变化误判为“进展”。
- AI 失败/超时/空响应只产生 warning，run 标为 `partial`，抓取和报告继续；周报回退规则摘要。
- AI 摘要只在抓取时生成一次；更换模型/prompt 后需要重新抓取或另行回填，不会自动重算历史周报。
- 内容型条目的周报链接为 `/artifacts/view?path=<抓取 Markdown 绝对路径>`；Task Center 的 `artifacts.roots` 必须包含技术雷达数据目录。内容条目不登记 `/l/{id}` 链接代理，因此不参与点击统计。

易车数据：

- 使用易车月份 API 校验目标月份是否已发布；目标月份是服务器时区的上一个自然月。品牌榜分页读取，车型明细用于比亚迪王朝/海洋与鸿蒙智行各“界”的子品牌拆分。
- 易车没有固定发布时间；定时策略从每月 7 日起每天 07:00 重试，成功后暂停到次月 7 日。
- 生成两个 content 条目：车企销量与市场份额、品牌销量排行；两者 URL 带不同 `view` 查询参数，避免周报按 URL 去重。
- 车企/品牌份额分母都是品牌榜 `total`（榜单内合计），不是全市场总销量。
- 品牌分组数据在 `scripts/tech_radar/data/yiche_groups.json`，比亚迪车型名单在 `yiche_byd_channels.json`；未匹配品牌/车型计入“其他”并 warning。
- 车型明细或签名失败时保留品牌榜，车企条目不生成，run 为 partial 且 `complete=false`；`--require-complete` 会让进程退出 1，避免定时任务把不完整结果当作成功。AI 摘要失败不计入 `complete`。
- 完整归一化数据写入两个条目的 `extra`（`companies`/`brands`），随 inputs/SQLite 保存。

## 7. 分类

- fetch 时用当前规则分类，写入 `items.category`；report 时用当前规则 **重新分类**，因此调整规则后只需重新生成周报。
- 过程文档记录 `fetch_category`、`report_category`、置信度、依据，以及 taxonomy sha256 是否变化。
- 分类只使用 `tags` 和 `title`，**不使用 summary/language**；避免文章里偶然出现一次 LLM 就进入 AI 算法。
- 标签是主信号：
  - `财经`、`美股`、`Python`、`Machine Learning` 等强标签直接定类；
  - `AI`、`人工智能` 只有 0.2 分，不能单独决定分类；
  - 来源/版块标签（`华尔街见闻`、`hacker news`、`product` 等）被忽略。
- 标题是主旨判断和兜底：强 AI 标题可以压过泛财经标签；Hacker News/知乎这类只有来源标签的源主要靠标题。
- 特例：
  - Product Hunt 是产品发布源，统一归“其他业界”；
  - AI Index 的研究标签默认归“AI 算法”；标题明确含 Agent 时归“AI Agent”；
  - Cool Papers / ModelScope Papers / Hugging Face Papers 没有强标签时默认归“AI 算法”，标题明确含 Agent 时归“AI Agent”；
  - 标签和标题都没有强信号时按来源默认分类，未知来源落到“其他业界”。
- `priority` 只在同分时决定顺序（AI Agent > AI 算法 > 财经 > 其他技术 > 其他业界），不参与分数计算。
- 置信度 = 选中分类得分 / (选中分类得分 + 第二高分类得分)，基于“标签分 + 1.5 × 标题分”。

## 8. SQLite

数据库 `<home>/radar.db`，独立于 Task Center：

- `meta`：schema_version。
- `runs`：每次源运行，含 status、item_count、error、`raw_paths` JSON、`markdown_path`、`taxonomy_sha256`。
- `items`：规范化条目，`UNIQUE(source, external_id)`，保存 fetch 时分类。
- `observations`：每次运行的出现记录，`UNIQUE(item_id, run_id)`；用于本周出现次数和排名聚合。

抓取类型不新增数据库列：它由 `SourceMeta.fetch_type` 派生，并写入 `inputs/` 的 run、报告 JSON 和过程文档；旧数据库/旧 inputs 仍可读。

时间统一 UTC；`week` 使用 `TECH_RADAR_TZ`（默认 `Asia/Shanghai`）的 ISO 周。

## 9. 周报与过程文档

周选择：

- `--week current`、`--week last`（默认）、`--week YYYY-Www`。
- 周一 00:00 本地时间为周开始，范围 `[start, end)`。
- 默认用 `--input-mode auto`：优先读取 `inputs/<week>/*.json`，没有时回退到 `radar.db`。
- `--input-dir` 指定只读输入目录；`--output-dir` 指定报告输出目录；`--input-mode files|db` 可强制模式。
- 用 `observations.week` 或 inputs 的 run 选条目；跨周持续热门只要本周仍在榜就会进入候选。

聚合：

- `best_rank=min(rank)`、`best_score=max(score)`、`seen_count=count(distinct run_id)`。
- 去重键：arXiv/DOI 内容标识 → 规范化 URL → 规范化标题；标题兜底要求规范化后至少 10 个字符，且两组强标识不冲突。跨源同一论文即使链接不同也只保留一条。
- 排序：`0.8 × 1/(best_rank+1) + 0.2 × min(seen_count/5, 1)`。
- 默认每分类 20 条、每来源 8 条；0 表示不限。
- 中指云按数据周期只在被实际抓取的那一周进入周报；没有该周 run 时不显示该月度源，也不做跨周携带。

历史与新进展：

- 默认读取前 12 周的 process JSON；只把 `decision=selected` 视为已展示；同时兼容新 `radar-*` 和旧 `tech-radar-*` 文件名。
- `new`：历史没有；`progress`：新增来源、摘要变化、分数/排名上升或新标签；`repeat`：其余。
- 默认抑制 `repeat`，只写入过程文件；`--keep-repeats` 保留并标注。
- 月度/季度/年度数据周期不同的条目按新内容处理。

分类分节：

- 默认不拆分，每个分类一个文件、一个小节。
- `--max-section-items N` 可按 N 条拆成「分类（1/2）」等；`0` 表示不拆分。

点击反馈：

- Task Center 可用时读取前 N 周 `tech-radar/<week>` 的链接点击；不可用时自动跳过。
- 按分类点击/展示计算配额系数，范围 0.85–1.15；无数据或 API 失败不阻塞报告。
- 完整反馈写入过程文件。

汇总周报与分类分册：

- 总览 `radar-<week>.md`：周报周期、数据周期、生成时间、运行统计。
- 本期要点（每分类最多 1 条，总最多 5 条）。
- 分类概览（新增/进展/重复抑制/展示/分节/上期点击）。
- 分类分册文件列表；总览不重复分类正文。
- 每个分类写一个文件到 `radar-<week>/`，例如 `AI 算法.md`、`AI Agent.md`、`财经.md`；分类名去掉“方面最新进展”后缀，重名时追加分类 key。
- 分类分册包含该分类全部分节、周期、新增/进展/重复标记；空分类也生成占位文件。
- 内容型条目链接为抓取 Markdown 的 `/artifacts/view?path=...`，链接介绍优先显示 `ai_summary`；没有 AI 摘要时回退 `summary`。
- 榜单型条目链接仍使用原始 URL 或 Task Center `/l/{id}` 代理；过程文档保留原始 URL。
- 上期反馈（有点击数据时）。
- 数据源状态表；本周没有 run 的月度源不列出。
- 限制与缺口、过程文档链接。

过程文档 `*.process.md` / `*.process.json` 记录：

1. 配置快照（路径、taxonomy 路径与 sha、分类/优先级、标签规则/标题规则数量、抓取参数、代理脱敏信息、报告配额；不含 cookie/密码）。
2. 数据流计数：raw 响应 → 解析条目 → observations → 唯一条目 → 去重后 → 选中。
3. 源文件清单：每次 run 的 raw 文件、markdown、状态、错误；raw 的 meta 文件保留 sha/字节数。
4. 分类概览：各分类候选/展示数、来源分布。
5. 分类变化与低置信度：fetch/report 分类差异、低置信度条目。
6. 条目分类与选择明细：每个条目的 fetch/report 分类、置信度、依据、决策与排除原因。
7. 条目与源文件映射：每个条目对应的 markdown 源文档和 raw 文件。
8. 去重与聚合：去重组、保留/丢弃条目、来源分布。
9. 历史与重复抑制：历史窗口、被抑制条目、上次展示周。
10. 周期覆盖：月/季/年数据周期。
11. 点击反馈：分类点击/展示、CTR、配额系数、未匹配点击。
12. 分节与建议：切分明细和下一次周报建议。
13. 输出文件路径。
14. 限制说明。

过程 Markdown 面向人阅读；过程 JSON 保留完整结构化中间数据。

## 10. CLI

```bash
# 单源 / 每日聚合
uv run python scripts/fetch/fetch_github_trending.py
uv run python scripts/fetch/fetch_cool_papers.py
uv run python scripts/fetch/fetch_modelscope_papers.py
uv run python scripts/fetch/fetch_huggingface_papers.py
uv run python scripts/fetch/fetch_daily.py

# 中指云单源 / 月度聚合
uv run python scripts/fetch/fetch_cih_index.py --no-proxy
uv run python scripts/fetch/fetch_monthly.py --no-proxy

# 兼容别名（deprecated）
uv run python scripts/fetch/fetch_all.py

# 代理覆盖 / 关闭
uv run python scripts/fetch/fetch_daily.py --proxy socks5h://127.0.0.1:1081
uv run python scripts/fetch/fetch_daily.py --no-proxy

# 统一入口
uv run python -m scripts.tech_radar fetch --source hacker_news
uv run python -m scripts.tech_radar report --week last
uv run python -m scripts.tech_radar status
uv run python -m scripts.tech_radar sources

# 周报
uv run python scripts/report_weekly.py --week last

# 从服务器同步文件夹生成周报
uv run python scripts/report_weekly.py \
  --input-dir var/radar-server \
  --input-mode auto \
  --output-dir var/radar/output \
  --week 2026-W46

# 从已有 SQLite 回填 inputs/
uv run python scripts/export_inputs.py --home var/radar

# 从服务器同步 output/markdown/raw/inputs
uv run python scripts/sync_radar.py
```

- `report` 默认写总览 md/json、过程 md/json 和 `radar-<week>/` 分类分册；`--no-write` 只渲染。
- `--input-dir` 只读；`--output-dir` 控制写入位置；`--input-mode auto|files|db` 控制输入。
- `--keep-repeats` 保留历史重复；`--max-section-items` 控制分节；`--feedback/--no-feedback` 控制点击反馈。
- `fetch_daily.py` 读取每日源；`fetch_cih_index.py` / `fetch_yiche.py` 是月度单源入口；`fetch_monthly.py` 运行中指云 + 易车；`fetch_all.py` 是每日兼容别名。
- `export_inputs.py` 从 SQLite 回填 `inputs/`，已有服务器数据先回填再同步。
- 退出码：0 成功/partial；1 有 failed 源，或指定 `--require-complete` 时有 failed/不完整源；2 配置/参数/存储/输入错误。
- `--require-complete` 适合 Task Center 定时任务：只有完整抓到目标数据才返回 0，便于“成功后暂停”策略生效。
- 环境变量：`TECH_RADAR_CONFIG`、`TECH_RADAR_HOME`、`TECH_RADAR_TZ`、`TECH_RADAR_TIMEOUT`、`TECH_RADAR_RETRIES`、`TECH_RADAR_DELAY`、`TECH_RADAR_PROXY_ENABLED`、`TECH_RADAR_PROXY_URL`、`TECH_RADAR_PROXY_HOSTS`、`TECH_RADAR_PROXY_AUTO_START`、`TECH_RADAR_SSH_TARGET`、`TECH_RADAR_SYNC_TARGET`、`TECH_RADAR_SYNC_REMOTE_HOME`、`TECH_RADAR_SYNC_LOCAL_HOME`、`TECH_RADAR_SYNC_INCLUDE`、`TECH_RADAR_SYNC_TIMEOUT`、`TECH_RADAR_MAX_SECTION_ITEMS`、`TECH_RADAR_HISTORY_WEEKS`、`TECH_RADAR_FEEDBACK_WEIGHT`、`TECH_RADAR_REPEAT_POLICY`、`TECH_RADAR_ZHIHU_COOKIE`、`TECH_RADAR_PRODUCT_HUNT_FEED`、`TECH_RADAR_AI_ENABLED`、`TECH_RADAR_AI_BASE_URL`、`TECH_RADAR_AI_MODEL`、`TECH_RADAR_AI_API_KEY_ENV`、`TECH_RADAR_AI_TIMEOUT`、`TECH_RADAR_AI_MAX_INPUT_CHARS`、`TECH_RADAR_AI_MAX_OUTPUT_TOKENS`、`TECH_RADAR_YICHE_MONTH`、`YICHE_PC_SECRET`、`YICHE_PC_CID`、`SELF_LOOP_URL`、`SELF_LOOP_TOKEN`、`TASK_CENTER_URL`、`TASK_CENTER_TOKEN`。

### 10.1 SelfLoop 链接代理

- 启用条件：SelfLoop 正在运行，且内置 `link-proxy` 插件已启用（提供 `/links` `/l/{id}` `/api/v1/links`；未启用时 API 404，脚本自动降级保留原始链接）；`SELF_LOOP_URL`（兼容旧 `TASK_CENTER_URL`）默认 `http://127.0.0.1:8765`。
- SelfLoop 鉴权：`/api/v1/links` 需要 Bearer token，脚本对 POST `/api/v1/links` 和 GET `/api/v1/links?...` 均发送 `Authorization: Bearer <token>`。
  - token 由 `self-loop token create <user> --name <name>` 生成；填到 `SELF_LOOP_TOKEN`（兼容旧 `TASK_CENTER_TOKEN`，旧 Task Center token 在 SelfLoop 下无效），空值视为无 token。
  - 未配置 token 时不发送 `Authorization` 头（向后兼容）；此时若服务端要求鉴权会返回 401，并按下面的失败规则处理。
  - token 建议放在权限 0600 的 `.env`（已被 `.gitignore` 忽略）或用进程环境注入；不写入仓库、配置模板、日志、过程文档或报告输出。脚本会 strip 后使用，并拒绝含换行/控制字符的 token，错误消息中不回显 token。
  - 示例：

    ```dotenv
    # .env（chmod 600，不提交）
    SELF_LOOP_URL=http://127.0.0.1:8324
    SELF_LOOP_TOKEN=sl_xxx
    ```

- 不指定时自动尝试，API 失败则 warning 并保留原链接；`--link-proxy` 强制启用（失败则报告生成失败，鉴权失败同样失败）；`--no-link-proxy` 保持原链接。
- 只登记需要外链的周报选中条目；内容型条目改用抓取 Markdown 的 `/artifacts/view` 链接，不登记代理。
- 摘要 Markdown/JSON 使用代理 URL 或内容抓取 Markdown URL，过程文档保留原始 URL 作为审计。
- 点击统计与结果文件查看见 [15-v0.2.1-link-proxy-and-artifacts.md](15-v0.2.1-link-proxy-and-artifacts.md)。

## 11. 调度与服务器运行

推荐每天 08:00 运行每日源、20:00 只抓快速变化源；中指云可在每月 1 日运行；易车不要按月一次抓取，而是在 Task Center 配置每月 7 日起每天 07:00 重试，抓取成功后暂停到次月 7 日；每周一 08:10 生成上一周周报。cron/launchd 示例见 [scripts/README.md](../scripts/README.md)。

服务器模式：

- 服务器可直连每日源时，直接运行同一套脚本，使用 `--no-proxy`，不启动 SSH 隧道；月度源单独调度。
- 服务器是 Ubuntu 20.04 + Python 3.8 时，用 `uv` 安装用户级 Python 3.11；无需 sudo、git。
- 代码用 `rsync` 同步；数据目录与本地分开（如 `var/radar-server/`），避免 SQLite 混写。
- 结果回传用 `scripts/sync_radar.py`：默认复用 `[proxy].ssh_target`，同步 `output/markdown/raw` 到 `var/radar-server`，不复制 `radar.db`，不删除本地文件。
- 要在 Task Center `/artifacts` 预览，把 `var/radar-server` 加入 `task-center.toml` 的 `[artifacts].roots`。
- 详细命令见 [scripts/README.md](../scripts/README.md) “在服务器上运行”和“从服务器同步结果”。

## 12. 测试

- 不访问真实网络；源解析用注入 `HttpClient` + 裁剪 fixture。
- SOCKS5 握手/认证/失败和 SSH 隧道生命周期使用本地假服务器/假进程。
- 覆盖：14 源解析、月度源周内可见性、标签/标题分类与同分优先级、配置路径与 local 合并、raw/meta/markdown、SQLite upsert/周聚合、动态 taxonomy、周报/过程文档、HTTP 重试、代理路由、CLI 参数、SelfLoop 链接登记（含 `SELF_LOOP_TOKEN`/`TASK_CENTER_TOKEN` 兼容与 Bearer 头）与摘要 URL 映射、内容型来源类型/AI 摘要/失败回退/抓取 Markdown 链接、服务器同步配置/路径校验/rsync 参数/失败与超时。
- 手工冒烟：逐源真实抓取、自动隧道/复用隧道、重复抓取、生成周报、修改 taxonomy 重新生成、从服务器同步结果。

## 13. 验收

- [ ] 12 个每日源可由 `fetch_daily.py` 运行；中指云、易车可分别由单源脚本运行，或由 `fetch_monthly.py` 月度运行；`fetch_all.py` 兼容别名可用。
- [ ] 中指云只在抓取周进入周报；无 run 的周不显示该源。
- [ ] 易车目标月份未发布时失败重试；发布后生成车企份额、子品牌明细和品牌排行；车型明细失败时只输出品牌榜并 warning，`--require-complete` 返回非零。
- [ ] `fetch_monthly.py` 同时运行中指云和易车；两者互不阻塞。
- [ ] raw/markdown/output 目录可配置并按周归档。
- [ ] 每次抓取有 raw + meta + markdown；失败有错误文档。
- [ ] 重复抓取不重复 items，observations 增加。
- [ ] GitHub / Hugging Face 可通过 SSH SOCKS5 抓取；未命中 hosts 的源仍直连。
- [ ] 自动隧道会清理；已有手工隧道会被复用且不被终止。
- [ ] `--no-proxy` / 环境变量可关闭代理。
- [ ] 服务器可用 `uv` + Python 3.11 + `--no-proxy` 运行。
- [ ] `sync_radar.py` 可把服务器 `output/markdown/raw/inputs` 同步到 `var/radar-server`，不复制 `radar.db`，不删除本地文件。
- [ ] 周报可用 `--input-dir` 从同步文件夹生成；历史重复默认抑制，周期与分节正确。
- [ ] 周报章节由 taxonomy 动态生成；新增分类需同时补 taxonomy 和 topic_rules 规则。
- [ ] report 重新分类并记录 fetch/report 分类差异。
- [ ] 过程文档可定位源文件并解释每个条目的选择/排除。
- [ ] 每个源有明确的 `fetch_type`；中指云、易车为 `content`，其余为 `list`；类型写入 inputs、报告 JSON 和过程文档。
- [ ] 内容型来源在启用 AI 时生成逐条摘要并保存；AI 不可用时回退规则摘要且不影响抓取。
- [ ] 周报中内容型条目链接为抓取 Markdown 的 `/artifacts/view?path=...`，介绍优先使用 AI 摘要；榜单型仍为原始链接或代理链接。
- [ ] Task Center 运行时，榜单型报告摘要链接为 Task Center 代理 URL；过程文档保留原链接。
- [ ] `--no-link-proxy` 可生成原链接报告；SelfLoop 不可达或鉴权失败时显式 `--link-proxy` 会失败。
- [ ] Task Center `/artifacts` 可查看本周 output 文件和内容型来源的抓取 Markdown。
- [ ] `ruff`、`mypy src scripts`、`pytest` 全绿。
