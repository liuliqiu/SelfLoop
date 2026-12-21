# 11 命令导入增强：工作目录、解释器、uv run 与 --help 参数命名

> **状态**：C1–C4、C6–C7 已实现（v0.1.1 核心）；C5 选项值配对与角色切换仍待定。AI 解析器与 Bash wrapper 见 [12-ai-parser-and-shell-wrapper.md](12-ai-parser-and-shell-wrapper.md)。
>
> **背景**：用户尝试导入：
>
> ```bash
> cd ~/code/scripts/ & python3 merge_photos.py \
>   --a "/Volumes/My Passport/Pictures/照片导出2" \
>   --b "/Volumes/My Passport/Pictures/照片导出-2026"
> ```
>
> 当前结果：整条命令因 `&` 被拒绝；即使去掉 `&`，`merge_photos.py` 也会被当作第一个位置参数，而不是脚本。

## 1. 问题归因

### 1.1 `cd ... &` 被当作 shell 操作符拒绝

- 现有校验在看到 `&` 时直接报错「暂不支持 shell 操作符」，没有识别**命令开头的 `cd`**。
- 用户的真实意图是「工作目录是 `~/code/scripts/`」。
- 严格来说，`cd dir & command` 在 shell 中会把 `cd` 放到后台，**不会**改变后续命令的目录；用户写的 `&` 在语义上不等于 `&&`。但导入场景下意图非常明确，完全拒绝会打断流程。
- 导入页面已有「工作目录」字段，但用户习惯把 `cd` 写进命令，二者没有联动。

### 1.2 `merge_photos.py` 被识别为参数

- 解释器命令 `python3 merge_photos.py --a ... --b ...` 目前走 `generic` 规则：
  - 可执行文件是 `python3`；
  - `merge_photos.py` 是第一个位置参数 → 被建议为参数 `arg1`；
  - `--a`/`--b` 是固定选项；
  - 两个路径成为参数 `arg2`/`arg3`。
- 根因：缺少「解释器 + 脚本」规则，没有区分**程序本体**和**程序参数**。
- 对用户来说，脚本路径不是每次运行的变量；它应该固定在脚本定义里，参数是 `--a`/`--b` 对应的值。

## 2. 目标与非目标

### 2.1 目标

1. 支持命令开头的 `cd <dir> &&|; <command>`，提取工作目录并从 argv 中移除 `cd`。
2. 对 `cd <dir> & <command>` 明确拒绝并给出可操作的修正建议；不静默改变 shell 语义。
3. 识别常见解释器（python/bash/sh/zsh/node 等）后的脚本路径，把脚本路径固定为 literal，而不是参数。
4. 解释器脚本后的参数按现有规则继续生成参数；尽量让 `--a value` 生成可读参数名。
5. 导入页面自动填充「工作目录」，并显示来源/警告。
6. 不引入 shell 执行；只解析这一个受控的 `cd` 前缀。

### 2.2 非目标

- 不支持任意 `cd` 出现在命令中间、多个 `cd`、`cd` 后接管道/重定向。
- 不支持 `&` 作为 `cd` 分隔符；检测到时提示改用 `&&` 或 `;`。
- 不把脚本路径默认暴露成参数（可在后续版本增加「脚本路径参数化」）。
- 不自动理解任意脚本的选项 arity；`--a value` 的配对是启发式，需要 UI 确认。
- 不在本版本支持完整 shell 语法（管道、重定向、变量、通配符）。

## 3. 方案 A：识别开头的 `cd` 前缀

### 3.1 语法

```text
cd <path> && <command>
cd <path> ; <command>
```

`cd <path> & <command>` 不支持，会返回修正提示（见 3.3）。

- `<path>` 支持引号、空格、`~`；使用 `shlex` 解析，必须恰好一个 token。
- 只识别命令**最开头**的 `cd`；之后必须是受支持的分隔符，再接一条简单命令。
- 提取出的路径作为 `suggested_cwd` 返回；`<command>` 进入现有解析流程。
- 解析结果保留 `original_command`（完整原文）用于展示，`command` 为去掉 `cd` 前缀后的命令。

### 3.2 `&&` 与 `;`

