# ADR-004：空间、归属与隔离（简化版 v2 + 可见性修订）

- 状态：已接受（P0）
- 日期：2026-12-21（含 2026-12-21 可见性修订）
- 相关：[ADR-005](ADR-005-identity-auth-and-agent-spaces.md)、[ADR-006](ADR-006-delivery-copy-and-requests.md)、[docs/planning/SelfLoop多用户与AI协作架构建议-简化版.md](../planning/SelfLoop多用户与AI协作架构建议-简化版.md)

## 1. 背景

旧 Task Center 是单用户本机工具：无用户、无归属、无隔离，默认只监听回环地址。SelfLoop 需要支持多人协作以及 AI 账号参与，但不想引入企业级权限体系。简化版 v2 给出方向：**每个账号有自己的空间，每份数据有唯一主人；共享 = 投递一份副本；AI 也有自己的空间和每周记录。**

## 2. 决策

### 2.1 1 账号 = 1 空间

- `User`（账号）`type` = `human` | `agent`；每个账号对应**一个**个人空间（`Space`）。
- 不做一人多空间；将来需要再扩展。空间由账号代表（可选 `spaces` 表以 `owner_id` 唯一，或直接用账号代表空间，P2 定稿）。
- 人和 AI 都是 `User`，只是 `type` 不同；AI 账号由创建它的人类账号创建，`users.created_by` 记录 AI 的创建者/负责人（人类账号的 `created_by` 为空或系统值）。

### 2.2 归属字段：`owner_id` + `actor_id`

- **所有数据表带 `owner_id`（唯一主人）** 与 `actor_id`（谁做的这次操作）。
  - `owner_id`：数据属于哪个账号的空间（读取/写入/查询一律按它过滤）；
  - `actor_id`：本次创建/修改者（AI 代表人类执行时为触发者或 AI 账号，按场景记录，见下）。
- 旧表（`scripts`、`tasks`、`runs`、`links`、`planner_entries`、`planner_summaries`、`planner_meta` 等）在迁移时补 `owner_id`/`actor_id`，旧单用户数据归**默认人类账号空间**（见 `docs/migration-strategy.md`）。
- 审计：关键操作写审计记录，带 `actor_id`（ADR-005）。

### 2.3 默认私有与空间隔离

- **默认私有**：一个空间的数据，其他账号看不到，除非：
  1. 收到**投递副本**（副本归接收者，见 ADR-006）；或
  2. 得到**显式授权**（限定范围/时间的只读或写入授权，按需最小实现）。
- 投递是唯一跨空间的写：投出时自动在目标空间创建副本并记录来源（ADR-006）。
- 读别人的数据只能靠收到的副本或显式授权；不能直接查询/修改原空间数据。

### 2.4 AI 空间的只读透明与可见性（修订）

- **AI 空间（`type=agent`）对其创建者/负责人（`users.created_by`）只读透明**：创建者/负责人可以查看 AI 空间的全部内容（周期/复盘、计划项、请求/执行/产物/投递记录、每周活动）。
- **其他人类账号（包括 admin）不可读 AI 空间**，除非收到副本或得到显式授权。
  - 本修订取代简化版 v2 §9 决定 3 的原始表述（“人默认能看 AI 的全部内容”）；2026-12-21 修订为“只对创建者/负责人开放，其他人类/admin 不可读”。详见 ADR-005 §2.4。
- AI 账号**不能**读取人类空间或其他 AI 空间的数据，除非收到投递副本或显式授权。
- 可读不可改：创建者/负责人可读 AI 空间，但**不能修改 AI 的原始数据**，除非收到副本或显式授权（修改自己的副本不受限）。
- **admin 不默认绕过**：管理员角色不自动获得跨空间数据读取权；需要时走显式授权并审计。

### 2.5 不采用的模型

明确**不采用**：Workspace / Tenant 租户、Membership 成员关系、RBAC 权限矩阵、Connection、Assignment 状态机、租约、Inbox、Handoff、多人同时编辑/锁/合并。简化版 v2 为准。

### 2.6 强制隔离：服务/仓储按 `owner_id` 过滤 + 架构/隔离测试

- 服务层与仓储层对业务表的所有查询/更新**强制带 `owner_id` 条件**（由请求上下文中的当前账号注入，不由客户端直接传参）。
- 写入时 `owner_id` 取当前账号；`actor_id` 取实际操作者。
- 跨空间访问只能通过投递/显式授权服务完成。
- **测试守卫**：
  - 架构测试断言业务服务不提供无 `owner_id` 过滤的跨空间查询入口；
  - 隔离测试：账号 A 不能读到/改到账号 B 的数据；AI 不能读人类/其他 AI 空间；非创建者人类（含 admin）不能读 AI 空间；收到副本后可读、可改副本但不影响原件。
- 违规（跨空间读/写）返回 404/403 类错误并记审计，不泄露是否存在。

### 2.7 文件按空间存放

- 结果文件、上传 Markdown、复盘 Markdown、报告、日志等文件按空间分目录存放（如 `<data_dir>/spaces/<owner_id>/...`）；归属校验同时覆盖数据库记录与文件路径。
- 缓存（imagekit 图片、去重索引）可重建、不作为状态；可放在空间外但访问时仍需归属校验。

## 3. 最小数据模型（简化版 v2 §8）

| 表 | 关键字段 |
| --- | --- |
| `users` | id、name、type（human/agent）、role、password_hash（人类）、created_by（AI 创建者/负责人）、created_at |
| `spaces`（或省略，用 owner 代表） | id、owner_id（唯一）、name |
| `requests` | id、from_owner、to_owner、instruction、attachments、status、result_ref、created_at |
| `deliverables` | id、request_id、owner（产出者/空间）、type、data_ref、created_at |
| `deliveries` | id、source_owner、target_owner、source_ref、copy_ref、kind、delivered_by、created_at |
| 各业务表 | `owner_id`（归属）、`actor_id`（谁做的） |

## 4. 后果

- P2 引入 `users`/`spaces` 以及全业务表 `owner_id`/`actor_id`（迁移见 `docs/migration-strategy.md`）；
- 所有服务/仓储改造为按 `owner_id` 过滤；新增隔离测试与架构测试；
- 旧无鉴权 API 在登录 + 归属校验就绪前保持回环地址限制，不直接暴露公网。
