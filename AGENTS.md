# AGENTS.md

> **SelfLoop 迁移说明（置顶，先读）**
>
> - 本仓库是 **SelfLoop** 新项目仓库：原 Task Center 的插件化 / AI 原生化重构，保留 MIT [LICENSE](LICENSE)。
> - 当前处于 **v0.5.0**（P0 基线 / P1 做缝已完成，插件化与 AI 原生化已落地；schema `v16`、**1375 tests**）：**不要改对外 URL、CLI 命令、配置键、包名/模块名 `task_center`**。
> - **架构决策以 `docs/adr/`（ADR-001 ~ ADR-009）与 `docs/planning/`（规划输入说明、简化版 v2、总览）为准**；旧 `docs/01`–`docs/24` 描述的是 SelfLoop 历史/专题设计，与新 ADR 冲突时以新 ADR 为准。术语以 `docs/glossary.md` 为准。
> - 多用户/空间模型以《SelfLoop 多用户与 AI 协作架构建议-简化版 v2》为准：1 账号 = 1 空间、`owner_id` + `actor_id`、Delivery 副本是唯一共享机制；不采用 Workspace / Membership / RBAC 权限矩阵 / Connection / Assignment 状态机。
> - 旧项目 `~/code/task_center` 保持运行；本仓库当前版本为 SelfLoop v0.5.0（schema v16、1375 tests；包名 `self-loop`、模块 `task_center`、CLI `self-loop`），迁移策略见 `docs/migration-strategy.md`。
> - 不提交运行数据（`var/`、`.env`、SQLite、日志、缓存、密钥）；许可 MIT，开源边界见 `docs/open-source-scope.md`。
>
> 以下为原 Task Center `AGENTS.md` 规范，在 P0/P1 阶段继续有效（除与上述 SelfLoop 说明或 `docs/adr/` 冲突处）。

本文件约束所有参与本仓库的开发者与 AI Agent。开始工作前必须阅读；与 `docs/` 冲突时，以 `docs/` 为准并先修正本文件。

## 1. 项目定位

SelfLoop 是一个**本地优先**的任务中心。v0.1.0 聚焦：把一条 shell 命令导入为可复用脚本，管理参数/任务，在本地 Web 界面中选择文件/目录并主动执行，查看输入、输出、错误和简洁摘要。v0.2.0 加入任务级 cron 定时；v0.2.1 加入报告链接代理、点击统计和结果文件查看；v0.2.2 默认安全阅读模式，新增最新结果页和 Markdown 上传；v0.3.0 增加定时成功策略；v0.4.0 增加周计划、周总结、父总结、追加与可选 AI 汇总；当前包版本为 v0.5.0（schema v16），备份/恢复（#41）已实现，gc/通知/指标等其余运维功能尚未实现；interval/condition 在后续版本。