- `cd A && cmd`：shell 语义是 cd 成功后执行 cmd；我们要求 A 存在且是目录，否则拒绝。
- `cd A ; cmd`：shell 语义是无论 cd 是否成功都执行 cmd；v0.1.1 仍要求 A 存在，避免运行到错误目录。
- 两者都视为「设置工作目录」，不产生警告（或只产生信息提示）。

### 3.3 `&` 的处理（已确认）

- 只支持 `&&` 与 `;` 两种 `cd` 分隔符。
- 检测到 `cd A & cmd` 时**拒绝**，并给出针对性提示：
  > shell 中 `&` 会把 cd 放到后台，不能改变后续命令目录；请改用 `cd ... && <command>` 或 `cd ... ; <command>`，也可以直接把工作目录填到下方字段。
- 这样不会在用户不知情时改变原命令语义。

### 3.4 解析算法

1. 用引号感知的状态机找开头的 `cd` 和第一个未引用分隔符（`&&`、`;`）；`&` 单独识别后返回修正提示。
2. 取出 `cd` 后的路径片段，`shlex.split` 后必须只有一个 token。
3. `expanduser` + 相对当前导入 cwd 解析为绝对路径；必须是目录。
4. 剩余部分作为新的命令字符串进入原解析器。
5. 返回：
   ```json
   {
     "suggested_cwd": "/Users/liqiuliu/code/scripts",
     "original_command": "cd ~/code/scripts/ & python3 ...",
     "command": "python3 merge_photos.py --a ... --b ...",
     "warnings": ["检测到 cd ... & ..."]
   }
   ```
6. 原命令中的 `cd` 不再出现在 `argv_template`；`source_command` 保存完整原文。

### 3.5 安全边界

- 只有**开头**的 `cd` 被特殊处理；命令其余部分仍经过现有 shell 元字符检查。
- `cd` 路径必须存在且是目录；不允许 `cd -`、`cd` 无参数、`cd` 后接 `&&` 再跟另一个 `cd`（只允许一个前缀）。
- 不允许 `cd A && cmd | tee`：`cmd` 中的 `|` 仍被拒绝。
- 不把 `&` 传给子进程；执行时只使用 argv + cwd。

## 4. 方案 B：解释器 + 脚本识别

### 4.1 解释器集合

v0.1.1 建议支持：

| 解释器 | 识别方式 | 脚本位置 |
| --- | --- | --- |
| Python | `python`、`python3`、`python3.x` | 第一个非解释器选项的位置参数 |
| Bash | `bash` | 同上 |
| sh/zsh | `sh`、`zsh` | 同上 |
| Node | `node`、`nodejs` | 同上 |
| Ruby/Perl | `ruby`、`perl` | 同上 |

其他解释器（`php`、`deno` 等）可先走通用模式，后续按需增加。

### 4.2 脚本 token 的判定

对解释器命令，按顺序扫描：

1. 解释器自身选项：
   - Python：`-u`、`-B`、`-O`、`-OO`、`-s`、`-S`、`-E`、`-I`、`-q`、`-v`、`-b`、`-d` 等固定选项；
   - 带值解释器选项：`-W`、`-X`（值单独一个 token 或 `-W=...`）；
   - Python `-m module`：`-m` 与 module 作为脚本本体，固定；
   - Python `-c code`：`-c` 与 code 作为程序本体；v0.1.1 建议**固定**，不再当参数（见开放决策）；
   - Bash `-c code`、`-o option`、`-x/-e/-u` 等；
   - Node `-e/--eval`、`-r/--require` 等。
2. 第一个非选项 token = 脚本路径（或 `-m` 的 module / `-c` 的 code）。
3. 脚本路径作为 **literal** 写入模板，不生成参数。
4. 脚本之后的 token 进入参数解析。

### 4.3 脚本路径校验

- 如果脚本路径是相对路径：
  - 用 `suggested_cwd`（若存在）或导入页面的当前 cwd 解析；
  - 文件不存在时产生 warning（不阻止保存；可能部署后才存在）。
- 如果脚本路径以 `/` 开头：直接作为 literal。
- 如果解释器后没有脚本（如只有 `python3 --version`）：退回 generic，不强行识别。
- 脚本路径包含空格时必须用引号；`shlex` 已处理。

