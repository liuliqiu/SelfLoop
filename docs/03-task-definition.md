# 03 任务定义

> **版本说明（v0.1.0）**：v0.1.0 不使用 YAML 清单；脚本与参数保存在 SQLite，由 Web 导入向导创建。本文档描述 v0.2+ 的清单方案；v0.1.0 模型见 [10-v0.1.0-design.md](10-v0.1.0-design.md)。

## 1. 清单位置与加载

- 任务清单放在 `tasks_dir`（默认 `tasks/`）下，扩展名 `.yaml` 或 `.yml`。
- **只加载顶层文件**，不递归子目录；以 `.` 开头的文件忽略。示例放在 `tasks/examples/`，不会被自动加载。
- 每个文件一个 YAML 文档，使用 `yaml.safe_load`；多文档、空文档、超过 1 MiB 的文件报错。
- 任务的身份是 `name`，不是文件名。文件名建议与 `name` 一致，但不强制。
- 所有文件校验通过后才同步数据库；任何一个失败，`task reload` 整体失败，旧注册表保持有效。启动时默认失败即退出（见路线图中的容错选项）。
- 清单是任务定义的唯一来源；数据库保存同步后的快照、哈希和运行态覆盖（启用/禁用），不反向覆盖 YAML。

## 2. 完整示例

```yaml
# tasks/daily_report.yaml
name: daily_report
description: 生成每日经营报表并上传
enabled: true
tags: [report, daily]

# command 与 shell 必须二选一
command: ["python", "scripts/report.py", "--date", "${params.date}"]
cwd: "."

env:
  REPORT_MODE: "daily"
env_passthrough: ["SMTP_URL"]

timeout: "30m"
retries:
  max_attempts: 2
  delay: "30s"
  backoff: 2.0
  max_delay: "5m"
concurrency:
  max_parallel: 1
  on_overlap: skip

params:
  - name: date
    type: string
    required: false
    default: ""
    description: "报表日期，格式 YYYY-MM-DD；为空表示今天"

triggers:
  - id: every_morning
    type: cron
    expr: "0 7 * * *"
    timezone: "Asia/Shanghai"

  - id: files_ready
    type: condition
    every: "1m"
    cooldown: "10m"
    when:
      all:
        - type: file_exists
          path: "/data/exports/ready.flag"
        - type: task_last_status
          task: extract_orders
          status: ["success"]
```

## 3. 字段说明

### 3.1 顶层字段

| 字段 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `name` | string | 是 | — | 任务唯一标识，`^[a-z][a-z0-9_-]{1,63}$` |
| `description` | string | 否 | `""` | 人类可读说明 |
| `enabled` | bool | 否 | `true` | 清单级默认启用状态；可被运行时覆盖 |
| `tags` | list[string] | 否 | `[]` | 用于过滤；每项 1–32 字符，去重 |
| `command` | list[string] | 二选一 | — | argv 形式，不经过 shell |
| `shell` | string | 二选一 | — | shell 命令，显式使用 `/bin/sh -c` |
| `cwd` | string | 否 | `"."` | 工作目录；相对路径基于项目根目录（配置文件所在目录） |
| `env` | map[string,string] | 否 | `{}` | 追加环境变量；键必须合法，值必须为字符串 |
| `env_passthrough` | list[string] | 否 | `[]` | 从守护进程环境透传的变量名白名单 |
| `timeout` | duration | 否 | `executor.default_timeout`（默认 `"1h"`） | 单次尝试超时；`0` 表示不限制（不推荐） |
| `retries` | object | 否 | 见 3.3 | 重试策略 |
| `concurrency` | object | 否 | 见 3.4 | 并发与重叠策略 |
| `params` | list[object] | 否 | `[]` | 运行参数声明 |
| `triggers` | list[object] | 否 | `[]` | 触发器声明；为空表示仅手动触发 |

未列出的字段一律报错（`extra="forbid"`），避免拼写错误被静默忽略。

`command` 与 `shell` 必须**恰好提供一个**：

- `command` 非空数组，每个元素为字符串，直接 `exec`，不进行 shell 展开、通配符或管道解释。
- `shell` 非空字符串，以 `["/bin/sh", "-c", shell]` 执行；仅在需要管道/重定向时使用。
- 两者同时存在或同时缺失都是校验错误。

### 3.2 参数（`params`）

| 字段 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `name` | string | 是 | — | `^[a-z][a-z0-9_]{0,31}$`，任务内唯一 |
| `type` | enum | 否 | `string` | `string` / `integer` / `number` / `boolean` |
| `required` | bool | 否 | `false` | 为真时不允许同时有 `default` |
| `default` | any | 否 | `null` | 必须与 `type` 匹配 |
| `description` | string | 否 | `""` | 帮助文本 |
| `choices` | list | 否 | `null` | 仅允许 `type: string`；默认值/输入必须在其中 |

