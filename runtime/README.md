# Nahida V3 迁移记录

本分支从 `v2@f978b4b` 起步。[架构草案](../docs/design/nahida-v3-architecture.md) 的历史基线是 `aae9db4`。两者相差一笔群聊跟进与时间片更新，所以调度测试同时覆盖原生群聊和整轮兼容模式。

**M2a 的 Rust ExecRunner 已接入可选运行路径。** `execution.runner_backend` 选择应用内执行池，`execution.supervisor_backend` 选择每条命令的监督进程。默认均为 Python。Rust 组合沿用现有 Python 启动入口、插件权限和 SQLite 主库，不新增服务或数据库迁移。Desktop 的 Cargo 工程保持独立。

## 先迁移模块，再交接主进程

前期继续用 `uv run nahida-bot start` 启动应用。每个模块先做成能独立测试的 Rust 库，PyO3 只放在 Python 与 Rust 之间的绑定层。原 CLI、虚拟环境、asyncio 和插件 SDK 可以在这个阶段继续使用。

| 阶段 | 生效路径 | 验收与回退 |
| --- | --- | --- |
| M0–M1 | Python 主程序 → 单行 JSON → 独立监督器 | Rust 监督器可按配置替换 Python 监督进程。排空后可切回 Python 监督器 |
| M2a · 扩展 | Python 调用方 → PyO3 扩展（`.pyd` / `.so`）→ Rust 核心 | 每个模块比较 Python 参考实现、Rust 直接调用和已安装的 wheel。可以独立发布，回退时恢复配套的上一版环境 |
| M2b · 嵌入试验 | 隔离的 Rust 程序 → CPython → 原应用与 SDK | 同一核心、同一输入与 M2a 对比，另测跨线程取消和重启。线上仍由 Python 启动，可以长期停在 M2a |
| M3 · 入口交接 | Rust 启动应用，内建模块承接原扩展接口 | 只切换启动与关闭方式。排空整个实例后能回到 M2a，避免重复启动渠道或 Cron |
| M4–M7 | Rust 调用方直接调用同一核心 | M4 交接协调与授权，M5 交接插件目录和 SDK，M6 交接 Agent 循环，M7 可选交接主库写入权。每次验证旧持有者已退出 |

Windows 上已在独立实验中验证扩展和嵌入两种方式能使用同一份 CPython 3.12.12 虚拟环境，加载 Echo、初始化内存数据库并启动 Python 子进程。实验范围见[架构草案](../docs/design/nahida-v3-architecture.md)第 4.1 节。M2a 现通过独立 wheel 把 Tokio 任务接入 asyncio。Linux 嵌入、Rust 主入口的完整启停及回退留到 M2b 评估。

## 分支和迁移单位

- `v2` 保留可发布的 Python 版本。`v3` 作为集成分支，每个能独立验证的修改单独提交。在下一次接管前合入 `v2` 的增量，重跑受影响的基线。生产需要的通用修复可以单独回移，避免两边各改一遍。
- 按谁有权做决定来切分工作。例如 Router、Cron 和其他使用同一会话的入口一起交接调度权。交接前先排空旧任务，关掉旧入口，再启用新入口。模型、脚本、消息投递和主库写入始终只有一方真正执行。
- 先复用已有通信方式。用合成输入及已记录的回执对照两种实现，不双跑真实命令。遇到未知执行结果先核对，禁止换后端重试。

