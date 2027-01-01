<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { Check, Copy, PanelRightClose, RotateCcw } from "lucide-vue-next";

import MarkdownContent from "@/components/MarkdownContent.vue";
import { turnStatusLabel, type TurnRecord } from "@/domain/conversation";

const props = defineProps<{
  sessionId: string;
  turns: TurnRecord[];
  closable?: boolean;
  canRetry?: boolean;
}>();

const emit = defineEmits<{
  close: [];
  retry: [text: string];
}>();

const listElement = ref<HTMLOListElement | null>(null);
const pinnedToBottom = ref(true);
const copiedTurnId = ref<string | null>(null);
let copyTimer: ReturnType<typeof setTimeout> | null = null;

const chronologicalTurns = computed(() => [...props.turns].reverse());

function updateScrollPinned() {
  const el = listElement.value;
  if (!el) return;
  const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
  pinnedToBottom.value = distanceFromBottom < 48;
}

async function scrollToBottom(force = false) {
  await nextTick();
  const el = listElement.value;
  if (!el) return;
  if (force || pinnedToBottom.value) {
    el.scrollTop = el.scrollHeight;
  }
}

watch(
  () =>
    chronologicalTurns.value
      .map((turn) => `${turn.id}:${turn.status}:${turn.assistantText.length}`)
      .join("|"),
  (_next, prev) => {
    const grew = !prev || chronologicalTurns.value.length > 0;
    if (grew) void scrollToBottom(false);
  },
);

watch(
  () => props.turns.length,
  (nextLen, prevLen) => {
    if (nextLen > (prevLen ?? 0)) {
      pinnedToBottom.value = true;
      void scrollToBottom(true);
    }
  },
);

async function copyReply(turn: TurnRecord) {
  if (!turn.assistantText) return;
  try {
    await navigator.clipboard.writeText(turn.assistantText);
    copiedTurnId.value = turn.id;
    if (copyTimer) clearTimeout(copyTimer);
    copyTimer = setTimeout(() => {
      copiedTurnId.value = null;
    }, 1800);
  } catch {
    // Clipboard unavailable.
  }
}

onMounted(() => {
  void scrollToBottom(true);
});

onBeforeUnmount(() => {
  if (copyTimer) clearTimeout(copyTimer);
});
</script>

<template>
  <section
    id="runtime-conversation"
    class="runtime-conversation"
    aria-label="当前对话"
  >
    <header class="runtime-conversation__header">
      <div>
        <strong>当前对话</strong>
        <span>{{ props.sessionId || "尚未创建会话" }}</span>
      </div>
      <div class="runtime-conversation__header-actions">
        <span class="runtime-conversation__count">{{ props.turns.length }} 轮</span>
        <button
          v-if="props.closable"
          type="button"
          class="btn-icon btn-icon--square"
          title="收起对话栏"
          aria-label="收起对话"
          @click="emit('close')"
        >
          <PanelRightClose :size="15" aria-hidden="true" />
        </button>
      </div>
    </header>

    <ol
      v-if="chronologicalTurns.length"
      ref="listElement"
      class="runtime-conversation__list"
      aria-live="polite"
      @scroll="updateScrollPinned"
    >
      <li
        v-for="turn in chronologicalTurns"
        :key="turn.id"
        class="runtime-conversation__turn"
        :data-status="turn.status"
      >
        <div v-if="turn.userText" class="runtime-conversation__message is-user">
          <div class="runtime-conversation__sender">
            <span>你</span>
          </div>
          <p class="runtime-conversation__plain">{{ turn.userText }}</p>
        </div>

        <div
          v-if="turn.assistantText"
          class="runtime-conversation__message is-assistant"
        >
          <div class="runtime-conversation__sender">
            <span>纳西妲</span>
            <button
              type="button"
              class="runtime-conversation__copy"
              :title="copiedTurnId === turn.id ? '已复制' : '复制回复'"
              :aria-label="copiedTurnId === turn.id ? '已复制回复' : '复制回复'"
              @click="copyReply(turn)"
            >
              <Check v-if="copiedTurnId === turn.id" :size="12" aria-hidden="true" />
              <Copy v-else :size="12" aria-hidden="true" />
            </button>
          </div>
          <MarkdownContent :content="turn.assistantText" />
        </div>

        <div class="runtime-conversation__progress">
          <span class="runtime-conversation__status-dot" aria-hidden="true" />
          <span>{{ turnStatusLabel(turn.status) }}</span>
          <time>{{ new Date(turn.updatedAt).toLocaleTimeString() }}</time>
        </div>

        <div v-if="turn.error" class="runtime-conversation__error-box" role="alert">
          <p class="runtime-conversation__error">{{ turn.error }}</p>
          <button
            v-if="turn.status === 'failed' && turn.userText && props.canRetry"
            type="button"
            class="runtime-conversation__retry"
            @click="emit('retry', turn.userText)"
          >
            <RotateCcw :size="12" aria-hidden="true" />
            <span>重试</span>
          </button>
        </div>
      </li>
    </ol>

    <div v-else class="runtime-conversation__empty">
      <p>发送一条消息，开始与纳西妲对话。</p>
      <small>支持 Markdown、代码块复制，以及 Shift+Enter 多行输入。</small>
    </div>
  </section>
</template>
