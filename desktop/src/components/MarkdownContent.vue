<script setup lang="ts">
import { computed, defineComponent, h, ref, type PropType, type VNode } from "vue";
import { Check, Copy } from "lucide-vue-next";

import {
  parseMarkdown,
  type MarkdownInlineToken,
} from "@/utils/markdown";

const props = defineProps<{
  content: string;
}>();

const blocks = computed(() => parseMarkdown(props.content));
const copiedIndex = ref<number | null>(null);
let copyTimer: ReturnType<typeof setTimeout> | null = null;

function renderTokens(tokens: MarkdownInlineToken[]): Array<string | VNode> {
  return tokens.map((token, idx) => {
    switch (token.type) {
      case "text":
        return token.text;
      case "code":
        return h("code", { key: idx, class: "md-inline-code" }, token.text);
      case "strong":
        return h("strong", { key: idx }, renderTokens(token.children));
      case "em":
        return h("em", { key: idx }, renderTokens(token.children));
      case "strike":
        return h("del", { key: idx }, renderTokens(token.children));
      case "link":
        return h(
          "a",
          {
            key: idx,
            href: token.href,
            target: "_blank",
            rel: "noopener noreferrer",
            class: "md-link",
          },
          token.label,
        );
    }
  });
}

const InlineNodes = defineComponent({
  name: "MarkdownInlineNodes",
  props: {
    tokens: {
      type: Array as PropType<MarkdownInlineToken[]>,
      required: true,
    },
  },
  setup(nodeProps) {
    return () => renderTokens(nodeProps.tokens);
  },
});

async function copyCode(code: string, blockIndex: number) {
  try {
    await navigator.clipboard.writeText(code);
    copiedIndex.value = blockIndex;
    if (copyTimer) clearTimeout(copyTimer);
    copyTimer = setTimeout(() => {
      copiedIndex.value = null;
    }, 1800);
  } catch {
    // Clipboard may be unavailable in restricted contexts.
  }
}
</script>

<template>
  <div class="md-content">
    <template v-for="(block, index) in blocks" :key="index">
      <component
        :is="`h${block.level}`"
        v-if="block.type === 'heading'"
        class="md-heading"
        :data-level="block.level"
      >
        <InlineNodes :tokens="block.tokens" />
      </component>

      <div v-else-if="block.type === 'code'" class="md-code-block">
        <div class="md-code-block__bar">
          <span>{{ block.language || "code" }}</span>
          <button
            type="button"
            class="md-code-block__copy"
            @click="copyCode(block.code, index)"
          >
            <Check v-if="copiedIndex === index" :size="12" aria-hidden="true" />
            <Copy v-else :size="12" aria-hidden="true" />
            <span>{{ copiedIndex === index ? "已复制" : "复制" }}</span>
          </button>
        </div>
        <pre><code>{{ block.code }}</code></pre>
      </div>

      <blockquote v-else-if="block.type === 'blockquote'" class="md-quote">
        <p v-for="(line, lineIdx) in block.lines" :key="lineIdx">
          <InlineNodes :tokens="line" />
        </p>
      </blockquote>

      <component
        :is="block.ordered ? 'ol' : 'ul'"
        v-else-if="block.type === 'list'"
        class="md-list"
      >
        <li
          v-for="(item, itemIdx) in block.items"
          :key="itemIdx"
          :class="{ 'md-list__task': item.checked !== undefined }"
        >
          <span
            v-if="item.checked !== undefined"
            class="md-list__check"
            :data-checked="item.checked ? 'true' : 'false'"
            aria-hidden="true"
          >
            {{ item.checked ? "✓" : "" }}
          </span>
          <span><InlineNodes :tokens="item.tokens" /></span>
        </li>
      </component>

      <hr v-else-if="block.type === 'hr'" class="md-hr" />

      <p v-else-if="block.type === 'paragraph'" class="md-paragraph">
        <template v-for="(line, lineIdx) in block.lines" :key="lineIdx">
          <br v-if="lineIdx > 0" />
          <InlineNodes :tokens="line" />
        </template>
      </p>
    </template>
  </div>
</template>

<style scoped>
.md-content {
  display: grid;
  gap: 8px;
  font-size: 13.5px;
  line-height: 1.65;
  color: inherit;
  overflow-wrap: anywhere;
}

.md-heading {
  margin: 4px 0 0;
  color: var(--text);
  font-weight: 750;
  line-height: 1.3;
}

.md-heading[data-level="1"] {
  font-size: 17px;
}

.md-heading[data-level="2"] {
  font-size: 15px;
}

.md-heading[data-level="3"],
.md-heading[data-level="4"] {
  font-size: 14px;
}

.md-paragraph {
  margin: 0;
}

.md-inline-code {
  border: 1px solid var(--line-subtle);
  border-radius: 5px;
  padding: 1px 5px;
  background: var(--surface-muted);
  font-family: var(--font-mono);
  font-size: 0.9em;
}

.md-link {
  color: var(--accent);
  text-decoration: underline;
  text-underline-offset: 2px;
}

.md-code-block {
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: 10px;
  background: var(--surface-input);
}

.md-code-block__bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  border-bottom: 1px solid var(--line-subtle);
  padding: 5px 10px;
  background: var(--surface-muted);
  color: var(--text-muted);
  font-size: 11px;
  font-family: var(--font-mono);
}

.md-code-block__copy {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-height: 24px;
  border-color: transparent;
  padding: 0 7px;
  background: transparent;
  color: var(--text-secondary);
  font-family: inherit;
  font-size: 11px;
}

.md-code-block__copy:hover:not(:disabled) {
  border-color: var(--line);
  background: var(--surface);
}

.md-code-block pre {
  margin: 0;
  padding: 10px 12px;
  overflow-x: auto;
  font-family: var(--font-mono);
  font-size: 12px;
  line-height: 1.55;
}

.md-quote {
  margin: 0;
  border-left: 3px solid var(--accent-border);
  border-radius: 0 8px 8px 0;
  padding: 6px 10px;
  background: var(--surface-muted);
  color: var(--text-secondary);
}

.md-quote p {
  margin: 0;
}

.md-list {
  display: grid;
  gap: 4px;
  margin: 0;
  padding-left: 18px;
}

.md-list__task {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  margin-left: -18px;
  list-style: none;
}

.md-list__check {
  display: inline-grid;
  place-items: center;
  flex: none;
  width: 15px;
  height: 15px;
  margin-top: 3px;
  border: 1px solid var(--line-strong);
  border-radius: 4px;
  font-size: 10px;
  font-weight: 800;
}

.md-list__check[data-checked="true"] {
  border-color: var(--accent);
  background: var(--accent);
  color: var(--accent-contrast);
}

.md-hr {
  margin: 4px 0;
  border: 0;
  border-top: 1px solid var(--line);
}
</style>