| 边界 | 共存期间 | 退出条件 |
| --- | --- | --- |
| 单次命令监督 | M1 由 Python 负责准入。M2a 可由 Rust 执行器独占队列、准入、监督通信与隔离。控制管道 EOF 表示父端失联 | 进程树保护长期使用独立进程。扩展和将来的 Rust 入口复用同一执行核心 |
| 应用内部绑定 | M2a 的扩展与 M3 的内建模块复用参数及错误转换。Rust 核心不依赖 PyO3 | 调用方迁入 Rust 后直接调用核心。最后一个 Python 调用方退出、回退包可独立运行且直接调用通过差分测试后，删除对应过渡绑定 |
| Python SDK | 可信插件继续通过 SDK 调用，隔离宿主按需启用。M2b 以 Echo 和待办 CAS 为试验 | 保留 Python 插件时继续维护 SDK 绑定。无 Python 部署还要替换或停用依赖 Python 的 Provider、渠道、存储及启动工具，并验证整包 |
| SQLite | Python 保持唯一主库写入者。跨语言调用传完整领域操作，不传裸 SQL 或跨回调事务 | M7 可选。完成数据副本验证、停写和回退演练后，一次交出全部主库写入权 |

## 首批对照

以下缺陷先用 `f978b4b` 和临时数据复现。M0 首批已纳入回归，M1 对照见下节。

| 规则 | 原观察 | 当前断言 |
| --- | --- | --- |
| [C1 执行拒绝](../tests/test_cron_timeout.py) | 最后一个名额被隔离后，脚本未启动，Agent 被调用一次 | 两者都不调用，释放认领，保留原到期时间及计数。回收后同一次任务可成功执行 |
| [S1 会话独占](../tests/test_session_cron_coordination.py) | 整轮聊天已登记时，同 ID 的主会话 Cron 仍进入了替身 Agent | 整轮模式从读历史持有到提交。原生群聊保留时间片，Cron 能在工具等待时决策，不能和另一次模型决策重叠 |
| [D1 事务](../tests/test_memory_transactions.py) | 拒绝 FTS 插入后，一次无关提交让第二连接看到主表、索引、版本分别为 `1, 0, 1` | 失败后保持 `0, 0, 0`，下一条合法记录为 `1, 1, 1`。在 BEGIN、主行插入、回滚时取消均不泄漏事务 |
| [A1 委托范围](../tests/test_delegated_tools.py) | 草案中的有限枚举之前只做过本地实验 | 对三个工具的 5,184 对策略逐一比较，实际可见集等于父方与申请方的交集 |

**Cron 的行为变化需要在回移前确认。** 确定未启动的资源拒绝沿用退避。已知的运行失败仍遵循 `script_then_agent`。配置拒绝、未知终态、监督器失联或清理未确认会停用该 job，并在 `last_error` 留下原因，供人工核对后再激活。关闭取消若发生在脚本已启动之后，也不会释放认领重跑，而是停用任务并写入 `script_interrupted`。这保留了 v2 的数据结构。跨重启效果对账、所有取消窗口和外部动作去重还需单独实现。

**D1 应用内读隔离已补齐（2026-12-22）。** `DatabaseEngine` 的写锁记录持有任务；写事务期间其他任务的读取等待提交或回滚，持有写锁的任务仍能读到自己尚未提交的修改。普通对话写入、批量删除和清理路径也使用同一写事务边界，失败时回滚。

## M2a 应用级执行器

- [exec-runner](exec-runner/src/lib.rs) 不依赖 Python。每个应用持有一个池，按账号与服务类别排队，执行前检查主机预算与剩余期限。已派发操作的进程、回执和租约由 Rust 任务持有。
- [python](python/src/lib.rs) 导出 `nahida_exec_native`。通过 PyO3 和 Tokio 提供可取消的任务句柄与 asyncio Future。适配层保留原生取消，先收回证据再退出等待。监督器失联时不切换后端。
- [Cron](../nahida_bot/scheduler/fire.py) 使用显式执行快照，不在异常上附加字段。已确认成功的提交在业务超时之外收尾。未知结果与遗留脚本认领先停用核对，原计划和计数保留。包括可能刚刚入队的脚本。未持久化的进程隔离记录仍需在异常重启后核对。

从项目根目录构建，要求 Windows 或 Linux、Rust、uv、CPython 3.12 和已有的项目虚拟环境。

```sh
uv run --no-sync python scripts/build_exec_runtime.py --install
uv run --no-sync pytest tests/test_exec_native.py tests/test_exec_handoff.py tests/test_exec_supervisor_backend.py runtime/design/test_execution_state.py
```