- 技术栈：Python 3.11+、uv、FastAPI、Jinja2、原生 JS/CSS（无 Node 构建）、markdown-it-py（结果文件渲染）、Pydantic v2、SQLAlchemy 2 async + SQLite、Typer/Rich；可选外部出图工具 imagekit（Node，独立子进程，不进入构建链）。
- 独立附加功能：`/visuals` 最近周数据可视化（v0.4.1，见 [19](docs/19-weekly-visuals.md)）；只读 planner 指标，调用外部 imagekit 生成 PNG，不接入周总结/调度器。
- 独立附加工具：`scripts/health/` 下的 Garmin 健康取数（睡眠/身体电量（7 天窗口切片）/训练状态/HRV，按天 JSON 与 ISO 周聚合，见 [20](docs/20-garmin-health.md)）；周总结自动带健康行、`self-loop health append` 历史追加、每周一 06:00 抓取最近完整周；不改数据库 schema。
- 独立附加功能：`self-loop health runs` 拉取 Garmin 跑步活动、下载解析 FIT 跑步动态（触地平衡/触地时间/垂直振幅/垂直比率/步幅），按公里分段、写入 `var/health/runs/` 与 weekly `runs`，回写 `life/运动` 周计划卡片的 `<!-- garmin:run -->` 机器块，并把跑步动态写进周总结「本周数据」（见 [21](docs/21-garmin-runs.md) 与 [18](docs/18-v0.4.0-weekly-planner.md)）；复用同一 token，不改数据库 schema。
- 独立附加功能：`scripts/daily_cards.py` 从本地 git 提交与 `docs/selfdev/YYYY-MM-DD.md` 日志生成每日周计划卡片草稿（只读、纯标准库、不联网，见 [24](docs/24-daily-card-drafts.md)）。
- 领域模型：**Script（脚本模板+参数）→ Task（脚本+保存参数）→ Run（一次执行）**。
- 运行模型：`self-loop serve` 启动 Web 服务 + 进程内执行器；SQLite 是唯一状态源；任务在子进程中以 argv 执行，不经过 shell。
- 当前阶段：**包版本 v0.5.0**：v0.2.0 任务级 cron、进程内调度器、schema v2；v0.2.1 链接代理、点击统计、结果文件查看、schema v3；v0.2.2 安全阅读模式、最新结果页、Markdown 上传；v0.3.0 定时成功策略 schema v4；v0.4.0 周计划、周总结、父总结/追加、可选 AI 汇总、schema v5；v0.4.1 独立 `/visuals` 周数据可视化；Garmin 跑步 FIT 动态与卡片回写；v0.5.0 周期复盘对话化/动态过程+静态总结（schema v12–v15）、文件中心三 Tab 与插件文件源（#39）、GitHub 数据源插件（#36，schema v16）与只读助手工具（#40）、备份/恢复（#41）、每日卡片草稿 `scripts/daily_cards.py`（#42）、复盘 AI 质量测评与清理（#44）。当前全量 **1375 tests**，schema `v16`。gc/通知/指标、Web 备份恢复向导、Bash wrapper/AI 解析器尚未实现。v0.1.1 的 `cd`/解释器/`uv run`/`--help` 参数命名已实现；Bash wrapper 与 AI 解析器设计完成（[12](docs/12-ai-parser-and-shell-wrapper.md)），待实现；interval/condition/YAML/自动重试未实现。`scripts/` 另含独立的技术雷达抓取/周报/服务器结果同步辅助工具（[13](docs/13-tech-radar.md)），可通过链接 API 与 SelfLoop 集成。

## 2. 开始前必读

按顺序阅读：

1. `docs/README.md`（索引、术语、设计先行规则）
2. **`docs/10-v0.1.0-design.md`（v0.1.0 基础设计）**
3. `docs/01-requirements.md`（长期范围与验收）
4. `docs/08-development.md`（环境、测试、提交）
5. `docs/09-roadmap.md`（版本节奏与下一步）
6. `docs/14-v0.2.0-scheduling.md`（v0.2.0 定时功能）
7. `docs/15-v0.2.1-link-proxy-and-artifacts.md`（v0.2.1 链接代理/结果文件）
8. `docs/17-v0.2.2-reader-mode.md`（v0.2.2 安全阅读模式/最新结果/上传）
9. `docs/18-v0.4.0-weekly-planner.md`（v0.4.0 周计划/周总结/父总结/AI 汇总）
10. `docs/19-weekly-visuals.md`（v0.4.1 最近周数据可视化，imagekit 出图）
11. `docs/22-github-data-source.md`（GitHub 数据源插件与只读助手工具，schema v16）
12. `docs/23-backup-and-restore.md`（备份与恢复 CLI、每日定时备份）
13. `docs/24-daily-card-drafts.md`（`scripts/daily_cards.py` 每日卡片草稿）与 `docs/review-ai-eval.md`（复盘 AI 质量改造/测评）