### 4.4 脚本参数解析

**阶段 A（最小修复，建议先做）**：

- 脚本路径固定后，剩余 token 复用现有 generic 规则：
  - `--a` 固定，`"/Volumes/.../照片导出2"` → 参数 `arg1`；
  - `--b` 固定，`"/Volumes/.../照片导出-2026"` → 参数 `arg2`。
- 用户在导入向导里把 `arg1`/`arg2` 改名为 `a`/`b`、类型改为 path。
- 这已经解决「脚本被当成参数」的核心问题。

**阶段 B（可选，同一版本或 v0.1.2）**：

- 对脚本后的参数做「选项-值」配对：
  - `--a value` → literal `--a` + 参数 key `a`，默认 value；
  - `--a=value` → literal `--a` + 参数 key `a`；
  - `-a value` → literal `-a` + 参数；
  - `--flag`（后面是另一个选项或结尾）→ 固定开关；
  - 裸位置参数 → `arg1...`。
- 值看起来像路径（以 `/`、`~`、`./`、`../` 开头）时，建议 `type=path`、`path_kind=any`；`must_exist` 默认 false（由用户确认）。
- 产生 warning：「已按『选项/值』配对推断脚本参数，请确认；如某选项是开关，请在导入页改为固定。」
- **前提**：导入向导需要支持「固定/参数」角色切换，否则误判无法纠正。角色切换也是当前 v0.1.0 的已知差异之一。
- 如果不在本版本做角色切换，阶段 B 不应自动配对，只保留 arg1/arg2，避免引入无法纠正的错误。

### 4.5 用户命令的预期结果

```bash
cd ~/code/scripts/ & python3 merge_photos.py \
  --a "/Volumes/My Passport/Pictures/照片导出2" \
  --b "/Volumes/My Passport/Pictures/照片导出-2026"
```

阶段 A 解析结果（已实现）：

- `suggested_cwd = /Users/liqiuliu/code/scripts`
- `recipe = python`
- `argv_template`：
  ```json
  [
    {"kind": "literal", "value": "merge_photos.py"},
    {"kind": "literal", "value": "--a"},
    {"kind": "param", "param_id": "p_..."},
    {"kind": "literal", "value": "--b"},
    {"kind": "param", "param_id": "p_..."}
  ]
  ```
- 参数：`arg1`（默认第一个路径）、`arg2`（默认第二个路径），类型自动推断为 path。
- `merge_photos.py` 不再出现在参数列表中。
- 如果仍使用 `&`，会得到上文所述的可操作错误；改成 `&&` 或 `;` 即可。

阶段 B 参数名：`a`、`b`，类型 `path`，默认值分别为两个路径。

### 4.6 启动器前缀：`uv run`

Python 项目常用 `uv run python script.py`。此时第一个 token 是 `uv`，现有解释器规则不会命中，`run`、`python`、脚本路径都会落入 generic 参数。

**识别规则**：

1. 可执行文件 basename 为 `uv`，且第二个 token 为 `run`。
2. 从第三个 token 开始扫描，找到第一个能通过 `_parse_interpreter` 的解释器 token。
3. 解释器 token 本身作为固定 literal；其前面的 `run` 和 uv 选项也整体固定。
4. 若候选解释器后面解析出的“脚本”本身又是一个解释器名，则跳过该候选。例如：
   - `uv run --python python3.13 python script.py`：跳过 `python3.13`，选中后面的 `python`；
   - `uv run --with python python script.py`：同样跳过 `--with` 的值，选中真正的 `python`。
5. 找不到解释器/脚本时回退 generic，并给出 warning。

**示例**：

```bash
uv run python scripts/fetch/fetch_daily.py
```

结果：

- `executable = "uv"`
- `recipe = "python"`
- 固定槽位：`run`、`python`、`scripts/fetch/fetch_daily.py`
- 参数：无
- 执行 argv：`["uv", "run", "python", "scripts/fetch/fetch_daily.py"]`

支持 `uv run --frozen python ...`、`uv run --with requests python ...`、`uv run --python 3.13 python ...`、`uv run python -m module`、`uv run -- python ...`。`uv run` 后不是解释器（如 `uv run pytest`）时按 generic 处理。

