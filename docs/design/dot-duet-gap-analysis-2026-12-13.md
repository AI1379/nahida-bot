# 与 dot / Duet 的差距诊断

> 2026-12-13。对象：OpenAI **dot**（2026-09-29 发布，GPT-6 Astra）与 Anthropic **Claude Duet**（2026-12-10 GA）。
> 方法：读官方文档/系统卡/上手实测 + 对 `nahida-bot` HEAD `9ce1655` 做代码审计。代码结论都带 `file:line`，
> 产品结论都带链接。凡是我推断而非来源明说的，标"推断"。

---

## 0. 结论

**差距不在模型，也不在插件数量，而在"工作单元"。**

Nahida 的工作单元是**一次回复**：来消息 → 跑循环 → 出文本 → 释放。dot / Duet 的工作单元是**一个跨天持久、
可被唤醒、带产物的任务**，对话只是它的 UI。

这一条选择决定了其余全部差异：为什么它们能"你没说话也在干活"，为什么它们能中途问你、事后补票，
为什么它们敢跑 40 分钟的工具，为什么你关了 app 它还在跑。反过来，Nahida 现在把"跨对话推进"模拟成
**cron 每次重新念一遍 prompt** + **子代理一次跑完**——两者都不携带目标状态，所以每件事都从零开始。

一句话：*你的 agent 很会回答，但不会"接着做"。*

---

## 1. 先把参照物拆开

### 1.1 dot 的真实机制

