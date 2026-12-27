# GitHub 数据源插件与账号基本信息（issue #36）

本文档定义账号级「基本信息」（GitHub 用户名 / Git 提交邮箱）、`plugins/github/` 数据源插件与周期复盘材料中的 GitHub 提交 / issue / PR 归属和卡片 `#编号` 自动关联。状态：✅ 已实现。

## 1. 范围

- 只支持配置 **GitHub 仓库**（`owner/repo`）；不支持 GitHub Projects 看板。
- 身份字段：**GitHub 用户名** + **Git 提交邮箱**（可多个），按账号 / owner 保存，多用户空间各自生效。
- 数据源支持 **commits / issues / PRs** 三类，只保留周期时间范围内发生的相关动作。
- 插件默认禁用（清单 `enabled = false`），由管理员显式启用；禁用/卸载后 material source `github` 自动注销。
- token 只从环境变量读取，不保存、不显示 token 明文；缺失 token / 身份 / 仓库配置 / API 失败都降级为材料来源 notes（覆盖缺口），不生成用户提问型 gap。

## 2. 账号基本信息（schema v16）

`users` 表新增账号/owner 级字段：

| 字段 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `github_username` | `VARCHAR(64)` | `''` | GitHub 用户名（1-39 位字母/数字/连字符；不能以连字符开头/结尾，不能连续连字符）；允许输入前导 `@` 并规范化去掉 |
| `git_emails` | `JSON` | `[]` | Git 提交邮箱列表；表单支持换行/逗号/分号/空白分隔，小写去重，最多 20 个 |

- schema v16 为增量迁移：旧库打开时自动 `ALTER TABLE users ADD COLUMN ...`，已有用户和数据保留，旧用户两个字段默认为空。`SCHEMA_VERSION = "16"`。
- 设置页 `/settings/accounts` 新增「基本信息」区域：每个账号显示只读的账号 name（显示名称沿用账号 name，不在此处改名），可编辑 `github_username` / `git_emails`；表单 `POST /settings/accounts/{user_id}/profile` 仅 admin 可访问，要求全局 CSRF 校验，与账号管理的权限/隔离一致（非 admin 403，未登录跳转登录，未知账号 404）。每个账号独立保存，互不影响。
- 服务层：`services.auth.validate_github_username` / `parse_git_emails` 做校验；`get_user_profile(db, user_id)` / `update_user_profile(db, user_id, ...)` 读取/保存；`user_dict` 返回这两个字段。

## 3. 插件配置 `plugins/github/`

默认禁用清单 `plugins/github/plugin.toml`：

- `id = "github"`，`provides = ["material_source:github", "ai_tool:github_activity", "ai_tool:github_get_item"]`，`contributions.material_sources = ["github"]`、`contributions.ai_tools = ["github_activity", "github_get_item"]`，`capabilities.ai = true`。
- 配置 schema：
  - `projects`（`text`，默认空）：关注的仓库列表，每行一个 `owner/repo`，可选别名映射 `别名 = owner/repo`（例如 `LikeWater = liuliqiu/LikeWater`）；忽略空行与 `#` 注释；无别名时默认使用仓库短名。非法行作为覆盖缺口 note 跳过，不阻塞其他仓库。
  - `token_env`（`string`，默认 `TASK_CENTER_GITHUB_TOKEN`）：保存 GitHub token 的环境变量名；只读取环境变量，不落盘、不渲染明文、不写入错误/材料详情。
- 插件通过 `ctx.register_material_source(GitHubMaterialProvider(...))` 注册材料源（同时 `ctx.register_migration("0.1.0", ...)` 登记版本），并注册两个只读 AI 助手工具 `github_activity` / `github_get_item`（issue #40，见 §7）；禁用/卸载由插件运行时自动撤销贡献点（含 `ToolRegistry` 工具与助手只读白名单）。

## 4. 材料数据源 `github`

- `MaterialSpec(id="github", title="GitHub 开发动态", tags=("dev", "github"), stage=self_output, order=75)`。
- 通过可选 `collect_with_notes` 钩子返回 `(items, notes)`；`material_sources.collect_material_sources` 把 notes 合并到材料结果 `notes`（现有 `collect` 返回列表的数据源不受影响）。复盘材料页与 AI prompt 把 notes 标为「数据源覆盖说明」，不进入草稿用户提问 gap。
- 时间窗口：按 `Config.timezone` 将周期 `start_date..end_date` 的本地自然日边界换算成 UTC `[begin, finish)`；HTTP 查询带 `since/until`，本地再按动作时间过滤一次。
- HTTP：标准库 `urllib` + `asyncio.to_thread`（不阻塞事件循环、不新增运行时依赖）；超时默认 10 秒；`Link: <...>; rel="next"` 分页（最多 10 页）；错误按仓库隔离并转成 note（401/403/404 等信息明确，且不泄漏 token）。
- 归属规则：
  - **commits**：周期内提交作者邮箱（小写）匹配 `git_emails`，或 API 返回的 `author.login` 匹配 `github_username`（不区分大小写）。
  - **issues**（排除 issue 列表中的 PR 行）：我创建（周期内 `created_at` + author 是我）、分配给我（`assignees` 含我且周期内更新；或 issue events 中周期内 assigned 给我）、由我关闭（`closed_by.login` 是我且 `closed_at` 在周期内；缺失时读 `/issues/{n}/events` 的 closed 事件 actor 是我且在周期内）。
  - **PRs**：我创建（周期内 `created_at` + author 是我）、分配给我（`assignees` 含我且周期内更新）、我 review（周期内 PR 有我的非 PENDING review，`submitted_at` 在周期内）、我合并（`merged_by.login` 是我且 `merged_at` 在周期内）。
  - 只保留周期内有相关动作的记录。
