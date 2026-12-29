# M4 会话协调、验收与回退

M4 把**谁可以开始下一次模型决策**与**谁可以执行一次动作**分开。工具等待时可以让另一位群友先得到回复；同一请求恢复时沿用原始账号、修订和期限。收到停止信号、工具结束、渠道确认、写入历史是不同的事实。

## 启动和核对

先在临时工作区验证，不要在运行中的服务上更新依赖或启动第二个消费者。下列是已有配置中的可选字段，不是完整配置：

```yaml
agent_runtime:
  coordination_backend: rust   # 默认 python，仅启动时选择
  max_session_tasks: 256       # 单个最终会话的在途任务，1–4096
  max_tool_invocations: 256    # 工具调用上限，1–65536
```

`--runtime` 选择 Python 或 Rust **进程入口**；`execution.runner_backend` 和 `execution.supervisor_backend` 选择命令执行方案。它们都不会自动开启 M4。Python 入口要求安装匹配的 wheel，Rust 入口要求重建带内建绑定的宿主。显式选择 M4 但缺少协调接口时启动失败，不会回落到另一套队列继续派发。

```sh
uv run --no-sync python scripts/build_exec_runtime.py --install
uv run --no-sync python scripts/build_m3_runtime.py --release --check --with-supervisor
uv run --no-sync nahida-bot doctor --runtime python --config-yaml ./test.yaml
uv run --no-sync nahida-bot doctor --runtime rust --config-yaml ./test.yaml
```

就绪后访问 `GET /api/coordination`。它沿用状态接口的认证，只返回计数与实际调度后端，不返回账号、会话标识、命令或对话内容。`durable_effects` 表示效果记录仍生效，回退后也可能为 `true`。`lanes` 为仍被引用的会话队列数，`queued_decisions` 不包括入站暂存的消息。`blocked_sessions` 指本次运行中因无法确认决策提交而停止发放新许可的会话。`dispatching` 与 `unknown` 分别是待回执与待核实的操作数，包含嵌套动作，不能作为用户请求总数。资源曲线和时延分解见[性能面板](./runtime-performance.md)。

## 哪些工作由谁处理

| 工作 | Rust 模式下的约束 |
| --- | --- |
| 会话调度 | 以最终会话键排队。整轮驱动从读历史持有至必要提交；原生群聊可以在工具、退避等边界让出。前台按账号轮转，恢复队列非空时最多连续两个前台机会，主动插话最后。 |
| 任务生命周期 | 同一任务恢复不创建新 run。旧宿主、已失效的修订和旧批次不能释放当前决策。`agent_wait` 使用独立的观察名额，超时只结束观察。附属任务随父任务结束，后台子任务独立，等待环会被拒绝。 |
| 工具与控制命令 | 继续使用现有授权策略。工具批次冻结注册代次、主体和参数，等待审批及写入后复核；同一对象重新注册也属于新代次。工具、命令、投递和 Cron 脚本分开核算，避免嵌套调用耗尽同一组名额。命令子进程的资源保护和隔离仍归执行器。 |
| 定时任务 | 操作键来自任务实例、计划字段和原定到期时间，而非认领时间。脚本明确未启动或纯 Agent 任务在会话准入时遇到容量上限，均释放认领，保留原到期时间和计数。已执行脚本后的 Agent 回退不适用。已确认的成功重认领只结算；结果未知暂停核对，不再发脚本，也不改走 Agent。脚本与允许的一次回退共用同一发生记录。 |
| 发送与入站 | 有稳定平台消息 ID 时，按渠道、传输层凭据实例和聊天区分重复入站。切换身份解析开关不会使原消息重新生效。未提供凭据实例时也核对历史版本使用的发送者键。入站 `routed` 仅说明已路由，不表示用户收到消息。以渠道回执为发送确认；子任务完成通知按原任务键防重复。没有稳定键的独立通知不按文本去重。 |
| 管理操作 | WebUI 和 WebAPI 受保护路由的 POST、PUT、PATCH、DELETE 在认证后登记。命令单独使用许可。只有处理函数正常返回才记录 `handler_returned`。 |
| Node | 请求绑定设备会话、凭据和能力，匹配请求 ID 后记录响应。桌面通知按账号和通知 ID 防重。定向单向事件的 `socket_write` 仅表示写入连接。 |
| 插件任务 | 通过 SDK 创建的后台任务在首次运行前核对插件代次，运行期间占用名额，结束或取消后释放。`admitted` 仅表示已准入，发送另计。 |

MCP 在调用中断时只为后续请求恢复连接。Milky 收到明确拒绝才可改用降级消息，丢失回执时不再追加投递。Cron 先核对已派发的操作，再执行迟到策略。没有可信完成终态的 Agent 不会被结算为成功。