写代码前再读与任务相关的专题：`02` 架构、`05` 执行、`06` 数据模型、`07` 接口。文档 03–07 描述 v0.2+ 方向；链接代理/结果文件以文档 15 为准，安全阅读模式/最新结果/上传以文档 17 为准，周计划/周总结以文档 18 为准。

## 3. 铁律

1. **先设计，后代码。** 新功能/行为变更必须先更新 `docs/`；不允许实现文档没有描述的行为。
2. **一个变更内闭环。** 实现、测试、文档、路线图状态在同一次提交序列中更新。
3. **公开契约谨慎修改。** 脚本/参数模型、状态枚举、CLI 参数、API 路径/字段、错误码都是契约；修改需同步 `docs/` 并说明兼容性。
4. **数据库即状态。** 队列、运行状态以 SQLite 为准；不要引入内存中的「第二事实来源」。
5. **默认安全。** 任务以 argv 执行，不经过 shell；Web/API 默认绑定 `127.0.0.1`；mutating API 需要 Origin/Host 校验，并拒绝 `Origin: null`；参数选择器只通过 fs API 访问允许根目录且不读取内容；结果文件页只读取显式配置的 artifact roots，并限制路径/扩展名/大小。
6. **时间统一 UTC。** 存储与 API 用 UTC；界面按配置时区展示。
7. **不提交运行数据。** `var/`、`.venv/`、日志、数据库、`.env`、`self-loop.local.toml`、密钥一律不提交。
8. **不要静默扩 scope。** v0.1.0 只做手动执行与 Web UI；v0.2.0 只做任务级 cron；v0.2.1 只做链接代理、点击统计和只读结果文件；v0.2.2 只做安全阅读模式、最新结果页和 Markdown 上传；v0.3.0 已实现定时成功策略（schema v4）；v0.4.0 周计划、周总结、父总结/追加与可选 AI 汇总（schema v5）；v0.5.0 周期复盘、GitHub 数据源/助手工具、备份/恢复（#41，不新增 schema）、每日卡片草稿脚本；gc/通知/指标/鉴权等尚未实现；外链正文抓取、interval/condition/YAML/重试/通知/DAG/分布式/多用户仍不在当前版本；需要时先改路线图与版本设计。

## 4. 常用命令

```bash
uv sync --all-groups          # 安装运行 + 开发依赖
uv run self-loop version
uv run self-loop serve --open            # 默认安全阅读模式
uv run self-loop serve --full --open     # 完整管理界面
uv run self-loop serve --no-open --port 8876
uv run self-loop doctor
uv run self-loop --help
uv run pytest
uv run pytest -q tests/unit
uv run ruff check .
uv run ruff format --check .
uv run mypy src scripts
# 技术雷达辅助工具（独立于 SelfLoop 运行时）
uv run python scripts/fetch/fetch_daily.py
uv run python scripts/fetch/fetch_daily.py --no-proxy
uv run python scripts/fetch/fetch_cool_papers.py --no-proxy
uv run python scripts/fetch/fetch_modelscope_papers.py --no-proxy
uv run python scripts/fetch/fetch_huggingface_papers.py
uv run python scripts/fetch/fetch_cls.py --no-proxy
uv run python scripts/fetch/fetch_ifeng.py --no-proxy
uv run python scripts/fetch/fetch_cih_index.py --no-proxy
uv run python scripts/fetch/fetch_yiche.py --no-proxy
uv run python scripts/fetch/fetch_monthly.py --no-proxy
uv run python scripts/report_weekly.py --week last
uv run python scripts/report_weekly.py --input-dir var/radar-server --week 2026-W46
uv run python scripts/export_inputs.py --home var/radar
uv run python scripts/sync_radar.py --dry-run
uv run python scripts/sync_radar.py
# Garmin 健康取数（独立脚本；fixture 模式离线）
uv run python scripts/health/fetch_garmin.py --fixture tests/unit/fixtures/garmin_health \
  --from 2026-12-07 --to 2026-12-08
uv run python scripts/health/fetch_garmin.py --login
uv run python scripts/health/fetch_garmin.py --cn --week 2026-W50
uv run python scripts/health/fetch_prev_week.py --out var/health
uv run self-loop health append 2026-W49 --dry-run
uv run self-loop health register-fetch-task
# Garmin 跑步 FIT 动态（复用 health token；dry-run 只打印卡片）
uv run self-loop health runs --cn --from 2026-11-23 --to 2026-12-13 --dry-run
uv run self-loop health runs --fixture tests/unit/fixtures/garmin_runs \
  --from 2026-12-07 --to 2026-12-08 --dry-run
# 链接代理（先启动 SelfLoop，报告默认自动尝试）
uv run self-loop serve --no-open
uv run python scripts/report_weekly.py --week last
```