**限制**：

- `--directory`/`--project` 可能改变脚本相对路径，解析时给出 warning，工作目录仍需人工确认。
- 只识别 `uv run`，其他启动器后续按需增加。
- `python -c` 仍回退 generic；`python -m` 的模块固定。

### 4.7 用 `--help` 命名已有选项

**动机**：

`scripts/fetch/*.py` 是薄包装，选项定义在共享的 `scripts/tech_radar/cli.py`；只分析 wrapper 源码无法发现 `--source`、`--timeout` 等。`--help` 会沿 import 链执行 argparse，是选项、choices、metavar、描述的权威来源。

**交互**：

- 导入页 Step 1 增加复选框「读取 --help 识别参数」，**默认关闭**。
- 勾选后，解析 API 在执行常规解析后，用 `--help` 运行一次脚本，并把命令中**已经出现**的带值选项转成命名参数。
- 不新增命令中未出现的选项；`-v`/`--verbose` 等开关保持固定。
- 失败只产生 warning，不阻断导入；原解析结果仍可保存。

**流程**：

```text
POST /commands/parse {command, cwd?, introspect: true}
  → parse_with_fallback
  → 运行 <command> --help
  → parse_help_options
  → 用 help map 重新 parse_command
  → 返回带命名参数的解析结果
```

**选项命名**：

- key 优先取长选项名：`--source` → `source`，`--per-category` → `per_category`。
- choices → `select`；超时/次数/间隔等 → `number`；路径类 → `path`（`must_exist=false`）；其余 → `text`。
- 默认值取命令中的实际值。
- `--opt=value` 拆成固定 `--opt` + 参数，运行时使用 `--opt value` 形式。

**限制**：

- 只支持 Python 解释器脚本；shell/node help 后续按需支持。
- 只支持带值选项；开关固定。
- 可重复选项暂按单值处理：第一次参数化，后续固定 + warning。
- 只解析 argparse/click 风格的 `options:` 段；其他格式回退 warning。
- `--help` 会执行脚本启动代码，因此必须显式勾选；服务限制 cwd/脚本在允许根目录内，15 秒超时、128 KiB 输出上限、无 shell、进程组终止。

## 5. UI 与 API 变更

### 5.1 导入页面

- 解析成功后，如果返回 `suggested_cwd`：
  - 自动填入「工作目录」字段；
  - 显示 notes（cd 提取或项目根目录回退）。
- 解析结果中显示：
  - 固定脚本路径（`merge_photos.py`）作为一个 literal 槽位；
  - 参数卡片只包含脚本参数。
- Step 1 增加「读取 --help 识别参数」复选框（默认关闭）：
  - 勾选后请求带 `introspect=true`；
  - notes 显示识别结果；失败显示 warning，仍可保存；
  - 只命名命令中已有的带值选项，开关保持固定。
- 脚本名默认取脚本 basename（去扩展名），例如 `fetch_daily 任务`，而不是 `uv 任务`。
- 保存时 `source_command` 保留完整原文；执行使用提取后的 cwd 和 argv。

### 5.2 API

`POST /api/v1/commands/parse` 请求新增可选字段：

```json
{
  "command": "uv run python scripts/fetch/fetch_daily.py",
  "cwd": "/Users/liqiuliu/code/task_center",
  "introspect": true
}
```

- `cwd`：解析工作目录；省略时使用 `~`。
- `introspect`：是否读取脚本 `--help` 命名已有选项，默认 `false`。

响应新增字段：

```json
{
  "suggested_cwd": "/Users/liqiuliu/code/task_center",
  "original_command": "uv run python scripts/fetch/fetch_daily.py",
  "command": "uv run python scripts/fetch/fetch_daily.py",
  "executable": "uv",
  "script": "scripts/fetch/fetch_daily.py",
  "script_path": "/Users/liqiuliu/code/task_center/scripts/fetch/fetch_daily.py",
  "recipe": "python",
  "notes": ["脚本相对路径已按项目根目录解析"],
  "warnings": ["..."],
  "slots": [],
  "argv_template": [],
  "params": []
}
```

