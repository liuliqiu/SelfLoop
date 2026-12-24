# SelfLoop 样例数据（全部为虚构示例）

本目录提供**不含任何真实个人数据**的样例，用于演示配置、捕获项与周期复盘 JSON 的形状。所有标题、正文、链接、日期、数值均为虚构（`example.invalid` 为保留的不可解析域名），不是真实健康/Garmin/技术雷达/个人记录。

| 文件 | 说明 |
| --- | --- |
| `self-loop.example.toml` | 最小示例配置（仅回环监听、`provider = "mock"`、禁用可选个人插件） |
| `plugins.toml` | `[plugins]` 配置片段示例（白名单/禁用/按插件配置） |
| `captures.json` | 样例捕获项（inbox）JSON，字段对齐 `Capture` API/服务输出 |
| `review.json` | 样例周期复盘（周）JSON，四栏 + intent + next_steps，全部虚构 |

## 用法（参考）

将样例配置复制为项目根的本机配置（被 `.gitignore` 忽略）后启动：

```bash
cp examples/self-loop.example.toml self-loop.local.toml
# 该示例配置只监听 127.0.0.1，AI 使用离线 mock provider。

# 创建首个管理员账号（首个人类账号自动为 admin）
uv run self-loop user create admin --password '换成你的强密码'

# 启动服务（可用 SELF_LOOP_CONFIG 指向复制的配置；旧名 TASK_CENTER_CONFIG 仍兼容）
SELF_LOOP_CONFIG=self-loop.local.toml uv run self-loop serve --no-open
```

`captures.json` / `review.json` 是参考样例，可通过 `/api/v1/captures`、`/api/v1/reviews*`（登录 + CSRF 或 Bearer token）录入你自己的内容，也可用于编写测试/fixture。不要把它们替换成真实个人数据再提交。

> 说明：仓库另含 `plugins/template/`（可复制的最小插件模板）与 `plugins/example/`（可加载示例插件，默认禁用），详见 [docs/plugins.md](../docs/plugins.md)。`samples/weekly-visuals/` 为可视化渲染示例图（合成指标数据）。