规则：

- 参数名在任务内唯一；名称冲突报错。
- 未声明的参数视为错误（CLI/API 都返回明确提示），防止拼写错误导致任务使用错误输入。
- 必填参数未提供且无默认值 → 运行创建失败，不产生运行记录。
- 类型转换：CLI 的 `--param k=v` 先按声明类型转换，再校验 `choices`；API 直接接收 JSON 类型，不做字符串猜测。
- 解析后的参数以 JSON 保存到运行记录，并注入 `TASK_CENTER_PARAMS` 环境变量。

运行参数优先级：清单默认值 < CLI/API 传入值。暂不支持从文件或环境批量注入参数。

### 3.3 重试（`retries`）

| 字段 | 类型 | 默认 | 约束 |
| --- | --- | --- | --- |
| `max_attempts` | int | `1` | 1–10；包含首次执行 |
| `delay` | duration | `"30s"` | ≥ 0，首次重试前等待 |
| `backoff` | float | `2.0` | 1.0–10.0，每次重试延迟乘数 |
| `max_delay` | duration | `"5m"` | ≥ `delay`，延迟上限 |

第 n 次重试（n 从 1 开始）的等待时间为 `min(delay * backoff^(n-1), max_delay)`。超时、非零退出、进程启动失败都可重试；取消与守护进程中断不重试。

### 3.4 并发（`concurrency`）

| 字段 | 类型 | 默认 | 约束 |
| --- | --- | --- | --- |
| `max_parallel` | int | `1` | 1–64，同一任务同时活动的运行数 |
| `on_overlap` | enum | `skip` | `skip` 或 `queue` |

- `skip`：达到上限时，新触发不执行，创建一条 `skipped` 运行记录（满足「调用可追溯」），原因 `overlap`。
- `queue`：新触发保持 `queued`，等待任务级许可；受全局队列上限约束，超过时创建 `skipped` 运行，原因 `queue_full`。
- 活动运行包括 `queued`、`running`、`retrying`。`skipped`、终态不计数。
- 同一任务的重试占用原运行，不额外占用并发名额。

### 3.5 环境变量

任务进程的环境由以下部分组成：

1. **基础变量**（若守护进程环境中存在）：`PATH`、`HOME`、`TMPDIR`、`LANG`、`LC_ALL`、`TZ`。
2. `env_passthrough` 白名单中从守护进程环境取到的变量；缺失时记录警告并忽略，不报错。
3. 清单 `env` 中声明的变量，覆盖同名基础/透传变量。
4. Task Center 注入变量：

| 变量 | 内容 |
| --- | --- |
| `TASK_CENTER_RUN_ID` | 运行 ID |
| `TASK_CENTER_TASK` | 任务名 |
| `TASK_CENTER_TRIGGER_ID` | 触发 ID；手动触发为 `manual` |
| `TASK_CENTER_SCHEDULED_AT` | 计划时间（UTC ISO-8601），手动触发为创建时间 |
| `TASK_CENTER_PARAMS` | 解析后的参数 JSON |
| `TASK_CENTER_DATA_DIR` | 数据目录绝对路径 |

不继承守护进程的完整环境，避免无意泄露凭据。需要更多变量时显式加入 `env_passthrough` 或 `env`。`TZ` 若存在则沿用守护进程环境，不会自动改为配置中的调度时区；任务需要特定时区时应显式在 `env` 中设置。

### 3.6 占位符

支持在 `command` 的每个元素、`shell`、`env` 的值、`cwd` 中使用：

| 占位符 | 值 |
| --- | --- |
| `${params.<name>}` | 解析后的参数值（字符串化） |
| `${task.name}` | 任务名 |
| `${trigger.id}` | 触发 ID；手动为 `manual` |
| `${run.id}` | 运行 ID |
| `${data_dir}` | 数据目录绝对路径 |
| `$$` | 一个字面量 `$` |

规则：

- `${params.x}` 中的 `x` 必须已声明；未声明在清单同步时报错，运行时缺失在运行创建时报错。
- 未闭合的 `${`、未知命名空间、空占位符都是错误。
- 占位符替换发生在运行创建时；替换后的 argv/env/cwd 快照随尝试保存（环境变量值不写入日志）。
- 不做 shell 级展开；`${...}` 替换是纯文本替换。

### 3.7 时长格式

`duration` 为一个或多个 `<整数><单位>` 片段，单位：`ms`、`s`、`m`、`h`、`d`。示例：`30s`、`5m`、`1h30m`、`2d`。不允许负数、小数和空字符串。归一化为秒存储。

