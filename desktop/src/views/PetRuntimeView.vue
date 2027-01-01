<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { isTauri } from "@tauri-apps/api/core";
import { useMediaQuery } from "@vueuse/core";
import { MessageSquare, SendHorizontal } from "lucide-vue-next";

import Live2DStage from "@/components/Live2DStage.vue";
import MotionFeedbackPanel from "@/components/MotionFeedbackPanel.vue";
import RuntimeConversationPanel from "@/components/RuntimeConversationPanel.vue";
import type { MotionPlaybackSummary } from "@/domain/motionTelemetry";
import type { DesktopRuntimeActions } from "@/runtime/desktopRuntimeController";
import { segmentMotionSync } from "@/services/segmentMotionSync";
import { useDesktopStore } from "@/stores/desktop";

const props = defineProps<{
  runtime: DesktopRuntimeActions;
}>();

const store = useDesktopStore();
const replyText = ref("");
const composerTextarea = ref<HTMLTextAreaElement | null>(null);
const submitting = ref(false);
const replayedPlanId = ref("");
const wideLayout = useMediaQuery("(min-width: 860px)");
const conversationOpen = ref(wideLayout.value);
const developerToolsAvailable = import.meta.env.DEV;
const recordsLocalStage = !isTauri();
let unregisterSurface: (() => void) | undefined;

onMounted(() => {
  if (recordsLocalStage) unregisterSurface = segmentMotionSync.registerSurface();
});
onBeforeUnmount(() => unregisterSurface?.());

const live2dStage = ref<{
  replayNormalizedClip: (
    clip: MotionPlaybackSummary["normalizedClip"],
  ) => boolean;
  setGazeTarget: (x: number | null, y: number | null) => void;
} | null>(null);

function handleStagePointerMove(event: PointerEvent) {
  const host = event.currentTarget as HTMLElement | null;
  if (!host || !live2dStage.value) return;
  const rect = host.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return;
  const nx = Math.max(
    -1,
    Math.min(1, ((event.clientX - rect.left) / rect.width) * 2 - 1),
  );
  const ny = Math.max(
    -1,
    Math.min(1, 1 - ((event.clientY - rect.top) / rect.height) * 2),
  );
  live2dStage.value.setGazeTarget(nx, ny);
}

function handleStagePointerLeave() {
  live2dStage.value?.setGazeTarget(null, null);
}

const activeSegment = computed(
  () => store.activePlan?.segments[store.currentSegmentIndex] ?? null,
);
const latestPlayback = computed(() => store.latestMotionFeedbackPlayback);
const showMotionFeedback = computed(
  () =>
    Boolean(latestPlayback.value) &&
    (store.localConfig.motionDataCollectionEnabled || developerToolsAvailable),
);
const previewRenderMode = computed(() =>
  store.petRuntime.renderMode === "suspended"
    ? "idle"
    : store.petRuntime.renderMode,
);

watch(wideLayout, (wide) => {
  conversationOpen.value = wide;
});

function adjustTextareaHeight() {
  const el = composerTextarea.value;
  if (!el) return;
  el.style.height = "auto";
  el.style.height = `${Math.min(132, Math.max(40, el.scrollHeight))}px`;
}

watch(replyText, async () => {
  await nextTick();
  adjustTextareaHeight();
});

async function submitReply() {
  const trimmed = replyText.value.trim();
  if (!trimmed || submitting.value) return;
  submitting.value = true;
  const result = await props.runtime.submitUserMessage(trimmed);
  if (result.ok) {
    replyText.value = "";
    await nextTick();
    adjustTextareaHeight();
  }
  submitting.value = false;
}

async function retryTurn(text: string) {
  const trimmed = text.trim();
  if (!trimmed || submitting.value || !store.connected) return;
  submitting.value = true;
  await props.runtime.submitUserMessage(trimmed);
  submitting.value = false;
}

function handleComposerKeydown(event: KeyboardEvent) {
  if (event.key !== "Enter" || event.isComposing) return;
  if (event.shiftKey) return;
  event.preventDefault();
  void submitReply();
}

function handleMotionExecuted(playback: MotionPlaybackSummary): void {
  store.rememberMotionPlayback(playback);
}

function replayMotion(playback: MotionPlaybackSummary): void {
  if (live2dStage.value?.replayNormalizedClip(playback.normalizedClip)) {
    replayedPlanId.value = playback.motionPlanId;
  }
}
</script>

