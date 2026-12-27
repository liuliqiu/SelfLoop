# 09 路线图

> **v0.1.0 的详细设计见 [10-v0.1.0-design.md](10-v0.1.0-design.md)，v0.2.0 定时见 [14-v0.2.0-scheduling.md](14-v0.2.0-scheduling.md)，v0.2.1 链接代理/结果文件见 [15-v0.2.1-link-proxy-and-artifacts.md](15-v0.2.1-link-proxy-and-artifacts.md)，v0.2.2 安全阅读模式见 [17-v0.2.2-reader-mode.md](17-v0.2.2-reader-mode.md)。** 本文档只维护版本节奏和跨版本范围，避免重复细节。

## 1. 版本节奏

| 版本 | 主题 | 状态 |
| --- | --- | --- |
| M0 | 仓库、uv、设计文档、AGENTS.md | ✅ 完成 |
| **v0.1.0** | 脚本导入、参数化执行、任务管理、Web UI、运行摘要 | ✅ 已实现 |
| v0.1.1 | 命令导入增强：cd、解释器脚本、uv run、--help 参数命名（已实现）；Bash wrapper（规划） | 🚧 核心已实现 |
| v0.1.2 | AI 解析器插件（生成代码需审查/启用） | 📝 设计完成 |
| v0.2.0 | 任务级 cron 定时（最小范围） | ✅ 已实现 |
| v0.2.1 | 报告链接代理、点击统计、结果文件查看 | ✅ 已实现 |
| v0.2.2 | 安全阅读模式、最新结果页、Markdown 上传 | ✅ 已实现 |
| v0.3.0 | 定时成功策略、备份/恢复与每日定时备份（已实现，[23](23-backup-and-restore.md)）；CLI/API 自动化、通知、保留清理（gc）、指标（构想） | 🚧 部分实现 |
| v0.4.0 | 周计划、周总结、父总结、追加、可选 AI 汇总 | ✅ 已实现 |
| v0.4.1 | 最近周数据可视化独立页面（imagekit 出图，不接入周总结） | ✅ 已实现（独立分支） |
| 附加 | Garmin 跑步 FIT 动态与周计划卡片回写（独立 CLI，不新增 schema） | ✅ 已实现 |
| v1.0 | 稳定性、迁移、发布与安全加固 | 💡 构想 |

> 注：包版本号为 0.5.0；定时成功策略（schema v4）、周计划/周总结（schema v5）与备份/恢复（issue #41，不新增 schema，见 [23](23-backup-and-restore.md)）已实现；其余运维与集成功能仍处于构想阶段。

版本号遵循 SemVer。v1.0 前允许破坏性变更，但必须提供数据库迁移或重置说明。

## 2. v0.1.0（基础版本）

### 2.1 目标

把「一条已经跑通的 shell 命令」变成可复用脚本，在本地 Web 界面中选择参数/文件并主动执行，然后查看输入、输出、错误和简洁摘要。

核心闭环：

```text
粘贴命令 → 解析参数 → 保存脚本 → 选择参数/文件 → 运行 → 查看摘要与日志 → 保存任务/重跑
```

### 2.2 范围

**做**：

- 本地 Web UI（FastAPI + Jinja2 + 原生 JS，无 Node 构建）。
- 命令导入向导：rsync 专用解析 + 通用降级。
- 脚本/参数管理；文件/目录服务端选择器。
- 脚本 + 保存参数 = 任务；任务 CRUD、运行、复制、归档。
- 手动运行、取消、超时、实时日志轮询。
- stdout/stderr、退出码、耗时、输入快照。
- 通用摘要 + rsync `--stats` 结构化摘要。
- SQLite 持久化、重启恢复、Origin/Host 安全基线。

**不做**：

- cron/interval/condition 触发、后台调度器。
- YAML 清单、自动重试、通知、DAG、多用户、远程执行、shell 管道。

完整范围见文档 10 §2。

### 2.3 工作阶段（已实现）

