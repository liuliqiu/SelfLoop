# 12 复杂命令的 Bash Wrapper 与 AI 解析器

> **状态**：设计稿，待确认后实现。
>
> **目标版本**：Bash wrapper 可进入 v0.1.1；AI 解析器建议 v0.1.2（涉及外部模型、生成代码审批与沙箱）。
>
> **前置**：v0.1.1 的 `cd` 前缀与解释器脚本识别已实现，见 [11-command-import-enhancement.md](11-command-import-enhancement.md)。

## 1. 背景

v0.1.1 已能把简单命令和解释器脚本转成 argv + 参数。但仍有两类命令：

1. **复杂 Bash 命令**：包含管道、重定向、变量、子 shell、Here-doc 等，无法安全地表示成 argv。
   - 例如：
     ```bash
     cd ~/code/scripts && python3 merge_photos.py --a "$SRC" --b "$DEST" | tee merge.log
     ```
   - 强行拒绝会让用户无法把已有脚本纳入任务中心。
2. **未内置规则的命令**：默认解析器只能给通用模式或报错。
   - 用户希望「让 AI 实现一个解析函数」，下次同一类命令可以复用。

本文档设计两个能力：

- **Bash wrapper**：把一条复杂命令包装成受管理的 Bash 脚本，Task Center 执行该脚本。
- **AI 解析器插件**：在默认解析失败时，让 AI 生成一个解析函数，经审查/启用后用于后续导入。

## 2. 总体策略

解析优先级：

```text
内置规则（rsync / python / bash / node / generic）
  → 已启用的解析器插件（AI 生成，按匹配规则）
  → 解析失败
      → 提供「包装为 Bash 脚本」
      → 提供「让 AI 生成解析器」（需配置 AI）
      → 手工整理/再次导入
```

原则：

- **Bash wrapper 是显式的**：用户看到并确认脚本内容；不在后台偷偷用 `bash -c` 执行用户输入。
- **AI 只生成解析代码，不直接执行命令**；生成代码必须经用户审查后启用。
- **AI 解析器默认禁用**：没有配置 provider 时不显示/不可用。
- **可回退**：插件失败时回到内置规则或报错，不阻塞其他任务。

## 3. Bash Wrapper

### 3.1 适用场景

- 命令包含管道 `|`、重定向 `>`/`>>`、`&&`/`||`、子 shell、变量展开、Here-doc、通配符等。
- 无法用 argv 模板安全表达，但用户愿意把原命令作为脚本运行。
- 脚本内容相对固定；参数可以在后续版本通过环境变量注入。

不适用：

- 需要在 UI 中频繁修改多个路径参数的命令（应优先用普通脚本/AI 解析器）。
- 不可信来源的脚本（用户必须确认）。

### 3.2 用户体验

导入页解析失败时，错误下方显示两个操作：

```text
[包装为 Bash 脚本]  [让 AI 生成解析器（若已配置）]
```

点击「包装为 Bash 脚本」：

1. 展示生成的脚本预览（原始命令 + 可选的 `set -euo pipefail`）。
2. 用户填写脚本名称、工作目录、超时。
3. 保存为 `kind = "bash"` 的脚本。
4. 脚本详情页可查看/编辑脚本正文；运行时执行该脚本。

脚本详情页：

- 显示类型徽章「Bash 脚本」。
- 脚本正文使用等宽编辑器/文本域（v0.1.1 用 textarea）。
- 参数区域为空或显示环境变量注入说明。
- 运行表单只有 cwd/超时等少量信息；不出现 argv 参数。

### 3.3 存储模型

新增字段（`schema_version = 2`）：

| 表 | 字段 | 类型 | 说明 |
| --- | --- | --- | --- |
| scripts | `kind` | TEXT | `argv`（默认）/ `bash` |
| scripts | `body` | TEXT NULL | bash 脚本正文；argv 类型为 NULL |
| scripts | `body_hash` | TEXT NULL | 脚本正文哈希 |

- 运行快照 `definition` 增加 `kind`、`body`、`body_hash`。
- `runs.argv` 对 bash 类型为 `["/bin/bash", "<run-script-path>"]`（运行时的临时路径），并保存 `command_preview = bash <path>`。
- 运行前把 body 写入 `var/run-scripts/<run_id>.sh`：
  - 目录 `0700`，文件 `0600`；
  - 运行结束保留用于审计，或按保留策略清理（后续）。
