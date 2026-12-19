# Nahida Bot 代码审查与重构建议

2026-12-12 · 基线 `9ce1655` · 评审范围为当前工作树

另见[记忆与上下文专项审查](./memory-context-review-2026-12-12.md)，包含群聊输入、回放缺口、证据归属、后台整理和向量维护的隔离复现。

最值得先处理的是**配置承诺与实际行为不一致，以及写入失败后的数据归属**。关掉长期记忆后仍能产生新记忆，报错的写入能被下一次操作提交，Desktop 读取失败后还会把回退值写回。这些都有可复现的触发条件，可以独立修复，不需要等待通用热更新。

## 阅读指南

| 优先级 | 问题 | 建议安排 |
| --- | --- | --- |
| P1 | 01 配置输出，02 SQLite 事务，03 记忆开关，04 Desktop 持久化，05 资源释放，06 Cron 编辑 | 先补故障测试，逐项独立修复。涉及旧配置含义的变更先做迁移预览 |
| P2 | 07–12 配置解析、交互、模型与上下文，13–18 会话、重放、插件与知识库 | 在对应模块下一轮变更前收敛规则，逐条验收 |
| 重构方案 | 参数归属、依赖方向、迁移顺序、验收矩阵 | 用现有服务逐步替换重复实现，保留外部接口 |

“复现”指临时目录、内存数据或替身上的本地验证。“走读”指能沿代码追踪到的分支，未声称已在生产触发。风险等级按影响范围、可恢复性和触发条件判断。所有源码链接固定到审查提交。

## P1 · 优先修复

### 01　完整配置进入调试日志，编辑接口同时返回原值和脱敏值

**复现。** 用两个无效标记分别代替 Provider 密钥和无关的 dotenv 变量。开启 DEBUG 后，两者都出现在本地日志流。读取配置文档时，同一测试值在 `redacted_data` 中已隐藏，在 `data` 中仍为原文。管理页初始化草稿只需要前者。这里确认的是数据被额外复制到日志和管理响应，未验证任何未授权访问，也未读取线上日志。