若 uv 缓存目录不可写：

```bash
export UV_CACHE_DIR="${TMPDIR:-/tmp}/uv-cache-task-center"
```

提交前必须全部通过：`ruff check`、`ruff format --check`、`mypy src scripts`、`pytest`。

## 5. 目录与分层

```text
docs/                     # 设计事实来源
src/task_center/
  config.py timeutil.py errors.py
  parsing/                # 命令解析、参数校验、模板渲染
  storage/                # SQLAlchemy 模型、SQLite、schema
  executor/               # 子进程、日志、超时/取消、摘要
  scheduler/              # 进程内 cron 调度器
  services/               # 用例编排；links/artifacts/results/uploads/planner/planner_summaries/health/health_runs/weekly_visuals
  api/                    # FastAPI app、JSON API、页面
  web/                    # Jinja2 模板 + static CSS/JS；/results、/planner、/summaries、/uploads、/links、/artifacts
  cli/                    # Typer：init/serve/doctor/version
scripts/                  # 独立辅助工具：技术雷达抓取/周报/服务器结果同步、Garmin 健康取数（不进入服务进程）
tests/                    # unit / api
var/                      # 运行时数据（忽略）
tech-radar.toml           # 技术雷达配置；tech-radar.local.toml 为忽略的本机覆盖
.env                      # 忽略的本机环境；代理开关/地址、SelfLoop URL
# v0.5.0+ 规划：interval/condition、manifests/triggers、标签管理、6/7/8 天周期
```

依赖方向：`web`/`api`/`cli` → `services` → `storage`/`executor`/`parsing`；`scheduler` → `services`，`api` 启动/停止 `scheduler`。禁止在 Web/API/CLI 写 SQL 或直接启动子进程；禁止 `storage` 依赖 `api`。

## 6. 实现约定

- **异步**：数据库、HTTP、子进程使用 async；事件循环中不做阻塞 I/O、`time.sleep`、`subprocess.run`。AI 请求通过 `asyncio.to_thread` 包装标准库 `urllib`；`scripts/` 是独立同步 CLI，不进入服务进程，允许使用同步 I/O。
- **命令执行**：argv 执行，禁止 `shell=True`；命令模板只能由后端生成，前端只能传参数值。
- **事务**：运行创建（含 save_as_task）与终态更新使用事务；不要在事务中执行子进程/网络/长文件操作。
- **状态机**：v0.1.0 严格遵循文档 10 §11.5 的 run 状态；没有 attempt/retry；终态不可回退。
- **子进程**：`start_new_session=True`，进程组终止；`stdin=DEVNULL`；日志达到上限后继续排空管道。
- **SQLite**：WAL、`foreign_keys=ON`、`busy_timeout`；写操作串行化；SQL 参数化。
- **Web 安全**：mutating API 校验 Origin/Host 并拒绝 `Origin: null`；Jinja 自动转义；前端用 `textContent`；CSP 禁止内联脚本；无 CORS；默认只监听回环地址。
- **文件访问**：参数选择器只通过 `fs` API 访问允许根目录，不提供文件内容上传/读取；只读 `/artifacts` 只读取配置的 `artifacts.roots`，Markdown 上传单独写入 `artifacts.upload_dir`；两者都限制扩展名/大小并做 realpath 校验，拒绝根外路径和符号链接逃逸。
- **API/CLI**：共享 services 和 Pydantic schema；错误码映射见文档 10 §12。
- **类型**：公开函数必须有类型标注；`mypy src scripts` 必须通过。
- **异常**：领域异常放 `errors.py`，带 `code` 与上下文；不要裸 `except` 吞掉 `CancelledError`。