## 4. 触发器

触发器明细与语义见 [04-scheduling-and-triggers.md](04-scheduling-and-triggers.md)。此处只列清单字段摘要：

```yaml
triggers:
  - id: optional_stable_id       # 可选；省略时自动生成
    type: cron                   # cron | interval | condition
    enabled: true                # 可选，默认 true
    # cron 专属
    expr: "0 7 * * *"
    timezone: "Asia/Shanghai"    # 可选，默认配置时区
    # interval 专属
    every: "15m"
    jitter: "30s"
    # condition 专属
    every: "1m"
    cooldown: "10m"
    fire_on: transition          # transition | always
    when: { ... }
```

- 手动触发是**所有启用任务的内置能力**，不需要也不允许声明 `type: manual`。
- 触发器 `id` 在任务内唯一；建议显式指定，以便修改配置后保留调度状态。省略时由 `type + 规范化配置` 生成 `cron-<hash8>` 形式的 ID；配置变化会导致 ID 变化，旧状态按新触发器重新开始。
- 触发器数组可以为空（仅手动任务）；可以为 `enabled: false` 暂时停用单个触发器。

## 5. 校验规则

清单校验分为三层：

| 层 | 时机 | 内容 | 失败后果 |
| --- | --- | --- | --- |
| 语法 | 读取时 | YAML 可解析、单文档、大小限制 | 该文件错误 |
| Schema | 同步/校验 | 字段类型、范围、互斥、名称、占位符命名空间 | 整个 reload 失败 |
| 运行时 | 运行创建 | 参数必填/类型/choices、cwd 存在、可执行文件可找到 | 该运行 `failed`（`spawn_error`/`param_error`），不启动子进程 |

补充约束：

- 任务名、触发器 ID、参数名在整个注册表中唯一（任务内）。
- `timeout: 0` 允许但产生校验警告；生产建议显式设置。
- `cwd` 在同步时只做路径规范化，不要求存在（可能由部署过程创建）；运行前检查，不存在则 `spawn_error`。
- `env` 值必须是字符串；YAML 中的数字/布尔值需显式加引号，否则 schema 报错。
- 条件表达式最大深度 5、最大节点 32、`all`/`any` 至少一个子节点。
- 不允许未知字段，避免配置漂移。

`task-center task validate` 输出示例（文本模式）：

```
tasks/daily_report.yaml
  ERROR triggers[1].when.all[0].path: 必须是绝对路径或相对于项目根目录的路径
tasks/import.yaml
  ERROR command: command 与 shell 必须二选一

2 file(s) checked, 1 failed, 2 error(s)
```

存在错误时退出码为 2。

## 6. 注册表同步

1. 读取全部清单，按 `name` 去重，计算每个有效清单的 canonical JSON 与 SHA-256。
2. 在单个事务中 upsert `tasks`：更新描述、标签、哈希、快照、清单路径、enabled 默认值。
3. 同步 `triggers`：按 `trigger id` 匹配并保留 `next_due_at` / `state_json`；新增则初始化；配置变化但 ID 相同的触发器保留状态（时间语义以新配置为准）。
4. 清单中被删除的任务：标记 `active = false`，保留历史运行；不再调度。触发器删除或禁用。
5. 清单中被删除的触发器：删除调度行（运行历史通过 `trigger_id` 文本保留）。
6. 运行时启用覆盖（如果存在）优先于清单 `enabled`；不因 reload 清除。
7. 只有整个事务成功后才替换内存注册表；失败则保持旧注册表。

## 7. 清单哈希与快照

- `manifest_hash = sha256(canonical_json(validated_manifest))`，不包含数据库中的运行时覆盖。
- 运行创建时保存 `definition_json`（完整清单快照）与哈希，保证历史可追溯。
- 修改清单后，新运行使用新哈希；历史运行不变。
- `task show` 展示当前哈希、清单路径、启用状态和触发器摘要。

## 8. 最小示例

```yaml
# tasks/hello.yaml
name: hello
command: ["python", "-c", "print('hello from', '${params.who}')"]
params:
  - name: who
    type: string
    default: "task-center"
```

## 9. 未来扩展

- 任务级依赖（`depends_on`）与 DAG。
- 参数从文件、环境变量或上游运行输出注入。
- 任务级资源限制（CPU/内存）与容器执行后端。
- 输出产物声明（artifact）与保留策略。
- 任务模板/继承（复用公共 env、retry）。
- 幂等键（外部重复触发去重）。

新增字段必须先在本文档定义，并说明默认值与兼容性；未知字段仍然报错。
