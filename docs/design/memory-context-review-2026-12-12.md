# 记忆与上下文专项审查

2026-12-12 · 基线 `9ce1655` · [整体审查](./code-review-2026-12-12.md)

**最应该先保证两件事。每一轮都要把真正的问题和最近的执行结果交给模型。每一条长期记忆都要能说明谁说了什么、哪条消息是证据、对谁可见。** 目前两边都会在转换数据时丢掉这些信息。单纯调大上下文窗口、增加召回条数解决不了这些问题。

本次对照[持久记忆设计](./persistent-tool-memory.md)，保留按需查记忆、dreaming、旧版本永久保留、管理员归档和群聊以实际投递为准等约定。新提出的策略取舍在下文单独说明。

## 决策摘要

| 优先级 | 现象 | 第一处应改的边界 |
| --- | --- | --- |
| P1 | 群聊保留了旁听信息却截掉当前问题。并行工具的两份结果整组消失 | 模型输入先按用途分配预算，再渲染文本 |
| P1 | 同一会话只要有旧回放，较新的无回放纠正就可能消失 | 逐轮合并原文、执行记录与实际投递 |
| P1 | Cron 内部任务出现在群聊时间线，任务创建人还可能被误作自述者 | 区分发起者、真正发言人、记忆主体和受众 |
| P1 | 同一条消息被算成两份证据。清空会话后，已在途的整理仍能新增记忆 | 证据使用稳定来源标识，提交检查会话重置版本 |
| P1，限旧数据 | 旧可迁移标记在分类查询和按 ID 查询中得到不同结果 | 统一历史数据解释和读策略 |
| P2 | 旧会话和低优先级条目可能永远轮不到维护，切换模型后索引状态不可信 | 从未处理的数据选批次，按向量模型与维度隔离索引 |
| P2 | 称呼排序、摘要、引用和历史翻页各自截断，结果取决于走了哪条路径 | 先确定可用内容与顺序，再施加容量限制 |

**验证范围。** 27 个现有测试文件共 664 个用例通过。另写 22 个独立审查用例，其中 3 个对照通过，19 个未满足建议行为。两个字符串形式的旧标记属于同一问题，部分断言表达建议采用的产品契约，不能把 19 当成独立线上事故数。使用内存 SQLite、临时设定、模拟渠道和模型、本地哈希向量以及本机 sqlite-vec。没有查询生产数据或调用在线模型。

## 1. 模型实际能看到什么

### 1.1 群聊里真正的问题可能先被裁掉

**已复现，贯穿 Router、Runner、AgentLoop 和测试 Provider。** 使用测试字符估算器，窗口 1,400、预留 50。只发一条请求时，模型看到请求。加入三条各约 1,100 字符的旁听消息后，模型看到背景和截断标记，当前问题标记消失。两次都没有发起模型压缩。这个小窗口用于稳定触发边界，不能据此推断线上频率。