| 阶段 | 内容 | 状态 |
| --- | --- | --- |
| P0 基础骨架 | 配置、SQLite schema、FastAPI/UI 骨架、`serve`/`init`/`doctor`、锁、Origin/Host 校验 | ✅ |
| P1 脚本导入 | shlex 解析、rsync 规则、通用降级、导入向导、脚本保存/列表/详情 | ✅ |
| P2 参数与文件 | 参数 schema/校验、动态表单、历史参数、fs API、文件选择器 | ✅ |
| P3 执行与日志 | 运行队列、子进程、超时/取消、日志、轮询、恢复 | ✅ |
| P4 任务与历史 | 任务 CRUD、保存为任务、运行列表、再次运行/删除 | ✅ |
| P5 摘要与体验 | 通用/rsync 摘要、危险命令提示、空状态 | ✅ |
| P6 测试与发布 | 单元/API 测试、手工验收、文档、打包 | ✅ 40 tests |

设计与实现的已知差异见 [10-v0.1.0-design.md](10-v0.1.0-design.md) §17.2。

### 2.4 验收门槛

以文档 10 §15.2 的清单为准，重点：

- 用户 rsync 示例能被正确解析并执行；含空格/中文路径不拆错；末尾 `/` 保留。
- 文件选择器可访问 `~` 与 `/Volumes`，根外路径被拒绝。
- 运行详情能看到参数、实际命令、stdout/stderr、退出码、耗时、摘要。
- 任务可保存、编辑、重跑；历史参数可一键填充。
- 服务重启后历史完整，未完成运行标记中断。
- 无 shell 执行；CSRF/path traversal 防护有效。
- `ruff`、`mypy`、`pytest` 全绿。

### 2.5 辅助工具（非版本范围）

`scripts/` 下新增独立的技术雷达工具：抓取 GitHub Trending、AI Index、稀土掘金、Hacker News、Product Hunt、知乎热榜、华尔街见闻最多阅读榜、财联社、凤凰网，以及中指云百城新建/二手住宅价格指数（月度），保存 raw/markdown/output 文件，生成五分类周报与过程文档。它不进入 Task Center 服务进程，不修改 API/数据库/UI，也不把调度器引入 v0.1.0；日常抓取用 cron/launchd。设计与验收见 [13-tech-radar.md](13-tech-radar.md)。

## 3. v0.2.0：最小定时（cron）

目标：给已有任务增加一个 cron 定时，由 `task-center serve` 的进程内调度器按时创建运行。v0.2.0 不追求完整调度器。

### 3.1 范围

- **任务级 cron**：每个任务最多一个 5 段表达式；启用/停用。
- **进程内调度器**：`serve` 启动；默认 5 秒 tick；重启恢复。
- **调度状态**：`next_run_at`、`last_fire_at`、`last_error`；用条件更新领取。
- **错过与并发**：超过 60 秒不补跑；同任务运行中跳过。
- **危险命令**：定时保存时显式确认。
- **数据迁移**：新增 `task_schedules`；v1 → v2 自动迁移。
- **UI/API**：任务详情配置；任务列表/运行记录显示。
- **明确不做**：interval/condition、YAML、自动重试、通知、多触发器、每任务时区、系统级常驻服务、独立 worker。

### 3.2 验收

- 任务可设置 `0 7 * * *`；重启后设置保留。
- 同一到期时刻只创建一个运行；重复 tick 不重复。
- 停机期间错过的触发不补跑，下一次在未来。
- 同任务运行中跳过；禁用/归档不触发。
- v1 数据库自动迁移，任务/运行历史不丢。
- 端到端测试覆盖「保存 → 到期 → 创建运行 → 执行 → 查询」。

### 3.3 设计来源

- [14-v0.2.0-scheduling.md](14-v0.2.0-scheduling.md)（**v0.2.0 唯一设计依据**）
- [04-scheduling-and-triggers.md](04-scheduling-and-triggers.md)（长期设计；v0.2.0 只取 cron 子集）
- [05-execution-and-observability.md](05-execution-and-observability.md)（执行器复用）
- [07-interfaces.md](07-interfaces.md)（API 长期方向）

## 4. v0.2.1：链接代理与结果文件