去掉 `--install` 可只生成匹配平台的二进制与 wheel。启用和回退步骤见[执行配置指南](../docs/guide/exec-resource-limits.md)。[离线决策模型](design/test_execution_state.py) 的 240 组输入在调度策略层对照，原生回执另用共享协议夹具与实际进程验证。下方 M1 数据只衡量监督进程。

## M1 监督器验证

配置项与协议不变，`execution` 增加两个可选字段：

```yaml
execution:
  supervisor_backend: python   # 默认；设为 rust 启用 Rust 监督进程
  supervisor_path: ""          # rust 时指向目标平台的 nahida-exec-supervisor
```

- `python` 后端继续启动 `exec_worker.py`；`rust` 后端启动 `nahida-exec-supervisor`。
- `rust` 在 `ExecRunner` 构造时执行 `binary --self-check`。自检在临时目录真实启动并回收一次无副作用命令；文件缺失、平台不符、Job/进程组或采样能力不足时，记录 `exec_runner.supervisor_unavailable`，后续请求返回 `execution_unavailable`，不会退回 Python。
- 后端在启动时固定。命令交给监督进程后出现启动失败、超时或清理失败，按 `supervisor_error` / 未知终态处理，禁止换另一个后端重试。
- Windows：以暂停状态创建 shell，成功加入带 `KILL_ON_JOB_CLOSE` 的 Job 后才恢复；用 Job 进程列表采样进程树 RSS 和进程数，关闭 Job 后核对后代全部退出。
- Linux：命令放入独立进程组，读取 `/proc` 统计后代 RSS 和数量，以 PID 加启动时间识别 PID 重用；采样发现的后代（包括脱离进程组的后代）会被单独清理。`MemAvailable` 提供宿主内存底线。
- 两种后端的清理证据都写入原协议：`cleanup_succeeded`、`cleanup_watch`（`(pid, create_time)`）和 `cleanup_failed`。非 Linux/Windows 平台不提供 Rust 监督器，自检直接失败。
- 同一采样轮次中命令已经退出时按完成处理，即使恰好到达 deadline。若仍收到 `timeout` 且退出码为 0、已启动且清理确认，则归一化为 `completed` 并按成功分类，避免 Cron 误回退 Agent。
- 输出管道在清理后仍未关闭视为清理未确认：`cleanup_succeeded=false`，执行名额进入隔离。主进程等待超时或观察失败时，`cleanup_watch` 包含主进程与已知后代的 `(pid, create_time)` 身份。取消路径会先收集最终回执并隔离未确认名额，再传播 `CancelledError`；空、截断或缺少字段的回执只触发隔离，不会覆盖取消语义。

2026-12-22 在 Windows NT 10.0.26300（Rust 1.93.1，CPython 3.12.12）与 WSL2 Arch Linux（Rust 1.99.0，CPython 3.12.14）用 release 构建各跑 10 轮合成命令，结果如下。`startup_ms` 从启动监督进程到命令写入标记文件；`call_roundtrip_ms` 是执行 0.3 秒 Python 脚本并返回的整次往返；`cancel_to_reclaim_ms` 是关闭控制管道到监督进程退出且命令进程确认消失；RSS 只统计监督器自身进程（Windows 上包含 venv 启动器与实际解释器，不包含命令）。

| 平台 | 后端 | startup 中位/P95 ms | 0.3s 调用中位/P95 ms | 取消到确认回收中位/P95 ms | 监督器峰值 RSS（MiB） |
| --- | --- | ---: | ---: | ---: | ---: |
| Windows | python | 166.8 / 176.0 | 471.5 / 485.3 | 119.6 / 153.7 | 26.0 |
| Windows | rust | 87.6 / 103.0 | 396.0 / 416.4 | 6.0 / 8.7 | 4.9 |
| WSL2 Linux | python | 184.8 / 239.0 | 513.1 / 580.8 | 8.1 / 13.4 | 18.2 |
| WSL2 Linux | rust | 49.7 / 58.3 | 351.3 / 383.3 | 6.8 / 10.4 | 2.9 |