- 也可以不落盘，通过 `bash -c body` 执行；**不采用**，因为：
  - 难以审计实际脚本文件；
  - 参数/正文在进程列表中不可见；
  - wrapper 的价值就是「一条可检查的脚本」。

### 3.4 执行

```text
argv = ["/bin/bash", "<run_script_path>"]
cwd = script.cwd
stdin = /dev/null
stdout/stderr = 现有日志管线
```

- 不使用 `shell=True`；`/bin/bash` 明确作为解释器。
- 脚本正文由用户确认，等同任务脚本的信任级别。
- 超时/取消/日志/摘要沿用现有执行器。
- 退出码即 bash 的退出码。
- `set -e` 是否加入由模板决定；默认不在 body 前强行添加，避免改变用户脚本语义；UI 可在预览中提供「加入严格模式」选项（P1）。

### 3.5 参数与环境变量

v0.1.1 **最小实现**：

- bash 脚本可以有参数定义，但导入复杂命令时默认不自动提取。
- 运行器注入：
  - `TASK_CENTER_PARAMS`：参数 JSON；
  - `TASK_CENTER_PARAM_<KEY>`：每个参数一个环境变量（key 大写、非字母数字转下划线）；
  - `TASK_CENTER_*` 现有变量。
- 脚本正文中可写 `"$TASK_CENTER_PARAM_SOURCE"`；这是**环境变量**，不是文本替换，避免 shell 注入。
- 导入页不自动生成参数；用户可在脚本详情页手工添加参数（复用现有参数编辑器）。
- 未来版本可以提供「从 `$VAR` 自动提取参数」或 AI 生成参数映射。

> 这样 v0.1.1 的 wrapper 可以先固定命令，同时保留后续参数化路径。

### 3.6 安全

- 脚本正文由用户创建/确认；等价于用户自己的 shell 脚本。
- 运行前写临时文件，路径只由运行 ID 构成，不拼接用户输入。
- 不在日志中打印环境变量；脚本可能输出敏感信息，沿用现有提示。
- 导入页的预览必须显示完整正文，不能只显示摘要。
- 若用户选择 AI 生成 wrapper，仍需用户审查正文。

### 3.7 验收

- 一条带 `|` 的复杂命令可保存为 bash 脚本并成功执行。
- 脚本正文可在详情页查看/编辑；修改后新运行使用新正文，旧运行快照不变。
- 运行详情显示 `bash <path>`、退出码、stdout/stderr、摘要。
- 取消/超时/日志正常。
- 旧数据库自动迁移到 schema v2，argv 脚本不受影响。
- 安全测试：脚本路径不来自用户输入；无 `shell=True`。

## 4. AI 解析器插件

### 4.1 目标

- 默认解析失败时，AI 生成一个**可复用的解析函数**。
- 生成的函数遵守统一接口，输出与内置解析器相同的 JSON 结构。
- 用户审查代码并显式启用；后续同类命令自动使用。
- 解析代码只能做纯文本解析，不能执行命令。

### 4.2 插件接口

生成文件是一个 Python 模块，必须提供：

```python
PARSER_API_VERSION = 1


def matches(command: str, cwd: str) -> bool:
    """Return True if this parser should handle the command."""
    ...


def parse(command: str, cwd: str) -> dict:
    """Return the same schema as the built-in parser."""
    ...
```

输出 JSON 至少包含：

```json
{
  "ok": true,
  "executable": "python3",
  "recipe": "ai:merge_photos",
  "suggested_cwd": null,
  "warnings": [],
  "notes": [],
  "slots": [],
  "argv_template": [],
  "params": []
}
```

- 不允许返回可执行命令之外的东西；模板仍由 Task Center 执行。
- `matches`/`parse` 不得读取文件、网络、环境变量、执行子进程。
- 插件可以 import 的模块严格限制：`re`、`json`、`shlex`、`typing`。
- 插件版本号与代码哈希写入运行快照的 `recipe`/`definition`（后续）。

### 4.3 生成流程