## 7. 测试要求

- 新行为必须有测试，包含失败路径（非法输入、超时、取消、路径越界、Origin 拒绝）。
- 单元测试不碰真实网络；纯函数不碰文件系统；需要临时目录的测试用 `tmp_path`；API 用 ASGITransport；e2e 用随机端口。
- 子进程测试用 `sys.executable -c`，确保进程被清理。
- v0.1.0 已覆盖：命令解析、参数校验、模板渲染、摘要、执行成功/失败/超时、fs 根限制、Host/Origin 拒绝。v0.2.1 新增链接 URL/去重/点击、代理跳转、报告链接映射、artifacts 路径/符号链接/大小/Markdown 渲染测试；v0.2.2 新增安全模式路由白名单、最新周回退、Markdown 上传/拒绝/路径穿越测试；定时成功策略新增跨月/跨年暂停、失败/手动不暂停、v3→v4 迁移测试；服务器结果同步新增配置、路径校验、rsync 参数、失败/超时测试；周报 v2 新增 inputs/文件输入、历史抑制、周期、分节、点击反馈测试；周总结本周数据新增跑步/力量/工作天数/工作项分类、工作天数手动覆盖、旧总结回填、缺数据渲染与正文一致性核验测试；周数据可视化新增 combo 缺口、按周分组 counts、渲染缓存/强制刷新/假 harness、页面降级与图片路径校验测试；Garmin 健康取数新增端点 URL、真实训练结构/设备选择、body battery 7 天切片、深睡 0 判断、missing/空数据、ISO 周聚合、周总结健康行、父总结剥离、历史追加 dry-run/幂等、定时注册、fixture 离线与 token 权限测试；Garmin 跑步新增活动分页/筛选、FIT zip 解析、跑步动态/缺失字段、按公里分段/lap 回退、weekly runs 距离加权/趋势/合并、卡片机器块替换/一天两跑、`--dry-run` 不建库、周总结跑步动态两行/父总结剥离/核验不误报、机器块优先解析/手写数字忽略/一天多跑计数、周总结标记行渲染剥离/`health clean-markers` 清理幂等、`health append --update` 整节替换/跑步动态两行测试；力量次数新增强制回填/不叠加测试（只有跑步卡片时回退旧总结运动小节，卡片含力量时不叠加）；当前共 1375 tests（schema v16）。
- 技术雷达测试放 `tests/unit/test_tech_radar_*.py`，不访问真实网络，fixture 放 `tests/unit/fixtures/tech_radar/`；SOCKS5 用本机假服务器，SSH 用假进程。
- 新增功能必须补测试；覆盖率参考：解析器/参数/摘要 ≥ 85%，整体 ≥ 75%。

## 8. Git 与提交

- 主分支 `main`；提交信息使用 Conventional Commits，例如：
  - `feat(parsing): recognize rsync source and destination`
  - `feat(web): add script import wizard`
  - `fix(executor): kill process group on timeout`
  - `docs(v0.1.0): clarify parameter history`
  - `test(summary): cover rsync stats parsing`
- 一个提交做一件事；文档/实现/测试尽量在同一提交序列内闭合。
- `uv.lock` 提交；依赖升级单独提交。
- 不允许提交密钥、运行数据、个人绝对路径配置。

## 9. 完成定义（DoD）