这些是监督器对照，不是 Bot 端到端收益；命令自身的 shell/Python 启动时间计入了前两项。复跑：`uv run --locked python scripts/bench_exec_supervisor.py --iterations 10`。

**部署与回退。** 在目标平台执行 `cargo build --manifest-path runtime/Cargo.toml --workspace --release --locked`，将 `runtime/target/release/nahida-exec-supervisor(.exe)` 放到稳定路径，配置 `execution.supervisor_backend: rust` 与 `execution.supervisor_path`，重启服务并检查 `exec_runner.supervisor_unavailable`。回退时将 `supervisor_backend` 改回 `python`（或移除两个字段）并重启；本阶段不迁移数据库、不改变配置结构。Linux 上监督器被强制 `SIGKILL` 时，独立进程组中的命令可能继续存活，这与 Python 监督器相同；正常取消、控制管道断开和 Windows Job 关闭都会触发回收。清理未确认时沿用隔离名额和 `cleanup_watch` 复查，不要自动改派另一个后端。

## 离线验证

在仓库根目录执行。Python 的日常测试无需 Rust。最后一项单独调用真实 Python 监督器运行临时脚本，再让 Rust 读取同一请求和结果并返回给 Python，只执行一次脚本。

```sh
uv sync --locked --python 3.12 --dev --group telegram
uv run --locked pytest tests/test_cron_timeout.py tests/test_session_cron_coordination.py tests/test_memory_transactions.py tests/test_delegated_tools.py tests/test_exec_protocol.py
cargo fmt --manifest-path runtime/Cargo.toml --all -- --check
cargo clippy --manifest-path runtime/Cargo.toml --workspace --all-targets --locked -- -D warnings
cargo test --manifest-path runtime/Cargo.toml --workspace --locked
uv run --locked pytest tests/test_exec_supervisor_backend.py
uv run --locked pytest runtime/exec-supervisor/tests/test_interop.py
```

[共享样例](../tests/fixtures/runtime/exec_supervisor_v1.json) 的版本号只属于测试文件。线上请求维持原字段。测试覆盖包含换行的 1 MiB 上限、显式环境继承、输出截断、停止条件优先级和 PID 及创建时间。不要向 `check_exchange` 输入真实环境或聊天数据，它会回显合成请求。

## M2b 嵌入式可行性试验

隔离工程位于 [runtime/embed-probe](embed-probe/Cargo.toml)（独立于主工作区，不改变现有 `uv run nahida-bot start` 启动入口），通过 [run_m2b_embed_probe.py](../scripts/run_m2b_embed_probe.py) 在当前项目虚拟环境下构建并运行：

```sh
uv run --no-sync python scripts/run_m2b_embed_probe.py --release
```

已验证的场景（2026-12-23，Windows 11、WSL2 Arch Linux 与生产 Ubuntu 24.04.4 LTS 服务器，均使用 PyO3 0.27.2 release 构建，7/7 全部通过）：

| 平台 | CPython 初始化 | `env_parity + exec` | `echo` 并发 | `todo` 单槽双向 CAS 往返 | 20 轮取消/换代竞态 | `Application` 全生命周期 | 残留句柄/任务 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Windows 11（CPython 3.12.12） | 9.3 ms | 271.9 ms | 6.5 ms | 450–837 µs | 278.2 ms | 1.97 s（17 插件） | 0 / 0 |
| WSL2 Arch Linux（CPython 3.12.14） | 15.7 ms | 154.6 ms | 5.5 ms | 474–591 µs | 90.2 ms | 6.17 s（17 插件） | 0 / 0 |
| Ubuntu 24.04.4 LTS 服务器（CPython 3.12.3，WSL 预编译） | 59.0 ms | 511.1 ms | 10.7 ms | 1.23–1.64 ms | 91.7 ms | 4.66 s（17 插件） | 0 / 0 |