```text
默认解析失败
  → 用户点击「让 AI 生成解析器」
  → 后端构造 prompt（命令 + 接口 + 安全约束 + 示例）
  → 调用 AI provider（OpenAI-compatible HTTP 或外部命令）
  → 解析返回的 JSON（code/name/explanation）
  → 静态检查 + 在隔离子进程试运行
  → 页面展示代码、测试命令、解析结果
  → 用户审查并点击「启用」
  → 保存插件；之后 matches 命中时使用
```

关键点：

- **不自动启用**。没有用户点击「启用」，代码不会参与解析。
- 生成失败/检查失败时展示原因，不落库。
- 如果 AI 返回多个候选，只展示第一个；v0.1.2 不做多候选对比。

### 4.4 AI Provider

配置：

```toml
[ai]
enabled = false
provider = "openai"          # openai-compatible
base_url = "https://api.openai.com/v1"
model = "gpt-4.1-mini"       # 示例，实际由用户配置
api_key_env = "OPENAI_API_KEY"
timeout = "60s"
max_tokens = 4000
```

- `provider = "command"` 可选：把 prompt 写入外部命令 stdin，读取 stdout 作为代码；适合用户已有本地 LLM CLI。
- API key 只从环境变量读取，不写入数据库/日志/页面。
- `enabled = false` 时，导入页不显示 AI 按钮，API 返回 409 `ai_disabled`。
- 失败时不影响默认解析和已有插件。

### 4.5 静态检查与试运行

静态检查（`ast`）：

- 拒绝 `import` 除 `re`/`json`/`shlex`/`typing` 之外的模块；
- 拒绝名称：`open`、`exec`、`eval`、`compile`、`__import__`、`subprocess`、`os`、`sys`、`socket`、`requests`、`urllib`、`pathlib`、`importlib`；
- 拒绝 `__` 开头的属性访问（防止逃逸）；
- 拒绝 `while True`？不强制；
- 文件大小 ≤ 32 KiB；函数必须存在。

试运行：

- 在独立子进程执行：`python -I -S <temp_plugin.py>`，通过 stdin 传入命令 JSON；
- 临时目录 `0700`，环境变量最小化（不含 API key/数据库路径）；
- 超时 2 秒，CPU/内存限制（POSIX `resource`）；
- 校验输出 JSON schema；
- 不保证完全沙箱；用户审查是主要安全边界。

> 为什么不直接在 Web 进程 import：AI 生成代码是不可信代码；即使有静态检查，也不应获得进程内数据库/SQLite/环境变量访问。
> 真正的强隔离（容器/seatbelt/bubblewrap）作为后续增强；v0.1.2 用子进程 + 超时 + 最小环境 + 显式审批。

### 4.6 存储

新增表 `parser_plugins`（schema v2 或 v3）：

| 列 | 说明 |
| --- | --- |
| `id` | `pp_<hex>` |
| `name` | 用户可读名称 |
| `match_executable` | 可执行文件 basename 正则/列表，用于快速筛选 |
| `code` | Python 源码 |
| `code_hash` | SHA-256 |
| `api_version` | 1 |
| `enabled` | 默认 0 |
| `approved_at` | 用户启用时间 |
| `source_command` | 触发生成的命令 |
| `explanation` | AI 解释 |
| `created_at` / `last_used_at` | 时间 |
| `failure_count` | 失败计数（可不自动禁用） |

- 插件代码也可落文件 `var/parsers/<id>.py`；数据库存元数据 + 文件路径。
- v0.1.2 建议**代码存 DB**，执行时写临时文件，避免插件目录被误改；导出/导入后续再做。

### 4.7 匹配与执行顺序

1. 内置规则（rsync、interpreter、generic）。
2. 若内置报错，或用户明确点击「用 AI 优化」：
   - 按 `match_executable` 过滤已启用插件；
   - 在子进程中依次调用 `matches`/`parse`，超时 2s；
   - 第一个成功且 schema 合法的结果被采用。
3. 插件失败：记录 `failure_count`，继续下一个；不自动禁用。
4. 生成插件时，AI 必须给出 `match_executable`；后端校验它只匹配可执行文件 basename，不允许正则灾难性回溯（长度限制/超时）。

### 4.8 审查 UI

页面「解析器」：

