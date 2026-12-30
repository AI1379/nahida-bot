# 运行时性能面板（M3.5）

从 WebUI 侧栏或 Overview 的 Resources 区进入 **Performance**（`/performance`）。无需额外部署监控服务。页面沿用原来的登录会话或 Bearer 认证；如果 WebAPI 本身不要求认证，面板也不会另外设置密码。

## 怎样比较两次启动

1. 选 15 分钟、1 小时、6 小时或 24 小时。当前实例取最近一段时间；默认对照上一次有样本的实例，也可选保留范围内最近 24 个历史实例之一或关闭对照。
2. 对照窗口以历史实例最后一次采样为终点。先看各自启动时间、采样跨度、版本、宿主、执行器与监督器。刚启动的 5 分钟和昨天最繁忙的 1 小时不是同负载测试。版本来自源码仓库 HEAD，不能区分同一提交中的本地改动；发布包可注入 `NAHIDA_BOT_VERSION`。
3. 先比较 **Single-Step**，再看 **Multi-Step**、模型、工具与排队。样本不足 20 时页面提示 `low n`，不要用几个请求的 P95 下结论。没有样本显示 `—`；基线为零时不计算相对变化。历史首轮启用后才开始积累，不从聊天记录、旧日志或旧运行账本反推。
4. 页面至少间隔 15 秒刷新一次，暂停或切到后台不再定时拉取。图中实线为当前，虚线为历史，按距离各自窗口终点的时间对齐。每条曲线最多 180 个点，图上的低值、平均值和高值都只反映抽取的点。延时表另用窗口内保留的逐次观测值计算中位数、最近秩 P95、最大值和失败数。

## 统计口径

| 指标 | 从哪里开始，到哪里结束 |
| --- | --- |
| First Text Reply | 用户消息进入路由器到该轮首次 Agent 文字回复获得有效渠道发送回执，含排队。批量输入按回复锚点计一次。命令、主动加入、静默、没有回执的路径不计入。不是上游到达耗时、模型首 Token 或用户已读时间。 |
| Agent Turn | 单轮 Agent 运行至终态，失败包括未完成和取消。单步/多步两组只纳入成功且观测到模型尝试的轮次，单步要求一次模型调用且无工具执行；多步包括工具与重试。 |
| Agent Non-Provider | 按同一轮减去串行主模型请求与轮内压缩请求的耗时，保留排队、工具、退避、存储等。不能解释为 CPU 时间。 |
| Provider / Tool | 每次调用尝试分别计时，包含重试。后台 Dreaming 的模型耗时也计入 Provider，不参与前台轮次的分组和耗时扣减。工具可并行，不能把所有耗时直接相加。 |
| First / Resume Slice Wait | 排入会话调度器到获得决策权。首次和后续分别统计，只含真正拿到时间片的申请。 |
| Exec Queue / Total | 本地执行器排队和包含排队的完整调用。未进入队列时不编造等待；命令退出非零不等于排队失败。 |
| DB Wait / Write Hold | 应用级 SQLite 写锁的等待和持有时间，不是单条 SQL 的耗时。WAL 仅指主库的日志文件大小。 |
| Outbound Delivery / WebAPI | 渠道发送到回执或异常；HTTP 到响应头就绪，不包含完整流式传输。面板自身的观测查询不计入 HTTP 样本。 |
| Event Loop Lag | 每 250 毫秒检查一次 Python 事件循环，本次采样记录该周期内最大延后。P95 的样本是这些周期峰值，不代表每次回调。 |

CPU 为主进程相邻采样的利用率（单核 100%，多线程可超过 100%），首次读数为空。RSS、USS、线程、句柄或文件描述符只统计主进程，不含子进程或整个 systemd 控制组。Tokio 为共享运行时的存活任务、全局队列深度和工作线程数，不等于任务等待延时。旧 Rust 模块未提供接口时不显示伪零值。

## 配置和容量

在应用配置中按需添加，重启生效。只有 WebAPI 开启时启动采样器。停用采样不会自动删除旧数据。

```yaml
performance:
  enabled: true
  persistent: true
  interval_seconds: 10  # 5–300
  retention_hours: 168 # 1–720
  max_mib: 64          # 8–128
```

采集器不存消息、命令、参数、模型回答、账号、聊天 ID 或异常正文。请求关联只在内存中完成，按固定指标名保存数值与失败标志。事件缓冲上限为 2048 条，过载丢弃并报告，不阻塞业务。后台线程批量写入 `<db_path>.performance.sqlite3`，不改主库表结构；按时间及容量两种限制滚动淘汰，可能比保留天数更早截断。`max_mib` 是指标库主文件的 SQLite 页上限，不含事务期间的临时日志。启动时磁盘余量不足预算加 256 MiB、运行中余量低于 256 MiB、库损坏或不可写时，转为最多 8 MiB 的内存 SQLite，下一次启动才重新尝试持久化。`:memory:` 或 `persistent: false` 也只用内存。主库备份不依赖指标库。

只读 API：`GET /api/performance?window_minutes=60&baseline_id=none`。省略 `baseline_id` 自动选上一实例；指定实例用响应中 `available` 的 `id`。已淘汰的实例返回 `baseline: null`。不支持的时间窗和非法 ID 返回 422。`dropped` 表示过载或采集失败，`truncated` 表示容量或保留期可能令所选时段不完整。

## 可重复的本地对照

使用仓库 `scripts/bench_runtime.py`，按 [V3 架构](../design/nahida-v3-architecture.md) 的隔离原则，在独立开发环境先构建 M2a wheel、M1 监督器和 M3 release。`NAHIDA_RUNTIME_PATH`、`NAHIDA_SUPERVISOR_PATH` 可指向非默认的对应产物。脚本不安装包，不使用实际聊天渠道、生产配置、模型或主库。

```sh
uv run --no-sync python scripts/build_exec_runtime.py --install
uv run --no-sync python scripts/build_m3_runtime.py --release --check
uv run --no-sync python scripts/bench_runtime.py --cases A,B,C,D --iterations 3
```

| 组合 | 启动入口 | 执行器 | 监督器 |
| --- | --- | --- | --- |
| A | Python | Python | Python |
| B | Python | Python | Rust |
| C | Python | Rust wheel | Rust |
| D | Rust 嵌入 Python | Rust 内建 | Rust |

每组独立预热一次后再测量。报告中的就绪时间、固定命令往返、正常停机和执行后主进程 RSS 分开看。缺少必需程序或 wheel 时以非零状态退出，不换成其他组合。C 与 D 对比的是入口切换；A 与 D 同时改了三个变量。该基准不是用户聊天延时、真实模型质量或并发吞吐量测试。
