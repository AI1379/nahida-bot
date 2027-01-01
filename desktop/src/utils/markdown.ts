/**
 * Pure, XSS-safe Markdown AST parser for desktop chat replies and reading views.
 * Rendered directly through Vue virtual DOM nodes without innerHTML/v-html.
 */

export type MarkdownInlineToken =
  | { type: "text"; text: string }
  | { type: "code"; text: string }
  | { type: "strong"; children: MarkdownInlineToken[] }
  | { type: "em"; children: MarkdownInlineToken[] }
  | { type: "strike"; children: MarkdownInlineToken[] }
  | { type: "link"; label: string; href: string };

export interface MarkdownListItem {
  tokens: MarkdownInlineToken[];
  checked?: boolean;
}

export type MarkdownBlock =
  | { type: "heading"; level: 1 | 2 | 3 | 4; tokens: MarkdownInlineToken[] }
  | { type: "paragraph"; lines: MarkdownInlineToken[][] }
  | { type: "code"; language: string; code: string }
  | { type: "blockquote"; lines: MarkdownInlineToken[][] }
  | { type: "list"; ordered: boolean; items: MarkdownListItem[] }
  | { type: "hr" };

function sanitizeHref(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "http:" || parsed.protocol === "https:"
      ? parsed.toString()
      : null;
  } catch {
    return null;
  }
}

const INLINE_PATTERN_SOURCE =
  "(`[^`\\n]+`)|(\\[([^\\]\\n]+)\\]\\(([^)\\s]+)\\))|(\\*\\*([^*\\n]+)\\*\\*)|(~~([^~\\n]+)~~)|(\\*([^*\\n]+)\\*)";

function matchToInlineToken(
  match: RegExpExecArray,
  depth: number,
): MarkdownInlineToken {
  if (match[1]) {
    return { type: "code", text: match[1].slice(1, -1) };
  }
  if (match[2]) {
    const href = sanitizeHref(match[4] ?? "");
    return href
      ? { type: "link", label: match[3] ?? "", href }
      : { type: "text", text: match[2] };
  }
  if (match[5]) {
    return {
      type: "strong",
      children: parseInlineMarkdown(match[6] ?? "", depth + 1),
    };
  }
  if (match[7]) {
    return {
      type: "strike",
      children: parseInlineMarkdown(match[8] ?? "", depth + 1),
    };
  }
  return {
    type: "em",
    children: parseInlineMarkdown(match[10] ?? "", depth + 1),
  };
}

/** Parse inline formatting tokens while rejecting unsafe link schemes. */
export function parseInlineMarkdown(
  source: string,
  depth = 0,
): MarkdownInlineToken[] {
  if (!source) return [];
  if (depth > 3) return [{ type: "text", text: source }];

  const pattern = new RegExp(INLINE_PATTERN_SOURCE, "g");
  const tokens: MarkdownInlineToken[] = [];
  let lastIndex = 0;

  let match: RegExpExecArray | null;
  while ((match = pattern.exec(source)) !== null) {
    if (match.index > lastIndex) {
      tokens.push({ type: "text", text: source.slice(lastIndex, match.index) });
    }
    tokens.push(matchToInlineToken(match, depth));
    lastIndex = match.index + match[0].length;
  }

  if (lastIndex < source.length) {
    tokens.push({ type: "text", text: source.slice(lastIndex) });
  }
  return tokens;
}

function isHorizontalRule(line: string): boolean {
  return /^\s*(?:---+|\*\*\*+|___+)\s*$/.test(line);
}

function matchHeading(
  line: string,
): { level: 1 | 2 | 3 | 4; text: string } | null {
  const match = /^(#{1,4})\s+(.+?)\s*$/.exec(line);
  return match
    ? { level: match[1]!.length as 1 | 2 | 3 | 4, text: match[2]! }
    : null;
}

function matchUnorderedItem(
  line: string,
): { text: string; checked?: boolean } | null {
  const match = /^\s*(?:[-*+•])\s+(.*)$/.exec(line);
  if (!match) return null;
  const content = match[1] ?? "";
  const taskMatch = /^\[([ xX])\]\s+(.*)$/.exec(content);
  return taskMatch
    ? { checked: taskMatch[1]!.toLowerCase() === "x", text: taskMatch[2] ?? "" }
    : { text: content };
}

function matchOrderedItem(line: string): { text: string } | null {
  const match = /^\s*\d+[.)]\s+(.*)$/.exec(line);
  return match ? { text: match[1] ?? "" } : null;
}