[群聊窗口](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/group_timeline.py#L482-L531) 已区分输入、引用、近期对话和旁听，且会保留输入。[SessionRunner](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L1025-L1031) 随后把全部内容拼进一条由旧到新的 user 消息。[轮内压缩](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/loop.py#L560-L570) 无旧历史可压时直接返回。[最终裁剪](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/context.py#L892-L938) 对这条消息从头部取前缀。上层保护了输入，下一层却无法辨认它。

**建议。** 将 `TimelineLine.role` 保留至预算分配结束。先为本轮所有直接输入和必要引用留位置，再装入已确认回复、相关上下文、旁听。最后按时间重排并渲染。单个原始问题自身放不下时要给出明确提示或分段处理，避免模型只看到半个问题。带图和合批场景验证每个当前 message_id 都保留。

### 1.2 最近一组工具执行成功，模型下一步却看不到结果

**已复现。** 两个同批工具各返回一段测试文本。原始执行记录有两份 7,058 字符结果。在 1,500 token 测试窗口下，第二次模型调用只剩 system 和 user，两条工具回执都没有。现有 [压缩测试](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/tests/test_model_compaction.py#L504-L542) 覆盖分两步的大工具结果，未覆盖同一步的多份大结果。

[保护消息裁剪](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/context.py#L687-L760) 尝试一次压短一条消息。若拿掉任意一条后，其余内容仍超过预算，每次都会跳过，最后按整组丢弃。[会话循环](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/loop.py#L480-L513) 继续请求模型，可能造成重复查询、重复尝试已完成的工作，或把“没有看到结果”解释成“没有执行”。

**建议。** 先保留每个 call ID、工具名、状态以及短结果，再按剩余预算扩充正文。完整内容保留在原始 transcript。最小配对仍放不下时返回明确的输入预算错误。验收需要同时检查下一次 Provider 请求和原始记录。

### 1.3 兜底摘要改变了历史文本的角色

**已复现到模型请求对象。** 禁用模型压缩，放入过长的历史用户消息。[同步摘要](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/context.py#L851-L867) 将其前 120 字符放进 `role=system` 的 `history_summary`。模型压缩成功时，[另一条路径](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/compaction.py#L71-L79) 却把摘要当作历史 user 数据。两者丢弃和标记来源的规则不同。

**建议。** 所有历史摘要复用相同的数据角色和历史标记，保留原始角色、来源和引用边界。明确区分固定指令与模型生成、用户引用、工具原文。[长期记忆注入](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L2072-L2080)、[KB 注入](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/knowledge_context.py#L191-L198) 也应纳入这份投影规则。此处只验证了角色转换，未用线上模型评估行为影响。

### 1.4 窗口和前缀还有三个边界

- **硬预算可以为零。** 对未声明能力的模型只设 `context.max_tokens=8192`，默认预留仍为 10,000。实测可用量为 0，短请求也被丢弃，结果只含 system。[设置模型](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/config.py#L128-L145) 分别验证字段，[预算](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/context.py#L269-L294) 将结果钳到 0。应在选定模型、扣除工具表与稳定前缀后检查能否容纳最小请求。
- **计数窗口会跳过中间组。** [截断函数](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/context.py#L168-L221) 的注释要求遇到放不下的工具组就停止，实际会继续拾取更老的短消息。测试序列“旧问题、完整工具组、最新答复”在两条预算下只剩旧问题和最新答复。连续对话建议保留连续后缀，独立相关片段另标来源。
- **稳定前缀被重复构造。** 开启模型压缩时，[预检查](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/loop.py#L545-L558) 和 [正式组装](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/context.py#L402-L447) 都会读取工作区和技能目录。建议每轮开始时生成一次前缀和计数，模型步骤复用。下一轮才读取用户新改的工作区指令。此条为代码走读。

## 2. 原始历史、执行回放与群聊投递

### 2.1 有一条回放就放弃其他原文，会丢掉最近的纠正

**已复现。** 同一会话中，第一轮有原文和完整回放，第二轮只有用户纠正和助手确认两条原文。再次加载普通历史，只取到第一轮。额外加入的 system 事件仍能出现。原文仍在 SQLite，丢失发生在组装输入时。

[回放查询](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_agent_run_repo.py#L202-L214) 只取带 transcript 的行。[Runner](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L1623-L1680) 在任何一轮能投影时将整个窗口切到回放，只额外合并 system 和 subagent 事件。[保存失败](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L3432-L3457) 按设计不会中断整轮，故障降级和旧数据混用都会造成这种部分覆盖。

**建议。** 在原文行和对应执行记录上共享 run_id，单轮判断可用性。回放可用时补入配对的工具过程，缺失时保留该轮原文。老数据优先用已有稳定引用精确匹配，无法可靠配对时保留原文，不按相近时间或相同内容强行配对。测试覆盖中间缺一轮、最近一轮失败、工具发出的语音和外部事件。

### 2.2 群聊回放排除了内部任务，时间线仍把它显示成群成员发言

**已复现。** 让 main 模式 Cron 在群会话中执行内部测试提示，模型只返回 `NO_REPLY`。下一条人类消息触发的模型输入中，Cron 提示仍成为一条 `group_message`，尽管它从未在群里发送。

[Cron](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/scheduler/service.py#L1043-L1087) 沿用主会话并构造创建者上下文，[持久化](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L3304-L3310) 把任务提示写成 user 行。[群时间线](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/group_timeline.py#L278-L317) 排除 node 和 steer，却接受 cron_trigger。相比之下，[工具重放](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/runtime/transcript.py#L334-L352) 已区分来源。两条路径以不同规则决定什么属于这个群。

**建议。** 源事件明确标记为真实入站、旁听、已确认群投递、内部任务或派生上下文。群聊对话只呈现真实入站、允许的旁听和实际送达内容。main 需要延续任务状态时单独提供任务摘要。原始历史工具当前按 [会话前缀](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_repo.py#L496-L510) 跨派生会话查询，已有 [测试](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/tests/test_chat_history_tools.py#L303-L346) 依赖这一点，应保留可追溯性并标注来源，避免悄悄改变查询范围。

### 2.3 同一段对话，模型按发言顺序看，dreaming 按落库顺序看

**已复现。** 对测试群发出一次普通提问，存储顺序为第 1 行 `group_delivery`、第 2 行 `user_input`。按平台时间整理后是第 2 行、第 1 行。后台整理读取的仍是“先答后问”。

[消息确认](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/router.py#L773-L797) 在流式回复时立即写入，[用户原文](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L600-L609) 等到流消费完才持久化。[后台取数](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_repo.py#L35-L42) 按 ID 前进，[输入构造](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/dreaming.py#L26-L43) 直接按该顺序拼接。[证据时间](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/attribution.py#L31-L54) 取的是记录创建时刻，[存储适配](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/sqlite.py#L291-L301) 没有转交调用方传入的 created_at。平台时间原本保存在 message_context。

**建议。** 将“处理到哪一行”与“事情发生顺序”分开。短期先按 ID 领取批次、按事件时间展示，复用 [群历史排序](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/group_timeline.py#L404-L432) 的平台规则，提交仍使用原领取批次的最大 ID。跨批次乱序需要更早记录入站，或让未闭合对话在相邻批次间可拼接。单纯对当前批排序无法解决跨批次问题。

### 2.4 压缩检查点能失效，但不能保证覆盖连续、写入单调

**局部复现。** 让相同会话、相同记忆修订号的两个保存调用先写较新摘要，再写较旧摘要，读到的为旧摘要。另在历史压缩入口模拟修订号读取异常，异常直接冒泡。没有假定生产一定存在并发写摘要。

[检查点读取](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_compaction.py#L52-L81) 用时间字符串判断已覆盖范围，[保存](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_compaction.py#L186-L219) 检查记忆修订号之后再单独写 metadata，没有检查旧水位。[历史预读](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L1545-L1557) 和 [回放预读](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/session_runner.py#L1634-L1647) 只加载最近一段。长时间压缩失败、修订失效或重放缺口之后，不能保证重建涵盖所有之前的事实。

**建议。** 增加稳定游标和覆盖区间。提交时在同一事务比较原水位、历史重置版本和相关修订号。缺段时明确标注“最近一段摘要”。读取检查点失败则回到允许的原文窗口，禁止复用无法验证的旧摘要。先保留已有全局修订号，再根据失效频率判断是否需要分范围。

## 3. 谁在说话，哪条消息能成为证据

### 3.1 任务创建者可以被当作偏好自述者

**已复现到写入策略。** 给会话上下文保留任务创建者账号，设置 `origin=cron_trigger`，不提供任何入站消息。请求生成称呼偏好，结果被标记为 `self_report`、置信度 0.9，证据的 message_id 为空。实验没有让真实定时任务修改任何人的记忆。

[即时证据](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/attribution.py#L56-L75) 把上下文里的 actor 固定写成 user。[称呼校验](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/address_preferences.py#L60-L69) 和 [评分](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/assessment.py#L31-L66) 用账号与角色认定自述。[批量候选](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/attribution.py#L113-L143) 只要求整组引用中至少有一条合格用户消息。额外实验中，一条 Alice 的普通发言加一条带 Bob 账号的 Cron 行，也能使 Bob 的偏好通过自述检查。

另一个方向是身份关联关闭时，Router 仍有已认证账号，[可选解析器](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/identity/resolver.py#L83-L95) 返回空，[当前发言人解析](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/identity/policy.py#L210-L235) 却只读 sender_account_key。使用“有认证账号、无 Person 解析结果”的真实消息替身，当前发言人称呼写入被拒绝。这项需要明确身份功能关闭时的产品语义。

**建议。** 分开表示执行发起者、原话作者、被描述主体和回复受众。即时写入只允许真实入站建立自述。批量写入按每条来源独立判断是否能证明该主体。Cron、派生摘要、子任务中复制的父对话可以提供线索，只能引用原始证据。身份关联关闭时可保留本聊天的已认证作者，仍不做跨渠道 Person 扩展。

### 3.2 只用数字子串确认第三人，可能把无关消息绑定到错误主体

**已复现。** 合成批次中一名参与者账号末段为 `7`。另一人说“Meeting starts at 17:00”，只引用这句，也通过了关于账号 7 的第三方主体确认。测试验证的是主体识别，未把这条转述当作称呼偏好。

[引用检查](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/attribution.py#L141-L170) 将完整账号、末段 ID 和不重复的显示名放进同一个子串判断。建议优先使用平台结构化提及、明确引用对应的发言人和规范账号。纯数字、模糊显示名只能产生待审建议。主体识别与是否自述分别判定。

### 3.3 同一平台消息从工具和后台各走一次，会产生补充版本

**已复现。** 工具在本轮原文落库前记下一个事实，后台再从同一条原文提取同一句话。旧证据为 `(turn_id=0, message_id=msg-alice)`，新证据为 `(turn_id=1, message_id=msg-alice)`。新版本指向旧条目，evidence_count 变为 2。这里确认的是重复计数和多写版本，未观察到每次必然提高分数。

[补充证据合并](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/consolidation.py#L794-L839) 比较整个 EvidenceRef。即使消息相同，落库 ID、时间和来源不同也会被当成新证据。相反，[批内去重](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/consolidation.py#L969-L980) 按正文和主体取第一条，相同陈述在两条独立原话上分别被提取时，另一组证据可能丢失。两种去重的粒度恰好相反。

**建议。** 引用保留来源聊天、渠道、平台消息 ID 与实际作者。优先使用平台保证唯一的消息标识，缺失时用原始会话和 turn_id。即时引用在落库后补全，观察、主动加入、子任务副本均指向同一来源。先校验证据再合并集合，只有新独立证据或真实订正才产生新版本。文本相同不足以证明来源相同。

### 3.4 旧可迁移标记的解释分叉

**已复现，仅限相应旧数据。** 在开启 soft_scope 的临时库中放入外部聊天的公开记录。布尔值 `false` 在三种入口都被排除。兼容字符串 `"false"`、`"off"` 在普通搜索与按 ID 展开中被排除，分类目录仍返回该记录。当前 [统一写策略](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/write_policy.py#L66-L75) 会将新写入规范化，未检查已有数据库是否存在这类旧行。

[Python 规范化](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/portability.py#L16-L36) 识别多种历史表示，[分类 SQL](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_catalog.py#L33-L57) 只和数值 0 比较。[检索适配器](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/retrieval/adapters.py#L335-L352) 又做了一层 Python 过滤。[知识库提升](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/knowledge_base/promoter.py#L110-L119) 单独用布尔值身份判断。

**建议。** 用一套数据样例同时测试 SQL 和 Python 的可见性规则。当前版本先让所有入口一致排除明确禁止迁移的旧值，在 LIMIT 之前过滤。需要数据整理时先做只读分类计数，保留缺失值与明确否定值的差别。受众范围不由召回排名、置信度或关系边决定。

### 3.5 称呼、版本和证据展示的顺序容易让有效记忆消失

- **本群称呼被先截断。** 在 soft_scope 下写入本群称呼，随后写入 20 个较新的其他群可迁移称呼。按工具默认上限 20 查询，本群称呼消失。增至 30，本群称呼排第一。[目录 SQL](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_catalog.py#L81-L90) 先按更新时间截断，[应用层](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/service.py#L279-L302) 再做 [称呼排序](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/address_preferences.py#L72-L86)。应先按当前聊天、适用范围、可见新版本排序，再限制数量。
- **证据越多越难展示。** 只改变一条短事实的证据数量，1 条时能显示，150 个不同时间的合成引用在 4,000 字符预算下显示“No matching durable memory found.”。[渲染器](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/rendering.py#L59-L124) 先铺开所有 ID 和时间，头部塞不下就跳过事实。建议保留主体、范围、证据总数和少量代表性引用，完整清单在管理视图按需展开。
- **修订仍依赖候选池。** [版本排序](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/assessment.py#L79-L115) 只识别已命中新旧条目的替换关系。这与当前设计一致。对“旧名称→完全不同的新名称”这类查询，建议在最终排序前补查一跳可见后继，再决定是否降权。保留旧条目按 ID 可读，不让关系链接扩大读取范围。

## 4. 后台整理与向量维护

### 4.1 清空历史没有使在途整理失效

**已复现。** 先把一条真实格式的测试消息交给 dreaming，模拟 Provider 等待。此时走 `/reset` 使用的清空方法，确认删除 1 行，再放行模型结果。最终 `applied=1`，新增记忆仍指向已经不存在的 turn。这里没有要求删除重置前已形成的长期记忆。

[清空](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_repo.py#L528-L549) 更新 history_reset_at 并移除压缩摘要。[整理提交](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_repo.py#L114-L182) 只比较旧 dreaming 游标。即便旧值都是 0，这个比较也会通过。[规则后台队列](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/task_runtime/postprocess.py#L100-L115) 可以等待自身任务，但 [Scheduler](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/scheduler/service.py#L595-L627) 单独启动 dreaming。只给清空动作套这把队列锁覆盖不到后者。

**建议。** 领取批次时记录会话重置版本，先可复用现有 history_reset_at。进入短写事务后同时比较重置版本、旧游标和证据是否仍存在。变化时返回 stale，放弃本批的新增和游标推进。规则后台任务和摘要提交采用同一边界，模型调用期间不持有 SQLite 写锁。

### 4.2 能解析 JSON 不代表本批已经完整处理

**已复现。** 假模型返回合法空数组 JSON，结束原因为 `length`。整理结果是 `applied=0`，仍将游标从 0 推到 1。[Dreamer](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/consolidation.py#L396-L425) 只解析 content，而 [模型压缩器](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/compaction.py#L250-L259) 已能检查截断、拒答、工具调用和协议异常。

**建议。** 复用响应完整性判断，再做各自的结构校验。正常空结果可推进，临时错误重试，输入被拒或单条过长继续保留现有可审阅的 deferred 分支。另将“输入太大”“有效空结果”“有待审候选”“已落库”分开计数，避免只看 applied 数。

### 4.3 两处后台任务都先截取固定候选，再找未处理项

| 维护路径 | 隔离结果 | 源码与原因 |
| --- | --- | --- |
| 梦境整理 | 1 个有待处理原文的旧会话，后建 20 个空会话。连续 3 次调度选择共 60 次，始终是同一批 20 个，旧会话 0 次 | [Scheduler](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/scheduler/service.py#L629-L658) 先取 [最近活跃会话](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_repo.py#L551-L559)，之后才查看游标 |
| 长期记忆向量 | 100 条高重要性记忆加 1 条低重要性记忆。连续刷新新增 `100 → 0 → 0`，第 101 条仍没有向量 | [仓库](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_repo.py#L913-L932) 先按重要性截 100 条，[刷新器](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/sqlite.py#L826-L871) 再跳过已经生成的向量 |

第一行用调度替身记录选中的 session，未执行 60 次模型请求。第二行使用真实 SQLite 写入与本地哈希向量。这里的 100 是长期记忆维护的默认批量，与独立 KB 集合的文档数无关。

**建议。** 先筛选有待处理行的会话，再以最早未处理时间和最近成功时间做公平选择。向量维护按未完成的条目 ID 分批，先排除相同配置下已完成项，再做 LIMIT。给显式写入、更新和管理变更提供同一维护入口。现有 [工具写入](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/api_bridge.py#L1599-L1653) 没有主动安排向量刷新，当前主要依赖规则或 dreaming 恰好产生新增。未开启 embedding 时不发起模型调用。

### 4.4 向量缓存没有完整标识所用的模型，索引损坏后也缺少补偿

| 验证 | 观察结果 | 建议 |
| --- | --- | --- |
| 同 Provider、同模型，维度从 16 改成 32 | 重新生成 0 条，按新维度查不到原条目 | [已建键](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_repo.py#L1048-L1067) 与 [查询](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_repo.py#L1024-L1046) 使用不同条件。将维度纳入有效性判断，验证实际返回维度 |
| 两个不同模型同为 16 维，只有旧模型有向量 | 新模型 JSON 路径返回 0 条，sqlite-vec 路径返回旧模型的 1 条 | [索引查询](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/storage/vector.py#L213-L229) 丢掉 embedding_id，[上层判断](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/sqlite.py#L896-L936) 只核对条目范围。按向量空间分索引，或保留 embedding_id 并校验命中来源，不足时使用同模型的备选路径 |
| JSON 写成功后，模拟索引写入失败 | 下轮刷新没有再次调用索引 upsert | [写入顺序](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/memory/sqlite.py#L764-L801) 和内容去重使两种完成状态混在一起。区分向量已生成和已入索引，从已有向量修复索引，避免重复计费 |

**另一个规模限制。** JSON 兜底查询默认只取同范围最近 1,000 条向量再排相似度。这是代码走读结果。要支持大范围精确兜底，可以按稳定游标分块计算 top-k，或明确记录本次为部分扫描。先测端到端耗时，再决定是否扩大扫描上限。

### 4.5 记忆与知识库之间还需要明确订正语义

[提升逻辑](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/plugins/knowledge_base/promoter.py#L146-L181) 将符合条件的记忆复制进知识库，并留下 promoted_from_item_id。[自动召回](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/knowledge_context.py#L129-L137) 在工具模式下排除提升来源，这是应保留的约束。当前代码中未看到手动归档或订正记忆后自动同步旧 KB 副本的机制。

建议先确认复制策略。若 KB 是独立出版物，管理页应提示存在关联副本并允许单独撤回。若它只是记忆的派生视图，订正、归档后就应失效。此处属于设计取舍，未证明线上启用了该功能。

## 5. 建议的重构边界

### 5.1 用三份不同的记录回答三个问题

| 记录 | 需要回答的问题 | 应持有的信息 |
| --- | --- | --- |
| 聊天原文与投递事件 | 人实际说了什么、群里实际看到什么 | 原始 ID、聊天和会话、作者、事件时间、入库序号、引用、投递确认、来源类型 |
| 一轮模型执行 | 模型当时收到什么任务、调用哪些工具、结果如何 | run_id、来源原文引用、工作区、调用与结果配对、可信终态。临时背景只在当轮使用 |
| 长期记忆与版本关系 | 哪个主体有什么事实、谁提供证据、现在是否适用于这个受众 | subject、scope、sensitivity、portable、规范化证据引用、修订与冲突关系。版本按设计保留 |

三个集合已有对应存储。先利用现有 metadata 和 ID 打通关联，压缩摘要、展示文本、向量索引均按可重建数据管理。保留 [现有记忆回放过滤](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/agent/compaction.py#L43-L68) 对工具正文的处理，保留 [条目及游标原子写入](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/db/repositories/sqlite_memory_repo.py#L114-L182)，保留 [已确认群投递](https://github.com/AI1379/nahida-bot/blob/9ce16557e0cac9b9e1c27544a8406da9bff5bd7d/nahida_bot/core/router.py#L773-L797) 作为实际群回复的依据。不要让推理用的 user 角色自动成为人类发言证明。

### 5.2 每个入口先声明读取目的

下表为建议契约。权限沿用现有策略，新增的约束主要是来源、适用受众、投影和预算的一致性。

| 入口 | 可用依据 | 应验证的边界 |
| --- | --- | --- |
| 交互群聊 | 当前输入、允许旁听、明确引用、已送达回复、适用的完整工具组 | 内部任务不显示为群成员发言。直接请求优先于旁听 |
| 私聊普通历史 | 本会话原文、每轮可用的执行回放、明确外部事件 | 混合窗口不遗漏无回放轮。历史重置生效。已移除的旧记忆工具正文不重新注入 |
| 自动长期记忆与社交上下文 | 自动开关、受众、主体、可迁移性、注入预算 | 默认关闭。开启后按更严格的自动召回规则，不能由插件自行扩大 |
| `memory_read` 搜索、分类与 `memory_get` | 同一受众下的可见条目和可见链接 | 搜索相关性、精确称呼和按 ID 展开可以分别排序，基础可见性一致 |
| 原始历史工具 | 现有聊天授权、查询范围、来源和时间 | 区分群发言、派生会话及任务记录。明确“前后文”是事件时间还是入库顺序 |
| 后台整理 | 可追溯原话与必要对话背景 | 引用必须指向实际证据，助手输出、Cron、复制的父会话不独立增信 |
| 管理视图 | 已有管理权限下的审阅范围 | 能审阅旧版、已归档和待审，不意味着能向当前聊天复述 |

### 5.3 先拆决策，再移代码

1. **输入预算。** 从 SessionRunner 提取一个纯函数，输入为当前请求、群聊结构、历史组、工具组和模型预算。输出为保留的消息、截断原因及各段计数。ContextBuilder 负责统一计量和最终渲染，AgentLoop 负责决定何时尝试模型压缩。避免三个地方各裁一次当前输入。
2. **历史投影。** 在 TranscriptProjector 外侧按轮合并原文与回放。将群聊来源判断、排序和消息去重提炼为可复用规则。聊天展示与 dreaming 共享事件身份，不强迫二者使用相同的可见范围。
3. **证据与读取。** 扩展现有 EvidenceRef 的归一化和自述判定。长期记忆写入、更新、规则提取、dreaming、称呼判断都调用它。由 MemoryService 统一构造读取范围和过滤参数，SQLite 在 LIMIT 前处理，服务返回前复核。保留管理 API 单独入口。
4. **维护。** Scheduler 只安排时间和限额。MemoryDreamingService 领取有待处理原文的会话。向量维护领取有缺口的条目。模型调用在事务外完成，短事务只负责复核与提交。队列和命令之间共享重置与修订条件。

### 5.4 哪些参数保留，哪些应该收敛

| 当前参数和常量 | 建议 |
| --- | --- |
| `router.max_history_turns`、群聊 `max_messages`、固定 4 轮互动、最多 200 条回放、2,000 条预取 | 区分原始行数、完成轮次和模型消息数。对外暴露用户能理解的保留轮次，预取倍数留在存储层 |
| `max_tokens`、`reserved_tokens`、模型有效窗口、工具表成本、`compaction_history_tokens` | 计算一次硬上限与软阈值。压缩触发阈值不能挤掉当前请求最低预算 |
| `max_injected_chars`、工具读取长度、称呼候选 20、证据列表 | 分开管理“取多少候选”和“显示多少字符”。显示不下时返回有截断标记的短视图 |
| `memory_dreaming_session_limit`、`recent_turn_limit`、批次 12,000 字符、已有条目 20 条与 8,000 字符 | 时间与周期归调度，证据批次与既有记忆预算归整理服务。只有真正展示给模型的已知 ID 才能作为订正目标 |
| 向量刷新 100、JSON 扫描 1,000、向量索引与数据模型 | 批量表示单次工作量，不能变成总覆盖上限。索引有效性至少包含 Provider、模型、维度和内容版本 |

## 6. 合并顺序与验收

| 批次 | 改动 | 通过条件 |
| --- | --- | --- |
| A | 群聊来源过滤、当前输入预算、同批工具回执与摘要角色 | 模型实际请求保留当前问题、所有必要 call ID 和状态。背景不足先裁背景。Cron 内部提示不伪装成发言 |
| B | 原文与回放按轮合并，证据身份和作者判定统一 | 混合历史的最新纠正恰好出现一次。同一原话经工具、观察、后处理只算一次。第三方数字巧合与任务账号不构成自述 |
| C | 重置边界、检查点、后台公平调度 | 并发清空后旧任务不新增条目。旧摘要不覆盖新摘要。截断结果不可当作成功空批。冷会话仍能推进 |
| D | 目录可见性、精确称呼、索引修复 | 同一受众下入口对旧数据判断一致。高噪声下本群称呼仍优先。超过一个批次能最终补齐，同维异模型不混查 |

建议先增加只记录计数和状态的观测项，包含本轮直接输入数与最终保留数、缺回放轮数、截断的工具组数、证据去重数量、最老待处理时间、向量缺口与索引缺口。避免在日志写原文、工具正文和个人偏好。历史数据修订先在独立副本上演练，无需删除旧对话或重写所有记忆。

## 7. 本地复现说明

本机的独立审查用例位于 `artifacts/memory-context-review-9ce1655/test_contracts.py`，已由本地 Git 排除规则忽略，没有并入原测试套件。运行目录为项目根目录。

```powershell
.venv/Scripts/python.exe -m pytest -o "addopts=--tb=short" -q artifacts/memory-context-review-9ce1655/test_contracts.py
```

| 对应章节 | 用例主题 | 当前结果 |
| --- | --- | --- |
| 1.1–1.3、2.1–2.3 | 直接问题有无背景、工具配对、摘要角色、部分回放、Cron 提示、问答顺序 | 1 通过、6 未满足 |
| 3.1–3.5 | 自述、主体消歧、证据去重、称呼和三种可迁移标记 | 1 通过、6 未满足 |
| 4.1–4.4 | 在途重置、模型截断、会话选择、向量覆盖、维度、模型隔离和索引恢复 | 7 未满足 |
| 保留行为 | 旧记忆查询正文已替换，工具配对 ID 与原始记录仍保留 | 1 通过 |

其余小实验和代码走读单列在对应章节。涉及模拟的并发、预算和故障只证明这些路径可达。未运行真实群聊、线上模型或生产规模性能回放。上述修改均为建议，未变更运行代码、数据、配置或部署。