- 现有字段保持兼容；`suggested_cwd`、`script`、`script_path` 可为 `null`。
- `script` 是命令中的原始脚本 token；`script_path` 是按有效 cwd 解析后的绝对路径候选（不保证存在）。
- 不新增数据库字段；脚本的 `cwd` 使用现有列。
- `--help` 失败、跳过、超时都写入 `warnings`，HTTP 仍为 200；解析错误仍为 400 `invalid_command`。

### 5.3 错误与提示

| 情况 | 行为 |
| --- | --- |
| `cd` 路径不存在/不是目录 | 错误，提示检查路径 |
| `cd -` / `cd` 无参数 | 错误 |
| 开头 `cd` 后没有受支持的分隔符 | 错误，提示使用 `&&` 或工作目录字段 |
| `cd ... &` | 拒绝 + 修正提示 |
| 解释器后没有脚本 | warning，退回 generic |
| `uv run` 后不是解释器/没有脚本 | warning，退回 generic |
| 解释器未知选项 | 固定并 warning |
| 脚本路径不存在 | warning，允许保存（运行时 `spawn_error`） |
| API 传入的 `cwd` 不存在 | 400 `invalid_cwd` |
| 勾选 `--help` 但脚本/工作目录不在允许根目录 | warning，跳过识别，保留解析结果 |
| `--help` 超时/失败/没有 options 段 | warning，保留解析结果 |
| 命令已含 `--help` 或 `--` | warning，跳过识别 |
| 命令其余部分含 `|`/`>`/`$`/`*` | 仍拒绝 |

## 6. 测试计划

### 6.1 解析器单元测试

1. 用户原命令（`&`）→ `suggested_cwd` 正确；`merge_photos.py` 不在 params；warning 存在。
2. `cd ~/code/scripts/ && python3 ...` → 无 `&` warning；cwd 正确。
3. `cd ~/code/scripts/ ; python3 ...` → cwd 正确。
4. 带空格/引号的 cwd：`cd "/Users/me/My Scripts" && ...`。
5. `cd` 路径不存在 → 错误。
6. `cd` 后接管道 → 仍拒绝。
7. `python3 merge_photos.py --a X --b Y` → 脚本固定；参数为 arg1/arg2（阶段 A）。
8. `python3 -u merge_photos.py ...` → `-u` 固定，脚本固定。
9. `python3 -m merge_photos ...` → module 固定。
10. `python3 -c "..."` → 按开放决策处理（固定 code 或保留参数）。
11. `bash script.sh --x 1`、`node app.js --x 1` → 脚本固定。
12. `python3` 无脚本 → generic 回退。
13. 脚本路径不存在 → warning，可保存。
14. 回归：rsync 示例、generic 命令、shell 拒绝保持原行为。
15. 阶段 B（若实现）：`--a value` → key `a`；`--flag` → 固定；`--x=value` → key `x`。
16. `uv run python script.py`：脚本固定，`run`/`python` 为 literal。
17. `uv run --frozen`、`uv run --with requests`、`uv run --python python3.13`：选中正确解释器。
18. `uv run python -m module`：模块固定。
19. `uv run pytest`：回退 generic + warning。
20. `cd ... && uv run ...`：cwd 与脚本都正确。
21. 相对脚本在 project_root 存在：返回 `suggested_cwd=project_root`。
22. `--help` help 文本解析：choices、flag、短/长选项、续行、无 options 段。
23. 带 help map 的解析：`source` select、`timeout` number、`-v` 固定。
24. `--opt=value`、重复/未知/缺值选项的 warning 与固定回退。
25. API：`introspect=true` 成功；help 失败/超时/非 Python/越界时返回 200 + warning。

### 6.2 API/UI 测试

- 解析 API 返回 `suggested_cwd`，页面脚本把它填入 cwd。
- 保存后脚本 `cwd` 等于提取值。
- 运行脚本时 cwd 正确，脚本路径按相对路径解析成功。
- `cd ... &` 警告在页面可见。
- 勾选「读取 --help」后，命令中已有的 `--source`/`--timeout` 显示为命名参数。
- 未勾选时不执行 `--help`，仍按 argN 处理。
- `--help` 失败显示 warning，保存按钮仍可用。
- 原有导入/运行回归。

### 6.3 手工验收