- **环境与内建模块一致性**：在 `Python::initialize()` 之前通过 `append_to_inittab!` 注册内建 `_nahida_embed_host` 与 `nahida_exec_native`（双平台均确认无 `__file__`，未加载磁盘 `.pyd`/`.so` 副本）；校验 `sys.executable` 指向 `.venv` Python 并成功派生 Python 子进程、`sqlite_vec v0.1.9` 加载正常，并通过内建 `nahida_exec_native` + M1 Rust 监督器完成真实命令执行。Linux release 二进制体积约 `2.9 MiB`。
- **原码 Echo 与 Todo 双向异步重入**：主线程运行常驻 `asyncio` 循环，Tokio 工作线程并发驱动未修改的 `EchoPlugin` 与 `TodoPlugin`。在**工具并发上限为 1**的约束下完成 `Tokio → asyncio → TodoPlugin → PyO3 → Tokio 原子 CAS → 唤醒原协程` 闭环，覆盖创建幂等、revision 冲突、账号隔离，双平台无死锁。
- **并发隔离、取消竞态与重载回收**：多账号并发触发异常、超时取消与泄露句柄写入，20 轮取消/完成/换代竞态与 5 轮插件停用重载后，活跃 Rust 句柄与泄漏 `asyncio` 任务均归零。

- **完整 `Application` 嵌入式生命周期（双平台 7/7 通过）**：在隔离临时 SQLite 库与随机本地端口上通过 Rust 主进程完整跑通 `Application`（加载全部 17 个内置/工作区插件）的三段演练：① 冷启动 → `GET /api/health` 返回 `ok` + 内建 `nahida_exec_native` 真实执行 → 优雅停机；② 同库同端口二次重启并再次通过健康检查；③ 端口占用触发 `StartupError` 的部分启动失败清理，残留 `asyncio` 任务为 `0`。实测同时暴露并修复了三个 M3 阻塞项：`uvicorn` 绑定失败调用 `sys.exit(1)` 砸穿事件循环、新版 `uvicorn` 通过 `capture_signals()` 抢占 `SIGINT`、以及 `Application.stop()` 在 `not was_started` 分支漏停 `webapi`/`scheduler`/`message_router`。

**本次试验暴露出的三个 M3 工程前提**：
1. **Rust Future Drop 不会自动取消 Python `asyncio.Task`**：直接 drop `pyo3_async_runtimes::into_future_with_locals` 返回的 Future 会让底层 Python 任务继续在事件循环里跑完。M3 的 Rust→Python 桥接必须在句柄表里跟踪 `asyncio.current_task()` 并用 RAII Drop guard 通过 `call_soon_threadsafe(task.cancel)` 显式传递取消。
2. **Windows MSVC 主线程默认 1 MiB 栈偏小**：Rust 二进制在 MSVC 下默认主线程栈仅 1 MiB（`python.exe` 为 2 MiB，Linux 为 8 MiB），在主线程承载 `asyncio` + Pydantic v2 深调用栈时容易触顶；需在 `build.rs` 显式链接更大的栈（如 `/STACK:8388608`）。
3. **Linux 动态链接 `libpython3.12.so.1.0`**：配合 `uv` 托管解释器时，二进制默认 `ldd` 找不到非系统路径下的 `libpython3.12.so.1.0`。M3 在 Linux（含 systemd 服务）部署时必须显式提供 `LD_LIBRARY_PATH`（或链接 `RPATH`）与 `PYTHONHOME`，并和 `.venv` 解释器小版本锁定一致。

## 下一步

M2b 的全部 7 组场景（含完整 `Application` 启停、重启、部分失败清理与信号归属）在 Windows 与 WSL2 Arch Linux 均已通过，**满足进入 M3 的前提**。M3 可直接基于本次验证过的 `append_to_inittab!` + 主线程 `asyncio` + Tokio 信号托管架构落地正式 Rust 启动入口 `nahida-runtime`，同时保留原 Python CLI 作为回退路径。