- 每条材料：`source="GitHub"`、`tags=("dev","github")`、阶段 `self_output`（我创建/提交/关闭/合并）或 `collab_output`（仅指派我 / 我 review / 指派给我的 issue），metadata 含 `repo`、`number`、`status`、`url`/`html_url`、`time`、`kind`、`matched_by`、`actions` 等；issue/PR 的真实状态写入 `status` 与 `status_label`（如 `closed` / `open` / `merged`），并出现在标题/摘要/详情中。
- 每个仓库额外输出一条 `kind="summary"` 概览材料，`metadata.structured` 为结构化汇总：
  ```json
  {
    "project": "liuliqiu/SelfLoop",
    "alias": "SelfLoop",
    "commits": 12,
    "issues": {
      "closed_by_me": ["#18", "#19", "#20"],
      "opened_by_me": 3,
      "assigned_open": ["#17"]
    },
    "prs": {"authored": 2, "merged": 2, "assigned": 1, "reviewed": 1}
  }
  ```
- 降级 notes：token 未配置（提示环境变量名）、身份未配置（提示到设置→账号→基本信息填写）、`projects` 为空/非法行、部分身份缺失（只配邮箱时仅 commits；只配用户名时 commits 按 login 归属）、仓库 API 失败均写入 notes；仓库之间互不影响。

## 5. 卡片 `#编号` / 仓库别名自动关联

- GitHub issue/PR 材料 metadata 带 `references` 显式引用标记：`#17`、`别名#17`、`别名 #17`、`仓库短名#17`、`owner/repo#17` 等（不区分大小写）。当同一编号在多个配置仓库中同时存在时，省略歧义的裸 `#17`，只保留别名/仓库限定形式以保持可信。
- `review_materials._link_materials` 新增通用显式引用匹配 `_reference_matches`（边界感知，`#17` 不匹配 `#170` 或 `LikeWater#17`，支持 `#18/#19/#20` 多编号），匹配到的材料 `linked_by="reference"`，`metadata.reference_matched` 记录命中的引用；可关联到多张提及同一编号的卡片。手动 override 与 `metadata.card_id` 显式关联优先级仍更高；之后才回退关键词自动关联。
- 卡片详情/材料列表展示关联材料的标题、摘要（含真实状态）与 GitHub 链接；结构化 summary 保留在材料 `metadata.structured` 与详情 JSON 中。

## 6. 测试

- `tests/unit/test_github_plugin.py`：项目/别名解析、token/身份/仓库配置/API 错误降级 notes、commit 邮箱/登录匹配与周期过滤、issue 创建/指派/关闭（含 events）、PR 创建/指派/review/合并、卡片 `#编号`/别名引用关联与真实状态、歧义编号引用、插件 manifest 默认禁用与注册/禁用注销。
- `tests/unit/test_github_assistant_tools.py`（issue #40）：GitHub 只读助手工具（mock transport，见 §7）与助手工具循环。
- `tests/api/test_settings_profile.py`：基本信息渲染/保存/校验/多用户隔离/CSRF/admin 权限/未知账号 404。
- `tests/unit/test_db.py`：schema v15 → v16 迁移新增 profile 列且保留旧用户。
- 所有 GitHub HTTP 测试均使用 fake transport/mock 响应，不访问真实网络。

## 7. 只读 AI 助手工具（issue #40）

启用 `github` 插件后，插件通过 `ctx.register_ai_tool` 注册两个 `permission=read` 工具（不注册写工具；`source=plugin:github`，进入 `/assistant` 只读白名单；禁用/卸载自动撤销）：

- **`github_activity`**：参数 `start_date?` / `end_date?`（闭区间本地自然日 `YYYY-MM-DD`）、`repo?`（配置的 `owner/repo` 或别名）、`kinds?`（`commit|issue|pr` 子集，默认全部）、`limit?`（默认 20，最大 50）、`offset?`。未给日期时使用工具 context 的 `date_context.recent7_start/recent7_end`（助手回合固定日期上下文）；无 `date_context` 时按 `config.timezone` 取本地今天往前 7 天。按 `owner_id`（仅来自工具 context）读取账号 GitHub 用户名 / Git 提交邮箱归属；复用材料源相同的 `GitHubClient`、`parse_projects_config`、issue/PR 匹配与 commits 归属逻辑（`_collect_project` 共享，`kinds` 可选）。
  - 返回：`available`、`range`、`timezone`、`repos`（命中仓库与别名）、`summary`（按仓库 counts）、`items`（最多 `limit`；字段 `kind`、`repo`、`alias`、`number`/`sha`、`title`、`status`、`action`/`matched_by`、`time`、`url`；不返回完整正文）、`total`、`returned`、`has_more`、`next_offset`、`notes`。
  - 降级：未配置 `projects` / 缺 token 环境变量 / 未填 GitHub 身份返回结构化 `available=false` 与明确原因 `notes`（不抛异常、不泄露 token）；单个仓库 API 错误只进 `notes` 并继续其他仓库；网络调用经 `asyncio.to_thread`，沿用现有超时与分页上限。
- **`github_get_item`**：参数 `repo`（`owner/repo` 或别名）、`number`（正整数）；返回单个 issue/PR 的 `kind`、`status`/`state`、标题、作者、指派、创建/更新/关闭/合并时间、`body_excerpt`（≤1000 字符，清理空白）、标签、URL；不存在/无权限返回可理解 `error`；不返回 token 或请求头。
- 助手提示词 `assistant.chat@v3`（默认）引导涉及 GitHub commits/issues/PRs 时调用这两个工具并与 `get_activity_overview` 组合回答，工具不可用/未配置时如实说明缺口不编造；详见 [assistant.md](assistant.md)。
