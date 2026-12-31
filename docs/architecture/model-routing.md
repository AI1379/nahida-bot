# Model Spec Resolution and Role Tags

> 最近审计：2026-05-15
> 状态：已实现（已迁移自 design/）

## 背景

内部任务，例如 memory dreaming、embedding、reranker、图片理解、摘要等，确实需要按用途选择模型。但当前 `model_routing.<task>.prefer_tags/fallback` 这层公开配置过早暴露了策略复杂度，并且和 provider model tags 的职责重叠。

更合适的当前设计是：

- `providers.*.models[].tags` 声明模型能力和用途。
- `ModelRouter` 解析模型和标签，并在进程内共享冷却状态。
- 内部任务在代码中声明自己的默认 tag 和 fallback 行为。
- 各模块配置层只暴露一个可选 model spec 字符串；这个字符串可以是 tag，也可以是固定模型 ID。

## Model Spec 语义

一个 model spec 是单个字符串，以下形式等价地进入同一个解析器：

```text
embedding
vision
memory
siliconflow/Qwen/Qwen3.6-35B-A3B
Qwen/Qwen3.6-35B-A3B
```

解析顺序：

1. `provider_id/model_name`
2. 裸模型名
3. tag

模型名本身可以包含 `/`；只有第一段命中 provider id 时才按 `provider/model` 拆分。

## 推荐配置形态

```yaml
providers:
  siliconflow:
    type: openai-compatible
    models:
      - name: Qwen/Qwen3.6-35B-A3B
        tags: [primary, vision]
      - name: Qwen/Qwen3-Embedding-8B
        tags: [embedding]
      - name: cheap-chat
        tags: [memory, cheap]

memory:
  embedding:
    enabled: true
    model: ""        # 空 = 默认找 embedding tag
    # model: embedding
    # model: siliconflow/Qwen/Qwen3-Embedding-8B

scheduler:
  memory_dreaming_model: ""  # 空 = 默认找 memory tag

multimodal:
  image_fallback_model: ""   # 空 = 默认找 vision tag
```

## 内部任务默认行为

- `memory_dreaming`：显式 spec -> `memory` tag -> session provider fallback。
- `embedding`：显式 spec -> `embedding` tag -> disabled。
- `reranker`：显式 spec -> `reranker` tag -> disabled。
- `image_fallback`：显式 spec -> `vision` tag -> disabled。

这些 fallback 是代码里的任务语义，不作为公开 `model_routing` 配置项暴露。未来如果真实需要多 tag 优先级或用户可配置 fallback 链，再新增高级配置。

## 迁移原则

- 废弃 `model_routing` 配置项；保留字段兼容旧配置但不参与新解析。
- 废弃各模块的 `provider_id + model` 双字段配置；新配置使用单个 `model` spec 字符串。
- 旧字段若仍存在，只作为兼容输入拼成一个 spec，并在文档中标为 legacy。
- 新代码不得绕过 `ModelRouter.resolve()` 直接解析 tag 或 provider/model。

## 实施清单

- [x] 扩展 provider model config，支持 `tags`。
- [x] 新增统一 `ModelRouter.resolve(spec)`，支持 provider/model、裸模型名、tag。
- [x] 移除公开 `model_routing.<task>.prefer_tags/fallback` 策略层。
- [x] 新增代码级 `resolve_for_task(task, explicit, default_spec, fallback)` helper。
- [x] 将 memory embedding 配置收敛为单个 `model` spec。
- [x] 将 memory dreaming 配置收敛为单个 `memory_dreaming_model` spec。
- [x] 将 image fallback 配置收敛为单个 `image_fallback_model` spec。
- [x] 更新配置样例和文档，明确 tag 与固定模型 ID 都是 model spec 字符串。

## 当前实现备注

- `ProviderModelConfig.tags` 已接入配置解析和 `ProviderSlot.tags_by_model`。
- `ModelRouter.resolve()` 的解析顺序是 provider/model 或裸模型名优先，tag 兜底。
- 同一标签下的模型按配置声明顺序尝试。前台默认路由先用默认模型，只有它显式带有 primary 标签才加入同标签候选。未标注的供应商不会自动加入。旧配置完全没有 primary 时，仍可单独使用未标注的默认模型。缺少凭据的默认供应商会被跳过，改用首个已加载的供应商。
- 直接请求或 /model 选中的有效模型始终固定，即使恰好是默认模型。冷却时返回失败，不向其他供应商转发。模型下线导致旧会话选择无法解析时沿用原有默认回退规则。
- HTTP 429 默认冷却 60 秒，有效的 Retry-After 支持秒数和 HTTP 日期，限制在 10 到 3600 秒。401、402、403 对同一供应商的全部模型冷却 300 秒。超时和传输错误冷却 30 秒。输入策略拒绝与普通 HTTP 400 直接返回。
- 冷却中的候选不参与正常调用。没有可用候选时，后台 Dreaming 保留未尝试的会话和游标，等待后续调度。前台只对超时或传输错误允许在 5 秒后提前试一次。限流和账户冷却均须等到期。成功或重新绑定供应商后清除对应状态。
- 前台切换计入现有重试预算，成功后本轮继续使用该模型。切换前校验工具调用和图片能力，按目标模型重建提示预算。历史签名按接收方筛选，执行记录保持原样。风险审核和动作规划分别对一次完整调用设置总超时。
- `memory.embedding.model`、`scheduler.memory_dreaming_model`、`multimodal.image_fallback_model` 都是单字符串 model spec。
- 已删除 provider/model 双字段和 `Settings.model_routing`；固定供应商时直接使用 `provider/model` spec。