<template>
  <section
    class="pet-runtime"
    :data-chat-open="conversationOpen ? 'true' : 'false'"
    aria-label="桌宠对话界面"
  >
    <div
      class="pet-runtime__stage-pane"
      @pointermove="handleStagePointerMove"
      @pointerleave="handleStagePointerLeave"
    >
      <Live2DStage
        ref="live2dStage"
        :emotion="store.currentEmotion"
        :expression-key="store.currentExpressionKey"
        :motion="store.currentMotion"
        :render-mode="previewRenderMode"
        renderer-profile="preview"
        :model="store.model"
        :speaking="store.speaking"
        :motion-duration-ms="store.petRuntime.segmentDurationMs"
        :segment-playback="store.petRuntime.segmentPlayback"
        :lip-sync-energy="props.runtime.lipSyncEnergy.value"
        :motion-data-collection-enabled="store.localConfig.motionDataCollectionEnabled"
        :motion-telemetry-enabled="recordsLocalStage"
        playback-surface="runtime"
        :caption-text="activeSegment?.text ?? ''"
        :expression-map-version="store.expressionMapVersion"
        :motion-map-version="store.motionMapVersion"
        :debug-enabled="false"
        :dev-chrome="false"
        @expressions-loaded="store.setModelExpressions"
        @motions-loaded="store.setModelMotions"
        @motion-executed="handleMotionExecuted"
        @motion-ready="recordsLocalStage && segmentMotionSync.acknowledge($event)"
      />

      <button
        v-if="!conversationOpen"
        type="button"
        class="pet-runtime__conversation-toggle"
        aria-controls="runtime-conversation"
        :aria-expanded="false"
        @click="conversationOpen = true"
      >
        <MessageSquare :size="14" aria-hidden="true" />
        <span>展开对话</span>
        <span
          v-if="store.currentSessionTurns.length"
          class="pet-runtime__conversation-count"
        >
          {{ store.currentSessionTurns.length }}
        </span>
      </button>

      <MotionFeedbackPanel
        v-if="showMotionFeedback && latestPlayback"
        class="pet-runtime__motion-feedback"
        :playback="latestPlayback"
        :enabled="store.localConfig.motionDataCollectionEnabled"
        compact
        collapsible
        initially-collapsed
        replayable
        rating-surface="runtime"
        :replay-of="replayedPlanId === latestPlayback?.motionPlanId ? replayedPlanId : undefined"
        @replay="replayMotion"
      />

      <form
        v-if="!conversationOpen"
        class="pet-runtime__composer pet-runtime__composer--floating"
        @submit.prevent="submitReply"
      >
        <textarea
          ref="composerTextarea"
          v-model="replyText"
          rows="1"
          :disabled="!store.connected || submitting"
          placeholder="给纳西妲发消息（Enter 发送，Shift+Enter 换行）"
          aria-label="给纳西妲发消息"
          @keydown="handleComposerKeydown"
        />
        <button
          type="submit"
          class="btn-primary"
          :disabled="!store.connected || submitting || !replyText.trim()"
        >
          <SendHorizontal :size="15" aria-hidden="true" />
          <span>{{ submitting ? "发送中" : "发送" }}</span>
        </button>
      </form>
    </div>

    <aside
      v-if="conversationOpen"
      class="pet-runtime__chat-pane"
      aria-label="对话侧栏"
    >
      <RuntimeConversationPanel
        :session-id="store.sessionId"
        :turns="store.currentSessionTurns"
        :can-retry="store.connected && !submitting"
        closable
        @close="conversationOpen = false"
        @retry="retryTurn"
      />

      <form
        class="pet-runtime__composer pet-runtime__composer--docked"
        @submit.prevent="submitReply"
      >
        <textarea
          ref="composerTextarea"
          v-model="replyText"
          rows="1"
          :disabled="!store.connected || submitting"
          placeholder="给纳西妲发消息…（Shift+Enter 换行）"
          aria-label="给纳西妲发消息"
          @keydown="handleComposerKeydown"
        />
        <button
          type="submit"
          class="btn-primary"
          :disabled="!store.connected || submitting || !replyText.trim()"
        >
          <SendHorizontal :size="15" aria-hidden="true" />
          <span>{{ submitting ? "发送中" : "发送" }}</span>
        </button>
      </form>
    </aside>
  </section>
</template>
