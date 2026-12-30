import type { DefaultTheme } from "vitepress";

export const sidebar: DefaultTheme.Sidebar = {
  "/guide/": [
    {
      text: "指南",
      items: [
        { text: "快速开始", link: "/guide/getting-started" },
        { text: "Workspace 文件", link: "/guide/workspace-files" },
        { text: "开发规范", link: "/guide/development" },
        { text: "配置参考", link: "/guide/configuration" },
        { text: "会话协调与回退", link: "/guide/session-coordination" },
        { text: "插件目录与 SDK", link: "/guide/plugin-catalog" },
        { text: "Agent 循环与回退", link: "/guide/agent-loop" },
        { text: "运行时性能面板", link: "/guide/runtime-performance" },
        { text: "CalDAV 提醒事项与日历", link: "/guide/caldav" },
      ],
    },
  ],
  "/plugin-api/": [
    {
      text: "插件 API",
      items: [
        { text: "概览", link: "/plugin-api/" },
        { text: "教程", link: "/plugin-api/tutorial" },
        { text: "API 参考", link: "/plugin-api/reference" },
      ],
    },
    {
      text: "Nahida Bot SDK API",
      collapsed: true,
      items: [
        { text: "总览", link: "/plugin-api/auto/" },
        { text: "BotAPI 协议", link: "/plugin-api/auto/api" },
        { text: "消息类型", link: "/plugin-api/auto/messaging" },
        { text: "事件系统", link: "/plugin-api/auto/events" },
        { text: "命令相关", link: "/plugin-api/auto/commands" },
        { text: "Plugin 基类", link: "/plugin-api/auto/plugin" },
        { text: "Manifest 清单", link: "/plugin-api/auto/manifest" },
        { text: "聊天地址与会话", link: "/plugin-api/auto/chat-address" },
        { text: "测试工具", link: "/plugin-api/auto/testing" },
      ],
    },
  ],
  "/architecture/": [
    {
      text: "概览",
      link: "/architecture/",
    },
    {
      text: "核心",
      items: [
        {
          text: "目录结构",
          link: "/architecture/directory-structure",
        },
        { text: "运行时流程", link: "/architecture/runtime-flows" },
        { text: "事件系统", link: "/architecture/event-system" },
        { text: "数据与状态", link: "/architecture/data-and-state" },
        { text: "配置类", link: "/architecture/config-classes" },
        {
          text: "优先级与策略",
          link: "/architecture/priorities-and-strategy",
        },
      ],
    },
    {
      text: "Agent 与 Workspace",
      items: [
        {
          text: "Provider 架构",
          link: "/architecture/provider-architecture",
        },
        { text: "Agent 编排", link: "/architecture/agent-orchestration" },
        {
          text: "Agent Loop 审计（#21 / #24）",
          link: "/architecture/agent-loop-context-audit",
        },
        { text: "沙箱安全", link: "/architecture/sandbox-security" },
        { text: "模型上下文预算", link: "/architecture/model-context-budget" },
        { text: "模型路由", link: "/architecture/model-routing" },
      ],
    },
    {
      text: "插件与 Channel",
      items: [
        { text: "插件系统", link: "/architecture/plugin-system" },
        { text: "Channel 插件", link: "/architecture/channel-plugin" },
        {
          text: "安全与可观测性",
          link: "/architecture/security-observability",
        },
      ],
    },
  ],
  "/design/": [
    {
      text: "设计文档",
      items: [
        { text: "V3 架构与 Rust 迁移", link: "/design/nahida-v3-architecture" },
        { text: "V3 记忆与知识库重构", link: "/design/memory-kb-v3-redesign" },
        { text: "V3 命令执行状态与 Cron 恢复", link: "/design/execution-state" },
        { text: "WebUI 设计", link: "/design/webui-design" },
        { text: "Desktop 桌宠", link: "/design/desktop-app" },
        { text: "OneBot Channel", link: "/design/onebot-channel" },
        { text: "GitHub Channel", link: "/design/github-channel" },
        { text: "Agent Core", link: "/design/agent-core" },
        { text: "事件记忆与持续委托", link: "/design/agent-continuity" },
        { text: "Agent 时间片与群聊调度", link: "/design/agent-time-slices" },
        { text: "群聊注意力与机会式处理", link: "/design/group-attention" },
        { text: "AgentLoop 改造计划", link: "/design/agent-loop-repair-plan" },
        { text: "记忆系统", link: "/design/memory-system" },
        { text: "记忆作用域", link: "/design/memory-scoping" },
        { text: "人物身份系统", link: "/design/person-identity-system" },
        {
          text: "动作授权与权限模式",
          link: "/design/action-authorization-capabilities",
        },
        { text: "Linux 执行隔离", link: "/design/linux-execution-isolation" },
        { text: "知识库", link: "/design/knowledge-base" },
        { text: "附属进程监管", link: "/design/process-supervisor" },
        { text: "MCP 动态服务器", link: "/design/mcp-dynamic-servers" },
        {
          text: "Cron 与 WebAPI 优化",
          link: "/design/cron-and-webapi-optimization",
        },
        {
          text: "聊天地址与会话 ID",
          link: "/design/chat-address-and-session-id",
        },
        {
          text: "跨会话消息",
          link: "/design/cross-session-messaging",
        },
        {
          text: "主动入话题",
          link: "/design/conversation-joiner",
        },
        { text: "运行时设置", link: "/design/runtime-settings" },
        {
          text: "工具产出的图片/媒体",
          link: "/design/tool-produced-image-media-design",
        },
        {
          text: "GPT-SoVITS 语音输出",
          link: "/design/gpt-sovits-voice",
        },
        {
          text: "Live2D 动作智能层",
          link: "/design/live2d-motion-intelligence",
        },
        {
          text: "Live2D 迁移实验与方案",
          link: "/design/live2d-retargeting-experiment-2026-09-06",
        },
        {
          text: "Live2D 联合拟合验证",
          link: "/design/live2d-inverse-fitting-pilot-2026-09-06",
        },
        {
          text: "仓库减法清单",
          link: "/design/subtraction-backlog",
        },
      ],
    },
  ],
};