用用户命令导入真实 `merge_photos.py`，确认：

- 工作目录自动填 `~/code/scripts`；
- `merge_photos.py` 显示为固定脚本路径；
- 两个路径成为参数；
- 运行成功或按脚本真实行为报错；
- 运行详情的 cwd/argv 正确。

### 6.4 `uv run` / `--help` 手工验收

1. 在 Task Center 项目根目录启动服务。
2. 导入 `uv run python scripts/fetch/fetch_daily.py`：
   - 工作目录自动填项目根目录；
   - `fetch_daily.py` 为固定脚本；
   - 勾选「读取 --help」后 notes 显示识别结果，参数为空（命令中没有选项）。
3. 导入 `uv run python scripts/fetch/fetch_hacker_news.py --timeout 20 -v` 并勾选 `--help`：
   - `timeout` 为 number，默认 20；
   - `-v` 保持固定；
   - 保存后 preview 为 `uv run python scripts/fetch/fetch_hacker_news.py --timeout 20 -v`。
4. 不勾选 `--help` 时，重复 2/3，确认仍可保存，参数退回 argN（只有带值选项时）。

## 7. 实施拆分

| 阶段 | 内容 | 依赖 | 工作量 |
| --- | --- | --- | --- |
| C1 | 开头 `cd` 提取、`suggested_cwd`、warning/错误 | ✅ 已实现 |
| C2 | 解释器识别、脚本路径固定、Python/bash/node 规则 | ✅ 已实现 |
| C3 | 导入页自动填 cwd、提示/警告展示 | ✅ 已实现 |
| C4 | 解析/API/页面测试、回归 | ✅ 40 tests（C1–C4） |
| C5 | 可选：选项值配对 + 角色切换 | 📝 待定；需先做角色切换 |
| C6 | `uv run` 启动器识别、相对脚本项目根目录回退 | ✅ 本次实现 |
| C7 | 可选 `--help` 参数命名（仅已有带值选项） | ✅ 本次实现 |

C1–C4、C6–C7 已覆盖用户当前问题；当前全量测试 **101 passed**（含技术雷达辅助工具）；C5 与 AI/Bash wrapper 的方案见文档 12。

## 8. 验收标准

- [x] `cd A && cmd`、`cd A ; cmd` 正常工作；cwd 自动填充。
- [x] `merge_photos.py` 是固定脚本，不出现在参数列表。
- [x] `--a`/`--b` 的值成为可编辑参数（arg1/arg2，可改名）。
- [x] 运行时 cwd 为 `~/code/scripts`，argv 不含 `cd`。
- [x] `cd A & cmd` 给出明确的修正提示。
- [x] `cd` 路径不存在时给出错误。
- [x] 其余 shell 元字符仍被拒绝。
- [x] rsync、generic、python 旧测试不回归。
- [x] UI 显示「已设置工作目录」。
- [x] `uv run python script.py` 中脚本固定，不再作为参数。
- [x] 相对脚本在项目根目录存在时，自动建议项目根目录为 cwd。
- [x] 勾选 `--help` 后，命令中已有的带值选项命名为参数并推断类型/choices。
- [x] `--help` 失败/超时/越界不阻断保存，只显示 warning。
- [x] 文档更新、测试计数更新。

## 9. 开放决策

| 问题 | 当前实现 | 后续 |
| --- | --- | --- |
| `cd ... &` | 拒绝并提示 | 保持 |
| 脚本路径 | 固定 literal，并提供 `script`/`script_path` 元数据 | 可考虑脚本路径参数化 |
| Python `-c` code | 回退 generic，code 为参数 | 如需，改为固定 |
| 选项值配对 | 无 help 时仍为 argN；有 help 时命名已有带值选项 | C5 + 角色切换 |
| 开关选项 | 固定 literal | 需要时做布尔参数/角色切换 |
| 可重复选项 | 首次参数化，后续固定 | 需要时新增 repeated-option 模板 |
| 未出现的选项 | 不自动添加 | 需要时做完整选项发现 |
| `uv run` 选项 | 前缀整体固定 | 其他启动器按需 |
| 新行分隔 `cd` | 不支持 | 按需 |
| 其他解释器 | Python/bash/sh/zsh/node | 按需增加 |