function isBlockStarter(line: string): boolean {
  return (
    line.trim() === "" ||
    line.trimStart().startsWith("```") ||
    isHorizontalRule(line) ||
    matchHeading(line) !== null ||
    /^\s*>\s?/.test(line) ||
    matchUnorderedItem(line) !== null ||
    matchOrderedItem(line) !== null
  );
}

interface ConsumedBlock {
  block: MarkdownBlock;
  nextIndex: number;
}

function consumeCodeFence(
  lines: string[],
  start: number,
  language: string,
): ConsumedBlock {
  const codeLines: string[] = [];
  let index = start + 1;
  while (index < lines.length && !/^\s*```\s*$/.test(lines[index] ?? "")) {
    codeLines.push(lines[index] ?? "");
    index += 1;
  }
  return {
    block: { type: "code", language, code: codeLines.join("\n") },
    nextIndex: index < lines.length ? index + 1 : index,
  };
}

function consumeBlockquote(lines: string[], start: number): ConsumedBlock {
  const quoteLines: MarkdownInlineToken[][] = [];
  let index = start;
  while (index < lines.length && /^\s*>\s?/.test(lines[index] ?? "")) {
    quoteLines.push(
      parseInlineMarkdown((lines[index] ?? "").replace(/^\s*>\s?/, "")),
    );
    index += 1;
  }
  return { block: { type: "blockquote", lines: quoteLines }, nextIndex: index };
}

function consumeList(
  lines: string[],
  start: number,
  ordered: boolean,
): ConsumedBlock {
  const items: MarkdownListItem[] = [];
  let index = start;
  while (index < lines.length) {
    const matched = ordered
      ? matchOrderedItem(lines[index] ?? "")
      : matchUnorderedItem(lines[index] ?? "");
    if (!matched) break;
    const checked: boolean | undefined =
      "checked" in matched && typeof matched.checked === "boolean"
        ? matched.checked
        : undefined;
    items.push({
      tokens: parseInlineMarkdown(matched.text),
      ...(checked !== undefined ? { checked } : {}),
    });
    index += 1;
  }
  return { block: { type: "list", ordered, items }, nextIndex: index };
}

function consumeParagraph(lines: string[], start: number): ConsumedBlock {
  const paragraphLines: MarkdownInlineToken[][] = [];
  let index = start;
  while (index < lines.length) {
    const current = lines[index] ?? "";
    if (paragraphLines.length > 0 && isBlockStarter(current)) break;
    paragraphLines.push(parseInlineMarkdown(current));
    index += 1;
  }
  return {
    block: { type: "paragraph", lines: paragraphLines },
    nextIndex: index,
  };
}

function consumeNextBlock(lines: string[], index: number): ConsumedBlock {
  const line = lines[index] ?? "";
  const fenceMatch = /^\s*```([A-Za-z0-9_+.-]*)\s*$/.exec(line);
  if (fenceMatch) return consumeCodeFence(lines, index, fenceMatch[1] ?? "");
  if (isHorizontalRule(line)) return { block: { type: "hr" }, nextIndex: index + 1 };

  const heading = matchHeading(line);
  if (heading) {
    return {
      block: {
        type: "heading",
        level: heading.level,
        tokens: parseInlineMarkdown(heading.text),
      },
      nextIndex: index + 1,
    };
  }
  if (/^\s*>\s?/.test(line)) return consumeBlockquote(lines, index);
  if (matchUnorderedItem(line)) return consumeList(lines, index, false);
  if (matchOrderedItem(line)) return consumeList(lines, index, true);
  return consumeParagraph(lines, index);
}

/** Parse a Markdown document into safe, structured blocks for Vue rendering. */
export function parseMarkdown(source: string): MarkdownBlock[] {
  const lines = source.replaceAll("\r\n", "\n").replaceAll("\r", "\n").split("\n");
  const blocks: MarkdownBlock[] = [];
  let index = 0;

  while (index < lines.length) {
    if (!(lines[index] ?? "").trim()) {
      index += 1;
      continue;
    }
    const { block, nextIndex } = consumeNextBlock(lines, index);
    blocks.push(block);
    index = nextIndex;
  }
  return blocks;
}