- 列表：名称、匹配命令、状态、创建时间、最近使用、失败次数。
- 详情：源码（只读，可复制）、生成时的命令、测试结果、启用/禁用、删除。
- 启用前必须勾选：
  > 我理解该代码由 AI 生成，将在本机解析命令；我会审查其内容。
- 生成页展示：
  - AI 代码；
  - 对源命令的解析结果；
  - 「启用并用于后续导入」按钮。
- 禁用后不参与匹配；删除需确认。

### 4.9 安全与风险

| 风险 | 缓解 |
| --- | --- |
| AI 代码窃取/破坏 | 子进程、最小环境、静态检查、用户审查、默认禁用 |
| 提示注入（命令里藏指令） | prompt 明确把命令当数据；生成代码仍需审查 |
| 解析错误导致命令执行错 | 解析结果在导入页展示；用户确认后保存；只生成参数，不直接执行 |
| 插件匹配过宽 | `match_executable` 限制 + 用户可禁用 |
| 模型 API 泄露数据 | 用户显式配置；不发送环境变量/文件内容；只发送命令字符串 |
| 成本/超时 | 超时、token 上限、失败不重试 |
| 依赖外部网络 | 默认关闭；离线时内置解析仍可用 |

### 4.10 验收

- 配置 mock provider 后，默认解析失败 → 生成插件 → 代码审查 → 启用 → 同一类命令再次解析命中插件。
- 生成代码包含 `subprocess`/`open` 等被拒绝。
- 未启用插件不参与解析。
- 插件超时/异常时回退到内置报错，不阻塞页面。
- API key 不出现在日志/页面/数据库。
- 插件代码不运行在 Web 进程内。

## 5. 实施拆分

### 5.1 Bash wrapper（建议 v0.1.1）

| 阶段 | 内容 | 工作量 |
| --- | --- | --- |
| B1 | schema v2（kind/body/body_hash）+ 迁移 | M |
| B2 | 导入失败页、wrapper 预览/保存 | M |
| B3 | 执行器 bash 模式、临时脚本、日志 | M |
| B4 | 脚本详情/编辑、参数 env 注入 | M |
| B5 | 测试（复杂命令、取消、迁移） | S |

### 5.2 AI 解析器（建议 v0.1.2）

| 阶段 | 内容 | 工作量 |
| --- | --- | --- |
| A1 | 插件接口、存储、schema 迁移 | M |
| A2 | provider 抽象（OpenAI-compatible + command） | M |
| A3 | prompt、代码返回解析、静态检查 | M |
| A4 | 子进程试运行/超时/资源限制 | M |
| A5 | 审查/启用/禁用 UI、API | M |
| A6 | mock provider + 安全/回归测试 | M |

AI 部分的工作量与安全评审明显高于 wrapper；建议先交付 wrapper，再单独做 AI。

## 6. 开放决策

| 问题 | 推荐 | 备选 |
| --- | --- | --- |
| Bash wrapper 版本 | v0.1.1 | 与 AI 一起 v0.2 |
| Wrapper 参数 | v0.1.1 用环境变量注入，不自动提取 | 文本替换（不推荐，注入风险） |
| 脚本正文存储 | DB + 运行临时文件 | 长期 `var/wrappers/*.sh` |
| AI provider | OpenAI-compatible，默认关闭 | 外部命令 provider |
| 自动启用 AI 代码 | 禁止，必须审查 | 自动启用（不推荐） |
| 插件代码存储 | DB | 文件 + 元数据 |
| 沙箱强度 | 子进程 + 静态检查 + 最小环境 | 容器/seatbelt（更重） |
| AI 生成 Bash wrapper | 不自动；用户可复制代码到 wrapper | 允许 AI 直接生成 body |
| 插件匹配范围 | 按 executable 过滤 | 任意命令行正则 |

## 7. 与现有设计的关系

- v0.1.0 的「不用 shell」仍然适用于普通 argv 脚本。
- Bash wrapper 是**显式的另一种脚本类型**，不是把任意命令偷偷交给 shell。
- AI 解析器只扩展「命令 → argv 模板」的解析层，不改变执行器的安全边界。
- 普通脚本/任务/运行模型不变；wrapper 只增加 `scripts.kind/body`，AI 只增加 `parser_plugins`。
- 所有新代码仍遵循：先本文档评审，再实现、测试、更新验收。
