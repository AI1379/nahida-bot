# 纳西妲 V3 记忆系统与知识库统一重构设计

> 状态：已拍板（2026-12-29，仅在 `v3` 线实施，`v2` 保持冻结）。
> 实施基线：`v3` @ `bf3017f`（分支 `feat/v3-memory-kb-redesign`）。
> 整合来源：[memory-system.md](./memory-system.md)、[memory-scoping.md](./memory-scoping.md)、[memory-soft-scope-and-authz.md](./memory-soft-scope-and-authz.md)、[memory-attribution-refactor.md](./memory-attribution-refactor.md)、[social-memory.md](./social-memory.md)、[persistent-tool-memory.md](./persistent-tool-memory.md)、[kb-direction.md](./kb-direction.md)、[memory-context-review-2026-12-12.md](./memory-context-review-2026-12-12.md)、[agent-continuity.md](./agent-continuity.md)、[nahida-v3-architecture.md](./nahida-v3-architecture.md)。

## 1. 背景与核心取舍

过去数月记忆与知识库演进中出现五个叠加缠结：

1. **可见性维度膨胀**：`scope_type`、`audience`、`sensitivity`、`sensitivity_source`、`portable`、`soft_scope`、`address_scope` 七维交织，导致 SQL 与 Python 过滤分叉。
2. **自动召回与纯工具的两极摇摆**：全自动 RAG 注入污染上下文并破坏 KV Cache，完全关闭又导致连基本称呼与人物印象都需主动调工具。
3. **双写与冗余路径**：`DreamPromoter` 将记忆复制到 KB `dreams` 集合制造双真相源；`RuleBasedMemoryExtractor` 线上已关但仍在代码默认开启。
4. **宏观硬不变量失守**：12-12 审查复现群聊截断当前问题、同批工具回执整组丢失、部分回放吞掉纯原文纠正、Cron 混入群时间线、`/reset` 与 dreaming 竞态、先 `LIMIT` 后过滤导致冷会话/向量永久饥饿、向量模型与维度隔离缺失。
5. **任务承诺与静态记忆混杂**：`kind="task"` 长期应迁出记忆表，由持续委托/任务账本承载。

已拍板的 V3 方向：

- 收敛为 **四只正交抽屉**：原始事件档案（Raw Archive）、常驻名片（Working Profile）、长期记忆（Durable Memory）、独立知识库（Knowledge Base）。
- 收敛为 **单一 4 值可见性模型**：`secret` / `private_person` / `chat_local` / `shared`，作为 SQL 层唯一真源。
- 新增 **常驻名片（Working Profile）**：仅包含当前在场人物的精确称呼偏好与极简置顶背景（≤800 字），每轮确定性读取并置于对话历史之后的动态尾部，保护 Provider KV Cache；其余长期记忆保持 `memory_read` / `memory_get` 按需检索。
- **退役 `DreamPromoter`**（KB 回归纯粹外部文档库）与 **`RuleBasedMemoryExtractor`**（只保留精简后的 LLM Dreaming + WebUI 候选审批闭环）。
- 坚守永久保留原则：长期记忆形成后不自动归档或删除，订正追加新版本并保留旧版本，归档仅限管理员通过 WebUI/API 操作。

## 2. 四只抽屉架构

### 2.1 原始事件档案（主库）

- 表：`memory_turns`、`agent_runs`、`agent_events`、`message_deliveries`。
- 明确区分真实人类发言、旁听、确认投递、工具话语和内部 Cron/系统任务；Cron 内部提示不进入群成员对话时间线，也不能作为当事人自述证据。
- 历史组装按轮次合并原文与可用回放；`read_chat_history` / `search_chat_history` / `find_chat` 继续作为 `rg` 式精确回查工具。

### 2.2 常驻名片（Working Profile，主库）

- 面向当前聊天的在场参与者与本群，确定性读取：
  - **精确称呼偏好**（当前群 `chat_local` 优先于跨聊天 `shared` / 私聊 `private_person`，排序在截断前完成）。
  - **极简置顶名片**（标记为 `pinned` 的当前人物、关系与本群核心背景）。