- [ ] 对应设计文档已更新且与实现一致。
- [ ] 测试覆盖成功与失败路径。
- [ ] `ruff check` / `ruff format --check` / `mypy src scripts` / `pytest` 全绿。
- [ ] 手工冒烟：导入一条命令、运行一次、查看日志与摘要。
- [ ] 无运行时数据/密钥进入提交。
- [ ] 路线图或 README 状态已更新（如适用）。

## 10. 推荐工作流程

1. 从 [docs/09-roadmap.md](docs/09-roadmap.md) §11 选择一个下一步（Bash wrapper、AI 解析器或 v0.3 运维/集成）。
2. 阅读相关设计；若有缺口，先补文档并说明决策。
3. 写最小实现 + 测试；保持提交可回滚。
4. 运行全部检查；修复而不是绕过。
5. 更新文档与路线图状态；提交。

## 11. 明确禁止

- 未设计就新增 API/字段/状态/配置。
- 用 `shell=True` 执行用户命令，或允许前端传入 executable/argv/模板。
- 引入 Node/npm/Vite/React 构建链（v0.1.0 前端为 Jinja2 + 原生 JS）。
- 在 v0.1.0 实现 cron/interval/condition 或后台调度器。
- 在 `scripts/` 内实现常驻调度器；技术雷达可独立用系统 cron/launchd，或交给 SelfLoop 定时。
- 绕过 Origin/Host、参数根目录、artifact roots、upload dir、realpath 校验。
- 在安全模式下通过隐藏导航代替服务端路径白名单。
- 抓取外链正文或把代理链接当作内容抓取入口（v0.2.1 只跳转+计数）。
- 在日志中打印环境变量全量、密钥、令牌。
- 默认启用 AI 或把 API key 写入配置/仓库；AI 只发送用户内容到显式配置的端点。
- 把 `var/`、数据库、日志、`.venv/` 提交到 Git。
- 为了通过测试而关闭类型检查/lint、删除断言或跳过失败测试（除非记录原因并开 issue）。
- 一次性实现多个阶段导致无法审查。

## 12. 文档地图

| 要改什么 | 先改哪里 |
| --- | --- |
| v0.1.0 范围/交互/数据/API/计划 | `docs/10-v0.1.0-design.md` |
| 前端交互规范（SSR/同页局部加载/hash/弹窗/可访问性/测试约定） | `docs/ui-interaction-guidelines.md` |
| v0.1.1 命令导入增强（cd/解释器/uv run/--help） | `docs/11-command-import-enhancement.md` |
| v0.2.0 任务级 cron 定时 | `docs/14-v0.2.0-scheduling.md` |
| v0.2.1 链接代理/点击统计/结果文件 | `docs/15-v0.2.1-link-proxy-and-artifacts.md` |
| v0.2.2 安全阅读模式/最新结果/上传 | `docs/17-v0.2.2-reader-mode.md` |
| v0.4.0 周计划/周总结/父总结/AI 汇总 | `docs/18-v0.4.0-weekly-planner.md` |
| GitHub 数据源插件与账号基本信息/只读助手工具（#36/#40） | `docs/22-github-data-source.md` |
| 备份与恢复、每日定时备份（#41） | `docs/23-backup-and-restore.md` |
| API key / token 泄露应急处理（#48） | `docs/security/incident-response.md` |
| 提交前密钥扫描与 gitleaks 白名单（#46） | `docs/security/secret-scan.md` |
| CI action 固定 SHA、Dependabot 与依赖审计（#49） | `docs/security/dependency-audit.md` |
| 每日周计划卡片草稿（#42） | `docs/24-daily-card-drafts.md` |
| 复盘材料汇总与 AI 质量测评（#38/#44） | `docs/review-material-digest.md`、`docs/review-ai-eval.md` |
| 文件中心三 Tab 与插件文件源（#39） | `docs/15-v0.2.1-link-proxy-and-artifacts.md`、`docs/plugins.md` |
| 最近周数据可视化（imagekit 出图） | `docs/19-weekly-visuals.md` |
| Garmin 健康数据取数（睡眠/身体电量/训练状态/HRV） | `docs/20-garmin-health.md` |
| Garmin 跑步 FIT 动态与周计划卡片回写 | `docs/21-garmin-runs.md` |
| Bash wrapper / AI 解析器 | `docs/12-ai-parser-and-shell-wrapper.md` |
| 技术雷达抓取/周报/过程文档 | `docs/13-tech-radar.md` |
| 技术雷达周报 v2（文件输入/进展/分节/反馈） | `docs/16-report-generation-v2.md` |
| 长期产品范围/验收 | `docs/01-requirements.md` |
| 长期架构/技术选型/决策 | `docs/02-architecture.md` |
| v0.2+ 清单字段/参数/环境变量 | `docs/03-task-definition.md` |
| v0.2+ cron/interval/condition 语义 | `docs/04-scheduling-and-triggers.md` |
| 长期执行/日志/重试/汇总 | `docs/05-execution-and-observability.md` |
| 长期表结构/状态/索引 | `docs/06-data-model.md` |
| 长期配置/CLI/API/错误码 | `docs/07-interfaces.md` |
| 环境/测试/提交/发布 | `docs/08-development.md` |
| 版本节奏/范围/风险 | `docs/09-roadmap.md` |

