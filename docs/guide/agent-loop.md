# M6 Agent 循环

M6 是可选的本地运行后端，默认使用 Python。选用 Rust 后，每个 Agent run 持有一个独立的状态机，整轮模式与群聊时间片共用同一套转换规则。一次只发出一个模型决定或一批工具。模型调用、命令、外部投递和写入都只执行一次实际流程。

## 启用与核对

在已有配置的 `agent_runtime` 下设置 `loop_backend`。下面给出与 M4、M5 配合的示例。三个后端分别选择，切换进程入口不会改变这些选项。

```yaml
agent_runtime:
  coordination_backend: rust
  plugin_backend: rust
  loop_backend: rust
```

- Python 入口需要配套的 wheel，嵌入式入口需要重建 `nahida-runtime`。二者使用 `AGENT_API_VERSION = 2`，支持批次停止和取消回执。显式选择 Rust 时，旧模块或缺少接口会在启动插件之前报错。未知的后端名会被拒绝。
- 在独立测试环境执行以下命令，使用临时配置和数据库。Linux 生产机沿用离线构建的宿主与监督器。
- 通过受保护的 `GET /api/coordination` 核对 `loop_backend`。值为 `python`、`rust` 或 `disabled`，最后一项表示当前未建立 Agent 循环。原有 `backend` 仍表示会话协调器。另用 `GET /api/plugin-catalog` 核对插件目录。

```sh
uv run --no-sync python scripts/build_exec_runtime.py --install
uv run --no-sync python scripts/build_m3_runtime.py --release --check --with-supervisor
uv run --no-sync nahida-bot doctor --runtime python --config-yaml ./test.yaml
uv run --no-sync nahida-bot doctor --runtime rust --config-yaml ./test.yaml
```

## 分工

| 工作 | Rust 负责 | Python 负责 |
| --- | --- | --- |
| 模型决策 | 群聊选择、步数、重新规划、重试名额、是否继续和终态 | asyncio 驱动、请求构建、策略、Provider、模型输出转换 |
| 输入预算 | 压缩次数、冷却、收益和停止原因 | 分词、前缀用量校正、受保护的工具对、摘要与本轮分页 |
| 工具批次 | 按可信并行标志划分读段和串行屏障，限制并发，按步数、位置和调用 ID 收取回执 | 冻结登记信息、复查权限、等待工具、保留原始结果并按调用顺序投影 |
| Cron | 根据可用名额和排除名单从到期候选中选取本轮任务 | 计算日程、容量和退避，维护占用记录，在同一个 SQLite 写事务内查询并条件认领，处理恢复及结算 |
| 后台子 Agent | FIFO 准入、取消和名额移交，按可信终态判断子任务结果 | 创建协程、执行策略和时限、记账与通知 |

群聊从对话选择转入任务时只退回本次选择占用的步数。请求被修订而丢弃的决策仍计入预算。只有明确完成且有非空回复的子任务会被记为成功。

同一 run 的 `call_id` 必须唯一。批内重复或复用较早步骤的 ID 时，两种后端都在工具授权前拒绝整批，保留旧回执，以 `duplicate_tool_call_id` 结束本轮。启用运行账本后可以查看对应的 `provider_anomaly`。已撤销且未派发的提案不占用 ID，新 run 可以使用相同 ID。工具自身的重试沿用原位置和 ID。

外部停止信号和会话任务的停止信号都能中断等待。停止后不再授予后续工具执行权，按原顺序补齐未派发调用的取消结果。已经发生的外部效果仍需核对。缺失、错位、过期或重复的回执不能启动下一次模型请求。

模型调用和工具调用沿用既有超时、重试策略及 M4 操作证据。模型循环完成、写入历史和渠道确认是三个不同的事实。使用第三方自定义 `run_stream` 的实现仍遵循其自身驱动。

## 离线验收

在匹配的虚拟环境中，先安装同一源码构建的 wheel。将 `NAHIDA_RUNTIME_PATH` 设为 release 宿主绝对路径，并设 `NAHIDA_REQUIRE_M6=1`，以运行包含重启的验收。

```sh
cargo test --manifest-path runtime/Cargo.toml --locked -p nahida-agent-core
uv run --no-sync pytest tests/test_m6_loop.py tests/test_m6_invariants.py tests/test_m6_runtime.py tests/test_performance_events.py tests/test_agent_run_store.py tests/test_parallel_tools.py
```

`test_m6_loop.py` 对比两个后端的输入消息、工具顺序、回执、压缩和终态。四个读取工具按全部 24 种顺序完成，再检查写入屏障和中途停止。`test_m6_runtime.py` 在同一个临时库上依次运行 wheel、嵌入式 Rust 循环和嵌入式 Python 循环。使用真实会话、插件工具和 SQLite 账本，模型由本地替身提供。

SDK 后台消费者、记忆后处理队列和桌面面板的异步刷新只继承应用级性能采集器。父请求的身份、附件、工具许可、期限和 trace 不随上下文传给后台任务。新采样可在[性能页](./runtime-performance.md)查看，旧记录不会补写。

## 回退

停止接收新工作并暂停 Cron 认领，排空当前任务和回执。核对 [M4 会话协调](./session-coordination.md) 的在途操作、待核对记录、原到期时间及 [M5 插件目录](./plugin-catalog.md) 的消费者。确认旧进程和写入者已退出后，只将 `loop_backend` 改为 `python`，用同版宿主重启并复核。M6 没有新增数据库迁移。保留现有主库与操作记录，结果不明的外部动作先对账，禁止通过换后端重派来验证。
