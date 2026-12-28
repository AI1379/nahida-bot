# M5 插件目录与 SDK

M5 将当前可用的插件名、回调引用、注册代次和调用权限交给 Rust。Python 继续解析清单、驱动 asyncio、运行插件和访问存储。可信插件仍然通过 `nahida_bot_sdk` 的 `Plugin`、装饰器和 `BotAPI` 工作。仓库内的 Echo 示例无需改动。

## 选择后端

在已有 YAML 的 `agent_runtime` 节中配置。以下片段同时打开 M4 和 M5，适用于已安装匹配原生模块的临时测试环境。

```yaml
agent_runtime:
  coordination_backend: rust
  plugin_backend: rust
  plugin_drain_seconds: 5
```

- `plugin_backend` 的默认值是 `python`。设置为 `rust` 后，这个实例中的所有受管插件共用一个 Rust 目录。
- `coordination_backend` 独立选择 [M4 会话调度与操作许可](./session-coordination.md)。`--runtime` 选择进程入口。命令执行池和监督器另有配置。任何一项都不会隐式开启另一项。
- `trusted_plugin_ids` 可指定允许在进程内加载的插件 ID 列表。省略时沿用运维方选择的内置包和 `plugin_paths`。空列表不允许导入任何插件。只从可信目录加载，按 ID 限制不能验证包内容或签名。
- 如插件清单声明 `runtimes.gateway.isolation: process`，当前构建会在导入前拒绝该入口。M5 本次交付覆盖可信的进程内后端。没有独立插件进程、RPC 服务或恶意代码沙箱。Node、Desktop 自有 facet 保留原有运行方式。

### 构建与诊断

在与测试宿主匹配的独立 Python 3.12 环境里执行。选择 Python 入口时需要 wheel，选择 Rust 入口时需要重建 `nahida-runtime`。两种入口都暴露同一份 PyO3 绑定，应用启动时核对 `PLUGIN_API_VERSION` 和所需接口。

```sh
uv sync --locked --python 3.12 --dev --group telegram
uv run --no-sync python scripts/build_exec_runtime.py --install
uv run --no-sync python scripts/build_m3_runtime.py --release --check --with-supervisor
uv run --no-sync nahida-bot doctor --runtime python --config-yaml ./test.yaml
uv run --no-sync nahida-bot doctor --runtime rust --config-yaml ./test.yaml
```

`doctor` 会列出插件清单、当前信任限制，以及通过源码静态扫描发现的内部导入、私有 API、任务创建和宿主服务引用。扫描不执行插件入口，不能推断动态导入或所有第三方依赖的行为。缺少绑定时，应安装匹配的产物或显式切回兼容后端。

## 生命周期

1. **发现与准备**。读取 `plugin.yaml`，核对宿主要求并分配代次。准备中的装饰器、`on_load` 和 `on_enable` 声明都留在 Python。此时允许必要的只读初始化。SDK 的后台任务在发布后才开始运行。
2. **发布**。Python 将声明规范化，生成元数据摘要和回调引用。Rust 以期望目录版本校验整批名称、别名、所有者和引用。发生冲突则撤销本次准备。外部事件、Webhook、Provider 的 Python 入口在调用时也必须通过当前代次检查。
3. **执行**。每个回调绑定插件代次、账号和工作修订。SDK 操作复查能力，返回时再核对句柄。工具必须返回文本，最大 4 MiB。服务和管理页面返回字典。未知工具异常向调用方提供错误码和追踪 ID。控制台日志可以按同一 ID 核查。
4. **停用**。先撤销路由与写入能力，然后取消和排空回调、定时器及消费者。取消请求发出后，尚未退出的回调继续占用名额。无法确认退出的插件标记为 `restart_required`，不会在同一进程内启动第二个实例。
5. **重载**。可并存准备的本地 Python 入口先在独立模块命名空间中检查候选版本。准备失败时保留旧实例。渠道、独占网络与子进程等入口需先停旧消费者，再启新代次。重载不支持改变插件 ID。

### 编写插件

- 用 `api.spawn_task` 和 `api.spawn_interval_task` 创建有所有者的任务。如果需要持有 asyncio Task，可使用 `nahida_bot_sdk.runtime.background_task(api, coro)`。后台工作不会隐式沿用触发用户的会话、附件或临时期限。使用显式业务键进行幂等写入。
- 服务调用保留发起插件和经认证的账号。调用方不能替换当前账号。嵌套服务在进入处理器和执行 SDK 操作时复查每一层调用方。等待环和超过深度限制的请求会被拒绝。
- 普通插件只能查询当前聊天的活动会话和本次请求的运行状态。内置群聊观察器还可以在合并消息的后台任务中查询运行状态。早报的定时读取要求该账号已开启订阅，且仅限配置的来源和当日查询。后台桌面投递须匹配发件箱里的账号、通知、目标和内容。
- 插件数据和密钥写入在取得 SQLite 写锁后及提交前复查权限。条件写入还会在读取旧值后复查，无需第二个普通工具名额。取消会回滚尚未提交的变更。若提交后丢失回执，应按原业务键读取并核对结果。
- 不要保存旧回调、跨代次使用管理对象，或访问 `RealBotAPI` 私有字段。知识库集合、Cron、执行器和媒体等通过受限操作访问。共享服务的寿命由宿主管理。
- MCP 发现的工具按目录版本成批注册。断开时先撤销路由，再关闭连接。丢失执行回执时不会自动重发工具调用。依赖库的会话和传输上下文由同一任务打开和关闭。

## 运行检查与回退

认证后读取 `GET /api/plugin-catalog`，同时核对 `GET /api/plugins` 的逐包状态和 `GET /api/coordination` 的待核对操作。目录接口使用 `Cache-Control: no-store`，不返回回调、账号、参数或凭据。

| 字段 | 含义 |
| --- | --- |
| `backend` | 当前实际生效的插件后端 |
| `version` | 目录快照版本，成功发布和撤销均会推进 |
| `active`、`preparing` | 活动和准备中的所有者数。宿主注册的服务也可能占一个所有者 |
| `entries`、`objects` | 可路由名称数和 Python 绑定对象数。命令别名共享对象 |
| `calls` | 尚未实际退出的回调数，包括正在收尾的已取消回调 |
| `restart_required` | 需要重启宿主才能安全恢复的插件数 |

切换前记录启用状态、未决动作和各入口的外部订阅，停止新工作并排空。确认旧进程、实例锁和消费者都已退出，再用相同版本将 `plugin_backend` 改回 `python` 启动。保留 M4 协调配置与 SQLite 033 操作记录。M5 没有新增主库迁移。不要靠重发外部操作来验证回退。