目标：让技术雷达周报中的外链经过 Task Center，记录点击，并能在本地查看结果文件。

### 4.1 范围

- `POST /api/v1/links` 登记链接并返回 `/l/{id}` 代理链接。
- `GET /l/{id}` 记录点击后 302 到原 URL；不需要鉴权，id 不可猜。
- `links` 表（schema v3）：URL、标题、来源、点击次数、首次/最近点击。
- 报告生成时调用 API，摘要 Markdown/JSON 写入代理 URL；过程文档保留原始 URL。
- 链接 API 不要求 token；写请求依赖 Host/Origin 校验，默认只监听回环地址。
- `/links` 点击页；`/artifacts` 只读结果文件页。
- 结果文件 Markdown 渲染、JSON/文本预览、路径/符号链接/扩展名/大小限制。

### 4.2 验收

- 任务/运行/定时数据在 v1/v2 → v3 迁移后保留。
- 同一 `(url, source)` 重复登记返回同一代理 ID。
- 点击 `/l/{id}` 跳转原 URL，`/links` 计数增加。
- 报告摘要链接为代理 URL；过程文档保留原链接。
- `/artifacts` 可查看 output 文件；根外路径/符号链接/二进制被拒绝。
- 链接 API 不要求鉴权；代理跳转仍可用于报告阅读。
- `ruff`、`mypy src scripts`、`pytest` 全绿。

### 4.3 设计来源

- [15-v0.2.1-link-proxy-and-artifacts.md](15-v0.2.1-link-proxy-and-artifacts.md)（**v0.2.1 唯一设计依据**）
- [13-tech-radar.md](13-tech-radar.md)（技术雷达与报告链接代理）

## 5. v0.2.2 安全阅读模式 / v0.4.0 周计划与周总结

目标：默认只开放阅读/上传入口，隐藏管理页面，同时保持定时调度运行。

### 5.1 范围

- 默认安全模式：只开放 `/results`、`/uploads`、`/artifacts`、`/api/v1/links`、`/l/{id}`、`/health`、`/static`。
- `/` 在安全模式跳转 `/results`；其他页面/API 返回 404。
- `serve --full` 显示原有概览/脚本/任务/运行/链接页。
- 新增 `/results`：从当前 ISO 周向前找 `output/<week>/radar-<week>/` 的 Markdown；没有则回退总览/旧周。
- 文件卡片显示标题、内容链接、文件名/大小/时间、头部元信息。
- 新增 `/uploads`：只接受 Markdown，保存到独立 `artifacts.upload_dir`，并加入 `/artifacts` 根列表。
- 调度器不因安全模式改变，定时任务继续运行。

### 5.2 验收

- 安全模式不显示任务/脚本/运行/调度页面；直接访问返回 404。
- `/results` 正确选择当前周或回退最近可用周。
- `/uploads` 只接受 `.md`/`.markdown`，拒绝非 UTF-8/超大/路径穿越。
- 上传目录出现在 `/artifacts`；上传文件可渲染。
- `--full` 恢复全部管理页面。
- 定时调度器仍启动并运行。
- `ruff`、`mypy src scripts`、`pytest` 全绿。

### 5.3 设计来源

- [17-v0.2.2-reader-mode.md](17-v0.2.2-reader-mode.md)（**v0.2.2 唯一设计依据**）

### 5.4 v0.4.0：周计划与周总结

范围：

- `/planner` 七列周看板；卡片 Markdown、层级 tag、可选时间段；标签 chip 筛选、前后周、选择周、双击就地编辑、同周跨天拖动；周/标签切换通过 hash + 前端加载，不整页刷新。
- `/summaries` 只展示根总结；自动/手动周总结；按 tag 生成 Markdown。
- 父总结：同级、无父、已结束总结的连续区间；不提供逐项勾选；无缺口校验。
- 追加：根总结追加到相邻、更粗粒度的父总结；必须使用 AI 合并，失败不改数据。
- AI 可选配置 `[ai]`，默认关闭；父总结创建失败回退规则汇总。
- schema v5；安全模式开放 `/planner`、`/summaries`。