如果本文件与专题文档不一致，以专题文档为准，并在同一次变更中修正本文件。

## 13. 文档、自开发归档与敏感信息规范

> 本节优先级高于历史示例和旧归档习惯；违反本节的内容必须在提交前移除。

### 13.1 文档提交边界

- `docs/` 只提交设计文档、ADR、用户文档、决策记录和人工整理后的总结。
- **禁止提交原始运行产物**：对话/session、trace、完整工具输出、环境变量 dump、执行日志、stdout/stderr 全量文本、数据库、备份和缓存。
- `docs/selfdev/` **只允许**保留人工整理、已脱敏的每日汇总 `YYYY-MM-DD.md`。
- 禁止提交 `docs/selfdev/` 下的子目录及任何原始任务归档文件，包括但不限于：
  - `session.json`
  - `trace.jsonl`
  - `task.yaml`
  - `result.json`
  - 其他 `*.json` / `*.jsonl` / `*.yaml` / `*.yml` / `*.log` 运行文件
- 原始运行记录（LikeWater session/trace/task/result、夜间计划、fixture）只保存在本地忽略目录（如 `var/selfdev-archive/`）、`/tmp/opencode/` 或仓库外私有归档，不进入 Git。

### 13.2 禁止提交真实凭据

严禁提交或粘贴到文档/提交信息/截图中的内容：

- API key、GitHub PAT、Bearer token、登录密码、CSRF/session token、cookie、私钥、证书、SSH 密钥
- `.env` 或任何本地 secret 配置文件内容
- 带凭据的 URL、`Authorization` 请求头、带 token 的 curl 命令或日志
- Garmin token、健康/运动个人数据、数据库、备份文件
- 真实账号、邮箱、服务器登录信息

示例与 fixture 必须使用明显的占位符或合成假值，例如 `sk-example-...`、`<your-token>`、`Bearer <token>`、`<user>@<server>`。

如果发现真实凭据已经泄露（工作区、日志、提交、issue/聊天或 CI 产物），按 [docs/security/incident-response.md](docs/security/incident-response.md) 处理：**先止血、先轮换**（provider 吊销/重建 key、`self-loop token revoke <id>`、`self-loop user set-password` 失效 session），再清理工作区与 Git 历史；只删除文件或改 commit 不算解决，已推送过的 secret 按已泄露处理。

### 13.3 禁止提交个人/内部敏感信息