- 硬预算默认 `max_chars=800`，以数据角色插入对话历史之后的动态尾部（在当前输入之前），不修改稳定 system 前缀，不破坏 KV Cache。

### 2.3 长期记忆（Durable Memory，主库）

保留 `memory_items` 主表并新增收敛字段（schema 034，非破坏性保留旧列作兼容）：

| 字段 | 值域 / 语义 |
| :--- | :--- |
| `visibility` | `secret`（仅原聊天）/ `private_person`（仅当事人 1:1 私聊，含已确认跨渠道账号）/ `chat_local`（仅原聊天公开上下文）/ `shared`（跨聊天公开可回忆） |
| `about_type` / `about_id` | `person` / `account` / `chat` / `relationship` / `bot` / `world` / `unknown` |
| `origin_chat_id` | 来源聊天键（`chat_key`） |
| `trust_tier` | `direct`（直接一手/自述）/ `reported`（转述或推断印象）/ `operator`（人工确认） |
| `pinned` | `0 | 1`，是否进入常驻名片 |

**单一 SQL 可见性谓词**（在 `LIMIT` 之前执行，搜索、分类、按 ID 读取、名片与情绪背景共用）：

- **1:1 私聊**（当前聊天 `C`，已确认 Person `P` 及其账号集合 `A`）：
  `visibility = 'shared' OR (visibility IN ('chat_local', 'secret') AND origin_chat_id = C) OR (visibility = 'private_person' AND (about_id = P OR about_id IN A))`
- **群聊 / 多人频道**（当前聊天 `C`）：
  `visibility = 'shared' OR (visibility IN ('chat_local', 'secret') AND origin_chat_id = C)`

**证据与版本**：

- 规范证据去重键优先 `(chat_id, message_id)`，缺失时退回 `(session_id, turn_id)`。
- 渲染时默认展示证据总数与代表性出处（最多 3 条），避免大量证据撑爆字符预算。
- 排序前补查一跳可见后继版本，确保订正后的新版优先且旧版按 ID 仍可读。
- 后台 Dreaming 仅保留 LLM 路径，响应截断（`finish_reason="length"` 等）不推进游标；提交时联合校验游标与 `history_reset_at`，防止 `/reset` 后在途批次写回悬空记忆。
- `memory_candidates` 补齐 WebUI/API 的 `approve` / `reject` 审批闭环。

### 2.4 知识库（独立分库 `data/kb/{collection}.db`）

- 彻底退役 `DreamPromoter` 复制通道（旧配置项保留兼容忽略，不破坏启动）。
- 延续 per-collection 独立数据库、MarkItDown 导入、Markdown 层级树（`document → section → passage`）、`raw_text`/`retrieval_text` 分离、领域词表+实体别名、10× 候选池加权 RRF、`kb_search` + `context_read`、以及金标 eval 回归体系。

## 3. 横切不变量

1. **输入预算保底**：群聊渲染与上下文裁剪优先保护本轮直接输入、必要引用和最近完整工具组（先保留全部 `call_id` + 状态 + 短摘要再扩充正文）；兜底历史摘要统一使用数据角色而非 `system`；计数窗口严格保持连续后缀。
2. **后台维护公平与索引隔离**：Dreaming 调度直接查询存在未处理 turn 的会话；向量维护直接查询缺少当前 `(provider_id, model, dimensions, content_hash)` 向量的条目；`sqlite-vec` 查询按当前 `(provider_id, model, dimensions)` 校验，且 JSON 向量落库后若索引写入失败，下轮维护零 API 成本自动补偿。
3. **对齐 V3 Rust 路线**：权威存储边界（SQLite 事务、单一 visibility 谓词、重置与游标 CAS）收口在仓库存储层，便于后续按 [nahida-v3-architecture.md](./nahida-v3-architecture.md) 交接给 Rust；Dreaming、分词、检索排序与文档解析保留在 Python。
