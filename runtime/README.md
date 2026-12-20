# Nahida V3 迁移记录

本分支从 `v2@f978b4b` 起步。[架构草案](../docs/design/nahida-v3-architecture.md) 的历史基线是 `aae9db4`。两者相差一笔群聊跟进与时间片更新，所以调度测试同时覆盖原生群聊和整轮兼容模式。

**当前可以运行 Python 服务和离线对照测试。** Rust 库只实现单次命令监督协议和停止条件。没有 Rust 命令启动入口，线上后端选择、PyO3、数据库迁移和切流都未启用。Desktop 的 Cargo 工程保持独立。

## 先迁移模块，再交接主进程

前期继续用 `uv run nahida-bot start` 启动应用。每个模块先做成能独立测试的 Rust 库，PyO3 只放在 Python 与 Rust 之间的绑定层。原 CLI、虚拟环境、asyncio 和插件 SDK 可以在这个阶段继续使用。

| 阶段 | 生效路径 | 验收与回退 |
| --- | --- | --- |
| M0–M1 | Python 主程序 → 单行 JSON → 独立监督器 | 先验证 Rust 监督器的进程管理。排空后可切回 Python 监督器 |
| M2a · 扩展 | Python 调用方 → PyO3 扩展（`.pyd` / `.so`）→ Rust 核心 | 每个模块比较 Python 参考实现、Rust 直接调用和已安装的 wheel。可以独立发布，回退时恢复配套的上一版环境 |
| M2b · 嵌入试验 | 隔离的 Rust 程序 → CPython → 原应用与 SDK | 同一核心、同一输入与 M2a 对比，另测跨线程取消和重启。线上仍由 Python 启动，可以长期停在 M2a |
| M3 · 入口交接 | Rust 启动应用，内建模块承接原扩展接口 | 只切换启动与关闭方式。排空整个实例后能回到 M2a，避免重复启动渠道或 Cron |
| M4–M7 | Rust 调用方直接调用同一核心 | M4 交接协调与授权，M5 交接插件目录和 SDK，M6 交接 Agent 循环，M7 可选交接主库写入权。每次验证旧持有者已退出 |

Windows 上已在独立实验中验证扩展和嵌入两种方式能使用同一份 CPython 3.12.12 虚拟环境，加载 Echo、初始化内存数据库并启动 Python 子进程。实验范围见[架构草案](../docs/design/nahida-v3-architecture.md)第 4.1 节。正式的 M2a 扩展、Linux 嵌入、Tokio 与 asyncio 跨线程协作、完整启停及回退仍待验证。

## 分支和迁移单位

- `v2` 保留可发布的 Python 版本。`v3` 作为集成分支，每个能独立验证的修改单独提交。在下一次接管前合入 `v2` 的增量，重跑受影响的基线。生产需要的通用修复可以单独回移，避免两边各改一遍。
- 按谁有权做决定来切分工作。例如 Router、Cron 和其他使用同一会话的入口一起交接调度权。交接前先排空旧任务，关掉旧入口，再启用新入口。模型、脚本、消息投递和主库写入始终只有一方真正执行。
- 先复用已有通信方式。用合成输入及已记录的回执对照两种实现，不双跑真实命令。遇到未知执行结果先核对，禁止换后端重试。

| 边界 | 共存期间 | 退出条件 |
| --- | --- | --- |
| 单次命令监督 | Python `ExecRunner` 负责队列、准入与隔离。单行 JSON 传递命令和结果，控制管道 EOF 表示父端失联 | 进程树保护长期需要独立进程。将来 Rust 调用方复用同一协议和类型，移除 Python 客户端 |
| 应用内部绑定 | M2a 的扩展与 M3 的内建模块复用参数及错误转换。Rust 核心不依赖 PyO3 | 调用方迁入 Rust 后直接调用核心。最后一个 Python 调用方退出、回退包可独立运行且直接调用通过差分测试后，删除对应过渡绑定 |
| Python SDK | 可信插件继续通过 SDK 调用，隔离宿主按需启用。M2b 以 Echo 和待办 CAS 为试验 | 保留 Python 插件时继续维护 SDK 绑定。无 Python 部署还要替换或停用依赖 Python 的 Provider、渠道、存储及启动工具，并验证整包 |
| SQLite | Python 保持唯一主库写入者。跨语言调用传完整领域操作，不传裸 SQL 或跨回调事务 | M7 可选。完成数据副本验证、停写和回退演练后，一次交出全部主库写入权 |