- 真实服务器 IP、SSH 用户名/目标、内网地址、生产 URL
- 个人绝对路径（例如 `/home/<user>/...`）；统一使用 `~/...` 或相对路径
- 个人文件名、健康数据、行程、家庭住址、私人账号等
- 文档示例统一使用占位符：`<server>`、`<user>`、`~/code/<repo>`、`example.com`
- 截图、图片、PDF 等附件提交前确认不含个人信息、token、内部页面或 EXIF 定位信息

### 13.4 自开发/夜间任务归档规范

夜间任务和 LikeWater 任务在仓库内只允许沉淀以下信息：

- issue 编号、标题和范围摘要
- commit hash 与变更摘要
- 独立验收结论、测试数量、验证命令/结果摘要
- 花费、耗时、返工次数、遗留缺口
- 必要的脱敏后结论说明

禁止把完整 `session.json`、`trace.jsonl`、`task.yaml`、`result.json`、工具调用原始输出或环境变量输出复制进 `docs/selfdev/` 或任何 Git 跟踪文件。

### 13.5 提交前检查

新克隆先安装本地门禁（见 `docs/security/secret-scan.md`）：`gitleaks` 在 PATH 中，然后 `git config core.hooksPath .githooks`。之后每次 `git commit` 会自动运行 `.githooks/pre-commit`：拒绝 staged 的 `docs/selfdev/` 原始产物并用 `.gitleaks.toml` 扫描 staged diff（`git add -f` 也绕不过）。**CI 的 secret-scan 在 push/pull_request 之后才跑，不能把它当第一道防线。**

提交前必须自查：

1. `git status --ignored`：确认没有将 `docs/selfdev/*/`、`var/`、`.env`、token、日志、缓存加入索引。
2. `git diff --cached`：逐项检查文档与提交内容是否含密钥、个人路径、服务器 IP、内部地址或原始日志。
3. 手动运行本地扫描（与 hook 相同，失败信息只显示规则/文件/行/指纹，不回显完整密钥）：
   - staged：`python3 scripts/security/precommit_scan.py --staged`
   - 当前树：`python3 scripts/security/precommit_scan.py --tree`
   - 完整历史：`python3 scripts/security/precommit_scan.py --history`
   - 或原生 `gitleaks git --staged --config .gitleaks.toml --redact --no-banner .` / `gitleaks dir --config .gitleaks.toml --redact --no-banner .` / `gitleaks git --config .gitleaks.toml --redact --no-banner .`。
4. **加白流程（只在确认是合成 fixture 后）**：不要放行整目录或整文件；按精度优先使用行内 `# gitleaks:allow: <原因>`、`.gitleaks.toml` 的 `[[allowlists]]`（`condition = "AND"` + 精确 `paths` + `regexTarget = "line"` 精确字面量）或审核后的 `.gitleaksignore` 完整指纹；禁止重新加入 `tests/.*` / `examples/.*` / `samples/.*` 或整文件 `scripts/tech_radar/yiche.py` 例外。真实凭据命中按 `docs/security/incident-response.md` 先轮换，不加白。
5. 失败后处理：真实命中先移除并重新暂存（已泄露则按 runbook 轮换/清理）；`docs/selfdev/` 产物用 `git restore --staged <path>` 并移到仓库外/`var/`；`gitleaks` 缺失先安装；不要用 `git commit --no-verify` 绕过。
6. `git ls-files docs/selfdev` 应只列出 `YYYY-MM-DD.md`。
7. 确认没有把测试日志、备份、数据库、`.pytest_cache`、`.venv` 等带入提交。

### 13.6 完成定义新增项

- [ ] `docs/selfdev/` 仅含脱敏后的 `YYYY-MM-DD.md` 汇总，无原始运行产物。
- [ ] 无真实密钥、token、个人敏感信息、真实服务器 IP 或本机绝对路径进入提交。
- [ ] 已安装本地 pre-commit 门禁（`git config core.hooksPath .githooks`），staged 扫描通过；当前树与完整历史扫描通过，必要的合成 fixture 白名单已按精确原因维护。
