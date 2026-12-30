# 纳西妲 V3 架构设计

> 设计草案 · 2026-12-20 修订 · 实施分支 `v3` 从 [v2 的 f978b4b](https://github.com/AI1379/nahida-bot/commit/f978b4b5e78dd49fb99ef1f7193dca436d1a1437) 分出，保留原草案基线 `aae9db4` 及历史复现链接。
>
> 2026-12-30 实施进度。M1 监督器、M2a 执行池、M3 进程宿主、[M4 会话协调](../guide/session-coordination.md)、[M5 可信插件目录](../guide/plugin-catalog.md)和 [M6 Agent 循环](../guide/agent-loop.md)可分别选择。M6 的 Rust 状态机在本地接管单步决策、批次、预算、终态、Cron 认领选择与后台子任务准入。Python 保留异步执行、策略、插件和 SQLite 事务。下文的独立插件宿主协议是后续可选设计，当前明确要求独立隔离的插件会在导入前被拒绝。

## 1. 决策摘要

**先迁移模块，再交接主进程。** 保留 `uv run nahida-bot start`、现有虚拟环境和 asyncio。先替换独立命令监督器，再由 Python 导入 PyO3 扩展，逐个使用纯 Rust 核心模块。这个组合可以独立发布。只有 Rust 嵌入 CPython 的兼容性、启停和回退验证通过，才考虑让 Rust 启动应用。

**核心逻辑只写一份。** 过渡期间由绑定层把 Python 参数转换成 Rust 值。调用方迁入 Rust 后直接调用同一核心，逐项删除过渡接口。长期目标是 Rust 持有调度、授权、资源归属和提交规则。仍需 Python 的部署保留 SDK、可信插件、Provider 和适配器，需要独立依赖或强制终止的组件另用进程宿主。

**先让关键行为能自动验收，再切换实现。** 第 4、5 节定义调用边界和兼容面，第 8 节给出可执行的测试设计，第 9 至 11 节规定何时接管、放行和回退。形式化验证仅保留为可选研究方向。

| 需要决定的事 | 建议 | 可以停下来的位置 |
| --- | --- | --- |
| 主进程 | M2a 由 Python 加载 Rust 扩展，M2b 离线验证 Rust 嵌入 Python，M3 才交接入口 | 可长期保留 Python 入口和已验收的 Rust 模块 |
| Python 的位置 | 前期由 Python 管理应用和事件循环，后期由 Rust 按部署需要承载一个 CPython 解释器 | 只有替换全部必需的 Python 依赖并通过整包测试，才能提供无 Python 部署 |
| 语言绑定 | PyO3 集中在边界层。迁移用的内部接口与插件 SDK 分开维护 | 旧调用方退出后清理过渡绑定，继续支持的 Python 插件仍使用原 SDK |
| 跨进程通信 | 私有 RPC 只服务独立宿主。单次命令监督、远程 Node 各自保留已有协议 | 仅运行可信内置插件的部署不启动插件 RPC 服务 |
| 主库 | 继续使用 SQLite，同一时刻只有一个主库写入服务 | 可以先由 Python 持有全部主库连接，Rust 通过领域操作提交 |
| 正确性 | 用类型和所有权约束状态，用属性测试、确定性回放、故障注入与平台集成测试检查行为 | 先冻结已知故障和核心规则。证明工具不进入默认构建、发布或运行依赖 |

当一次聊天和一次定时任务争用同一会话，V3 应能说明**谁先读到了哪一版历史，哪些动作已发生，谁有权提交下一版**。即使模型超时、插件重载或服务重启，这些问题也要有确定的答案，证据不足时要能明确回答“未知”。

### 1.1 设计范围

首版部署仍是一台主机、一个机器人实例和本地数据库，兼顾 Linux 的 systemd 用户服务与 Windows 本地运行。保留 YAML 与环境变量、现有会话 ID、聊天地址、插件包、WebUI 和 Desktop 的外部接口。现有 [Gateway-Node 协议](../architecture/gateway-node-protocol.md)继续承担远端通信。

本轮不引入分布式调度、通用工作流语言、额外消息中间件或新的向量库。模型、提示词、主动回复策略、记忆可见范围与授权模式的产品变更单独评审。迁移不能顺带启用插件、扩大权限、移动定时任务的到期时间或重算现有 embedding。

### 1.2 为什么先改这些边界

以下三项来自 `11bbd61` 的本地替身和临时数据库实验。它们是迁移时必须保留的回归场景。`aae9db4` 已包含[群聊时间片](./agent-time-slices.md)与[调度测试](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_session_slices.py)，群聊和私聊、原生循环和第三方适配器需要分别验收。

| v2 观察 | 代码路径 | V3 必须能检验的行为 |
| --- | --- | --- |
| 隔离唯一的执行名额，脚本启动 0 次，调度器选择 Agent 回退 1 次 | [准入拒绝](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/core/task_runtime/admission.py#L105-L117) → [字符串分类](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/scheduler/script_executor.py#L37-L41) → [回退](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/scheduler/service.py#L1003-L1026) | 新增拒绝原因时，所有调用方仍能区分“未派发”和“运行后失败” |
| 向真实 tracker 登记阻塞聊天，`main` Cron 已在同一 ID 进入并完成替身 Agent | [Router 登记](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/core/router.py#L1098-L1176)、[Cron 直接调用](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/scheduler/service.py#L1044-L1126)、[done 后落库](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/core/session_runner.py#L593-L609) | 所有入口共用会话调度，前一决定提交前下一决定不能以旧快照开始 |
| 让记忆 FTS 插入失败，另一连接所见的主表和索引行数在一次无关写入后从 (0, 0) 变为 (1, 0) | [记忆单条写入](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/db/repositories/sqlite_memory_repo.py#L666-L734)、[ensure_session](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/db/repositories/sqlite_memory_repo.py#L226-L238) | 一次领域写入独占完整事务，失败和取消都能结束事务 |

在 v2 桥接版先确认每个场景的当前结果，缺陷仍在的先修复，已经修复的保留防回归用例。调度语义沿用[统一任务运行时](./unified-task-runtime.md)中对工作、资源租约和停止的区分，群聊按最新时间片实现细化。

## 2. 目标架构与职责

### 2.1 进程和依赖方向

迁移过程中，同一段 Rust 逻辑有两种调用方式。以 ExecRunner 为例，M2a 由 PyO3 接收任务并把异步结果送回 Python，后续 Rust 调用方可以直接持有同一执行器。第 8.3 节的权限求交保留为纯函数试验。

```text
M2a  Python 主进程 · asyncio
     Python 调用方 → PyO3 扩展（.pyd / .so）→ Rust 领域函数

M3   Rust 主进程 · 嵌入 CPython
     原 Python 调用方 → 内建 PyO3 模块 → 同一 Rust 领域函数

M4+  Rust 主进程
     Rust 调用方 ────────────────────→ 同一 Rust 领域函数
     Python 插件 → SDK → 受限绑定 → Rust 领域操作（按需保留）
```

下图是 Rust 接管主要职责后、仍启用 Python 插件的目标部署。第 2.2 节列出最终分工，交接顺序见第 9 节。

```text
WebUI / Desktop / Node / 聊天平台
             │ REST · SSE · WebSocket · 渠道协议
             ▼
Rust 主进程 nahida-runtime
  ├─ CPython 主解释器 · asyncio
  │    Python SDK / 可信插件 / Provider / 渠道与 Gateway 适配
  │                      ⇅ PyO3 对象、回调与异步结果
  ├─ Rust 运行时 · Tokio
  │    会话与任务 / 操作授权 / 资源租约 / 插件目录 / 结果提交
  ├─ 存储接口 ── 单一写入服务 ── SQLite
  ├─ 可选私有管道 ── 独立 Python 宿主
  └─ 单次监督协议 ── 命令监督器 ── 脚本及其子进程
```

常规部署只需一个长期运行的主进程。`nahida-runtime` 在初始化 CPython 前注册内建绑定模块，可信 Python 代码与 Rust 共享进程寿命和故障范围。每个需要独立环境的包或信任组才额外启动宿主。模型生成的脚本始终走命令监督器，不导入主解释器。Desktop 的 Tauri 进程继续通过 Gateway-Node 工作。

Rust 内部采用模块化单体。`domain` 只接收值与显式事件，返回新状态和拟执行的动作。它不读取时钟、数据库、环境变量，也不依赖 Tokio 或 PyO3。`runtime` 持有目录、任务和事务，按已提交的决定执行 I/O，再送回事实。两者都能脱离 Python 构建和测试。扩展和嵌入入口复用同一套参数、错误与异步转换，只有嵌入入口的 `python-host` 负责初始化解释器。`exec-supervisor` 作为独立二进制构建。只有启用进程宿主时才需要插件传输适配器。

建议由 Tokio 驱动异步 I/O，每个会话只有一个负责推进状态的执行单元，空闲时可回收。共享额度由独立的准入器管理。任务通过有界队列发送命令和完成事件，等待网络时不锁住状态。阻塞数据库和进程采样工作放到专用执行线程或进程。`SessionId`、`RunId`、`OperationId` 使用不同类型。决策租约不能复制，完成或转入隔离必须消费原租约并检查代次。从 Python 返回的 ID 在两种模式下都要核对核心持有的记录。

例如模型给出“向群里发送消息”的建议，Rust 解析操作，绑定发起者、目标、权限和唯一操作 ID，记录发送意图，再让渠道执行。渠道返回消息 ID 或明确失败原因。模型说“已发送”只影响正文，不能替代渠道回执。测试时让模型声称发送成功、渠道却没有回执，投递状态仍须为未确认。

### 2.2 按当前模块划分

| v2 起点 | Rust 的最终职责 | Python 保留的职责 |
| --- | --- | --- |
| [Application](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/core/app.py#L167-L309)、`core/config*`、`core/tasks.py` | 启停顺序、宿主监督、配置版本、健康、任务归属 | YAML 兼容解析、编辑与插件配置校验，迁移期保留 CLI |
| [Router](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/core/router.py#L1055-L1240)、`message_batch`、`group_timeline` | 入站去重、请求快照、会话队列、取消与回复路由 | 平台载荷转换、提及和引用解析、群聊语义投影 |
| [SessionRunner](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/core/session_runner.py#L559-L621)、[AgentLoop](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/agent/loop.py#L355-L456) | 整轮生命周期、决策切换、工具顺序、步数与总预算、终态和提交 | 提示词、模型选择建议、上下文候选、摘要、多模态转换、回复文风 |
| [Provider](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/agent/providers/base.py#L107-L172)、`turn_budget`、`tool_output` | 请求额度、可见工具快照、原始结果的访问范围、压缩次数与停止条件 | 各厂商协议、计量解释、tokenizer、提示词实际序列化、模型连接 |
| [时间片与资源准入](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/core/task_runtime/slices.py)、`scheduler`、`agent/orchestration` | 准入、公平排队、时限、Cron 认领、父子等待、停止和回收 | 前期保留 croniter 时间计算与既有时区规则，返回下一计划候选 |
| [AuthorizationGate](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/identity/authorization.py#L1-L22)、`identity`、`tool_scope` | 认证主体、策略裁决、委托上限、敏感操作复核 | 渠道认证事实采集、风险模型建议、人物识别候选 |
| `agent/runtime`、`db`、`agent/memory`、`agent/storage` | 领域事务、会话与回执、可见性约束、版本和提交冲突 | 记忆提取、dreaming、分词、别名、检索排序、向量模型、文档导入 |
| `plugins/manager.py`、`api_bridge.py`、`tool_executor.py` | 生效目录、权限上限、所有者、代次、调用能力与配额 | 清单解析、装饰器、钩子、回调与服务实现。Rust 在导入前选择宿主 |
| `channels`、`gateway`、`voice`、`speech` | 认证后的会话绑定、操作许可、出站意图、投递审计 | REST/SSE、WebSocket、渠道协议、ASR/TTS、实时音频流及设备适配 |
| `exec_runner`、`exec_worker`、`exec_process`、`process_supervisor` | 资源准入与监督分离，命令进程树、常驻服务生命周期各自管理 | 兼容工具参数与输出渲染，独立脚本虚拟环境仍可使用 |

若同一个决定会影响多个调用方的权限、资源、持久化或外部副作用，把决定放在 Rust。若实现依赖快速变化的厂商 API、领域语料、Python 库或用户代码，把实现留在 Python。每个决定只有一个生效方，不能在两端各维护一套会随时间分叉的规则。

### 2.3 一次嵌入式工具调用

以 Milky 群聊触发、调用本地待办插件、最后回复原群为例。

1. 可信渠道适配器提交原消息 ID、群地址、平台账号、引用锚点和附件引用。Rust 校验渠道绑定和当前访问策略，生成独立的请求快照。观察消息与触发消息保持区别。
2. 同一会话正在做模型决策时只入队。轮到它后取决策租约，读已提交历史、当前规则版本和授权后的记忆片段。Python 组装上下文，不能靠提供另一个 `session_id` 扩大读取范围。
3. Rust 取得模型额度，向 Python 发一次模型请求。收到标准化的完整工具调用后释放模型额度，提交工具批次，让出决策机会。派发前核验目标和参数，通过 PyO3 将 `todo_add` 提交给 asyncio。
4. Python 处理器等待 `BotAPI.plugin_data_compare_and_set`。绑定从本次调用的受限句柄确定命名空间，把预期旧值和新值交给 Rust。存储端原子提交并唤醒原协程。这一步的语言绑定无需 JSON 序列化或插件 RPC，双方的事件循环都能接受取消。
5. 批次完成后重新竞争决策机会，刷新获准的公共时间线，下一次模型调用只得到预算内的本任务工具投影。Rust 记录回复意图，渠道负责平台分段、引用和发送，逐段返回实际投递情况。
6. 必要的输入、可回放 transcript、回执关联和终态提交后工作才结束。记忆提取以已提交 turn ID 和作用域版本为输入单独运行。后处理失败不覆盖已投递的事实。

若第 4 步已成功而第 5 步断线，待办仍然存在。恢复时查询该操作的结果，补全记录或提示投递不确定，不能再创建一次待办。

## 3. 运行时的状态与不变量

### 3.1 一个 ID 只回答一个问题

| 标识 | 含义与寿命 |
| --- | --- |
| `request_id` | 一次已接受的输入，排队和合批保留所有原始成员。按渠道、账号实例、聊天和稳定消息 ID 去重，不能以文本相同去重 |
| `session_id` | v2 历史键，按现有映射使用，不能从其字符串推断身份或权限。`chat_address`、`conversation_id`、`reply_route` 分开记录 |
| `task_id` / `run_id` | 用户可观察的逻辑任务 / 一次 Agent 循环。可调度工作 `WorkItem` 绑定任务及目标修订号，`slice_id` 标识一次模型决策机会。脚本成功时一个 Cron 任务可以完全没有 Agent run |
| `occurrence_id` | 一次 Cron 到期，绑定 job、计划版本和原定 UTC 时间，同一次重认领保持不变 |
| `call_id` / `operation_id` | 模型给出的工具配对键 / 核心给出的独立业务操作键。后者跨重试稳定，分段送达和嵌套写入各有子操作键 |
| `attempt_id` | 一次真正的派发尝试。队列拒绝没有执行尝试，已派发但启动证据丢失仍保留尝试 |
| `lease_id` / `epoch` | 本次资源占用 / 当前持有代次。旧持有者的迟到结果不能释放新租约或提交新版本 |
| `host_epoch` / `plugin_generation` | 宿主实例 / 插件启用代次。嵌入式绑定到本次启动，进程式绑定到本次握手。过期回调不能发起动作 |
| `invocation_id` / `rpc_id` / `trace_id` | 一次插件调用 / 独立宿主的一次传输往返 / 观测关联。三者都不授予权限，也不作为业务去重键 |

任务来源、等待关系和取消归属分别记录。`agent_spawn` 的后台任务有独立会话与期限，继承不扩大的授权上限。`agent_wait` 超时只结束观察。显式附属的工具随父 run 停止，后台任务由自己的停止请求、权限撤销或服务关闭处置。禁止持有某会话再同步等待必须取得同一会话的任务，拒绝跨任务等待环。

### 3.2 会话、任务与资源分别管理

**会话调度。** 所有影响会话历史或主 Agent 决策的入口经过同一个协调器，包括 Router、Cron、子 Agent、主动插话、命令和管理写入。`run` 包装 `run_stream` 时只登记一次。按最终解析的会话键分组，授予决策权与登记持有者在一个决策中完成。`ActiveRunTracker` 逐步变成只读视图。

- 排队时保存 [SessionContext](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/core/context.py#L12-L64) 中的认证主体、原消息、附件、投递锚点、来源、到期时间和规则版本。保留同群同发送者连续合批、原 FIFO 和 TTL。`steer`、命令和普通输入不混批。
- `main` 绑定现有活动会话，`named` 按共享名共用决策队列，`isolated` 按 job，`fresh` 按次。排队请求不随 `/new` 静默迁移。切换、清空与静音需要显式检查旧代次和当前目标。
- 观察消息可追加到带序号的独立入站记录。单次决策只看固定截止点的群时间线。影响历史投影的重置、压缩与更正使用会话版本条件提交。
- `done` 只说明模型循环结束。提交必要的输入、可见回复、工具配对及终态后结束工作。数据冲突先对账，绝不重新运行整轮来修复写失败。

**同一协调器支持两种调度粒度。** [v2 原生群聊](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/core/config.py#L468-L469) 默认开启时间片，[群聊 Cron 也能创建工作项](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/core/session_runner.py#L590-L611)。[第三方流式适配器](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/core/session_runner.py#L489-L494) 仍保留独占契约。迁移时按入口选择已验收的粒度，所有实现共用同一个会话持有者。

| 模式 | 独占范围 | 交出机会的条件 |
| --- | --- | --- |
| 整轮兼容 | 读取历史到整轮必要数据提交 | 旧入口尚未拆出安全暂停点时使用 |
| 协作时间片，原生群聊默认 | 一个会话同一时刻至多一项主 Agent 决策。持有至模型返回和短提交完成 | 工具批次与依赖、回复意图或终态决定已经登记，并且调度状态已提交 |

时间片按安全边界切换，无需抢占模型或保存 Python 协程栈。`READY` 工作才参加选择。附件下载、工具运行、重试退避、投递等待均可让出决策机会。准备阶段读的快照在正式发起模型决策前校验版本，过期就刷新。普通入站消息进入下一快照，目标修订、撤权、重置和取消则立即使旧决定失效。模型返回后与真正派发前都要核验。

一次工具批次提交后进入 `WAITING_TOOLS`，以工作 ID、目标版本、批次 ID 和调用 ID 归并回执。依赖齐全只唤醒一次。工作重新就绪时读获准的最新公共记录，把私有调用与结果成对放回原工作，其他群友看不到未配对的调用、私有附件或结果。时间片切换不重置期限、步数、分页引用、压缩保护、发起人和回复锚点。终态或中断才释放这些数据。已发出的动作保留回执，撤销后的旧结果不能自动投递。

沿用 [SessionLane](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/core/task_runtime/slices.py#L128-L189) 的公平策略，前台按账号轮转，若后台持续就绪，至多连续给新前台两次决策机会。主动插话最后选择。该参数独立于下面的资源公平权重。切换模式只允许在会话排空后进行。

**执行资源。** 工作贯穿整轮，模型、exec、MCP、渠道发送的额度只覆盖各自操作。等待工具时先归还模型额度，等待子任务时不能占住它需要的最后一个执行名额。跨会话可变资源另按 workspace、插件账号或文档集合分组，不能把会话决策串行误当作全局互斥。

延续 [v2 准入器](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/core/task_runtime/admission.py) 的交互、后台、维护 4∶2∶1 派发机会和同级按账号轮转。不同代次的子任务不能产生额外账号额度。限全局数、每账号数、排队字节与最长等待。沿用用户配置的运行上限、启动内存估算、宿主余量和运行采样策略。容量缩小时先停止发新租约，已有占用降到新上限再放行。

**期限与停止。** 根任务在协调器使用单调时钟计时，排队、执行与收尾消耗同一预算。附属调用取父剩余时间和自身上限的较小值，预留清理时间。收到 `/stop` 先禁止继续派发，再请求中断，排空回执并保存部分对话。控制请求有独立的有界处理能力。到期不能跳过清理，超出清理预算的资源转入隔离。

```text
决策   空闲 → 独占决策 → 提交中 → 空闲
                             ↘ 提交结果未知 → 查提交键 → 完成或暂停该会话

资源   可用 → 已授予 → 运行中 → 清理中 → 已确认释放
                    ↘ 未启动且已确认  ↘ 未确认 → 隔离 → 核实身份与退出 → 释放

任务   排队 → 已准入 → 执行或等待 → 收尾 → 终态
         ↘ 未启动结束        ↘ 停止请求 → 收尾
```

对一个已派发任务，停止请求、取消确认、外部效果和进程清理是四条独立事实。会话可以在保存“不确定”记录后结束，相关资源仍保留隔离，后续会产生冲突的动作需等对账。`Drop` 只作为本地兜底，不能作为异步清理已完成的证据。

### 3.3 结果类型与 Cron 决策

M2a 完整 ExecRunner 的接口、取消语义、认领结算和异常重启处理见[命令执行状态与 Cron 恢复](./execution-state.md)。首版复用现有认领字段，后续按需要增加第 7 节的计划发生记录。

将 [ExecResult](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/core/exec_runner.py#L40-L61) 的字符串和可空布尔组合改成互斥结果。第一层按有没有派发和启动证据区分，第二层记录原因。另存 `cleanup` 和 `effect` 两个维度。无法解码的新终态进入协议错误路径，根据派发记录保守判断，不默认为成功。

| 已知事实 | 核心结果示意 | `script_then_agent` 行为 |
| --- | --- | --- |
| 队列满、排队超时、启动前内存不足 | `NotStarted(Deferred)` | 释放 claim，在原迟到窗口内退避，不累计业务失败 |
| 所有名额隔离，`execution_unavailable` | `NotStarted(Unavailable)` | 立即结束此次等待，暂停密集重试并告警，按原到期时间退避或跳过 |
| 无权限、无效参数、确定未启动的配置错误 | `NotStarted(Denied / Invalid)` | 明确记录拒绝或配置错误，不能靠 Agent 改道执行 |
| 已启动、正常退出且回收完成 | `Started(Succeeded)` | 提交本次成功，无需调用 Agent |
| 已启动且明确失败 | `Started(Failed)` | 仅在原因允许、时间充足、效果已核对且策略允许时进入回退，携带已完成的效果 |
| 取消或关机 | `Cancelled / Interrupted`，保留阶段 | 不当成普通脚本失败，关闭中断不累计失败，不再派发回退 |
| 已派发但失联、清理未确认、远端可能已执行 | `Indeterminate` 或效果 `Unknown` | 保留证据，隔离相关资源或操作，禁止自动重放和替代执行 |

最后一行优先于一般退出码判断。例如命令退出码为 0 但无法确认进程树回收，仍须隔离。拒绝原因采用封闭枚举，消费方不得使用“其余都回退”分支。对 v2 的未知字符串由边界适配器统一降级。

### 3.4 Agent 循环的保留项

Rust 持有整轮权威状态，Python 每次处理一个有界请求。把 [动态参数字典](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/core/session_runner.py#L1222-L1277) 拆为不可变输入、历史快照和已授权工具目录，避免每步回传整个 Python 对象图。

1. **上下文。** Python 根据固定证据构造消息和分词估算，保留群聊快速回复、引用、多模态降级和工具回放。Rust 固定 Provider、模型、工具与提示版本。可复用前缀时发送版本引用和增量，缺失时重新传递授权快照。
2. **预算。** Provider 返回规范化 usage 并区分缓存读写。仅在前缀完全一致时沿用实测校正。保留 [CompactionGuard](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/agent/turn_budget.py#L43-L79) 的次数、过快回填与无收益停止规则。候选摘要不合格时本地裁剪，不能无限追加模型调用。
3. **工具。** 目录按批固定代次，逐项校验参数、授权与作用域。连续且明确可并行的只读调用有界并发，写操作为屏障，按原索引组装结果。重复 `call_id` 先作为协议异常拦截并保留诊断，不允许覆盖旧回执。该处比 [v2 的串行处理](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/agent/tool_batch.py) 更严格，需单独回放验证。
4. **结果。** 保留 [ToolOutputWindow](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/agent/tool_output.py) 的原始结果和预算投影之分。`read_tool_output` 只可读本 run 已授权的引用，结束时撤销。可回放结果按既有留存规则单独投影，临时句柄不写入长期记忆。
5. **终态。** 文本增量、工具开始、工具结束、模型循环结束和提交完成分别建模。保留 `completed / incomplete / failed / cancelled / unverified`，旧记录的缺失终态不能升格成功。保持 `NO_REPLY`、`HEARTBEAT_OK`、主动错误静默以及已投递中间发言的现有语义。

## 4. PyO3 扩展、嵌入与异步调用

### 4.1 选择进程边界

[PyO3 的两种构建方式](https://pyo3.rs/v0.27.2/building-and-distribution)对应两个独立的问题。第一步解决 Python 如何使用新模块，第二步验证 Rust 能否可靠地启动其余 Python 应用。

| 项目 | M2a · Python 导入 Rust 扩展 | M2b 试验、M3 启用 · Rust 嵌入 CPython |
| --- | --- | --- |
| 启动与依赖 | 继续用 uv 管理 `.venv`。将匹配平台和解释器的扩展 wheel 安装到该环境，由应用导入 | Rust 加载匹配的 CPython 动态库，注册同名内建模块，再按发布清单初始化解释器和模块搜索路径 |
| 事件循环 | 继续使用应用已有的 asyncio 循环。简单同步计算直接返回，耗时操作提供可等待接口 | Python 协程继续在主线程的 asyncio 循环运行，Rust 调度器使用 Tokio。跨线程转交任务时显式携带上下文 |
| 模块调用 | Python 侧定义小范围接口，扩展负责转换值和错误。原调用方持有尚未交接的状态 | Python 调用方可以沿用相同接口。迁入 Rust 的调用方直接调用核心，进程内只保留一份权威状态 |
| 应用与插件 | 沿用 Python 的 `Application`、`RealBotAPI` 和插件加载方式 | M3 先嵌入原应用，M5 再按插件包交接目录和 SDK 后端。插件继续从 `nahida_bot_sdk` 导入公开类型 |

**环境兼容要在运行时验收。** `PYO3_PYTHON` 用于选择构建时查询的解释器。嵌入时还要根据 [CPython 初始化配置](https://docs.python.org/3.12/c-api/init_config.html)核对动态库、标准库、`sys.prefix`、`sys.executable` 和实际导入路径。依赖通过锁文件在目标机创建或随发布包安装。现有 `ExecRunner` 和 `exec_env` 会用 `sys.executable` 启动 Python 子进程，必须验证它指向匹配的 Python 可执行文件，避免再次启动 Bot。模型脚本继续使用独立环境。

**本地验证范围。** Windows 上用 CPython 3.12.12 和 PyO3 0.27.2 做过一次隔离对照。扩展与嵌入两种方式使用同一份 uv 虚拟环境，115 个已安装包的名称及版本相同。两边都用 SDK 测试替身注册了真实 Echo 插件，在同一 asyncio 循环并发处理两个合成会话，并验证了上下文隔离、内存数据库初始化、`sqlite-vec` 加载和 Python 子进程启动。嵌入方式与普通 `uv run python -c` 相比少了隐式当前目录，测试显式指定插件目录。Rust 在该实验中同步调用 Python 并交回可等待对象，尚未验证 Tokio 跨线程调度、待办回写、Linux 嵌入或完整应用启停。

下表描述启用 Python 组件时的进程选择。

| 工作负载 | 优先位置 | 选择依据 |
| --- | --- | --- |
| 受信内置插件、普通渠道、Provider、上下文提供器 | 主解释器 | SDK 调用频繁，能配合取消，依赖与本机发布包兼容 |
| 依赖冲突、阻塞式原生库、需要独立重启或硬超时的插件 | 独立宿主 | 允许杀掉单独进程并核对在途操作，代价是序列化、背压与失联处理 |
| 来源未知的插件 | 默认不加载 | 由运维显式批准信任范围。仅当具备所需系统隔离能力时，才可在受限宿主运行 |
| 模型生成的脚本 | 单次命令监督器 | 不获得内建模块、BotAPI 或主进程环境 |
| Desktop、远端节点 | Gateway-Node | 保留原有配对、认证和设备侧许可 |

选择依据包含一次本机微基准。Windows、CPython 3.12.12、PyO3 0.27.2、Rust 1.93.1 Release，使用已预热的解释器或常驻 Python 子进程。Rust 传入 ID、模式及 ASCII 字符串，函数只回传 ID 和长度。每轮串行调用并计算中位耗时，表中取三轮中位耗时的中位数，单位为微秒。

| 字符串大小 | PyO3 直接调用 | 管道 JSON | PyO3 加跨线程 asyncio 调度 | 管道 JSON 加相同调度 |
| --- | ---: | ---: | ---: | ---: |
| 128 B | 0.2 | 17.0 | 50.4 | 73.9 |
| 16 KiB | 0.7 | 33.0 | 51.0 | 94.5 |
| 128 KiB | 4.2 | 138.0 | 55.5 | 201.3 |

每轮先预热 250 次，前两档各测 5,000 次，最后一档测 1,200 次。异步组均通过 `run_coroutine_threadsafe` 切入另一个线程的事件循环。该实验只反映一次调用的成本，没有覆盖 Tokio 桥接、并发、复杂对象、真实数据库和插件负载。选型时还必须测整个请求的延迟、内存、停机和恢复。**减少不必要的调度次数与减少序列化同样重要。** 同步读取用本地快照，批量查询一次提交，音频帧和流式文本聚合后传递。

### 4.2 解释器生命周期与线程归属

M2a 的解释器、信号和事件循环归 Python 启动入口管理。扩展复用现有解释器，在应用关闭时释放自己持有的任务和回调。原生扩展升级时排空并重启进程。M2b 和 M3 的嵌入入口按以下顺序工作。

1. **初始化。** 一个主进程只初始化一次 CPython，装入与发布包匹配的运行库、标准库和受控导入路径。在初始化前注册内建绑定模块。首版只支持常规带 GIL 的单解释器配置。插件不自行创建第二个常驻事件循环或覆盖进程信号处理。
2. **调度。** 主线程运行一个长期存活的 asyncio 循环，Tokio 工作线程运行 Rust 调度器。启动器统一将系统停止事件送入 Rust 控制入口，避免 CLI、Web 服务器和插件各自接管信号。已有异步服务提供可等待的启动与关闭入口，不能在已运行的 loop 内调用 `asyncio.run`。参考 [Python 线程与事件循环](https://docs.python.org/3.12/library/asyncio-dev.html)。
3. **交接。** `python-host` 集中维护 loop、Python 回调表与任务引用。跨线程提交使用线程安全调度，显式携带本次调用上下文。可评估 [pyo3-async-runtimes](https://docs.rs/pyo3-async-runtimes/latest/pyo3_async_runtimes/) 的 Future 转换与 `TaskLocals`。插件无需感知 Tokio，也无需为每次调用创建线程。
4. **释放。** 先关闭新调用入口，再排空及取消任务，等待最后的回执与存储确认，解除订阅并释放 Python 对象引用，最后停止 loop 并退出进程。Python 存储后端和回调所需的 Tokio 执行器保持可用直至排空结束。插件重载不销毁解释器。

**锁与所有权规则。** 只在提取参数、调度回调或转换返回值的短区间附着解释器。Rust 在等待锁、阻塞 I/O 或异步结果前释放 GIL。不得让 `Python<'py>`、借用的 Python 对象或未结束的可变借用跨越 `await`。不得持有 Rust 互斥锁、目录写锁或数据库事务进入插件代码。主事件循环不调用阻塞式 `Future.result()` 或 `block_on`。参考 [PyO3 的互斥与死锁说明](https://docs.rs/pyo3/latest/pyo3/marker/struct.Python.html)。

### 4.3 插件 SDK 的两条调用路径

以下是 M5 的插件调用方式。M2a 的扩展仅供应用内部调用，插件作者无需感知迁移中的模块位置。

```text
                              Python 插件
                                   │
                          nahida_bot_sdk.BotAPI
                       ┌───────────┴───────────┐
                    可信包                   独立包
               内建 PyO3 绑定             私有 RPC 代理
                       └───────────┬───────────┘
                         Rust 领域操作入口
                验证句柄 → 授权 → 准入 → 执行 → 回执
```

两种后端共享方法输入、错误类别、允许的效果与取消语义。Rust 领域类型不携带 Python 对象和传输帧。本地调用直接转换参数，没有握手和逐调用 JSON 编解码。独立宿主的可选协议见附录 A。

**Rust 调用 Python。** 调度器按已生效目录定位 `handler_ref`，创建绑定宿主实例、插件代次、工作修订、账号、能力上限、期限的调用记录。桥接层在 asyncio loop 中创建 Task，并在 `finally` 恢复上下文。返回值需通过结构、大小与用途检查。业务失败、未处理的 Python 异常、取消、超时和绑定错误分别映射。异常只公开稳定错误码和追踪标识，原始 traceback 不交给模型。

**Python 回调 Rust。** 给每个 handler 一个短期上下文句柄。插件可保留 Python 引用，核心每次仍核验记录是否有效。同步 getter 只读快照，异步 SDK 调用将必要数据转为 Rust 拥有的值，返回可等待对象。Rust 将完成通知投回原 loop，并核实原 Future 仍能接收结果。禁止暴露核心可变状态、数据库连接和任意调度器对象。

以创建本地待办为例，Rust 等待 `todo_add`，其内部又在等待核心执行条件写入。两条等待都释放执行线程。存储回调不能争用该工具已占据的最后一个工具名额。请求链上限、循环依赖检查和同会话自等待拒绝对两种后端一致。独立回调队列保留响应与取消容量，不能仅串行消费一个队列直至最外层返回。

### 4.4 取消、重载与故障范围

| 事件 | 核心动作 | 必须保留的证据 |
| --- | --- | --- |
| `/stop`、期限到达、插件停用 | 禁止新效果，通知 Python Task 与关联 Rust 操作停止，等待受限清理 | 请求取消、实际退出和资源回收分别记录。取消等待不等于撤销已提交的操作 |
| Python 回调吞掉取消或迟到 | 旧句柄失效，拒绝新的写入和投递，迟到回执交原操作对账 | 任务仍在执行时不能把额度归还或让同名新回调接管 |
| 协程异常或参数无法转换 | 完成一次失败记录，释放注册的等待者。区分派发前错误和有未知效果的失败 | 同一调用至多结算一次，不能按异常文案判断重试 |
| 内嵌循环失去进展、原生扩展崩溃 | Rust 控制端能响应时停派发并报告降级。不能确认恢复则由外层服务管理器重启整个实例 | 崩溃前持久化的操作意图与新启动代次，重启后先核对。禁止自动把同一写操作转发给另一后端 |
| 独立宿主失联 | 撤目录，单独重启该宿主，使用新代次注册 | 逐项核对该宿主所有在途操作，不能影响无关宿主的租约 |

嵌入式调用只承诺合作式取消。主线程阻塞或原生代码长期持有 GIL 时，Rust 侧不能保证 Python 清理逻辑得到调度。进程内监测也可能一起失效，需由外层服务监督。需要在固定期限内终止的任务应在启动前放到可单独终止的进程。

插件的停用与重新启用可以重建业务实例。对残留线程、模块级单例、无法安全重载的原生扩展，要求重启对应进程。[Python 的模块重载说明](https://docs.python.org/3.12/library/importlib.html)列出了旧引用和扩展模块重复初始化的限制。不得把删除模块缓存作为资源回收证据。

## 5. Python 插件与绑定

### 5.1 插件作者看到什么

保留 `nahida-bot-sdk`、`Plugin`、`BotAPI`、`plugin.yaml`、装饰器、异步 handler、`CommandResult` 和现有测试替身。目标是让 [Echo 插件](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/plugins/echo/nahida_plugin_echo/plugin.py) 在 v2、Python 加载 Rust 扩展、Rust 嵌入 Python 和独立宿主上使用同一份源码。M5 交接目录后，`@register_command("ping")` 将绑定方法保存在 Python 回调表中。Rust 目录登记名称、参数、所有者、代次和 `handler_ref`。注册一次，调用时按句柄分派。

插件作者只依赖 Python 包，不需要编译 Rust wheel，也不直接导入私有绑定。SDK 的公开模型、装饰器与测试替身在没有嵌入解释器时也可导入。宿主启动时显式注入后端。缺少绑定时应报告宿主配置错误，不能静默换后端、加载未批准的包或连接公开 Gateway。

| 用户操作 | 嵌入式行为 | 独立宿主行为 |
| --- | --- | --- |
| 同步读取当前账号和附件 | 读取本次调用的只读快照 | 使用启动调用时收到的同一份快照 |
| 等待存储、记忆或模型 | 绑定将 Rust 结果送回当前 asyncio 循环 | 代理将领域请求编码，按请求 ID 唤醒等待者 |
| 注册、禁用与重载 | 内建接口提交声明，清除回调引用和任务 | 提交同一声明，另有握手与断线撤销 |
| 插件之间调用服务 | 由核心检查调用方和被调用方，再分派 | 经过相同检查，跨进程时走私有连接 |

无论插件是否共处一个解释器，面向 SDK 的跨包服务调用都经过生效目录和身份校验。任意直接导入另一个包的内部服务不属于受支持的接口。

### 5.2 现有 SDK 的迁移清单

基线 [BotAPI](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida-bot-sdk/nahida_bot_sdk/api.py#L203-L893) 共 79 个方法和属性，45 个异步、34 个同步。表中列的是已有接口，目标处理方式是 V3 的提案。**同步方法只能执行有界的本地工作，不在 asyncio 线程里同步等待 Rust 或其他进程。**

| 接口族 | v2 名称 | V3 处理 |
| --- | --- | --- |
| 注册与订阅 | `on_event`、`subscribe`、`register_tool`、`unregister_tool`、`register_command`、`register_page_handler`、`register_plugin_service`、`register_channel`、`register_provider_type`、`register_webhook_endpoint` | Python 保存函数、类或实例，提交声明与句柄。返回的注销对象只操作所属代次 |
| 上下文与展示 | `register_desktop_surface_provider`、`unregister_desktop_surface_provider`、`request_desktop_surface_refresh`、`register_prompt_supplement`、`unregister_prompt_supplement`、`register_context_provider`、`register_status_provider`、`unregister_status_provider` | 句柄注册。刷新合并为脏标记，快照带版本。声明不能越过页面与 surface 所有权 |
| 本地运行 | `logger`、`spawn_task`、`cancel_task`、`spawn_interval_task` | 协程留在 Python，按插件与代次管理。核心只看到任务归属、取消进度与能力租期 |
| 只读快照 | `actor_account_key`、`get_current_attachments`、`get_active_session_id`、`get_session_run_status`、`list_commands`、`list_models`、`get_multimodal_image_fallback_model` | 从调用快照或订阅缓存读取，标明版本。不能用状态缓存做准入、鉴权或写入判断 |
| 活对象与路径 | `scheduler_service`、`get_media_store`、`get_document_store_manager`、`resolve_workspace_path`、`get_workspace_root` | 仅 v2 兼容层临时保留。即使同进程也不能长期借出对象。拆为具体的 Cron 操作、媒体引用、集合读写和受控文件接口 |
| 会话与模型 | `clear_session`、`start_new_session`、`get_session_info`、`complete_command_argument`、`query_provider_quota`、`set_session_model`、`llm_chat`、`run_subagent`、`update_runtime_settings`、`request_agent_response` | 异步领域操作。模型、子任务、主动插话都经核心准入。请求同会话续轮只允许排队 |
| 记忆与身份 | `identity_claim`、`identity_manage`、`memory_context`、`memory_browse`、`memory_get`、`memory_search`、`memory_store`、`memory_list_items`、`memory_update`、`memory_archive` | 带认证上下文的查询或事务操作，候选与已确认身份分开 |
| 历史与聊天 | `search_chat_history`、`recall_cross_chat`、`read_chat_history`、`search_chats`、`get_chat_names` | 核心先限定可用聊天集合，插件只能进一步缩小 |
| 数据与秘密 | `plugin_data_get`、`plugin_data_set`、`plugin_data_delete`、`plugin_data_list`、`plugin_data_compare_and_set`、`plugin_secret_get`、`plugin_secret_set`、`plugin_secret_delete` | 绑定当前插件命名空间，CAS 在存储端一次完成。密钥按显式权限单独传递，禁止进入模型和诊断 |
| 文件与附件 | `workspace_read`、`workspace_write`、`create_temp_file`、`cleanup_temp_files`、`cleanup_temp_attachment`、`resolve_current_attachment` | 用受限引用和到期清理约束文件访问，大对象按需读取。依赖本地临时文件的适配器使用宿主私有暂存区 |
| 事件与服务 | `send_message`、`record_session_event`、`record_message_delivery`、`call_plugin_service`、`collect_status_providers`、`publish_event` | 消息与事实分开。保留版本化服务、超时和订阅语义。自报投递记录不能充当可信渠道确认 |

在旧 SDK 上增加绑定适配层，保留 [RealBotAPI](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/plugins/api_bridge.py) 作为 v2 后端，默认接入 PyO3，另提供进程代理与统一测试替身。新 SDK 面向窄接口组织能力。需要最新状态的同步查询逐项补异步版本。缓存缺失禁止假装会话空闲，依赖强一致同步语义的插件留在旧宿主直至改造。

兼容检查还要扫描 `nahida_bot.*` 内部导入、对 `RealBotAPI` 私有属性的访问、泄漏的宿主可变对象、需要跨进程但不可序列化的参数和自行创建的后台线程。内置渠道目前还会导入 `MessageRouter`、媒体存储等内部类型。仅实现上述 79 项不足以宣称全部兼容。`doctor` 应列出每个包的可用模式、阻塞接口和替代方法，不能静默跳过插件。

### 5.3 发现、启停与动态更新

沿用[多运行时插件清单](../architecture/plugin-runtime-facets.md)。旧 `entrypoint` 继续映射到 `runtimes.gateway.entrypoint`。`gateway` 表示插件的服务端职责，具体由哪个进程运行交给部署策略。未声明服务端入口的包不导入 Python。保留 `pre-agent`、`post-agent` 时序和 [PluginManager](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/plugins/manager.py#L436-L528) 的钩子次序。

1. **发现。** 可信加载器解析清单，核心绑定允许的包、信任域、版本与权限上限，分配代次。未受信任的包不能先在可信进程里导入再分类。
2. **准备。** 宿主收集装饰器和 `on_load`、`on_enable` 产生的声明。同步注册先在本地检查并暂存，定时协程、消息消费与外部订阅在激活屏障后才放行。需要在启动钩子中直接产生效果的旧插件须改造。
3. **发布。** 核心一次校验所有者、名称冲突、工具参数、管理员要求、并行属性、页面与订阅范围。整批确认后发布目录版本，失败则撤销暂存项。动态 MCP 工具变更走同一增量协议，带期望目录版本和显式异步确认。同步注册返回只表示本地收录。
4. **调用。** 批次固定目录版本。变更时旧批次不能按同名工具重新绑定另一个 handler。撤权或停用后未派发调用返回不可用，已派发调用只允许完成受限收尾。
5. **停止。** 先停止新路由、撤销新动作能力、停止定时器，再有界排空或取消，调用 `on_disable` 和 `on_unload`，清除句柄和临时资源。重复停用幂等。独立宿主失联或嵌入实例停止时，核心主动撤销对应目录。
6. **重载。** 新代次准备就绪后再切换。对轮询、定时提醒、Webhook 和独占渠道连接，必须先确认旧实例停止消费。无法确认时暂停该入口，不能启动第二个消费者。回退也分配新代次。嵌入式仅对通过清理测试的插件支持进程内重载，其他包走受控进程重启。

[EventBus](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/core/events.py#L149-L163) 当前有串行和并发两个阶段。迁移时核心顺序处理需要影响路由的规则，再并发通知观察者。原本依赖同步顺序的处理器改成显式请求和有界回复。通知带事件 ID 与序号，丢失可合并的状态通知后拉取全量快照。可靠的写操作不能依赖一次尽力而为的广播。

### 5.4 用哪些插件验证

| 顺序 | 实例 | 必须通过的场景 |
| --- | --- | --- |
| 1 | `echo-plugin` | 源码不变，命令、别名、引用回复、停用后无回调 |
| 2 | `todo`、`calendar`、`daily-brief`、`notification-router` | [本地待办条件写入](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/plugins/todo/service.py#L35-L69)、账号隔离、版本化服务、桌面刷新。保留业务 `operation_id` 与 revision，不能用 RPC ID 替换。CalDAV 另测远端结果未知 |
| 3 | `conversation_joiner`、`mcp` | 上下文提供、主动插话、动态工具注册、断线撤销、重入和取消。旧群观察不能附到新请求 |
| 4 | `knowledge_base`、`builtin-commands` | 去掉 manager 和 scheduler 实例依赖。迁移 KB 集合接口、媒体缓存、工作区、Cron 与内置特权工具 |
| 5 | Milky、Telegram、GitHub 等渠道与 `nahida.pomodoro` | 单一入站消费者、白名单、Webhook、附件、真实渠道回执契约，保留 Desktop 本地 facet 和页面权限 |

同一 `plugin_id` 只有一个生效代次。迁移和回退先排空旧调用、记录未决操作、撤销旧注册，再发布新代次。服务、工具、Webhook 和定时任务一起交接，避免新旧宿主各执行一次。

## 6. 身份、配置与信任边界

### 6.1 谁能代表谁

一个操作至少同时涉及认证账号、目标聊天或工作区、插件身份和当前工作的权限上限。`Person` 关联用于身份与记忆语义，不能自动获得关联账号的管理员资格。插件参数、模型参数、转发消息和旧会话字符串都不能覆盖可信入口的事实。

- **聊天与 Node。** 只有分配了对应入口的可信宿主可提交该渠道事实。保留账号、设备、凭据和来源地址的独立绑定。Desktop 上的本地许可继续生效。WebUI 管理动作经操作者认证和页面所有权校验，不能作为普通 Agent 工具调用。
- **Cron 与后台任务。** 保存创建者和原始授权上下文，在实际执行前按当前策略、渠道白名单和撤权记录复核。后台插件调用 `call_plugin_service` 时给出的账号只能选择预先授权的 owner。没有有效 owner 的请求不能冒用最近一次聊天的身份。
- **委托。** 可用能力取当前目录、运维批准范围、插件声明、父任务上限、当前请求限制和最新策略的交集，再扣除拒绝项。声明是上限，不能让插件自授管理员能力。`None` 与空集合含义不同，见第 8 节。`ContextVar` 只为 Python 调用提供本地视图，每次 handler 退出都重置。
- **动作与可见性。** 保留 `standard / relaxed / unsafe` 的配置含义和审查路径，迁移不改变所选模式。跨聊天原始历史继续依据 `chat_domains` 与具体授权。长期记忆的来源、主体、敏感度和可迁移性仍独立判定，见[记忆作用域与授权](./memory-soft-scope-and-authz.md)。在向模型或插件暴露材料前完成过滤。
- **撤销。** 收到有效撤销后，核心使相关调用上下文失效。排队、时间片恢复、重试和最终派发都重新检查目标与能力。已交到外部的请求只能尝试取消和对账。不能承诺撤回已经送达的消息。

### 6.2 宿主分级

| 类别 | 可见内容 | 限制 |
| --- | --- | --- |
| Rust 核心 | 权威状态、必要的持久化与策略 | 仅向绑定层导出受限操作。核心领域模块不导入 Python |
| 主进程内的可信插件、渠道与 Provider | 经 PyO3 传入的调用快照与各自所需配置 | 同进程代码属于受信计算基。批准前评估原生依赖、线程、阻塞、取消与重载。插件不能自选嵌入 |
| 独立适配或插件宿主 | 单包或显式信任组的环境、配置与资源引用 | 可独立升级和重启。承载低信任代码需另配操作系统身份、目录和网络限制 |
| 模型生成的脚本 | 本次允许的输入、工作目录与输出通道 | 不授予插件绑定、主库、宿主凭据和其他任务的目录 |

句柄校验只约束经 SDK 发起的操作。嵌入的任意 Python 和原生代码与核心共享地址空间和进程权限，不能依靠 PyO3 限制恶意代码。进程拆分可以缩小崩溃影响范围。同账号、同文件权限下的 Python 进程仍可能直接读取宿主文件，不能把进程边界宣传成恶意插件沙箱。保留[现有执行保护的限制](../guide/exec-resource-limits.md)和 [Linux 隔离独立设计](./linux-execution-isolation.md)。命令监督器原型不附带新增系统权限。若某项能力要求硬隔离，后端不可用时不降级到未隔离执行。

### 6.3 配置只有一份生效快照

前期由 v2 读取 YAML、环境插值、插件扩展字段与已存凭据。只向 Rust 交付校验后的必要字段、秘密引用和 `config_revision`。主进程切换后，由可信引导程序继续负责兼容解析，Rust 校验全局约束并发布版本。按宿主和插件投递最少配置，防止意外泄漏。同一进程内不存在强制的秘密隔离。缺失、显式清除、继承、空集合必须分开编码。

非安全配置在下一轮或显式重启后生效，具体字段声明生效时机。权限缩小、禁用和吊销尽快生效，运行中的工作不因重载获得额外能力。候选配置验证失败时保留原快照，管理界面显示未生效原因。不能把完整配置、环境变量、原始提示词或凭据塞进日志、差分样例或握手。

## 7. 持久化、恢复与切库

### 7.1 谁写数据库

基线 [DatabaseEngine](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/db/engine.py#L572-L695) 的迁移清单有 32 项。旧部署记录中的版本号不能代表待迁机器，部署前读取每个文件的 `schema_version`、实际列、索引、触发器和扩展能力。SQLite 的 [WAL 允许读写并行，但同一时刻只能有一个写者](https://www.sqlite.org/wal.html)。V3 额外规定每个物理库只有一个写入服务负责事务、迁移和关闭。

迁移期让受信 Python 存储模块继续独占主库。切换入口后模块随解释器嵌入，使用独立存储队列，保留单一写入者。Rust 经受信存储接口发起 `commit_decision`、`commit_turn`、`claim_occurrence`、`record_effect`、`apply_memory_changes` 等完整操作。禁止传输任意 SQL，持有事务期间不能等待模型、网络、插件回调或再次进入核心。存储接口不向普通插件开放。迁移前还要清点 [Cron 仓储](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/scheduler/repository.py)、[后台任务](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/agent/orchestration/sqlite_task_store.py)、用量记录、Gateway 管理写入、CLI 和知识库直接 SQL。

| 数据 | 复用的 v2 结构 | 需要补的约束 |
| --- | --- | --- |
| 会话与历史 | `sessions`、`active_sessions`、`memory_turns`、`memory_keywords` | 同事务校验会话代次、预期版本与幂等提交键。原输入只入库一次 |
| 运行证据 | `agent_runs`、`agent_run_events`、`agent_execution_receipts`、`transcript_json` | 复用现有 run 内序号和调用唯一键，必要提交与可丢诊断分离 |
| 调度与出站 | `cron_jobs`、`background_tasks`、`message_deliveries` | 区分计划发生、认领、动作意图和投递回执，逐段去重 |
| 记忆与身份 | `memory_items`、`memory_item_fts`、`memory_revision`、身份表 | 主行、FTS 与相应版本变化一起提交。后台计算按证据 ID 与版本条件应用 |
| 插件与凭据 | `plugin_data`、`plugin_secrets`、`provider_credentials`、`node_tokens` | 保留命名空间、CAS、原有格式与访问范围，不随迁移重新发放凭据 |

[RunRecorder](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/agent/runtime/recorder.py#L116-L140) 当前部分追加失败只记警告，不能据“没查到事件”认定操作从未发生。先增加以下逻辑记录，能复用旧表就复用。DDL 和迁移版本在实施时按实际基线分配。

- **会话提交记录**包含会话代次、工作 ID、修订号、决策序号、预期历史版本、已提交版本和结果引用。用稳定提交键去重，旧写入者即使迟到也无法越过版本检查。
- **操作记录**以作用域和 `operation_id` 唯一，保存目标、参数指纹、尝试、派发阶段、效果、清理状态与外部回执引用。相同键不同请求拒绝复用。涉及敏感材料只保留必要摘要和受控引用。
- **计划发生记录**按 job、计划版本和原到期时间唯一。旧进程的 claim 过期只能重新取得协调权，不能据此推断脚本、发送或外部写入尚未发生。

### 7.2 一次行动的提交点

1. **决定提交。** 在短事务里验证代次与工作修订，记录下一步决定、操作意图和批次归属。失败就不派发。纯本地写可在同一事务完成去重、修改和结果保存。
2. **动作派发。** 取得资源，在执行前复核权限和期限，以条件更新将一次尝试标记为即将派发，再进行外部 I/O。此处到收到确认之间崩溃都可能产生不确定结果。
3. **确认提交。** 条件写入启动事实、可信回执、分段送达和清理结果。流式中间消息也逐段有自己的意图与确认。确认丢失时优先按外部 ID 查询，不能对无去重能力的平台承诺恰好一次。
4. **结束提交。** 将实际可见内容、工具配对、终态与待处理证据关联，完成必要版本更新。后台固化、向量更新和 UI 通知消费已提交的引用。跨库工作以可重复处理的任务衔接，不承诺多个 SQLite 文件共同原子提交。

写事务由一个执行单元从开始持有到结束。调用方取消后，先确定提交是否已经发生，尚未提交则回滚，再允许下一次写入。回滚失败时隔离连接。存储服务重启后按提交键查询，绑定回调或 RPC 超时都不能导致二次写入。对外效果无法核实时把操作暴露给管理端核对，避免无限挂住无关会话。

### 7.3 兼容 KB 与迁移期间的回退

[DocumentStoreManager](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/agent/storage/manager.py#L16-L42) 有主库共存和按集合分库两种布局。主库共存时 KB 的 SQL 必须经过主库服务，不能让 Python 在 Rust 接管后继续直写。已拆出的集合可以长期由 Python 独占。保留现有分词、双粒度词表、实体别名、FTS 权重、向量维数和混合排序。用离线副本比对文档数、FTS/向量覆盖与固定探针的排名。

主库交接前验证两套驱动对 FTS5、sqlite-vec、时间戳、JSON、空值、触发器和事务取消的兼容性。任一必要扩展不兼容就保持 Python 写入服务，不在同一发布中强行拆库或重建索引。

正常切换采用“先扩展、后切换、最后清理”。先让桥接版识别新旧记录，新增结构必须可忽略或可兼容读取。排空写入，停旧迁移器并确认连接都关闭，再由新服务独占打开。记录写入代次，防止旧进程重新接管。回退到能识别新记录的桥接版，保留切换后写入。只有发生不可兼容变更或数据损坏时才考虑恢复快照，并先核对切换之后的写入和对外动作。

## 8. 正确性保障与自动化测试

**每条高风险规则都要能回答三个问题。** 哪段代码负责阻止错误，测试如何观察违规，生产出错后如何重现。优先让非法状态无法构造，在系统边界核验动态事实，最后用独立证据检查组合行为。测试夹具不能直接调用被测代码来计算自己的预期值。

### 8.1 先把约束放进接口

| 约束位置 | 具体做法 | 自动检查 |
| --- | --- | --- |
| Rust 类型与模块 | 私有化租约构造器。`release`、`quarantine` 消费同一不可复制的持有者，隔离记录只接受对应代次的清理证据。结果枚举穷尽匹配 | 编译失败样例覆盖重复消费、错用会话 ID、绕过构造器。新增结果变体时必须更新 Cron 与工具适配器 |
| Python 与 PyO3 边界 | SDK 提供类型标注。把 `Any` 限于适配层，输入和返回值校验类型、长度、缺省与空值。只向 Python 交付受限句柄 | 同一套正反样例按阶段覆盖 Python 替身、实际扩展、真实嵌入和启用的独立宿主。非法输入必须在效果发生前被拒绝 |
| 状态转换 | 时间、随机源、ID 和执行结果作为输入。每次转换记录旧版本、决定、新版本与待执行动作 | 对照独立的小型参考模型，检查每一步，不等到任务结束才检查 |
| 资源与存储 | 租约、作用域和事务有明确持有者。`Drop` 只处理可同步释放的本地对象。异步清理和外部投递需要显式确认 | 真数据库、第二连接、真实子进程和可编排的外部服务替身分别核对效果 |

运行时检查不能因关闭调试断言而消失。授权失败、过期代次和未知效果要返回有类型的拒绝或待核验结果。检测到重复归还、版本倒退等内部矛盾时，暂停相关资源或会话，记录诊断并对账，不能悄悄把计数修回有效范围。

### 8.2 关键不变量与验收证据

下表是拟议的首批验收清单。编号用于在测试名、失败记录和发布报告之间定位同一条规则。最后一列指向现有回归起点，仍需补齐跨模块场景。

| 编号 | 每次转换后应成立的性质 | 如何制造错误并判断 | v2 起点 |
| --- | --- | --- | --- |
| S1 决策独占 | 同一会话同一时刻最多一个有效主决策。过期的工作修订不得派发新动作 | 暂停模型响应，插入 `main` Cron、`/steer` 或 `/new`。记录决策区间、模型输入版本及真实调用次数 | [时间片](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_session_slices.py)、[请求边界](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_pending_request_boundaries.py) |
| S2 进展与归属 | 工具等待时其他人能决策，恢复后仍使用原账号、锚点与剩余预算 | A 等待长工具，B 发言。B 的输入无 A 私有工具块，A 恢复时只见获准的新事件。持续就绪的恢复队列不被连续新任务饿死 | [会话](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_session_runner.py)、[身份上下文](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_turn_identity_context.py) |
| A1 授权收窄 | 子权限恰好等于父权限与本次申请的可见交集，派发时还受最新策略约束 | 枚举允许、拒绝和缺省。排队后撤权、注册同名工具或伪造 owner，记录拒绝且副作用次数为零 | [委托](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_delegated_tools.py)、[授权](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_authorization_modes.py) |
| R1 资源守恒 | 固定容量下，可用数 + 正常占用数 + 隔离数 = 容量。每一代租约最多释放一次 | 交错授予和取消，重复回执，旧 PID 被复用，延迟清理。用独立集合核算在途租约，未确认的不能再借出 | [执行准入](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_execution_admission.py)、[进程树](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_process_tree.py) |
| C1 执行分类 | 未启动的资源拒绝不会触发 Agent 回退。关机中断不计入业务失败 | 隔离最后一个名额，提交脚本任务。断言脚本和 Agent 调用均为零，释放 claim、原计划不漂移、失败计数不变 | [Cron](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_scheduler.py)、[执行集成](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_exec_integration.py) |
| B1 工具批次 | 同批结果一一配对，完整批次至多唤醒一次。取消后不跨越写屏障 | 四个只读工具按全部 24 个顺序完成，另注入重复、缺失和取消。检查原调用顺序、终态、额度和唤醒次数 | [并行工具](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_parallel_tools.py)、[回放](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_transcript_replay.py) |
| D1 事务 | 记忆主表、FTS、修订变化同时可见或同时回滚。无关写入不能提交遗留事务 | 第二条语句失败或取消后执行无关写入，用独立连接和重开后的库比对三者 | [记忆](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_memory.py)、[后台处理](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_memory_postprocess.py) |
| D2 外部效果 | 同一操作的已确认效果不再次执行，结果未知不得伪造成功或盲重放 | 让平台替身收到消息后丢失确认，重启再查。比对平台实际接收清单、意图与回执，不能只查 Bot 日志 | [行动回执](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_action_receipts.py)、[投递](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_agent_orchestration_delivery.py) |
| P1 插件代次 | 同一插件只有一个生效代次。撤销后遗留回调不能访问新实例或获得新授权 | 等待中停用再启用、同名替换、交错两个账号。核对 handler、定时器、订阅与插件数据命名空间 | [管理器](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_plugin_manager.py)、[SDK](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_sdk_testing.py) |
| T1 模型输入 | 跨时间片不重置步数、压缩次数与工具引用范围。前缀改变时取消用量校正 | 反复填满上下文、跨 run 读分页、工具协议异常。检查请求字节、配对顺序、预算和实际退出原因 | [预算](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_turn_budget.py)、[上下文](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/tests/test_agent_context.py) |

### 8.3 小范围穷举，大范围做属性测试

以 [ToolScope.narrow](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/core/tool_scope.py#L8-L25) 为例，`None` 表示该层不额外限制，空允许集明确拒绝所有工具。授权断言应同时防止错误放行和错误拒绝。

```text
U = {read, send, exec}
可见(S) = U 中满足以下条件的每个工具 t
          (S.allow 为 None 或 t 在 S.allow 内) 且 t 不在 S.deny 内
预期 = 可见(父作用域) ∩ 可见(申请作用域)
实际 = 可见(父作用域.narrow(申请作用域))
```

**已做的有限对照。** 对 `aae9db4` 的 Python 函数，每层允许集有 8 个子集加 `None` 共 9 种，拒绝集有 8 种。两层共 `72 × 72 = 5,184` 个组合，实际与逐工具判定的预期相符。另在内存里计算三个故意错误的对照结果，确认这组样例能识别什么。

| 错误实现的行为 | 与预期不同的组合数 |
| --- | ---: |
| 子请求显式空允许集被解释为 `None` | 206 |
| 两层可见集取并集后再扣除双方拒绝项 | 1,690 |
| 对所有请求一律拒绝 | 1,096 |

这组 Python 穷举已在 `v3` 纳入 `tests/test_delegated_tools.py`。它只比较固定目录中三个名字的可见性。输入解析、目录换代、动态撤权、同名不同所有者和真实调用方身份仍需各自的测试。若 M2a 选用该函数试点，让 Python、Rust 直接调用和扩展调用都与上面的独立判定对照。

对更多工具、多层委托和并发事件，建议用 [Hypothesis 状态测试](https://hypothesis.readthedocs.io/en/latest/stateful.html) 与 [proptest](https://proptest-rs.github.io/proptest/proptest/index.html) 产生序列。先组合申请、授予、撤权、超时、隔离、确认和重复确认，再缩减失败序列。既生成合法路径，也生成乱序回执等外部异常。每步检查返回值、允许的动作、在途集合和持久结果。缩减后保存具体事件与初始状态，不能只保存随机种子。

### 8.4 确定性回放与并发测试

建议在 `tests/fixtures/runtime/` 保存带版本的最小场景。一个场景包含初始配置和状态、按顺序注入的事实、可控暂停点、必须和禁止发生的动作、最终存储断言。使用合成账号和内容。模型、渠道、MCP 与文件系统由可计数的替身驱动。测试时钟控制截止时间与退避，日历时钟单独处理时区与夏令时。每次授权与派发均可暂停，以便在中间插入撤销或取消。

下面是一条拟议夹具。A、B 共用一个群聊会话，A 的只读批次只有一次恢复机会。

```json
{
  "schema": 1,
  "case": "S2-B1-resume-once",
  "initial": {"session": "group-1", "mode": "sliced", "clock_ms": 0, "task_budget_ms": 300000, "tool_budget_ms": 240000},
  "events": [
    ["accept", "A", "msg-1"],
    ["model_returns_tools", "A", ["c1", "c2"]],
    ["accept", "B", "msg-2"],
    ["model_returns_text", "B", "ok"],
    ["complete", "A", "c2"],
    ["complete", "A", "c2"],
    ["advance_ms", 180000],
    ["complete", "A", "c1"],
    ["model_returns_text", "A", "done"]
  ],
  "expect": {
    "decisions": ["A", "B", "A"],
    "calls_started": {"c1": 1, "c2": 1},
    "resumes": {"A": 1},
    "replay_order": ["c1", "c2"],
    "private_calls_visible_to_B": [],
    "max_decision_holders": 1
  }
}
```

该例指定任务和工具预算都长于 180 秒，模型响应事件只有在对应请求发出后才可交付。切换到整轮模式时，B 的响应须等 A 结束才交付。若在 `c1` 完成前取消 A，另一个夹具要求无后续模型决策、原调用有收尾证据、没有第二条公开回复。对截止时刻的前一刻、同一刻和后一刻分别排程，明确决定何时生效。

**回放方法。** 每轮只推进到下一可观察事件，用屏障释放指定的请求或完成回调。无可运行步骤而期望仍未满足时，打印等待图、租约持有者和第一处分歧。真实时间只作测试看门狗，禁止靠固定 sleep 猜测顺序。将实际事件导出为可读记录，比较身份、目标、决策顺序、工具参数、投递次数、可见历史和终态。随机 ID 和墙钟可归一化，但要保留等值关系和先后顺序。独立并发操作按因果约束比较，避免把任意完成顺序写死。

**迁移差分。** 用同一输入依次驱动 v2 桥接版和 Rust，分别写入重置后的临时库。先核对不变量，再比较结果。预期差异必须附原缺陷、期望值和针对性测试。真实调度压力另跑多线程和双平台测试，防止单线程模拟隐藏锁与唤醒问题。

**已做的批次对照。** 对 [v2 的 execute_tool_batch](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/agent/tool_batch.py) 使用四个可并行的只读替身，等全部启动后，以事件屏障依次放行。24 种完成顺序中，每个调用均恰好执行一次，返回列表都按原始顺序排列。这个检查只覆盖批处理函数。重复回执、取消与整批只唤醒一次仍由 B1 的调度层用例验收。

### 8.5 PyO3 与插件兼容测试

先在纯 Python 基线上固定结果。M2a 在干净虚拟环境中安装实际 wheel，用原 CLI 和 SDK 验证已迁模块。M2b 另起真实 Rust 可执行文件初始化解释器，复跑相同场景并覆盖启动与关闭。扩展和嵌入分别出具结果，独立宿主按启用情况另测。可能阻塞、崩溃或污染模块缓存的用例各起一次隔离测试进程，由外层超时并收集退出状态。

| 实验 | 通过条件 |
| --- | --- |
| 从 Python 调用首个 Rust 模块，升级后再回退 | Python 参考实现、Rust 直接调用、已安装扩展三者分别满足独立预期。模块缺失、版本不符时在接流量前报错，回退后用原发布包启动成功 |
| 对照两种入口的解释器与子进程 | 记录解释器版本、依赖清单、模块来源和搜索路径差异。用临时库验证原生扩展，以 `sys.executable` 启动无副作用的 Python 子进程，并确认未重复启动 Bot |
| Echo 从加载到停用，待办处理器向核心回调 CAS | 无需改插件源码。仅一个普通工具额度时仍能完成嵌套写入，未阻塞 loop，只有一次业务变化 |
| 两个账号同时进同一个 handler，中途抛异常、取消和派生后台任务 | `ContextVar` 恢复，旧句柄不可复用，后台任务没有意外继承请求凭据或临时 deadline |
| 同时让 Rust 取消、Python 完成、目录换代 | Future 不被重复完成，旧结果只可对账。没有新动作、泄漏的等待者和未观察的异常 |
| 插件停用、重载和异常启动反复执行 | 注册数、存活任务、引用、线程和句柄在排空后回到基线。不能清理的包被标记为需要进程重启 |
| 嵌入式循环阻塞或测试进程异常退出 | 外层监督器能识别失去进展，按整实例恢复。已写意图保留，不自动重派未知操作 |
| 独立宿主被终止、输出污染、旧代次回调 | 无关宿主仍能服务，撤销范围正确，重启后旧请求不能执行 |
| 缺失运行库、错误 Python 小版本、导入路径污染或原生依赖不兼容 | 预检或启动明确失败，报告包和原因。未接通真实渠道，未偷偷改用其他信任模式 |

### 8.6 在提交边界注入故障

| 中断位置 | 怎样观察 | 允许结果 |
| --- | --- | --- |
| 记忆主表已写，FTS 尚未写 | 在真实临时 SQLite 库注入失败与取消，待写入单元完成收尾，再做无关写入 | 第二连接和重开后的主表、索引、修订号都保持写前状态 |
| 事务已提交，绑定回调尚未送达 | 丢弃完成通知，按原提交键重查 | 返回原成功结果，业务行、修订和回执不再新增 |
| 操作意图已落库，派发确认缺失 | 在派发标记前后分别终止测试进程，保留独立执行端日志 | 可证未派发时允许恢复排队。已进入不确定窗口则核对或暂停 |
| 渠道接收第一个分段后断线 | 替身记录分段和接收次数，重启调度器 | 已确认分段不重发，未知分段不能伪造成功 |
| 监督器退出，子进程尚存或身份不可查 | 无副作用进程树夹具，独立观察 PID 与创建时间及管道关闭 | 未确认名额保持隔离，核实后至多归还一次。全部隔离时同时检查 C1 |

同一操作键但不同参数应当冲突。相同键、相同参数、两个并发提交只能产生一次业务变化。测试要区分“失败发生在提交前”和“成功已经持久化但调用者没有收到回复”。模拟异常不能代替直接中止测试进程后的恢复演练。

### 8.7 协议健壮性与模型质量

- **模糊测试。** 对插件参数、Provider 工具调用、流式分片、附件引用和独立宿主解码器投入畸形、截断、重复、超长与深度边界输入。约束内存和处理时间，检查无进程崩溃、无未经授权的写入。可用 [cargo-fuzz](https://rust-fuzz.github.io/book/cargo-fuzz.html) 持续扩充 Rust 解析语料，最小失败输入回到普通回归。
- **确定性模型协议。** 固定 Provider 响应，检查预算、历史裁剪、原始工具配对、推理签名、跨用户隔离、静默哨兵、失败回复和已送达文本投影。故障回退和上下文压缩不得突破次数上限。
- **业务效果。** 用冻结的合成对话与脱敏检索探针对比 KB 命中、记忆归属、主动插话与错误打断。在独立评估中记录模型版本、语料、参数和样本量。网络模型的措辞变化不阻断离线 CI。任何越权、私有上下文泄漏或重复动作都按确定性缺陷处理，不能用平均质量分抵消。

### 8.8 可选研究方向

生产路径以类型、运行时校验和自动化测试为准。**不设证明覆盖率，不要求开发者安装验证器，不将证明结果作为 M0–M7 的交付条件。** 对规则稳定、故障代价高、测试仍难覆盖的纯函数，可另行评估 [Verus](https://verus-lang.github.io/verus/guide/verus-guarantees.html) 的源码契约、[Kani](https://model-checking.github.io/kani/) 的有界反例搜索或 [Lean](https://lean-lang.org/doc/reference/latest/Elaboration-and-Compilation/) 的独立规范。研究要说明究竟检查了什么模型、输入范围和假设。若没有比第 8.3 节的穷举或第 8.4 节的回放多发现有价值的问题，就保留测试，停止扩大验证范围。

## 9. 从 v2 逐步迁移

保留 M0–M7 编号，将 M2 拆为可独立交付的扩展阶段 M2a 和隔离的嵌入试验 M2b。先让现有 Python 应用使用 Rust 模块，再评估切换启动入口的收益。**一个决定的所有入口一起切换，一个在途任务只归一个实现负责。** 生产副作用只执行一次，影子版本消费记录的输入与回执。切换前后均不能让同一主库出现两个写入者，也不能让聊天和共用会话的 Cron 使用互不知情的调度器。

### 9.1 每一步接管什么

| 阶段 | 落地范围与唯一生效方 | 退出条件 | 失败时回到哪里 |
| --- | --- | --- | --- |
| M0 · v2 行为基线 | Python 继续持有全部决定。补齐第 1 节三个回归、参考模型、可控时间与回放夹具 | S1、C1、D1 同时覆盖正反路径。原生群聊和兼容独占各有预期结果 | 回退独立变更，保留回归用例与已确认修复 |
| M1 · Rust 监督器 | 仅替换命令监督进程。Python `ExecRunner` 仍负责全局队列、内存准入和隔离名额 | 两端消费同一组监督样例。R1、C1 在 Linux 与 Windows 通过 | 排空后下次启动选择 Python 监督器，核对未确认的占用 |
| M2a · Python 加载 Rust 扩展 | Python 保留 CLI、asyncio、插件和主库。逐个把边界清楚的计算交给 Rust，由 PyO3 扩展提供内部接口 | 每个模块分别通过独立预期、差分回放、实际 wheel 安装、异常及回退测试。确认所有调用方使用同一实现 | 排空后恢复上一套 Python 应用与匹配依赖，保留已通过验证的其他模块 |
| M2b · Rust 嵌入试验 | 服务继续由 Python 启动。隔离程序加载 CPython、同一 Rust 核心、真实 SDK、Echo 和本地待办，离线回放候选决定 | 第 8.5 节嵌入用例通过。与 M2a 对比跨平台发布、异步取消、故障恢复和资源开销，评审是否值得切换启动入口 | 停止试验，继续使用 M2a |
| M3 · Rust 启动入口 | Rust 控制进程、Tokio 和解释器启停，嵌入 M2a 的应用。已迁模块继续使用原 Rust 实现，调度、插件目录和主库仍归 Python | 完整启停、部分启动失败、进程崩溃、重启和配置兼容通过。入口只启动一组消费者 | 排空并停整个实例，恢复 M2a 的 Python 入口、扩展和配套环境 |
| M3.5 · 性能基线 | 宿主、执行器、监督器分别标记。通过 WebUI Performance 页查看跨重启采样和分段耗时，离线按 A/B/C/D 固定命令对比。不改变任何决策权 | 同一临时主库切换 Python/Rust 后能比较两个实例；能区分无数据、采样丢失和真实零值；低磁盘不影响业务；无消息正文进入指标库 | `performance.enabled=false` 后重启，独立历史库不参与主库迁移 |
| M4 · Rust 协调与授权 | Rust 接管会话决策、父子关系、取消、授权和额度。Python 保留 Agent 驱动、插件处理器、Cron 时间计算、主库服务 | S1、S2、A1、R1、C1、D2 在所有入口通过，旧 tracker 不再发放同类额度 | 排空并对账，关闭 Rust 准入，以 M3 兼容版恢复唯一协调器 |
| M5 · 插件目录与 SDK | Rust 接管唯一生效目录，可信包按组切换到 PyO3 后端。独立宿主只在需要时启用 | P1、SDK 对照、插件矩阵和启用的隔离模式故障测试通过 | 撤销新代次，恢复兼容绑定。不能满足隔离要求的包保持停用 |
| M6 · Rust Agent 循环 | Rust 接管单步决定、批次、预算、终态、Cron 认领和后台任务。Python 保留 Provider、策略、工具以及存储实现 | B1、T1 及跨入口场景回放通过。比较投递与提交证据，确认没有额外模型调用 | 排空后回 M5 的 Python 驱动，保留同一 Rust 协调器 |
| M7 · 可选主库交接 | 在离线副本验证全部仓储，再一次性交接主库连接、迁移权与写入代次。独立知识集合可留给 Python | D1、D2、存储兼容、故障矩阵、恢复及回退演练全部通过，实测维护成本下降 | 关闭新写入者，核实最新提交键与 schema，再启动兼容的 Python 存储服务 |

**M1、M2a 和 M6 都可以长期运行。** 如果嵌入收益不足，继续在 Python 主进程下迁移合适的模块即可。若 Python 存储服务稳定、开销很小，M7 可以不做。

### 9.2 前两次交付的具体切面

**M0 固定 v2 可观察行为并纠正已确认缺陷。**

- [SessionRunner](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/core/session_runner.py#L559-L611) 接收冻结请求。复用 `WorkItem`、`SliceDriver` 和 `SessionLane` 的安全暂停点。覆盖群聊、私聊、Cron、子 Agent、第三方流适配器和 Gateway。保留 `/tasks`、`/stop`、`/steer` 定向控制和长任务静默行为。
- [exec_runner.py](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/core/exec_runner.py#L104-L180) 区分拒绝、派发与已启动。让 `scheduler/script_executor`、`scheduler/service`、`plugins/builtin/commands` 共享同一个结果分类器。加上所有名额隔离时不得回退的跨模块测试。
- [db/engine.py](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/db/engine.py#L598-L665) 提供统一写事务边界，将 `sqlite_memory_repo` 的单条与批量写入对齐。保留真实 FTS 和第二个连接的故障验证，不能仅检查 mock 调用。
- 记录小型脱敏回放集，固定时钟、模型返回、工具输出与外部回执。每个行为差异注明原缺陷、预期新行为、对应测试。第一阶段无必要更改生产表结构。

**M1 只增加一个可替换执行文件。**

1. 从现有进程协议冻结样例，覆盖 `command / cwd / env / timeout / limits`、输出截断、启动事实、停止原因、峰值 RSS、清理证据和进程身份列表。保留当前请求上限、清理等待与错误码映射。脚本 stdin、日志和监督响应严格分开。M1 仍保留 Python 客户端所用的 `cleanup_confirmed` 与 `kill_descendants`，分别用于延迟回收复查和监督器关闭超时的兜底，不能直接删除整个 `exec_process.py`。
2. Windows 以 Job 与树退出验证为验收对象，Linux 以独立进程组、后代、管道和父进程失联为验收对象。保留 [PID 与创建时间复查](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/nahida_bot/core/exec_process.py#L31-L46)，区分观察失败和确认退出。监督器崩溃时不能仅凭其 PID 消失就认定命令已被清理。
3. 两种后端只在隔离目录对无副作用夹具分别执行。生产配置在启动时选择一个已通过自检的后端。缺少需要的保护能力就标记 exec 不可用。命令一旦交给监督进程，不能因为连接失败换另一个后端再执行。
4. 两端记录启动与整次调用分位耗时、监督器自身峰值内存、取消到确认回收用时，以及现场部署和恢复步骤。先决定是否保留这个二进制，再投入常驻 Rust 协调器。

### 9.3 M2 到 M6 的交接纪律

**M2a 首先交付完整 ExecRunner。** Rust 进程内执行器由工具和定时任务共享，独立的 M1 进程仍只监督一条命令。Python 保留发起身份、权限、Cron 计划与数据库结算。`ToolScope.narrow` 的 5,184 组对照继续作为独立验证材料。各小步可单独测试，只有最后一步切换实际执行权。

| 小步 | 交付与验证 |
| --- | --- |
| M2a.0 | 独立核心与 PyO3 绑定，Windows / Linux 构建并安装实际 wheel，预检接口版本 |
| M2a.1 | 执行状态、停止来源、结果分类与租约处置。对照 240 组归一化事实和协议夹具 |
| M2a.2 | 应用级公平队列、每账号和全局上限、启动内存预算、隔离与延迟回收 |
| M2a.3 | Rust 监督器客户端，独立控制管道、限长双流、取消、期限与有界清理 |
| M2a.4 | Python 薄适配、原生取消、Cron 条件结算与恢复。验证双后端、故障注入与排空回退 |

启动时选择一个执行器。对照测试只使用合成命令，运行中出错禁止换实现重跑。长期保留独立监督进程，无需新增常驻 daemon。

**M2b 验证嵌入是否值得。** 独立测试程序复用目标发布包的解释器、路径和原生依赖。先跑 SDK 真实回调，再做有界压力、阻塞和强制退出试验。候选 Rust 调度器只接收合成或脱敏输入，不发凭据、原始对话、写权限或真实网络请求。比较时固定到达顺序和完成次序，记录首个分歧。

**M3 只切进程入口。** 将 Python 的启动、服务和关闭拆成可等待的操作，使用已经启动的主事件循环。以同名内建模块承接尚有 Python 调用方的接口，核实模块来源，避免同时加载磁盘扩展并创建第二份状态。此时真实插件请求仍走 `RealBotAPI`。通过完整发布包启动测试后才让已有渠道接收输入。切回旧版本前先停止整个新进程，确认旧入口不会重复拉取消息。

本地验收分别覆盖 `start --runtime rust` 和 `doctor --runtime rust`。Linux CLI 用 `execve` 将原 PID 交给 Rust，Tokio 在初始化 CPython 前注册信号。两个入口在启动消费者前争用同一个主库实例锁；正式就绪要求 `/api/health` 同时返回 `status=ok` 和 `started=true`。停机超限以失败退出，不能据此推断所有外部操作均已回收。生产切换仍需按第 10.3 节单独验收。

**M4 交出决定权。** 桥接版先支持第 7 节所需的增量存储和兼容读取。所有受管操作归到同一入口，含脚本、出站、管理写入、手动命令和插件后台任务。Python 驱动通过内建绑定提交决定，Rust 通过受信存储模块提交意图，再给出绑定操作、参数、工作版本和上下文的一次性许可。受信执行器使用许可并报告结果。未完成适配的特权插件不得绕过协调器，相关部署先停在 M3。

**M4.0–4.5 当前实现。** `runtime/session-core` 保留与 Python `SessionLane` 的离线授予顺序对照，同时经共用 PyO3 绑定支持[启动时选择 Rust 协调器](../guide/session-coordination.md)。`ActiveRunTracker` 保留驱动任务、停止信号和入站预留；Rust 模式不会调用旧 Python 队列的 `_dispatch`。同一最终会话内，整轮兼容路径和可暂停的群聊驱动由同一条 lane 发放决策权。`Slice` 不授予外部动作权限。

任务图分别记录父子来源、附属关系和观察边。工具、控制命令、脚本、渠道、受保护的 HTTP 写请求、Node 能力调用、定向事件和 SDK 后台任务在已有策略下核对短期许可。迁移 033 为决策、历史批次和外部效果补充了持久证据。恢复先于插件启用。管理写入确认处理函数已返回，Node 单向事件只确认连接写入。两者都不能证明远端业务完成。

测试在临时库中切换 wheel 与内建模块，向替身投递后故意丢失确认并强制退出，再切回同版本的 Python 协调路径。未确认的外部动作不自动重放。默认后端仍为 Python。使用自有网络客户端、私有任务循环或独立设备协议的扩展需要分别审查。Rust 不监控进程内插件的任意 Python 代码。

**M5 可信插件目录。** `runtime/plugin-core` 负责路由名称、所有者、回调引用、元数据摘要、能力上限、目录版本与调用记录。Python 只在 Rust 选中对应的回调引用后才能派发。插件入口仍从 `nahida_bot_sdk` 导入。SDK 调用绑定发起它的上下文，延迟使用不能切换到其他账号或代次。工具、命令、渠道在真正执行的协程内完成 M4 最后校验。旧回调不再产生新动作，已确认的渠道回执继续交给原操作结算。

**M6 循环交接。** 同一插件包的命令、事件、工具与服务一起换代。独立宿主和嵌入式之间只允许在排空后切换。驱动器按最终会话键交接，不能搬运运行中的 Python 协程。切换时暂停 Cron 认领并保留原到期时间，恢复执行既有迟到策略。对无法重放的入站消息，发布前说明停机窗口。每个交接点都核对旧持有者失效、新代次唯一、未决操作没有被重派。

### 9.4 什么时候删除绑定

- **应用内部接口。** 调用方迁入 Rust 后直接调用核心。确认现行版本已无 Python 调用方、回退包能独立运行、差分测试已覆盖直接调用，再删除对应导出、参数转换和旧 Python 实现。核心和行为测试继续保留。
- **插件 SDK。** 仍有 Python 插件时，保留它们使用的 SDK 与宿主接口。按需启用的独立宿主继续使用自己的协议。插件无需依赖 M2a 的应用内部接口。
- **无 Python 部署。** 逐项清点所选插件、Provider、渠道、配置解析、存储、运维命令和脚本启动依赖。全部有替代实现或明确停用后，在没有 CPython 和 `.venv` 的干净机器上验证构建、启动、请求、停止和回退。M7 只交接主库，完成 M7 仍需单独检查这些依赖。

## 10. 发布、观测与恢复

### 10.1 延续现有部署体验

- 保留 `nahida-bot start`、`doctor` 和 `--config-yaml`。M0 到 M2b 的服务沿用 Python 启动。M2a 发布时锁定 Python 包、扩展 wheel 和 Rust 核心的配套版本，预检模块来源及接口版本。M3 起服务直接启动 Rust 可执行文件，原 CLI 转交参数及退出状态，不能再启动一个 Bot 应用。Linux 保留 systemd 用户服务，Windows 提供能观察退出原因的等价入口。
- 为每个实际支持的操作系统、架构和 CPython 小版本构建、验证配套发布包。明确绑定的 CPython 运行库、标准库、依赖目录、原生扩展 ABI、SDK、监督器与 schema 读写范围。首版固定一个经过验证的 CPython 小版本。禁止依赖机器上碰巧位于 PATH 首位的解释器，启动前检查加载路径和实际版本。嵌入解释器要单独验证 DLL 或共享库的安装与发现，见 [PyO3 分发指南](https://pyo3.rs/main/building-and-distribution)。
- 保留上一个版本的完整环境和发布清单，独立宿主另列协议范围与依赖。生产机器不要求 Rust 工具链或证明工具。配置、数据库、媒体、插件状态和用户脚本虚拟环境独立于可执行版本。不得把开发机的虚拟环境原样搬到生产。
- `doctor` 离线检查动态库、绑定导入、受信清单、插件可用后端、原生依赖、数据库布局和资源保护能力。只对已选择的独立宿主检查协议交集。探测导入用隔离的测试进程，禁止顺带开启渠道、注册真实 Webhook、触发 Cron 或发送消息。

### 10.2 启停和故障处理

**启动。** 取得实例独占权，检查发布清单和配置。M2a 在已有解释器中导入扩展，M3 起按第 4.2 节准备 Tokio 与所需解释器。完成存储检查和未决动作核对，再按 `pre-agent`、`post-agent` 生命周期激活插件。只对独立宿主执行握手。最后放开入站、调度与主动工作。各初始化阶段注册逆序清理动作，覆盖部分启动失败和 KB 分库。必要组件失败不报告就绪，可选插件失败列出降级范围。

**停止。** 关闭新工作和 Cron 认领，保留回执、取消、存储和有限收尾能力。按第 4.2 节退出。进程内先排空，超出预算由外部监督兜底，内部期限须给外层服务留下清理余量。分别测量 uv 包装进程、Python 事件循环、独立宿主和 Rust 进程的停止时间。历史上包装进程曾等到 90 秒超时，不能据此推断某个模块就是根因。

**失联。** 独立宿主可单独恢复。内嵌解释器或原生扩展失效可能需要重启全部服务。存储不可用时停止新持久化动作，恢复时查询提交键。未确认清理的名额必须跨重启核验。若现有版本还不能可靠保存隔离记录，先停止相关执行池并核对宿主进程，不能通过重启自动清空隔离。

### 10.3 上线与回退检查表

1. 记录原版本、服务文件、实际配置与插件状态、数据库布局和原有告警。保留原始配置字节。使用 [SQLite 一致性备份](https://www.sqlite.org/backup.html) 并校验可读性和 `quick_check`。多库交接先停相应写入，逐库记录检查点。在隔离副本做恢复演练。
2. 对新版本做离线检查，排空旧实例。核实旧进程、监听端口、渠道消费者、Cron 认领与未决操作，再切换整套发布。任何时刻只允许一个实例持有生产入口和写入权。
3. 复核现有 `/api/health`、核心就绪、宿主代次、插件启停、主库版本、未决动作数量和队列。默认只用替身验证对外行为，生产观察使用已有业务证据。
4. 发现越权、重复发送、两名写入者、历史缺失或不能解释的额度泄漏时立即停止扩大范围，暂停相关动作。排空并核对后按第 9 节切回兼容版本。恢复快照不能撤回已送达的消息，也不能抵消已发生的外部操作。

## 11. 持续集成和发布条件

### 11.1 以已有工作流为起点

`aae9db4` 的 [CI](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/.github/workflows/ci.yml) 已配置 Ruff、Pyright、Python 3.12 与 3.13 的 pytest 和覆盖率报告。[本地执行工作流](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/.github/workflows/local-execution.yml) 还在 Ubuntu、Windows 和 macOS 跑进程相关用例。这些是 v2 的起点。下表为实施 V3 时要增加的自动化工作，本次设计不改工作流。

| 触发点 | 自动执行 | 放行规则 |
| --- | --- | --- |
| 每次提交或 PR | 保留 v2 检查。对应 crate 存在后加格式、Clippy、单元和编译失败测试。执行三工具穷举、固定种子属性测试、历史事故夹具与快速回放 | 关键断言失败、应该拒绝的负例通过、要求运行的测试未收集或意外跳过，均阻止合入 |
| 改动 SDK、运行时、存储、依赖或协议 | 在涉及的目标平台运行当前阶段的实际发布物、SQLite 故障用例及 v2 差分。进程后端另跑双向协议样例、背压、损坏帧和相邻版本互通 | M2a 验证已安装的扩展，M2b 起另验真实嵌入进程。共享绑定改动要覆盖所有仍支持的入口 |
| 夜间与手动压力测试 | 更换随机种子，放大状态序列与并发，长时间运行重载、异常退出、模糊测试、泄漏检测及离线效果集 | 失败归档并分派到具体模块。涉及关键不变量时暂停对应阶段发布，缩减后加入快速回归 |
| 候选发布 | 在干净 Linux、Windows 上安装实际发布包，检查 ABI、启动、控制、停止、数据副本升级与回退。复跑第 8 节矩阵、上一稳定版对照和性能基准 | 每个声明支持的平台均需提供完整报告。要求人工批准的行为差异必须已记录，未确认效果必须可对账 |

分阶段启用检查。M0 不依赖 Rust，M1 不依赖 PyO3。M2a 起验证扩展与纯 Rust 核心可以分别构建，核心测试不依赖解释器。Python SDK 的测试版本不自动等于嵌入式发布支持的 ABI。macOS 继续保留已有执行测试，未做整包验证前不宣称 V3 全平台可用。

### 11.2 防止测试失效

1. **对照独立。** 每个修复先让旧实现出现可解释的失败，再在修复版通过。对高风险变更抽取少量故意错误的版本，例如放弃代次校验、允许同一租约释放两次、把执行拒绝改成回退。若测试全绿，需要先改进断言。
2. **失败可重放。** 归档提交号、平台、Rust 和 Python 版本、配置摘要、夹具版本、种子、缩减后的事件、首个不一致状态与相关操作 ID。默认不留真实聊天、模型原文、密钥或完整环境。把可复现缺陷加入最小回归集，并注记关联的不变量。
3. **不可用也要有结论。** 超时、崩溃、无测试执行与通过分别计数。重跑用于诊断，保留首次失败。平台能力确实缺失时明确适用范围。偶发失败记录责任模块和修复期限，关键场景不能长期隔离后照常放行。
4. **检查预期的变更。** 涉及权限扩大、重试条件、终态、去重键和投递策略时，单独审阅规则和回放预期的差异。覆盖率用于定位遗漏路径，不允许用覆盖率达标替代关键断言。变更不能顺手批量重录样例来消除差异。
5. **保持测试隔离。** 默认运行只使用临时工作区、合成账号、独立端口、临时库和离线替身。对外适配器默认拒绝未声明的网络、文件和子进程访问。只有明确标记的集成测试可启用受控本地进程。真实平台试验另行授权，不作为日常 PR 的前提。

### 11.3 成本、指标与停止条件

M3.5 第一批已实现的范围、指标定义与隔离基准见[运行时性能面板](../guide/runtime-performance.md)。以下是完整目标，不代表所有指标已经接入；尤其不能把渠道首次文字确认当成用户已读，或把单步 Agent 时长当成端到端回复时长。

按 `trace_id → task_id → run_id → operation_id → attempt_id` 关联诊断，账号和调用 ID 不作为指标标签。分开测同会话首次获得机会、模型请求、Python 事件循环滞后、跨线程调度、可选 IPC、工具运行、存储、平台确认和取消到回收的时间。记录进程组总内存、活跃协程、插件引用、隔离额度、未决效果数量与最老未决时长。

在同一机器、同一配置和并发下，用固定模型与渠道响应对比 v2 桥接版、M2a 扩展、M2b 嵌入和启用的独立宿主。单独比较 M2a 与 M2b，固定 Rust 核心版本，衡量更换入口带来的变化。覆盖空载、普通短请求、长工具叠加新消息、并行工具、待办 CAS 往返、反复启停和退出。预热后至少重复三轮，公布样本数、P50、P95、异常数和峰值 RSS。真实模型延迟另列，不能用第 4 节微基准估算端到端收益。

- **正确性硬条件。** 不允许未解释的权限扩大、双重决策、重复外发、丢失已确认写入、额度误释放、私有上下文外泄或伪造成功。所有故意注入的不确定操作都必须可查。
- **性能预警建议。** 若短请求 P95 比桥接版增长超过 10% 且绝对增加超过 20 毫秒，暂停扩大试点，检查跨循环往返、队列、锁和复制。对反复重载，比较排空后的稳定基线，排查持续增长的任务、引用、句柄和内存。阈值在基线实测后调整。
- **继续迁移的理由。** 每一阶段至少要说明可靠性、可诊断性、资源使用或维护负担中的一项改进。若部署和回退复杂度明显上升且没有可解释收益，就停在上一可维护阶段。

## 12. 首轮实施范围

首轮先建立 M0 回归与 M1 监督器对照，再通过 M2a 交付一个 Python 可调用的 Rust 模块。M2b 单独评估 Rust 接管启动的成本。评审材料按阶段提交。

1. 一套能重放准入拒绝、会话竞争与失败事务的离线样例，含故意错误版本触发的失败记录。
2. Python 和 Rust 监督器在 Linux 与 Windows 的启动、取消、回收及回退对照。
3. M2a 首个模块的纯 Rust 测试、Python 参考结果、真实扩展调用对照，以及 Windows 和 Linux 上的安装与回退记录。
4. M2b 对比 Python 入口和 Rust 入口的兼容报告。用 Echo 和本地待办验证反向调用、账号隔离、取消、依赖打包、长时间重载和整进程恢复成本。

M2a 可以单独验收和发布。评审 M2b 的收益与风险后再决定是否进入 M3。首轮不切换生产入口、迁移主库、统一改写插件或建立强制证明流水线。

## 附录 A. 仅独立宿主使用的本地 RPC

这一协议只在选用独立插件或适配宿主时建立。嵌入式调用不编码这些帧。现有 [ExecRunner](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/core/exec_runner.py) 与 [命令监督器](https://github.com/AI1379/nahida-bot/blob/aae9db461278e993dfc74ce76d88340bf584c97f/nahida_bot/core/exec_worker.py#L143-L161) 的单行 JSON、EOF 取消协议单独演进，Gateway-Node 外部接口也不改变。

### A.1 传输与协商

Rust 父进程创建两条私有管道，一条发送、一条接收，不开放本地 TCP 端口。只让指定宿主继承控制句柄，宿主引导程序在加载插件前隔离控制通道、普通 stdout 和 stderr，持续排空日志并限速。验证插件 `print`、原生库写出、日志洪峰与控制端失联，不凭借重定向 `sys.stdout` 保证控制帧完整。

拟议的 `contracts/host/v1/` 保存 [JSON Schema 2020-12](https://json-schema.org/draft/2020-12)、方法目录和正反样例，作为通信契约的唯一来源。生成或手写的 Rust serde 枚举、Python 严格模型都要通过同一批样例。领域类型独立于线上字段，解析后再校验所有权、状态和策略。参考现有 [Python 样例测试](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/tests/test_node_protocol_fixtures.py) 与 [Rust 样例测试](https://github.com/AI1379/nahida-bot/blob/11bbd61a5754b7a26bf4498d159d06ed8ab3ab80/desktop/src-tauri/src/gateway_node/protocol.rs#L341-L375)。

1. 每帧先发 4 字节大端无符号长度，随后恰好该长度的 UTF-8 JSON 对象。先验长度再分配。拒绝空帧、重复键、非有限数、非法 UTF-8 和过深嵌套。截断或失去帧边界时关闭连接，不能扫描下一行猜测恢复。
2. 子进程首先发送 `hello`，列出角色、协议主次版本范围、构建 ID、SDK 版本、支持的方法与限额。父进程对照本地启动清单，仅接受预定角色，选定共同版本并发送 `welcome`，分配新的 `host_epoch`。无交集则拒绝就绪。能力声明不产生权限。
3. 双方交换所需方法和插件代次，完成注册后才发送 `ready`。次版本只增加协商过的可选能力。未知权限、结果变体和必填字段拒绝处理。显式划出的诊断扩展区可忽略未知字段。升级时测试相邻版本两个方向。
4. 连接断开后所有旧句柄和未完成 RPC 失效。新连接重新握手和注册，不能用旧 `rpc_id` 续跑。已派发操作先按 `operation_id` 对账，再决定能否继续。

每条连接只允许启动清单授予的方法。常规插件接收工具、服务与事件调用，并可请求权限范围内的数据和操作。只有绑定的可信渠道允许提交平台入站和投递确认。主库事务、调度器内部接口和嵌入式私有对象不在插件协议中。

握手后的帧带 `v`、`host_epoch` 和 `kind`。`rpc_id` 由发起方生成，按方向分配不同前缀，连接内不复用。请求携带 `method`、`budget_ms` 和 `params`。涉及插件的操作再绑定 `plugin_generation` 和仅本次有效的 `context_ref`。写入和外部动作必须能定位稳定的业务操作。回复为一个 `result` 或 `error`，不能两者皆有。流式请求允许在最终回复前发送带连续 `seq` 的 `chunk`。

### A.2 双向调用样例

下例为拟议报文，展示同一条连接的两个同时在途请求。`ctx-71` 是示意用的短名称，实际采用核心分配的不可猜测、可撤销的会话内引用。插件名和账号不由参数声明。此例假设待办包因独立依赖被分配到进程宿主。

```json
{
  "v": 1, "host_epoch": "h7", "kind": "request", "rpc_id": "r-41",
  "method": "tool.invoke", "plugin_generation": 3,
  "context_ref": "ctx-71", "operation_id": "op-55", "budget_ms": 18000,
  "params": {
    "handler_ref": "handler-12", "call_id": "call-5",
    "arguments": {"title": "整理本周待办"}
  }
}
```

Python 宿主找到本代次的回调并设置局部上下文。插件处理过程中发起存储请求，`parent_rpc_id` 只用于关联和检查调用链。SDK 给出本次稳定的子操作序号，核心从已绑定的父操作和序号派生子操作键，首次登记时同时记录方法与参数指纹。

```json
{
  "v": 1, "host_epoch": "h7", "kind": "request", "rpc_id": "p-92",
  "parent_rpc_id": "r-41", "method": "plugin.data.compare_and_set",
  "plugin_generation": 3, "context_ref": "ctx-71", "budget_ms": 17000,
  "params": {
    "child_op": 1, "key": "task/42", "expected": {"kind": "absent"},
    "value": {"title": "整理本周待办"}
  }
}
```

```json
[
  {"v":1,"host_epoch":"h7","kind":"result","rpc_id":"p-92","value":{"applied":true}},
  {"v":1,"host_epoch":"h7","kind":"result","rpc_id":"r-41","value":{"kind":"ok","output":"已创建待办"}}
]
```

最后两个对象在管道上逐帧传输，数组仅为展示顺序。示例省略真实待办的领域字段。已有 SDK 对“键不存在”和预期旧值的约定由适配器转换。子调用确认丢失时只查询原操作，不能让整个插件从头运行并重新分配序号。相同键对应不同参数时返回冲突。

### A.3 背压、重入和失联

- **持续读取。** 每条连接有独立读循环、单一写出队列和按 ID 分发的等待表。读循环只校验、分派和唤醒，不等待业务回调。Rust 等 `r-41` 时必须能响应 `p-92`。等待 Python 时不能持有数据库事务、调度器锁或插件目录写锁。兼容模式可保留会话逻辑租约，嵌套请求不得再次申请它。时间片模式下，工具等待前已交出决策权。
- **保留响应能力。** 响应、取消、额度更新和心跳有预留字节与调度机会。嵌套的存储回调不消耗最后一个普通工具名额。限制链长、识别插件 A → B → A 和同会话等待环，超限返回 `would_deadlock`。宿主无响应时停止向它派发，避免耗尽其他宿主的额度。Python 文档亦提示[等待子进程时未排空管道可能死锁](https://docs.python.org/3/library/asyncio-subprocess.html)。
- **建议试验值。** 单帧上限 1 MiB，流分片至多 32 KiB，每方向普通排队数据 8 MiB、控制预留 256 KiB，每宿主 32 个普通在途请求、8 个嵌套请求，最大业务嵌套 4 层。双端取较小值，另设实例总量。按字节发放流量额度，消费后归还。超限的新请求返回 `busy`，拒绝方要注明是否已派发。只能合并进度，不能丢终态或写入确认。
- **大对象。** 图片、长工具结果、超大上下文、语音不塞进普通帧。使用有大小、类型、所有者、用途和到期时间的 `artifact_ref`，通过受限分片读取或专用媒体路径传输。跨进程不授予任意绝对路径。绑定 run 的引用不能被下一轮或其他插件使用。长文本流按块聚合，不逐 token 发 RPC。
- **时间。** 发出时重算剩余毫秒，接收方只可缩短预算。各进程使用本地单调时钟，绝对单调时间戳不跨进程比较。上游计时器继续运行，派发有副作用的操作前向权威端确认仍有效。超时不自动延长下一次请求。
- **停止。** `cancel(rpc_id)` 可重复，`cancel_ack` 只确认收到。终态包含启动和清理证据。迟到响应不能重开任务或覆盖已提交结果，仍可作为原操作的对账证据。宿主无响应时先停派发并排空，超过期限后仅重启受影响的宿主。共享宿主重启影响全部同组插件，必须逐项结算在途动作。

**失联恢复按已知事实判断。**

| 最后一个可证事实 | 允许的恢复 |
| --- | --- |
| 请求仍在本地队列，未交给传输层 | 取消或在原期限内重新排队 |
| 已经写入管道，未收到启动确认 | 先查执行记录。缺少确认不能推断没有运行 |
| 本地事务已提交，响应丢失 | 用同一操作键读取已保存的结果，不重新执行写入 |
| 平台收到发送请求，回复 ID 丢失 | 用平台幂等键或查询接口核对。无法核对时记录 `Unknown`，停止自动重发 |
| 只有部分模型文本，未派发工具 | 保存已显示部分，终止本轮或在未产生可见效果且预算允许时由指定一层重试 |
| 宿主恢复后收到旧代次事件 | 不接纳新动作，带原操作键的收尾证据进入单独对账入口 |

传输错误统一包含稳定错误码、阶段、可公开说明和诊断关联 ID。插件主动返回的业务错误、授权拒绝与协议损坏分开处理。重试权归负责该操作的唯一一层，`retryable` 本身没有重放授权。