验收：

- 七列看板与 tag 过滤；周总结自动/手动/编辑/重新生成。
- 创建父总结只允许连续区间，跨过已有父总结或未结束总结被拒绝。
- 追加成功后父周期扩展、类型不变、子总结隐藏；AI 失败无变更。
- v4 → v5 迁移无损；安全模式可访问；Origin/Host 防护有效。
- `ruff`、`format`、`mypy src scripts`、`pytest` 全绿。

设计来源：[18-v0.4.0-weekly-planner.md](18-v0.4.0-weekly-planner.md)。

### 5.5 v0.4.1：最近周数据可视化

范围：

- `/visuals` 独立页面：默认最近 5 个完整周，`weeks=3–12`，`end=YYYY-Www` 可选。
- 复用 `planner_metrics`；不在周总结正文插图片，不新增定时任务。
- 转换器把每周指标映射为 imagekit `combo` 和按周分组的 `counts.group` 两张图；每周块只保留技术数字，不再出单图。
- 子进程调用 imagekit，PNG 按周写入 `output/visuals/<YYYY-Www>/`；按指标哈希缓存，`重新生成` 强制刷新两张图。
- imagekit/node 缺失或渲染失败时页面仍显示数据表和错误提示。

验收：

- 页面显示周标签、日期范围、关键数字、窗口图与周图。
- 缺失数据以 `null` / `未记录` 呈现，不插值。
- 数据不变不重复渲染；强制刷新生效。
- 图片路由拒绝根外路径和非 PNG。
- `ruff`、`format`、`mypy src scripts`、`pytest` 全绿。

设计来源：[19-weekly-visuals.md](19-weekly-visuals.md)。

## 6. v0.3.0：运维与集成

候选范围（按价值排序）：

- 保留策略与 `gc`：运行、日志、事件按天清理。
- 备份/恢复：✅ 已实现内核 CLI（`self-loop backup create/list/verify/restore/register-schedule`，SQLite Online Backup、保留与并发锁、`pre-restore` 快照、每日定时备份）；见 [23-backup-and-restore.md](23-backup-and-restore.md)。Web 恢复向导仍未实现。
- 通知：webhook/邮件/IM，订阅失败/超时/成功事件。
- 指标：运行计数、耗时、队列深度；Prometheus 可选。
- CLI/API 自动化：`run`、`runs list/show/logs`、`status`、`task` 子命令。
- 鉴权：用户体系或反向代理集成（若监听非回环）。
- 参数预设/命名模板、脚本模板/继承。
- 产物（artifact）登记与下载。
- 幂等键，外部重复触发去重。

## 7. v1.0：稳定与发布

- 数据库迁移工具（Alembic）与升级路径。
- 备份/恢复演练；崩溃/断电恢复测试。
- 性能基准：500 脚本、5 万运行、日志占用。
- 打包、安装文档、systemd/launchd 示例。
- 许可证与版本策略。
- 安全审计：路径、CSRF、命令注入、权限。

## 8. 更远的方向（构想）

| 方向 | 价值 | 备注 |
| --- | --- | --- |
| DAG 依赖 | 高 | 与 condition 并存，定义失败传播 |
| 容器/远程执行 | 中 | 隔离与多机，复杂度高 |
| 多用户/RBAC | 中 | 共享主机场景 |
| Web UI 增强（批量操作、图表） | 中 | 不引入第二套业务逻辑 |
| 移动端 | 低 | 桌面优先 |
| LLM 执行摘要 | 低 | 摘要必须可离线回退；v0.1.0 不做 |
| 秒级调度 | 低 | interval 可覆盖 |

## 9. 风险与缓解

