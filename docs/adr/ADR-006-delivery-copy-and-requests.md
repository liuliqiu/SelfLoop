# ADR-006：Delivery 副本共享与 Request 投递

- 状态：已接受（P0）
- 日期：2026-12-21
- 相关：[ADR-004](ADR-004-spaces-ownership-and-isolation.md)、[ADR-005](ADR-005-identity-auth-and-agent-spaces.md)、[docs/planning/SelfLoop多用户与AI协作架构建议-简化版.md](../planning/SelfLoop多用户与AI协作架构建议-简化版.md) §3–§4、§8–§9

## 1. 背景

SelfLoop 支持多人协作，但按同样逻辑隔离：每件事/文件有明确归属。简化版 v2 确定：**共享 = 投递一份副本，不是多人同时编辑**；需要回传就再投一次；不引入权限矩阵/状态机/租约等企业级复杂度。

## 2. 决策

### 2.1 Delivery 副本是唯一共享机制

```text
A 空间里有一份数据（周报 / 总结 / 代码 / 复盘草稿…）
  → 选择「投递给 B」或「投递给 AI」
  → 系统复制一份到目标空间（记录：来源、投递人、时间、类型、origin）
  → 目标空间里出现这个副本，可读/可改
  → 原件不动；若 A 之后更新原件，不会自动同步（需要再投一次）
```

- **投递记录字段**：`source_owner`（来源空间/账号）、`target_owner`（目标空间/账号）、`source_ref`（原件引用）、`copy_ref`（副本引用）、`kind`（投递类型，如 summary/report/code/request_result/note）、`origin`（来源信息：谁、什么时候、原件 id）、`delivered_by`（投递人/操作者）、`created_at`。
- 副本自带来源信息（`origin`）；副本归接收者，原件归原主人，各归各的。
- **副本独立且单向**：原件不动；接收方修改副本不回流原件；原件更新不自动同步到副本。
- **无写回标记**：不做“可写回/合并”标记；需要回传就由接收方把结果**再投一次**，每次都留一条 Delivery 记录。
- **投递不需要接收确认**：收到即生效，并记录一条 Delivery；不设 pending/accept 状态机。
- 跨空间写只通过投递完成（自动创建副本 + 记录来源）；原件不因投递被修改。

### 2.2 Request 投递给 AI

- 请求本质也是投递的一种：往 AI 的空间投一份任务/请求（`requests` 表：`id、from_owner、to_owner、instruction、attachments、status、result_ref、created_at`）。
- 请求状态保持 3 个：**`pending → running → done / failed`**。
- AI 在自己的空间执行并产出结果（AI 空间里有记录与产物 `deliverables`）；完成后把结果作为**副本投回**请求者空间（`deliveries`）。
- 结果进入请求者空间后即可直接看、改、采纳，不需要“确认后 AI 才完成”。
- 示例：抓周报（你 → AI 请求；AI → 你 周报副本）；总结工作（AI 读你投给它的数据 → 产出总结副本 → 投回）；开发任务（你 → AI issue/说明；AI 输出分支/补丁副本 → 投给你 review）。

### 2.3 最小数据模型

| 表 | 关键字段 |
| --- | --- |
| `users` | id、name、type（human/agent）、role、password_hash（人类）、created_by（AI 创建者/负责人）、created_at |
| `spaces`（或省略，用 owner 代表） | id、owner_id（唯一）、name |
| `requests` | id、from_owner、to_owner、instruction、attachments、status（pending/running/done/failed）、result_ref、created_at |
| `deliverables` | id、request_id、owner（产出者/空间）、type、data_ref、created_at |
| `deliveries` | id、source_owner、target_owner、source_ref、copy_ref、kind、origin（谁/何时/原件 id）、delivered_by、created_at |
| 各业务表 | `owner_id`（唯一主人）、`actor_id`（谁做的） |

- P2 实施时字段名可微调，但语义不变；新增表须带 `owner_id`/`actor_id` 并对 `deliveries` 建立 `(target_owner, created_at)`、`(source_owner, created_at)` 等索引。

### 2.4 明确不做

**不做**多人同时编辑同一份文件，不做锁、不做合并、不做冲突解决（未来若出现需求，再单独升级该份内容的协作模型）。

明确**不采用**：Workspace / Tenant、Membership、权限矩阵、Connection、Assignment 状态机、租约（lease）、Inbox、Handoff、接收确认/接收状态机、可写回标记/自动同步。

### 2.5 已确认的 4 个决定（2026-12-21）与可见性修订

1. **1 账号 = 1 空间**（不做一人多空间；将来需要再扩展）；见 ADR-004 §2.1。
2. **投递副本不带“可写回”标记**（默认单向，原件不动；要回传就再投一次）；见 §2.1。
3. **人默认能看 AI 的全部内容**——**2026-12-21 修订**：AI 空间只读透明**仅对创建者/负责人（`users.created_by`）开放**，其他人类（含 admin）不可读；AI 不能读人类/其他 AI 空间除非收到副本；可读不可改 AI 原始数据除非收到副本/显式授权；admin 不默认绕过。详见 ADR-005 §2.4。
4. **投递不需要接收确认**（收到即生效，并记录一条 Delivery）；见 §2.1。

由决定 3 及其修订带来的含义：AI 空间对其创建者/负责人是**只读透明**的；“可改”的边界仍按归属走——创建者/负责人不能改 AI 的原始数据，只能改自己收到的副本。

## 3. 后果

- P2 新增 `users`、`spaces`、`requests`、`deliverables`、`deliveries` 表与投递服务；各业务表补 `owner_id`/`actor_id`；
- 投递服务负责复制、来源记录、单向性保证（副本与原件无自动同步）；
- 测试覆盖：投递后原件不变、副本独立可改不回流、再次投递留多条 Delivery、无接收确认即生效、Request 状态流转 `pending→running→done/failed`、完成后结果副本投回、越权投递/读取被拒、审计 `actor_id`。
