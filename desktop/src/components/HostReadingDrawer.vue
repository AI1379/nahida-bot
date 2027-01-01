<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from "vue";
import { Check, Copy, ExternalLink, X } from "lucide-vue-next";

import MarkdownContent from "@/components/MarkdownContent.vue";
import type { ReadingNotification } from "@/services/readingNotifications";

const props = defineProps<{
  notification: ReadingNotification;
  canSendToPet?: boolean;
}>();

const emit = defineEmits<{
  close: [];
  sendToPet: [notification: ReadingNotification];
}>();

const copied = ref(false);
let copyTimer: ReturnType<typeof setTimeout> | null = null;

function handleKeydown(event: KeyboardEvent) {
  if (event.key === "Escape") emit("close");
}

async function copyBody() {
  try {
    await navigator.clipboard.writeText(
      `${props.notification.title}\n\n${props.notification.body}`,
    );
    copied.value = true;
    if (copyTimer) clearTimeout(copyTimer);
    copyTimer = setTimeout(() => {
      copied.value = false;
    }, 1800);
  } catch {
    // Ignore clipboard unavailability.
  }
}

onMounted(() => window.addEventListener("keydown", handleKeydown));
onBeforeUnmount(() => {
  window.removeEventListener("keydown", handleKeydown);
  if (copyTimer) clearTimeout(copyTimer);
});
</script>

<template>
  <div
    class="reading-drawer-backdrop"
    role="presentation"
    @click.self="emit('close')"
  >
    <aside
      class="reading-drawer"
      role="dialog"
      aria-modal="true"
      :aria-label="props.notification.title || '全文阅读'"
    >
      <header class="reading-drawer__header">
        <div class="reading-drawer__heading">
          <span class="reading-drawer__eyebrow">静音全文阅读</span>
          <h2>{{ props.notification.title || "通知正文" }}</h2>
        </div>
        <div class="reading-drawer__actions">
          <button
            type="button"
            class="btn-icon"
            title="复制全文"
            @click="copyBody"
          >
            <Check v-if="copied" :size="14" aria-hidden="true" />
            <Copy v-else :size="14" aria-hidden="true" />
            <span>{{ copied ? "已复制" : "复制" }}</span>
          </button>
          <button
            v-if="props.canSendToPet"
            type="button"
            class="btn-icon"
            title="发送到桌宠阅读气泡"
            @click="emit('sendToPet', props.notification)"
          >
            <ExternalLink :size="14" aria-hidden="true" />
            <span>桌宠气泡</span>
          </button>
          <button
            type="button"
            class="btn-icon btn-icon--square"
            aria-label="关闭阅读抽屉"
            @click="emit('close')"
          >
            <X :size="16" aria-hidden="true" />
          </button>
        </div>
      </header>

      <div class="reading-drawer__body" tabindex="0">
        <MarkdownContent :content="props.notification.body" />
      </div>

      <footer class="reading-drawer__footer">
        <span>静音阅读 · 关闭阅读面板不会自动完成任何待办任务</span>
      </footer>
    </aside>
  </div>
</template>

<style scoped>
.reading-drawer-backdrop {
  position: fixed;
  inset: 0;
  z-index: 40;
  display: flex;
  justify-content: flex-end;
  background: var(--surface-backdrop);
  backdrop-filter: blur(4px);
}

.reading-drawer {
  display: grid;
  grid-template-rows: auto minmax(0, 1fr) auto;
  width: min(560px, calc(100vw - 32px));
  height: 100%;
  border-left: 1px solid var(--line);
  background: var(--surface);
  box-shadow: var(--shadow-lg);
}

.reading-drawer__header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  border-bottom: 1px solid var(--line);
  padding: 16px 18px;
  background: var(--surface-elevated);
}

.reading-drawer__heading {
  display: grid;
  gap: 3px;
  min-width: 0;
}

.reading-drawer__eyebrow {
  color: var(--accent);
  font-size: 11px;
  font-weight: 750;
  letter-spacing: 0.05em;
}

.reading-drawer__heading h2 {
  margin: 0;
  color: var(--text);
  font-size: 17px;
  line-height: 1.3;
  overflow-wrap: anywhere;
}

.reading-drawer__actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: none;
}

.reading-drawer__body {
  overflow-y: auto;
  padding: 18px 20px;
}

.reading-drawer__footer {
  border-top: 1px solid var(--line-subtle);
  padding: 10px 18px;
  color: var(--text-muted);
  background: var(--surface-elevated);
  font-size: 12px;
}
</style>