[配置合并](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/config.py#L754-L770) 将 dotenv 的键整体并入允许扩展的 Settings。[应用构造](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L161-L165) 直接输出 `model_dump()`，[日志处理器](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/logging.py#L210-L246) 未在输出前替换这些值。[配置文档](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/gateway/services/config_service.py#L103-L119) 和 [响应](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/gateway/routes/config.py#L85-L97) 同时携带两份数据，[页面](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/webui/src/features/config/ConfigPage.vue#L591-L595) 只取脱敏草稿。

**修复。** 启动日志只列运行模式、插件数量等允许公开的摘要。将内部 YAML 文档和对外编辑视图定义成不同类型。先将旧 `data` 映射到脱敏值，再随客户端迁移移除。更新继续使用保留、替换、清除三种操作。用测试标记断言控制台、日志文件和管理响应序列化结果都不含原文。历史日志是否需要处置取决于实际开启的日志级别和访问范围。

### 02　一次失败的记忆写入可以被无关操作提交

**复现。** 对临时 SQLite 库的 `memory_item_fts` 插入注入一次异常。`append_item` 报错后，连接仍处于事务中。第二个连接此时查到 0 条主记录，调用 `ensure_session("unrelated")` 后查到 1 条主记录、0 条索引记录。调用方重试还可能重复写入。

[单条写入](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_repo.py#L695-L734) 在共享连接上先写主表再写 FTS，异常时仅释放锁。[会话写入](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_repo.py#L226-L238) 提交了该连接上遗留的事务。[对话和关键词](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_repo.py#L251-L267) 也有同样的结构。已有的 [批量提交](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_repo.py#L114-L182) 包含回滚和检查点校验，可作参照。

**修复。** 在 `DatabaseEngine` 提供写事务上下文，统一持锁、开启、提交和异常或取消后的回滚。让单条与批量写入共用不自行提交的插入函数。保留批次游标比较，禁止内层再次取得同一把锁。验收时用独立连接在下一次无关写入后查两张表，同时测第二条语句失败和任务取消。

### 03　`memory.enabled=false` 未阻止长期记忆写入和自动召回

**复现。** 使用临时库、默认规则提取、同步后处理和带群聊发送者的“请记住”消息。`memory.enabled=false` 仍新增 1 条聊天范围的长期记忆。另预置一条全局记忆，显式开启自动召回后仍能命中。此时调度配置中的 dreaming 仍为开，未实际调用远端模型。

[应用装配](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L333-L342) 总会创建共用存储，[总开关](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L613-L622) 拦截了 embedding 初始化。[Runner 装配](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L786-L828) 单独传入检索和固化参数，[自动召回](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L2009-L2049)、[规则固化](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L3554-L3574)、[定时整理](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/scheduler/service.py#L629-L697) 分别用不同条件决定是否工作。

**修复。** 建议将该开关明确为“启用长期记忆”，关闭后暂停规则提取、dreaming、长期记忆检索与写入、记忆向量维护。会话路由、原始对话和会话设置独立保留。显式记忆工具、跨聊天工具中的长期记忆分支、KB 内已提升的记忆和管理只读视图需分别列出行为。升级前报告旧配置中总开关与子开关互相冲突的地方，不删除存量数据。

### 04　Desktop 加载失败会触发反向写入

**复现到存储接口。** 在 Vitest 中模拟设置和凭据读取都失败、旧值为空。`hydratePersistentState()` 仍调用一次设置保存，并向凭据写接口传入两个空字符串。[Rust 存储层](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/desktop/src-tauri/src/secure_storage.rs#L20-L55) 将空字符串解释为删除。如果临时读取失败而后续写入成功，原有凭据可能丢失。测试使用替身，未操作系统凭据库。

[Pinia 启动流程](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/desktop/src/stores/desktop.ts#L137-L212) 把加载、回退、迁移、清理旧副本放在同一个动作里。[存储队列](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/desktop/src/services/desktopSettingsStorage.ts#L319-L370) 能排序写操作，无法分辨这次写入是否有可靠来源。

**修复。** 设置和凭据分别区分“已有值、确定缺失、读取失败”。只有确定缺失且有可迁移来源时才自动写入。失败的分支保持只读并允许重试。删除必须来自显式清除操作。旧副本按迁移结果清理。测试单侧失败、双侧失败、部分写成功、再次启动和用户主动清除。

### 05　分库连接没有随应用释放，部分启动失败也缺少清理

**复现。** 开启临时 KB 分库，创建集合，调用应用已启动分支的 `stop()`。主库关闭后，集合连接仍能执行 `SELECT 1`。另用抛错的 `start()` 替身调用 `run()`，`stop()` 调用数为 0。

[集合管理器](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/storage/manager.py#L84-L110) 自建连接并提供 [shutdown](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/storage/manager.py#L161-L170)，[应用停止](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L1347-L1359) 没有调用它。[run](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L1423-L1455) 在保护清理的 `try` 之前启动，[启动顺序](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L1133-L1199) 又在 Router、Scheduler、WebAPI 启动后才设置 `_started`。仅把 `start()` 移入 `try` 仍会遇到 [未启动分支](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L1262-L1276) 清理不完整。

**独立的测试问题。** [分库测试](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/tests/test_kb_storage_split.py#L27-L57) 在 `finally` 新建了一个空 manager 并关闭它。线程跟踪定位到第 32 行原 manager 创建的 aiosqlite 工作线程，测试显示通过后进程仍不退出。排除该例后同批其余 447 个测试正常退出。这个现象与应用漏调 `shutdown()` 分别验证，不据此解释历史部署的停止超时。

**修复。** 先关闭测试中的原对象，在应用中先停生产者、排空任务，随后关闭插件、集合库、主库。为成功取得的每个资源立即登记清理动作，可用 `AsyncExitStack` 保证中途失败也释放。每个清理步骤失败时仍执行其余步骤。验收需覆盖分库文件可重新打开、无存活连接线程和各启动阶段失败。

### 06　Cron 表单无法清空运行次数，普通编辑会移动下一次触发时间

**复现。** 创建间隔 900 秒、上限 5 次、超时 600 秒的任务。按页面形状提交原间隔、新提示词及两个 `null`。读取结果时超时已恢复继承，`max_runs` 仍为 5，`next_fire_at` 已变化。若临近触发点编辑，任务可能再等一个完整间隔。

[表单](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/webui/src/features/cron/CronJobFormDialog.vue#L123-L140) 每次提交所有字段，清空上限时发 `null`，[控件](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/webui/src/features/cron/CronJobFormDialog.vue#L256) 提示 Unlimited。[Gateway](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/gateway/routes/cron.py#L137-L160) 只为超时保留“未提供”的区别。[调度服务](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/scheduler/service.py#L375-L429) 将 `max_runs=None` 视为保留原值，并根据是否传入间隔决定重新计时。[仓库](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/scheduler/repository.py#L393-L435) 更新还会清零失败计数和错误。

**修复。** 页面只发变化字段。服务端统一采用省略、清空、赋值三态，基于规范化后的新旧调度规则比较决定是否重排。重置失败计数的条件单列成策略。兼容旧调用方时检查工具层传入的默认 `None`，避免把旧的“未填写”误作清空。用固定时钟验证编辑前后触发时间和上限。

## P2 · 配置的来源和含义

### 07　启动、诊断、编辑没有共享同一套解析规则

**复现。** 在 YAML 中设置 `agent.max_steps` 为 `${MAX:8}`，给显式 env 文件填 `MAX=12`。启动解析为 12，WebUI 的文本校验返回 1 个错误。再令 `ENV_PATH` 指向 `MAX=16` 的文件，路径发现函数返回显式文件，最终值却变为 16。

[路径发现和加载](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/config.py#L716-L770) 重复选择 env 文件。[CLI](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/cli/__init__.py#L81-L113) 总是传入默认 `debug=False`，并打印根级监听地址，[实际 WebAPI](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L957-L976) 优先取子项。[编辑校验](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/gateway/services/config_service.py#L289-L316) 直接构造 Settings，[插件 Schema](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/config_schema.py#L272-L284) 又自行加载并在异常时退回默认。启动还执行 [就绪检查](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/cli/__init__.py#L115-L146)，与结构校验承担不同职责。

**修复。** 启动时固定 YAML 路径、env 路径、明确传入的 CLI 参数。统一解析器接受候选文本和这份来源信息，返回有类型的设置、值来源和诊断。校验候选变更时在服务器内合并原文再解析，保留原文中的变量表达式。结构校验、跨字段校验和依赖是否就绪单独报告。预览只显示来源和脱敏后的结果。

### 08　WebUI 有写错位置的开关，也有与后端相反的默认值

**复现与走读。** 只配置 `router.enable_silent_reply=false`，Runner 和 Cron 仍得到 `true`。只设 `router.system_prompt`，Cron 使用根级默认提示词。[两套字段](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/config.py#L452-L470) 和 [根级字段](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/config.py#L649-L655) 均可通过校验，[交互路由](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L1114-L1126)、[会话](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L819-L826)、[Cron](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L909-L938) 读根级值，[表单](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/webui/src/features/config/ConfigPage.vue#L348-L360) 却写嵌套静默开关。

省略 YAML 键时，页面的 [布尔回退](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/webui/src/features/config/ConfigPage.vue#L640-L642) 和 [渲染](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/webui/src/features/config/ConfigPage.vue#L1227-L1232) 默认未勾选。对照 [字段表](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/webui/src/features/config/ConfigPage.vue#L329-L416)，`router.agent_enabled`、`router.reply_to_inbound`、群上下文、记忆、FTS、混合检索、规则固化、dreaming 等后端默认开启的项会显示关闭。反方向还有 `agent.subagent_notifications_enabled`，前端写死 `true`，[后端](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/config.py#L91-L95) 默认 `false`。显示错误本身不会立即改写文件。

**修复。** 第一轮先用现有根级键作为规范键。旧嵌套键单独出现时展示迁移前后差异，暂不静默激活此前无效的提示词。两处都有值时继续按根级优先，冲突要求在编辑时消解。未设置的表单项显示“继承，当前值为…”并允许恢复继承。增加仅写一项、重启装配、读回实际消费者的测试。

### 09　配置字段的发现、校验和补丁路径使用了不同规则

**复现。** `agent.max_stepps=33` 通过校验，实际步数仍为 8。另在临时 YAML 放入名为 `local.v2` 的 Provider，提交 `providers.local.v2.base_url` 补丁后保存成功，根下多了一个 `local` Provider，原 `local.v2` 没有被更新。

- [AgentConfig](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/config.py#L74-L88) 接受任意扩展，[ExecutionConfig](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/config.py#L586-L600) 拒绝扩展。[根级未知字典](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L994-L1006) 作为插件候选，[注入](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L1060-L1071) 只遍历已发现插件。插件拼写错误缺少统一反馈。
- [Schema 构建](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/config_schema.py#L159-L249) 手列嵌套模型。递归遍历默认 Settings 实例，把字典与列表各当一个叶子，排除动态插件内容，182 个叶子路径中只有 118 个有同路径条目。其余 64 个分布在 webapi 21、execution 11、processes 11、authorization 8、webui 6、motion_planner 3、identity 2、agent_runtime 2。部分仍能看到父节点。
- [前端访问器](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/webui/src/features/config/ConfigPage.vue#L600-L628) 以点分段，[差异生成](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/webui/src/features/config/ConfigPage.vue#L1033-L1069) 再拼接字符串，[后端解析](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/gateway/services/config_service.py#L595-L626) 又支持数组下标。合法的字典键和路径语法会碰撞。

**修复。** 从模型递归生成有类型的默认值和约束，单独标注可编辑性与敏感性。核心已知段先警告未知键，清理兼容键后再严格校验。动态插件依发现结果和插件自身 Schema 验证，未安装的插件配置保留并提示。补丁统一传路径片段数组，如 `["providers","local.v2","base_url"]`，数字下标与字符串键分开。旧协议遇到歧义拒绝保存。

### 10　Provider 配置有开放入口，实例化却使用固定参数清单

**复现。** 注册一个声明 `region` 的本地 Provider 工厂。配置模型保留了 `region`，工厂只收到 `base_url`、`api_key`、`model`。另用唯一模型带 `cheap` 标签的 Provider 验证 `primary`，配置校验认为可解析，运行时路由返回空。

[注册表](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/providers/registry.py#L69-L86) 保存 config_schema，[Application](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L449-L518) 知道具体厂商、鉴权方式和各类额外开关。[工厂](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/providers/registry.py#L126-L139) 只收到筛选后的参数。[校验器](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/config_validation.py#L61-L78) 认为任一非空模型表均有隐式 primary，[运行时](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/providers/router.py#L130-L153) 只给未列入 tags_by_model 的默认模型补隐式标签，并逐个 Provider 查找。

**修复。** 把专属选项校验、凭据需求和工厂参数转换放到 Provider 描述对象。只转交该类型声明的选项。共用模型目录解析名称、标签与候选顺序，分别报告“已声明”和“凭据就绪且能实例化”。把显式 primary、隐式默认、多供应商同名的顺序做成兼容测试，再决定是否变更顺序。

### 11　旧字符预算可以覆盖模型的真实 token 上限

**复现。** 传入 `context.max_chars=200000` 和声明 `context_window=8192` 的模型，结果为 `max_tokens=8192`、`reserved_tokens=410`、`usable_tokens=200000`。这证明预算对象允许超出模型窗口，实际请求是否超长还受输入和压缩路径影响。

[配置注释](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/config.yaml#L542-L552) 写 token 优先。[预算构建和消费](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/context.py#L269-L330) 先按模型计算上限，再让 `max_chars` 直接接管可用 token 数。[裁剪](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/context.py#L675-L706) 用估计 token 和这个值比较。

**修复。** 模型窗口扣除预留量后作为硬上限，工具定义也计入同一预算。保留旧字符限制时按字符单独裁剪，再校验 token，不能直接换单位。预留大于窗口、无模型能力声明、混合中文与图片、大工具表都需测试。

### 12　检索模式、向量后端和索引维护可以互相矛盾

**复现。** 令 `vector_enabled=true`、`vector_backend=none`、`fts_enabled=false`，注入本地 HashEmbeddingProvider 和已有向量。一次查询仍调用 1 次 embedding，结果标记为 `items_vector`。这不表示单独打开向量开关就一定会请求模型，仍须有可用 Provider。

[初始化](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L660-L704) 只把 sqlite-vec 视为需要构建索引的后端。[检索入口](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L2022-L2049) 根据开关和 Provider 选择向量，[SQLite 存储](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/sqlite.py#L896-L935) 在没有索引时改读存储向量。[模式选择](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/retrieval/adapters.py#L595-L607) 在两路开启而 hybrid 关闭时优先向量。此外，[逐轮刷新](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L3591-L3608) 检查 `embed_after_consolidation`，[dreaming 刷新](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/scheduler/service.py#L696-L717) 独立判断。

**修复。** 在装配时解析出唯一的检索模式 `off / fts / vector / hybrid`、向量存储和维护触发条件。保留“只建索引、暂不查向量”的合法情形。旧 `none + vector_enabled` 先显示当前实际行为，显式选用 JSON 或关闭向量后再迁移。带自动召回和手动检索分别验证实际调用数及降级原因。

## P2 · 运行时和插件边界

### 13　同一会话的排队规则只覆盖 Router

**复现。** 在一个临时库中，为已登记的聊天任务和 `cron_trigger` 调用使用同一 session_id。以等待信号的假 Agent 阻塞，两次调用都已进入模型层，看到的历史长度均为 0，Tracker 只记录 1 次。该测试模拟两个入口，没有运行真实定时器。

[Router](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/router.py#L1098-L1163) 管理排队和登记。[Cron 默认 main](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/scheduler/service.py#L193-L215) 可以选择 [创建来源或当前会话](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/scheduler/service.py#L1043-L1057)，然后 [直接调用 Runner](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/scheduler/service.py#L1109-L1123)。[Runner](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L584-L609) 不持有会话执行权。并发时后一轮可能看不到已开始但未持久化的前一轮，聊天侧的停止与状态也只反映一方。

**修复。** 保留 Router 对原始消息的合批和过期逻辑。只把“同会话一次由谁运行”抽到共用入口，先覆盖交互与 main、同名 Cron。忙时 Cron 可利用现有延期路径，按任务截止时间处理。不同会话、独立子任务继续并发，停止命令不能排到被停止任务之后。明确由谁登记和释放，避免两层重复加锁。

### 14　模型结束、发出回复、会话保存被压缩成一个完成状态

**复现。** 注入落库异常后，流消费者先收到 `done/completed`，随后收到异常。收到 done 后立即关闭异步生成器，该次保存没有执行。另用空终态、无 error 的结果验证，Router 得到 completed，Cron 使用的失败谓词为假，子任务映射为 failed。空终态属于兼容或异常路径，正常模型完成不一定触发。

[会话流](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L600-L609) 在最后一次 yield 后保存，[Router](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/router.py#L1223-L1262) 把后续异常归到 Agent 失败。[Loop 的约定](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/loop.py#L155-L166)、[Router 归类](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/router.py#L1442-L1451)、[通知判断](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/response_policy.py#L16-L18)、[Cron](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/scheduler/service.py#L1125-L1134)、[子任务](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/orchestration/service.py#L435-L483) 对缺失终态的解释并不一致。

**修复。** 共用一次终态分类，缺失值进入未确认状态。分开记录模型结果、投递回执、持久化结果。保持现有流式中间文本，模型 done 由会话层先接收，完成必要的持久化或明确记录失败后再发布会话结束。已投递的正文不因记账失败重发。早停与取消用显式收尾路径测试。

### 15　群聊新旧历史路径使用了不同的连续性规则

**走读。** [示例配置](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/config.yaml#L686-L692) 声明超出 `continuity_gap_seconds` 后丢弃旧对话。[旧路径](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L1803-L1833) 执行这条规则。[群聊路由](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/router.py#L1264-L1275) 传入 GroupRunInput 后，[Runner](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L691-L721) 走时间线分支，[时间窗](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L794-L809) 没有该参数。[时间线](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/group_timeline.py#L483-L527) 单独保留直接互动，工具历史另按 [最近 4 轮与 reset](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L833-L850) 读取。

[现有测试](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/tests/test_message_router.py#L2348-L2375) 明确要求跨 28、46、80 分钟仍保留直接互动。它体现了新产品行为。管理员按旧注释调小连续性阈值时无法控制这条主路径。

**修复。** 保留新行为，将旁听窗口、直接互动保留量、明确引用、工具重放写入一份群聊历史策略。为旧 gap 标注适用入口并给出弃用提示。若要提供统一时间上限，先约定它和直接互动保留量、主动引用及历史重置的优先级，再同时修改时间线与重放。

### 16　重放依赖账本记录，两个开关却可独立组合

**局部复现与走读。** 未创建 run 行时调用 `save_transcript` 正常返回，表内仍为 0 行。[账本装配](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L557-L570) 在关闭时给 Loop 传空存储，[重放装配](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L768-L778) 只检查始终构造的存储对象和重放开关。[写入](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_agent_run_repo.py#L190-L200) 只做 UPDATE，不检查受影响行数，[上层](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L3432-L3450) 会记录保存成功。

**修复。** 配置层明确区分关闭、仅账本、账本加重放。如果确需读取历史而停止新增记录，作为只读模式处理并跳过写入。仓库返回更新结果，账本写入失败导致 run 缺失时报告跳过原因。覆盖四种旧布尔组合和账本临时失败。

### 17　插件覆盖的粒度不统一，SDK 测试替身也已偏离实际契约

**复现。** 对 Joiner 全局设 `engagement.enabled=true`、`idle_exit_seconds=500`，单群只覆盖 `response_cooldown_seconds=90`。该群最终得到 `false / 180 / 90`。[单群配置](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/conversation_joiner/config.py#L111-L125) 先实例化完整 EngagementConfig，[生效计算](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/conversation_joiner/config.py#L189-L231) 对普通字段逐项回退，却对 engagement 整块替换。[插件管理器](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/manager.py#L308-L323) 对 manifest 配置另做浅合并，[reload](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/manager.py#L528-L558) 重新使用旧 overrides。

另用签名绑定验证，[SDK](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida-bot-sdk/nahida_bot_sdk/api.py#L336-L346) 和 [运行实现](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/api_bridge.py#L630-L650) 均接受 `register_tool(scope=...)`，[普通](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida-bot-sdk/nahida_bot_sdk/testing/_mocks.py#L116-L126)、[记录型](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida-bot-sdk/nahida_bot_sdk/testing/_mocks.py#L433-L451)、[控制台](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida-bot-sdk/nahida_bot_sdk/testing/_mocks.py#L783-L801) 三种替身都拒绝同一关键字。

**修复。** Joiner 用只含显式键的覆盖对象，与全局值按声明的字段规则合并后再校验。数组默认整体替换，明确区分 `false`、`0`、未设置。升级前对比逐群生效值，避免隐式打开原先关闭的群。把 reload 代码和重新加载主配置分为明确操作。SDK 三个替身共享一次工具注册参数定义，CI 对公开方法做签名与关键行为测试。

### 18　KB 查询会同步触发维护，跨集合又直接比较不同量纲的分数

**走读。** [自动召回](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/knowledge_context.py#L76-L115) 串行遍历集合。[向量准备](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/knowledge_base/plugin.py#L1045-L1096) 在首次查询持有集合锁，按文档总数调用 [向量回填](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/storage/sqlite_document_store.py#L455-L503)，读取并检查现有文档，只对缺失内容生成向量。大集合冷启动时，一次普通聊天可能承担全表检查和回填等待。这里没有测量生产耗时。

向量失败时 [适配器](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/retrieval/adapters.py#L121-L145) 可退回 FTS。[合并](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/knowledge_context.py#L129-L156) 在跨集合时仍直接按 score 排序，[阈值说明](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/config.py#L350-L357) 已指出 BM25 和 RRF 的数值范围不同。相同的最小分数和排序方向无法保证跨模式可比。

**修复。** 在导入后或受限的后台任务中做对账与增量回填。查询只使用已就绪索引，按配置降级并记录实际模式。先在固定数据集上比较同模式排序、跨模式按名次交错与现有结果，再决定切换。保留已有集合内加权融合、标题过滤和去重，复测 #49 的关键词与语义案例。

## 重构方案

### 一、按决定生效值的时机分工

先保留现有 YAML、启动参数、会话 metadata 和插件 manifest。一次解析产出带来源的值，每个业务模块只接收所需部分。将“重新启动后配置仍能按预期工作”作为第一阶段验收标准。通用热更新仍按 #68 单独排期。

| 目前散落的位置 | 建议负责人及归属 | 读值时间与迁移办法 |
| --- | --- | --- |
| `host/port`、`webapi.host/port`、CLI 启动提示 | Gateway 监听配置 | 启动解析一次。保留子项非空优先和旧根级回退，启动提示与实际绑定使用同一结果 |
| `system_prompt`、`enable_silent_reply`、`router.*` 同名项、Cron 和子任务的副本 | 回复策略 | 先统一读根级键，旧别名只做诊断和显式迁移。一个 run 内构造提示、规范化输出和保存可见文本用同一个值 |
| `router.show_reasoning`、会话推理设置、请求级推理强度 | 会话参数解析 | 每轮读取一次会话元数据，区分“模型推理强度”和“是否展示”。只对允许覆盖的字段应用请求值。保留错误通知在发送时读取的语义 |
| `router.max_history_turns`、`group_context.*`、`context.*`、模型 capabilities | 历史选择器、模型输入预算 | 会话选模型后确定预算。先确定哪些消息可用，再裁剪输入。消息条数、字符数、token 数分别计算 |
| `memory.enabled`、`retrieval.*`、`embedding.*`、`consolidation.*` | 长期记忆服务 | 统一生成可读、可写、可自动注入、可维护的有效策略。工具和自动注入共享策略，使用目的及允许的受众仍独立 |
| `scheduler.memory_dreaming_*` 六项 | 记忆维护服务 | 先保留原键，将模型、批次、处理上限交给记忆模块，Scheduler 只持有是否调度、首次延迟、间隔及执行入口 |
| `agent.*timeout*`、`execution.*`、Cron 总超时、单任务超时、脚本超时 | 当前任务持有总截止时间，各层持有局部预算 | 每层最多使用剩余时间。保留工具覆盖、排队、实际执行、收尾的不同含义。提示显式覆盖短于预计执行预算的情况 |
| `authorization.*`、各渠道访问限制 | 已有授权服务、渠道策略 | 当前配置仍按重启生效。今后若动态更新，在实际读取或发送前使用完整的新策略及其派生索引 |
| Provider、渠道连接、KB 分库目录、进程资源 | 创建它们的组件 | 先标注需要重启。以后做局部替换时先构建和检查新资源，再停止接收旧工作并释放旧资源 |
| Joiner 全局、单群覆盖、订阅和计时器 | Joiner | 配置解析产出每群有效值。纯阈值可在新决策时读取，订阅和计时器按实例生命周期管理，保留会话状态 |

这里有两处容易被“统一参数”误伤。[工具超时逻辑](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/tool_executor.py#L56-L69) 对 exec 和 agent_wait 有独立预算，[执行器](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/exec_runner.py#L202-L213) 已把排队与收尾计算在内。不要把这些压成一个秒数。[并发准入](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/exec_runner.py#L74-L91) 还持有在途任务的实际占用，改上限时不能重建空计数器。

### 二、先从三个已有的内部接口缩短调用链

以下名称是建议，均可在当前进程内实现。保留对外方法和现有存储格式。

#### A. SessionRunner 负责组织一轮执行

[构造器](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L263-L328) 有 28 个参数，[run 与 run_stream](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L458-L531) 分别有 18 与 20 个。内部已有 [请求与执行状态](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L169-L214)，但创建时机偏晚。两种入口对 agent_instruction 和 group_input 的支持不同，随后又转成 [无类型关键字字典](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L1068-L1113) 传给 [Loop](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/loop.py#L333-L377)。

建议按此顺序迁移。

1. 让 Router、Cron、子任务各自把原始输入转成现有请求类型。群消息批次、引用、发起者、工具可见范围、触发来源在入口校验一次。旧签名暂留包装层。
2. 将单一消息、群批次、主动加入的输入分开表达，避免三份重复消息载荷。`run` 只负责收集同一条流的终态。停止信号留在执行控制对象内。
3. 将 [模型选择](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L1326-L1508) 移至已有 ModelRouter 附近，将历史和媒体组装交给现有 timeline、context、media 模块，将 [持久化](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L3244-L3375) 和可见话语投影交给会话记录服务。逐步让 AgentLoop 直接接受已有的 `_LoopRequest`。
4. 保留原始 `InboundMessage` 供投递和证据使用。模型渲染文本与已确认群聊投递仍分别保存，防止重复写入。测试应验证可见文本、引用、工具回放及持久化后的下一轮历史。

#### B. Application 建立资源，插件只拿到其接口

[插件管理器](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/manager.py#L89-L142) 构造器 19 个参数，[RealBotAPI](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/api_bridge.py#L159-L191) 为 30 个。应用在 [第一处](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L253-L267)、[调度装配内部](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L939-L954) 和 [调度装配之后](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L275-L290) 分三次传服务。Manager 与 Bridge 各实现一套 15 参数的更新方法。当前省略与显式清空已有不同含义，[更换存储时也会清缓存](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/api_bridge.py#L2550-L2562)，应保留这些语义。

- 保留 pre-agent 阶段提供类型注册和启动所需的最小接口。创建数据库、Provider、会话与调度服务后，发布一次完整的运行时依赖。插件实例按需取得记忆、消息、工作区、调度接口。
- 先迁移 [插件记忆搜索](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/api_bridge.py#L1193-L1218)。它从事件总线反查 app、Settings 和私有 embedding 对象，而 [缓存服务](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/api_bridge.py#L1040-L1057) 又保存另一份 soft_scope。让同一记忆服务接收调用目的与会话，内部选择检索计划。保留 Bridge 的权限检查。
- 将资源初始化、运行期接线和释放放在同一处登记。`Application` 继续决定启动顺序。避免把 30 个字段原样塞入一个能被所有插件任意访问的对象。

#### C. 按操作建模，持久化边界只做一次转换

| 位置 | 目前的成本 | 建议改动 |
| --- | --- | --- |
| [记忆接口](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/store.py#L143-L165)、[SQLite 适配](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/sqlite.py#L471-L519)、[仓库](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_repo.py#L666-L690) | 新增记忆的参数逐层传递 18 → 18 → 21，单写和批写分别准备索引 | 写入意图与已准备入库的记录分开。复用现有 MemoryItem、MemoryChanges，统一生成 ID、证据、敏感性和索引文本 |
| [调度模型](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/config.py#L149-L168)、[运行配置](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/scheduler/models.py#L46-L67)、[装配](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/app.py#L901-L937) | 同一组 15 个字段定义两次、手抄一次 | 默认值只在设置模型定义，提供显式转换函数，把记忆业务参数移出调度服务。测试核对转换前后默认值与非默认值 |
| [Cron 创建](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/scheduler/service.py#L193-L215)、[更新](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/scheduler/service.py#L306-L343) | 创建 19 参，更新 14 参，模式决定哪些组合有效 | 把 once、interval、cron 建成互斥的时间规则，agent 和 script_then_agent 各有执行参数。更新先合成完整候选任务，校验后再比较变化 |
| [WebUI](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/webui/src/features/config/ConfigPage.vue#L557-L595) 与 [补丁提交](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/webui/src/features/config/ConfigPage.vue#L1033-L1106) | 表单维护类型、默认值、深层路径、异步校验、草稿和提交。文档变化会无条件重建草稿，旧校验响应也可能覆盖新结果 | 拆出草稿与基准版本、字段渲染、Provider 编辑三部分。脏草稿遇到新版本提示冲突。校验响应只接受最新序号，保存成功只确认实际发送的版本 |

### 三、建议的交付顺序与退出条件

| 批次 | 可单独合并的变更 | 验收与回退边界 |
| --- | --- | --- |
| 1　阻止额外输出和错误写回 | 01、02、04 各一个修复。加入日志标记、二次写入及 Desktop 读取失败测试 | 不改 YAML 和数据库结构。保留脱敏兼容字段。测试确认失败后没有额外持久化 |
| 2　闭合资源生命周期 | 先修 05 的测试清理，再补应用释放和启动失败清理 | 分库测试单独及混跑都能自行退出。每个启动阶段抛错后可以重新启动 |
| 3　修复可见配置行为 | 分开处理 03、06、08。先加冲突诊断和新旧有效值对照，再迁移有歧义的旧值 | 读旧文件不自动重写。主开关矩阵、间隔不变、清空上限、继承值显示、重启后取值全部通过 |
| 4　统一解析与派生规则 | 07、09、10、11、12、16、17 的配置部分。先接 CLI 与 WebUI 校验，再接消费端 | 同一候选文本和启动来源产生相同值与诊断。未知插件段、注释、环境表达式保留。歧义路径阻止写入 |
| 5　会话执行与插件解耦 | 先抽取兼容请求入口，再处理 13、14、15。插件从记忆检索开始按服务迁移，补 SDK 契约测试 | 旧入口仍可调用。同一会话不会并发改写，独立会话可并发。每轮只有一个可信终态，已送达文本不重发 |
| 6　检索性能与后续热更新 | 单独评估 18。固定数据回放后再切换排序。#68 只在前述字段归属稳定后恢复 | 记录冷启动耗时、查询时 embedding 调用数、已知问题命中排名和降级比例。动态应用失败时保留上一份可用状态 |

**建议先合并的三个小改动**是移除完整配置日志和响应里的原值、补全单条记忆写入的回滚、让 Desktop 读取失败时停止自动写回。它们相互独立，也不依赖配置格式和业务策略的选择。

## 审查方法与验证边界

- 以 Git 跟踪文件为基准，对 `nahida_bot`、`plugins`、`nahida-bot-sdk`、`webui/src`、`desktop/src`、`desktop/src-tauri/src` 中 Python、TS/TSX、JS、Vue 和 Rust 源文件做结构盘点，共 683 个，包含源目录内的测试。对 Python 做 AST 参数统计，人工重点走读上述调用链。未逐行审阅全部文件。
- 主包 391 个 Python 文件中有 40 个函数或方法至少 10 个具名形参，含仅限关键字的参数，不计 self、cls 和可变参数。SessionRunner 3,722 行、RealBotAPI 所在文件 2,635 行、ConfigPage 2,341 行。行数用于定位，优先级依据行为证据。
- 两批本地 Python 定向用例分别报告 456 和 448 通过，共 904 个不同用例。第二批测试结束后进程因 05 所述线程滞留，已停止该测试进程。加线程来源跟踪复跑定位后，排除该例的 447 个测试正常结束。重复执行未计入总数。
- Desktop 运行 store、desktopSettingsStorage、gatewayConnectionStorage 三个文件中现有的 37 个测试，另用一个临时模拟用例验证 04。38 个断言用例通过，临时文件已清理。模拟用例核实当前会写回的行为，修复后应反向断言禁止写回。
- 复现采用临时数据库、合成 YAML 和 env、本地哈希向量、模拟 Agent、模拟存储与异常注入。未连接生产环境，未发消息，未调用在线模型，未运行全量测试、WebUI 浏览器端到端或真实 Tauri 凭据库测试。未改运行代码、配置和已有设计稿。
