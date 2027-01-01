<script setup lang="ts">
import type { ReadingNotification } from "@/services/readingNotifications";

defineProps<{ notification: ReadingNotification }>();
defineEmits<{ close: [] }>();
</script>

<template>
  <section class="reading-bubble" role="region" aria-label="桌宠阅读气泡" @dblclick.stop>
    <header>
      <strong>{{ notification.title }}</strong>
      <button type="button" aria-label="关闭阅读气泡" @click="$emit('close')">关闭</button>
    </header>
    <div class="reading-bubble__body" tabindex="0">{{ notification.body }}</div>
    <footer>静音阅读 · 关闭不会完成任务</footer>
  </section>
</template>

<style scoped>
.reading-bubble {
  position: absolute;
  top: 10px;
  left: 12px;
  right: 12px;
  z-index: 12;
  max-height: calc(100% - 100px);
  display: flex;
  flex-direction: column;
  color: var(--text);
  background: var(--surface-glass-strong);
  border: 1px solid var(--accent-border);
  border-radius: 18px;
  box-shadow: var(--shadow);
  padding: 16px;
  pointer-events: auto;
  backdrop-filter: blur(12px);
}
header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
button {
  min-height: 30px;
  cursor: pointer;
  padding: 4px 10px;
  border-radius: 8px;
  border: 1px solid var(--line-strong);
  background: var(--surface);
  color: var(--text);
  font-size: 12px;
}
.reading-bubble__body {
  overflow-y: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  line-height: 1.7;
  margin: 12px 0;
  min-height: 0;
}
footer {
  font-size: 11px;
  color: var(--text-muted);
}
</style>