会话重置时，正在准备的旧输入和等待渠道派发的旧回复一并失效。已进入渠道的操作仍以回执为准。回执遗失时，路由器记录投递异常，不再向同一聊天追加 Agent 执行失败通知。

启动恢复会区分明确未启动和缺失证据。存在匹配的 `unstarted` 记录时可释放遗留认领。没有执行证据的孤立脚本认领仍保持暂停。交互式命令如果明确在执行器启动前被拒绝，工具记录为 `confirmed / handler_failed`，表示已确认处理器返回了失败。其他结果不明的操作仍须对账。

### 管理端发送和写入

管理写入依赖 [FastAPI 的函数级依赖](https://fastapi.tiangolo.com/advanced/advanced-dependencies/#dependencies-with-yield-and-scope) 在响应前完成结算，要求 FastAPI 0.121.0 或更新版本。普通管理写入可选用 `Idempotency-Key`。已派发、未知、已确认以及同键改参统一返回 409，客户端应读取业务状态核实结果。认证失败不登记。没有提供键的独立操作按不同请求处理。

启用效果记录后，`POST /api/send` 支持 `Idempotency-Key` 请求头（1–256 个字符，不得全空白）。首次请求前由可信客户端生成，传输重试沿用同一个键、目标、会话和正文。重复的已确认请求返回原渠道 `message_id`，不再次发消息或通知观察者；可能不再返回原业务日志的 `delivery_id`。同键改参、正在派发或结果未知返回 409。未启用持久记录时显式要求幂等返回 503，不会假装支持。不要通过更换键来绕过待核对状态。

## 存储和异常恢复

主库从 32 增量升级到 33，只新增表与索引。启动本版本即执行迁移，即使仍选择 Python。`coordination_decisions` 按提交键、会话版本和任务修订核对；`coordination_turn_commits` 与同批历史和关键词在同一事务内提交；`coordination_effects` 记录意图、尝试和回执引用；`coordination_active_children` 仅标识本版登记的在途本地子任务。正文仍归原有历史仓库，协调表不存提示词、回复正文或脚本参数。

实例独占锁生效后、启动消费者前，未确认派发改为 `unknown`，已失去驱动的本版本地子任务改为 `lost`，不重放。旧任务、远端任务以及已有终态不据此改写。外部系统接受了请求但没有回执时，不能由超时推断失败，也不能由本地记录缺失推断未发送。**不承诺端到端恰好一次。** 决策、可见历史、工具调用和外部确认是分别提交的；没有分布式事务，也不恢复协程栈或尚在内存中的排队消息。

## 交接与回退检查表

1. 备份并验证数据库和配置，记录版本、插件、计划认领、待核对动作、执行器隔离名额。协调记录不会随着性能采样库自动轮转，需另行评估主库增长。
2. 停止接收新工作，等待现有任务收尾。确认旧进程、实例锁和端口已经释放，核实未决命令及外部回执，再启动下一实例。不在运行时同时开启两套调度器。
3. 核对健康、实际宿主、协调后端、未知动作和插件状态。若需退回，将**同一版本**配置改为 `coordination_backend: python`，在排空后重启；保留效果表。旧 M3.5 虽能读取原业务表，却不识别新的防重放记录，不能未经对账直接降级。不要用恢复旧快照重发消息。
4. 核验实际启用的特权插件。自建 Python 协程、直连网络客户端、插件自有重试和设备端处理都需要独立审查。SDK 的任务记录不覆盖这些内部操作。状态接口不提供强制重发或伪造成功的按钮。

## 本地复现

设置 `NAHIDA_REQUIRE_M4=1`、`NAHIDA_RUNTIME_PATH`（release 宿主的绝对路径），需要原生监督器时另设 `NAHIDA_SUPERVISOR_PATH`。在与构建相同的独立虚拟环境运行：

```sh
cargo test --locked --workspace --manifest-path runtime/Cargo.toml
cargo build --locked --manifest-path runtime/Cargo.toml -p nahida-session-core --example lane_replay
uv run --no-sync python -m pytest -o addopts= -q -ra runtime/session-core/tests/test_lane_parity.py tests/test_coordination_store.py tests/test_m4_sessions.py tests/test_m4_permits.py tests/test_m4_graph.py tests/test_m4_occurrence.py tests/test_m4_effects.py tests/test_m4_runtime.py
```

跨宿主用例启动临时回环服务，模拟渠道先把收到的内容写入独立文件再丢失回执。杀掉测试宿主后，换回 Python 直读同一临时库，核对渠道实际接收次数、原回执和 409，而非只检查应用日志。工作流显式要求 M4 产物；普通无原生构建的 Python 开发环境可以跳过依赖原生产物的用例。