## 首批对照

以下缺陷先用 `f978b4b` 和临时数据复现。M0 仍需扩大入口与故障覆盖。

| 规则 | 原观察 | 当前断言 |
| --- | --- | --- |
| [C1 执行拒绝](../tests/test_cron_timeout.py) | 最后一个名额被隔离后，脚本未启动，Agent 被调用一次 | 两者都不调用，释放认领，保留原到期时间及计数。回收后同一次任务可成功执行 |
| [S1 会话独占](../tests/test_session_cron_coordination.py) | 整轮聊天已登记时，同 ID 的主会话 Cron 仍进入了替身 Agent | 整轮模式从读历史持有到提交。原生群聊保留时间片，Cron 能在工具等待时决策，不能和另一次模型决策重叠 |
| [D1 事务](../tests/test_memory_transactions.py) | 拒绝 FTS 插入后，一次无关提交让第二连接看到主表、索引、版本分别为 `1, 0, 1` | 失败后保持 `0, 0, 0`，下一条合法记录为 `1, 1, 1`。在 BEGIN、主行插入、回滚时取消均不泄漏事务 |
| [A1 委托范围](../tests/test_delegated_tools.py) | 草案中的有限枚举之前只做过本地实验 | 对三个工具的 5,184 对策略逐一比较，实际可见集等于父方与申请方的交集 |

**Cron 的行为变化需要在回移前确认。** 确定未启动的资源拒绝沿用退避。已知的运行失败仍遵循 `script_then_agent`。配置拒绝、未知终态、监督器失联或清理未确认会停用该 job，并在 `last_error` 留下原因，供人工核对后再激活。这保留了 v2 的数据结构。跨重启效果对账、所有取消窗口和外部动作去重还需单独实现。

## 离线验证

在仓库根目录执行。Python 的日常测试无需 Rust。最后一项单独调用真实 Python 监督器运行临时脚本，再让 Rust 读取同一请求和结果并返回给 Python，只执行一次脚本。

```sh
uv sync --locked --python 3.12 --dev --group telegram
uv run --locked pytest tests/test_cron_timeout.py tests/test_session_cron_coordination.py tests/test_memory_transactions.py tests/test_delegated_tools.py tests/test_exec_protocol.py
cargo fmt --manifest-path runtime/Cargo.toml --all -- --check
cargo clippy --manifest-path runtime/Cargo.toml --workspace --all-targets --locked -- -D warnings
cargo test --manifest-path runtime/Cargo.toml --workspace --locked
uv run --locked pytest runtime/exec-supervisor/tests/test_interop.py
```

[共享样例](../tests/fixtures/runtime/exec_supervisor_v1.json) 的版本号只属于测试文件。线上请求维持原字段。测试覆盖包含换行的 1 MiB 上限、显式环境继承、输出截断、停止条件优先级和 PID 及创建时间。不要向 `check_exchange` 输入真实环境或聊天数据，它会回显合成请求。

## 下一步

1. 完成 M1 监督器的进程管理，分开验证 Windows Job 与 Linux 进程组。覆盖启动失败、父端 EOF、超时、输出管道、孤儿进程、PID 复用和延迟回收，比较启动耗时、取消到回收的时间及峰值内存。通过前保留 Python 后端，不能通过超时后改派来兜底。
2. M2a 可先用 `ToolScope.narrow` 试验纯函数迁移，复用 A1 的 5,184 组策略验证等价性。Python 继续持有授权上下文和派发前复核。完成扩展安装、故障和回退测试后再评估下一模块。
3. M2b 用同一 Rust 核心验证嵌入式入口，评审兼容性和实际收益后再决定是否进入 M3。