| 风险 | 影响 | 缓解 |
| --- | --- | --- |
| 命令解析误判参数 | 脚本行为错误 | rsync 专用规则、槽位确认、通用模式提示、解析测试 |
| 浏览器路径限制 | 无法选绝对路径 | 服务端 fs API + 允许根目录 |
| 路径逃逸 | 读取根外文件 | 参数选择器只通过 fs API 且不读内容；结果文件只读、显式 roots、realpath/扩展名/大小限制 |
| CSRF/DNS rebinding | 本地命令被跨站触发 | 回环绑定、Origin/Host 校验、拒绝 `Origin: null` 写请求 |
| shell 注入 | 任意命令执行 | argv 执行、元字符拒绝、后端模板渲染 |
| 日志/磁盘增长 | 占满磁盘 | 单流上限、tail、删除运行、v0.3 gc |
| 长任务无输出 | 误判卡死 | 状态轮询、耗时、取消 |
| 范围蔓延 | v0.1.0 延期 | 明确非目标；调度/DAG/通知推迟 |
| 文档漂移 | 维护成本 | 版本文档优先、DoD、变更矩阵 |

## 10. 当前下一步

1. v0.1.0/v0.1.1 已完成并验证：`serve` 可启动、rsync 示例、`cd`/解释器/`uv run`/`--help` 参数命名。
2. v0.2.0 已完成最小定时（[14-v0.2.0-scheduling.md](14-v0.2.0-scheduling.md)）：任务级 cron、进程内调度器、schema v2、任务详情/列表/运行记录。
3. v0.2.1 已完成链接代理与结果文件查看（[15-v0.2.1-link-proxy-and-artifacts.md](15-v0.2.1-link-proxy-and-artifacts.md)）：schema v3、`/l/{id}`、`/links`、`/artifacts`、报告生成时写入代理链接。
4. v0.2.2 已完成安全阅读模式（[17-v0.2.2-reader-mode.md](17-v0.2.2-reader-mode.md)）：默认只开放最新结果/上传/结果文件/代理，`--full` 显示管理页；v0.3.0 已实现定时成功策略（schema v4，成功后暂停到次月第一次触发）。
5. v0.4.0 已完成周计划与周总结（[18-v0.4.0-weekly-planner.md](18-v0.4.0-weekly-planner.md)）：七列看板、周总结、父总结连续区间、追加、可选 AI 汇总、schema v5；当前全量 **613 tests**（含 v0.4.1 可视化与 Garmin 跑步）。
6. 后续再做 v0.1.2 AI 解析器插件（provider、代码审查、子进程试运行；默认关闭）与 Bash wrapper（[12](12-ai-parser-and-shell-wrapper.md)）。
7. 补 v0.2.x：interval/condition、YAML 清单、自动重试、导入槽位角色切换、批量路径选择、运行记录保留/清理、浏览器端交互测试。
8. v0.3.0 进入运维：gc、备份、通知、指标、CLI/API 自动化；v1.0 做迁移/发布/安全加固。
9. 技术雷达周报 v2 已实现（[16](16-report-generation-v2.md)）：`inputs/` 文件输入、`--input-dir`、历史重复抑制、周期标注、分节、点击反馈、`export_inputs.py` 回填；已区分 `list`/`content` 来源，内容型来源支持可选 AI 摘要并链接到抓取 Markdown；月度源增加易车新能源零售品牌/车企榜；不改变 Task Center 版本与 SQLite schema。
10. Garmin 跑步 FIT 动态已实现（[21](21-garmin-runs.md)）：活动列表、FIT 下载解析、跑步动态/按公里分段、weekly `runs`（距离加权）与 `life/运动` 卡片机器块回写；周总结「本周数据」增加跑步动态两行，父总结剥离、核验不误报；复用 health token，不新增 schema。
11. 每个版本结束时更新本文件的「状态」列与对应版本文档的验收清单。

## 11. 与旧里程碑的对应

| 旧里程碑 | 新归属 |
| --- | --- |
| M0 初始化与设计 | ✅ 已完成 |
| M1 离线核心 | 被 v0.1.0 取代（更聚焦脚本导入 + Web UI） |
| M2 调度守护进程 | v0.2.0（进程内 cron） |
| M3 条件触发与 API | v0.2.x / v0.3（未实现） |
| M4 加固与发布 | v0.3.0 / v1.0 |

旧文档中的 M1–M4 细节保留作技术参考，不再作为当前执行计划。