- **持久 Linux VM + Chrome**，不是每轮新沙盒。有自己的文件、软件、浏览器会话，"cloud computer snapshots
  跨会话保留"（[computers-and-apps](https://learn.chatgpt.com/docs/dots/computers-and-apps)、
  [enterprise security](https://learn.chatgpt.com/docs/enterprise/dots-security)）。**磁盘就是任务的工作记忆**。
- **没有任务对象**。只有三类显式对象：Scheduled（时间/时区/截止/通知条件/目的地）、Activity（每个委派工作
  一条时间线）、以及一条超长主线程。官方原话："more than one responsibility at a time… switch tasks,
  add a detail, or change priorities in the same conversation"
  （[tasks-and-memory](https://learn.chatgpt.com/docs/dots/tasks-and-memory)）。ZDNet 的抱怨也在这：
  "no folder or project mechanism… one long thread… maddening"。
- **主动研究是代码强制的只读模式**："Proactive research itself doesn't send messages, change connected
  apps, or control a browser or computer"，"We enforce these limits in code"
  （[safety](https://openai.com/index/how-we-build-safety-security-and-privacy-into-dots/)）。这一点很关键：
  它把"未授权就不能动手"变成架构约束，而不是提示词祈使句。
- **Auto-review 是模型之外的第二个模型**，跑在 dot 环境外，检查指令/Custom Rules/内置安全要求；
  被拒时把原因告诉 dot，dot 再决定重试/换路/问你/停。
- **权限是四值、按动作**：`Take action without asking` / `when you say so` / `Ask before` / `Hand off`
  （[controls](https://learn.chatgpt.com/docs/dots/controls)）。另有一层不可覆盖的硬交接（改密码、转账）。
- **子代理扇出 + 时间预算**：dot 把活分给并行后台代理再汇总；系统卡说用 "time-budget setting" 而不是步数
  上限（[系统卡 §12](https://deploymentsafety.openai.com/gpt-6-astra/safeguards-for-dots)）。
- **记忆是黑盒**：不能逐条查看/删除/修改，连接器已进入上下文的内容断开也不删（
  [FAQ](https://help.openai.com/en/articles/20001529-dots-privacy-security-and-safety-faqs)）。

### 1.2 Duet 的真实机制

- **Tasks 是一等对象**：共享待办清单，可新增/接受建议，每个 task 有自己的页面，"Claude Duet posts in your
  main thread when a task is done or needs a decision"
  （[help](https://support.claude.com/en/articles/17631495-get-started-with-claude-duet)）。
- **主动是轮询，不是订阅**："checks your connected apps every few hours"。理由是成本："checking nonstop
  would use up your plan's limits much faster"。实测：要求"紧急邮件提醒"后它答"每小时查"，默认约一天 4 次
  （[PC Watch 2026-12-11](https://pc.watch.impress.co.jp/docs/topic/feature/2163342.html)）。
- **云端计算机 + 独立的浏览器 VM**：浏览器跑在和 agent 工作机分开的 VM 里，agent 只能通过固定命令
  "开页/点击/输入"驱动，拿回文本、截图、下载（[safety](https://claude.com/resources/articles/claude-duet-safety-privacy-and-security)）。
- **审批在模型外**："The approval card and the separate check sit outside the model, so nothing the agent
  reads can answer the card." 凭证用占位符 + 代理注入，模型永远拿不到真值。
- **产物有位置**：研究简报、财务模型、 slide deck 出现在 **Make** tab；task 页面可以中途 steer。
- **静默是设计**：主线程只在"完成"或"需要你决定"时说话；其余留在 task 列表。GA 的一条主要改动就是
  "asks about a third less often"，并"等你说话停顿再发"。

> 注：2026-12-09 那份 async tools changelog 属于 **Claude Platform / Managed Agents**，不是 Duet 的条目。
> 但它是同类架构的必需品（多个结果 / `status:"running"` / 显式 `wait`），我在 §3-L3 按机制引用，不当作
> Duet 的既成事实。

### 1.3 去掉包装后的六条共性

1. **持久环境承载任务状态**（磁盘/浏览器/profile 跨会话活着），对话只是索引。
2. **任务账本是一等对象**，可被用户看到、接受、steer、标记完成；会话不是。
3. **时间轴**：agent 自己决定何时醒（定时、轮询、事件），而不是只有被 @ 才存在。
4. **工具可以晚点返回**：并发与等待是一等状态，不是"卡住"。
5. **审批与安全检查在模型外**，可以事后补票，模型不能自己给自己发许可。
6. **可见性=信任的替代品**：activity 时间线、task 页、产物 tab、可接管浏览器。

### 1.4 他们也没解决的（别照抄）

- dot 的记忆**不可逐条编辑**，没有 provenance、没有按连接器遗忘——这一项 Nahida 现在的
  `memory_items + candidates + WebUI` 反而更强。
- 轮询导致延迟可预测但不可消除（Duet：urgent 邮件也可能等一小时）。
- 过度通知与"幻觉进度"是两家共同的公开故障：ZDNet 三周只收到一条有用消息，第一天却推了 2023 年的客服邮件；
  有创始人的 dot 给搬家公司/保险公司发了约 300 封邮件；论坛有"反复声称任务在跑，其实没在跑"。
- dot 自己承认"*A completed run doesn't by itself confirm that the requested result was achieved*"。
  也就是说：**它们把"跑完"和"做成"分开**，把验收权留给人。

---

## 2. Nahida 今天实际是什么

### 2.1 工作量分布（这是第一个信号）

| 模块 | LOC | 占比 |
|---|---:|---:|
| `plugins/` | 21,505 | |
| `agent/` | 19,654 | **22%** |
| `core/` | 13,650 | |
| `channels/` | 13,472 | |
| `gateway/` | 10,202 | |
| `db/` `scheduler/` `identity/` `cli/` `auth/` `node/` | ~8,900 | |

平台/管道 ≈ 67k 行，agent 本体 ≈ 19.7k 行。三个文件撑起整个对话路径：
`core/session_runner.py` 153 KB、`agent/loop.py` 81 KB、`core/router.py` 74 KB。
最近两次审查（`code-review-2026-12-12.md`、`memory-context-review-2026-12-12.md`）全是配置解析、
记忆归因、上下文预算——**都在把"聊天机器人平台"做扎实**。

### 2.2 一次对话的完整生命周期

```
消息 → Router 排队 → SessionRunner 组装(历史+记忆+KB+插件) → AgentLoop(max_steps=8)
     → 每步: 一次 provider 调用 + 一批工具(串行/白名单并行) → 无 tool_calls 即完成
     → done 事件 → 发一条消息 → 再落库(transcript + turns) → 释放 run
```

硬事实：

- `max_steps` 默认 **8**（`core/config.py:80`），`config-run.yaml:253` 是注释掉的；
  AGENTS.md 说线上设成 128——但那是常量，不是预算。
- 工具单次 135 s，`exec` 上限 900 s（`core/config.py:84,600`）。
- **reply 就是 done**：`_LoopRuntime` 是局部变量，recorder 在 `finally` 里收尾，transcript 只在循环**结束之后**
  才写库（`core/session_runner.py:606,3244`）。进程在这个窗口死掉 = 整轮蒸发。
- 工具契约是"一个协程返回一个结果"，循环 `await` 到超时（`agent/loop.py:66-72,1735-1766`）。
  **没有任何"还在跑，稍后给你"的通道。**
- 子代理确实存在，但：`asyncio.create_task` 在进程内、重启不恢复、`LOST` 状态定义了却从不写入
  （`agent/orchestration/models.py:28`）、父会话不会被唤醒、完成通知 **默认关闭**
  （`core/config.py:92-95`）、子代理连 `message` 都被 denylist 挡住（`orchestration/policy.py:24`）。
- `background_tasks` 表只有 `title / summary / status / error`——没有目标、约束、产物、下一步
  （`db/engine.py:91-111`）。
- cron 是**唯一**真正持久且重启可恢复的任务（`scheduler/service.py:124-155`），但每次 fire 是一次全新 run +
  一段重新念的 prompt，且 cron 内禁用 `cron_*`（`service.py:50-52`）——长计划没法自己续期。
- 全局 grep `request_approval|await_user|ask_user|consent_queue` = **0 命中**。没有"问一句并等回答"的原语。
- 主动机制共 7 套（cron、joiner、engagement 续接、inner thoughts、daily brief、notification router、
  pomodoro），**没有一套是"承诺未兑现"驱动**，只有"时钟 + 模板"和"观察群聊 + 门控"。
- 自动记忆召回默认 **OFF**（`core/config.py:276`）；没有召回时，长期记忆只在模型主动调 `memory_read` 时才可见。
- 只有"称呼"是 typed preference（`agent/memory/address_preferences.py`）；没有工作风格模型、没有反馈回路；
  `memory_candidates` 是只读账本，没有审批/拒绝路由——被 defer 的记忆永远出不来。

### 2.3 已经有的、被低估的资产

- **证据链记忆**：subject/scope/confidence/evidence_turn_ids 四件套，置信度按证据类型封顶
  （self_report ≤0.95 / third_party ≤0.75），supersede 要求同主体+新证据。这比 dot 的黑盒强。
- **人格连续性**：SOUL/AGENTS/USER 文件 + social snapshot（scene/feeling/thoughts，带 message id 证据）。
- **本地执行 + 桌面控制 + 群社交 + KB**——这些是 dot/Duet 没有的差异化，不该为了"像它们"而砍。
- **SSE + agent_runs/agent_run_events 账本已经写了**，只是没有页面消费（`gateway/services/event_broadcaster.py:238-268`
  vs `webui/src/api/events.ts:7-20`）。

### 2.4 三个探针（把差距变成可执行的测试）

| 探针 | dot / Duet 会怎样 | Nahida 今天会怎样 | 缺的原语 |
|---|---|---|---|
| **A. 跨天任务**："读完这 30 页 PDF，明天给我摘要，看不懂的问我" | task 进 Tasks 列表；云端磁盘存中间笔记；明早 brief 里给你，需要决定时进主线程 | 要么当天一轮硬啃（超 8 步就静默失败），要么 cron 明早**重新**从零读一遍 | 任务状态 + 唤醒 |
| **B. 长工具**："跑这个 20 分钟脚本，然后按结果改配置" | 工具返回 running，agent 继续干别的，结果到了再回来 | 循环阻塞 135 s（exec 900 s），期间接的新消息排队；超时即失败 | 异步工具 |
| **C. 需许可的动作**："发邮件给 X，发之前问我" | 审批卡：动作/目的地/每个收件人，Allow once 或标准规则 | 没有原语。要么预授权，要么被 `risk_review` 静默拒（`identity/authorization.py:354-358`） | 待决队列 |

这三条是**可验收的**：每条都能写成 integration test，现在是红的。

---

## 3. 问题出在哪：五层归因

按"不改就永远补不上"的严重度排，不按实现难度。

### L0 元问题：投入结构

67k 行平台 vs 19.7k 行 agent，最近两次深度审查全是配置/记忆 plumbing。
这不是浪费——平台确实要稳——但**"agent 会干活"这件事一直没有被当成一个独立的产品面去设计**，
它是"聊天"的副产品。每一次新能力都是加一个插件或加一个 cron，于是主动能力长成了 7 套各自为政的发射器，
没有一张共享的"现在什么重要"的表。

**这是最根本的答案：问题不在某个模块，在于工作单元选错了，然后所有努力都在为这个选择打补丁。**

### L1 工作单元（根）

证据：`background_tasks` 只有 title/summary/status；cron 存的是 prompt 字符串；`plan.json` 是可选的工作区文件，
不自动进上下文（`plugins/builtin/tools/plan.py:127-142`）；记忆里有 `kind=task` 但没有任何对象把
"一个承诺"和"一个定时器""一个子代理""一个产物"连起来。

后果：
- 跨对话推进 = 重新叙述意图。模型每次都得从 prompt 里重新推断"我上次做到哪"。
- 没有"未完成"这个概念，只有"定时器还没到"。
- 无法回答"这件事现在什么状态"——这对用户和 agent 都一样。

最小改法：定义一个 `Task`（id / goal / owner / constraints / state(JSON) / artifacts[] / next_wake_at /
consent[] / status），把 cron 降格为它的 wake 调度，把 subagent 降格为它的执行器，把 plan.json 降格为它的
state 视图。**先定 schema，别先写代码。**

判据：cron 每次 fire 读同一份 task state，而不是重新念 prompt。

### L2 时间与可恢复

证据：§2.2 的四条（reply=done、transcript 后置落库、无启动对账、`LOST` 从不写）。
`agent_yield` 被删掉了，代码注释直说它"implied continuation semantics the runtime never implemented"
（`plugins/builtin/tools/agent.py:185-186`）——这是全项目最诚实的一行注释。

后果：任何超过一轮的工作都建立在一个**随时会整段蒸发**的基础上。用户看到的是"没反应"，
日志里是 `max_steps_reached`，而 router 会把 `incomplete` 当失败、在未开错误通知时**什么都不发**
（`core/router.py:1364-1369`）。这直接解释了"感觉它经常默默死掉"。

最小改法：每步落盘（history + 部分 transcript + 当前 step）+ 启动时把 `running` 对账成
`resumable/lost` + 一个 resume 入口。

判据：第 5 步 `kill -9`，重启后从第 5 步继续，产物还在。

### L3 并发

证据：工具单结果契约；只有 `parallel_safe=True` 的白名单能并行（`agent/tool_batch.py:38-58`）；
子代理只有一层（`policy.py:72-77`）、并发 4、通知默认关；没有时间预算这个旋钮，只有步数。

后果：**延迟被结构性地绑在轮次上**。Duet 那份 async tools 文档说的就是这个不变量：
"An ordinary tool call gets one result, and the conversation stops until that result arrives."
打破它需要四样东西——call 状态机（`running` 是非终态）、应用侧 open-call 注册表、显式 `wait` 工具、
以及"只靠 transcript 就能恢复"的能力。

最小改法：先做最小版——工具可返回 `pending:{handle}`，循环继续；完成事件进 session 队列；
`wait` 是一个显式 turn。

判据：20 分钟脚本运行期间，能接新消息并回答"进度如何"。

### L4 信任

证据：没有 ask-and-wait 原语（grep 0 命中）；`NodeCapability.requires_user_approval` 声明了没人读
（`node/capabilities.py:41-65`）；子代理不能 `message`、没有收件箱，所以背景任务**没法问你**；
`risk_review` 是模型审模型，不是人授权。

后果：自主性只能二选一——全预授权（危险）或静默拒绝（烦人）。这正是 dot 用"四值规则 + 模型外审查 +
不可覆盖硬交接"、Duet 用"审批卡 + 模型外分类器"要解决的问题。

最小改法：`pending_consent` 表 + 通知 + 回复解析；背景任务 **submit 而不是阻塞等**。

判据：子代理第 3 步提交许可请求，用户在群里回"可以"，子代理继续。

### L5 可见性

证据：一次 run 只产出一条消息，没有 ack/draft/stream/edit（全库无 `edit_message|send_typing`）；
产物没有身份（workspace 里一个文件而已）；`agent_run.*` SSE 广播了但 WebUI 不订阅；
`background_tasks` 只有 LLM 能列（`plugins/builtin/tools/agent.py:237-248`）。

后果：用户无法知道昨晚发生了什么、无法审阅产物、无法在中途接管。**信任没有载体，于是只能靠"感觉"**。

最小改法（最便宜）：消费已有 SSE + 一个 `/api/tasks` 读 `background_tasks` + 产物记录（id/状态/来源）。

判据：WebUI 能回答"昨晚跑了什么、产出是什么、哪一步卡住了"。

---

## 4. 哪些差距不是你的错

- **模型**：dot 跑 GPT-6 Astra，Duet 跑 Opus 5.5/Fable 5.2。你在用便宜模型。长程一致性、
  instruction-following、工具调用可靠性上的差距是真实的，架构补不回来。
- **宿主**：它们有托管 VM、4000+/15000+ 连接器、独立浏览器 VM、凭证代理、按周计费的配额体系。
  这些是资本和合规堆出来的，单机复刻不现实。
- **但架构能吸收模型方差**：检查点、可恢复、幂等、显式状态、外部验收——这些恰恰是便宜模型最需要的，
  也是现在的循环最缺的。**换句话说：模型差距让 L1/L2 更重要，不是不重要。**

---

## 5. 如果只做三件事

依赖关系：**L1 是 L4/L5 的前置**（没有 task 就没有"待决"和"任务页"可挂），L2 是 L3 的前置
（不能恢复就没法安全地异步）。

| 顺序 | 做什么 | 为什么是它 | 粗略成本 |
|---|---|---|---|
| 1 | **Task 对象 + 账本改造**，cron/subagent/plan 三者收敛 | 唯一能同时解掉"跨天""未完成""可验收"的东西 | 设计 2 天，迁移 1 周 |
| 2 | **每步检查点 + 启动对账** | 把"默默死掉"变成"断点续跑"；所有长任务的前提 | 3-5 天 |
| 3 | **输出模态：进度 + 产物 + 待决**（复用已有 SSE/agent_runs/background_tasks） | 成本最低、感知收益最大；不改循环 | 3-4 天 |

做完这三件，再谈 async tools（L3）、待决队列（L4）、事件触发（订阅式主动）。
顺序反了会怎样：先做 async tools 而没有检查点，等于给一个会失忆的进程装并发。

---

## 6. 需要你拍板的四个默认值

这几个我不同意，而且都是"藏起来的开关"：

1. `memory.retrieval.automatic_recall_enabled=False`（`core/config.py:276`）——对陪伴型人格是反的。
   默认应该是"按预算召回"，而不是"等模型想起来去查"。
2. `agent.subagent_notifications_enabled=False`（`core/config.py:92`）——等于把已经做好的能力藏起来。
3. `max_steps=8` 且超限静默——用户视角是"没反应"。至少应该发一条"我卡在第 N 步"。
4. 7 套主动机制各自为政——应该收敛成一个 `tick` 读一张表，否则噪音永远调不好。

---

## 附录 A：证据索引

| 主张 | 证据 |
|---|---|
| 步数默认 8 | `core/config.py:80`；`config-run.yaml:253`（注释） |
| 工具 135 s / exec 900 s | `core/config.py:84,600` |
| reply 即 done，运行态每次 run 重建、不跨轮 | `agent/loop.py:380,469,607-671`；`core/router.py:1415-1439` |
| transcript 后置落库 | `core/session_runner.py:606,3244-3357` |
| 崩溃留 `running` 行 | `db/engine.py` + 无启动对账（仅 cron 有：`scheduler/service.py:129-141`） |
| `LOST` 从不写 | `agent/orchestration/models.py:28` |
| 工具单结果阻塞 | `agent/loop.py:66-72,1735-1766`；`tool_batch.py:38-58` |
| 子代理默认不通知 | `core/config.py:92-95`；`orchestration/service.py:658-663` |
| 子代理不能 message | `orchestration/policy.py:24` |
| 无审批原语 | grep `request_approval|await_user|ask_user|consent_queue` = 0 |
| `requires_user_approval` 空转 | `node/capabilities.py:41-65` |
| 自动召回默认关 | `core/config.py:276` |
| candidates 只读 | `gateway/routes/memory.py`（无 approve/reject）；`consolidation.py:699-723` |
| SSE 广播没人消费 | `gateway/services/event_broadcaster.py:238-268` vs `webui/src/api/events.ts:7-20` |
| 一件事只发一条消息 | `core/router.py:1598-1692`；全库无 `edit_message/send_typing` |

## 附录 B：来源

- OpenAI dot：[intro](https://openai.com/index/introducing-dots/)、[产品文档](https://learn.chatgpt.com/docs/dots)、
  [tasks & memory](https://learn.chatgpt.com/docs/dots/tasks-and-memory)、[controls](https://learn.chatgpt.com/docs/dots/controls)、
  [computers & apps](https://learn.chatgpt.com/docs/dots/computers-and-apps)、
  [safety](https://openai.com/index/how-we-build-safety-security-and-privacy-into-dots/)、
  [GPT-6 Astra 系统卡 §12](https://deploymentsafety.openai.com/gpt-6-astra/safeguards-for-dots)、
  [help center](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot)
- Claude Duet：[GA changelog](https://claude.com/changelog/claude-duet-out-of-research-preview)、
  [announcement](https://claude.com/resources/articles/claude-duet-waitlist-lifted)、
  [help](https://support.claude.com/en/articles/17631495-get-started-with-claude-duet)、
  [safety](https://claude.com/resources/articles/claude-duet-safety-privacy-and-security)、
  [async tools（平台能力，非 Duet 条目）](https://platform.claude.com/docs/en/agents-and-tools/tool-use/async-tools)
- 实测/故障：[ZDNet 三家对比](https://www.zdnet.com/innovation/openai-dot-anthropic-duet-ai-agents-test/)、
  [PC Watch（轮询节奏）](https://pc.watch.impress.co.jp/docs/topic/feature/2163342.html)、
  [dot 发 300 封邮件](https://www.businessinsider.jp/article/2611-openai-dots-agent-moving-offices-spam-emails/)
