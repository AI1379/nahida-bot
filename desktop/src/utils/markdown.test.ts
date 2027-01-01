import { describe, expect, it } from "vitest";

import { parseInlineMarkdown, parseMarkdown } from "./markdown";

describe("parseMarkdown", () => {
  it("parses headings, lists, task items, quotes, rules, and code blocks", () => {
    const blocks = parseMarkdown([
      "# 今日简报",
      "",
      "> 保持专注，稳步推进。",
      "",
      "- [x] 完成架构设计",
      "- [ ] 推进阶段一",
      "• 兼容圆点列表",
      "",
      "1. 第一步",
      "2. 第二步",
      "",
      "---",
      "",
      "```ts",
      "const ok = true;",
      "```",
    ].join("\n"));

    expect(blocks).toEqual([
      { type: "heading", level: 1, tokens: [{ type: "text", text: "今日简报" }] },
      {
        type: "blockquote",
        lines: [[{ type: "text", text: "保持专注，稳步推进。" }]],
      },
      {
        type: "list",
        ordered: false,
        items: [
          { checked: true, tokens: [{ type: "text", text: "完成架构设计" }] },
          { checked: false, tokens: [{ type: "text", text: "推进阶段一" }] },
          { tokens: [{ type: "text", text: "兼容圆点列表" }] },
        ],
      },
      {
        type: "list",
        ordered: true,
        items: [
          { tokens: [{ type: "text", text: "第一步" }] },
          { tokens: [{ type: "text", text: "第二步" }] },
        ],
      },
      { type: "hr" },
      { type: "code", language: "ts", code: "const ok = true;" },
    ]);
  });

  it("parses inline formatting and strips unsafe link protocols", () => {
    const safe = parseInlineMarkdown(
      "查看 **重点**、*斜体*、~~旧项~~、`code` 与 [文档](https://example.com/a)",
    );
    expect(safe).toEqual([
      { type: "text", text: "查看 " },
      { type: "strong", children: [{ type: "text", text: "重点" }] },
      { type: "text", text: "、" },
      { type: "em", children: [{ type: "text", text: "斜体" }] },
      { type: "text", text: "、" },
      { type: "strike", children: [{ type: "text", text: "旧项" }] },
      { type: "text", text: "、" },
      { type: "code", text: "code" },
      { type: "text", text: " 与 " },
      { type: "link", label: "文档", href: "https://example.com/a" },
    ]);

    const unsafe = parseInlineMarkdown(
      "[点我](javascript:alert(1)) 和 <script>evil()</script>",
    );
    expect(unsafe.every((token) => token.type !== "link")).toBe(true);
    expect(
      unsafe.map((token) => ("text" in token ? token.text : "")).join(""),
    ).toContain("<script>evil()</script>");
  });
});
