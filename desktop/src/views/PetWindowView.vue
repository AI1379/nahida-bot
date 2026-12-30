<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import type { UnlistenFn } from "@tauri-apps/api/event";

import Live2DStage from "@/components/Live2DStage.vue";
import MotionFeedbackPanel from "@/components/MotionFeedbackPanel.vue";
import ReadingBubble from "@/components/ReadingBubble.vue";
import PluginSurfaceHost from "@/components/PluginSurfaceHost.vue";
import { turnStatusLabel } from "@/domain/conversation";
import type { ProximityIntent } from "@/domain/petProximity";
import type { MotionPlaybackSummary } from "@/domain/motionTelemetry";
import { selectPluginSurfaces } from "@/domain/pluginSurface";
import {
  listenForLipSyncEnergy,
  listenForRuntimeSnapshots,
  publishMotionPlayback,
  sendPetWindowCommand,
} from "@/services/desktopWindowBridge";
import { PetProximityWatcher } from "@/services/petProximityWatcher";
import { PetWindowController } from "@/services/petWindowController";
import { useDesktopStore } from "@/stores/desktop";

const store = useDesktopStore();
const replyText = ref("");
const replyInput = ref<HTMLInputElement | null>(null);
const latestTurn = computed(() => store.currentSessionTurns[0] ?? null);
const windowController = new PetWindowController();
const proximityWatcher = new PetProximityWatcher();
const interactive = computed(
  () => store.petRuntime.interactionMode === "interactive",
);
const petRenderMode = computed(() =>
  store.petRuntime.status === "hidden"
    ? "suspended"
    : store.petRuntime.renderMode,
);
const latestPlayback = computed(
  () => store.latestMotionFeedbackPlayback,
);
let unlistenRuntimeSnapshots: UnlistenFn | null = null;
let unlistenLipSyncEnergy: UnlistenFn | null = null;
const lipSyncEnergy = ref<number | null>(null);
const drawerOpen = ref(false);
const drawerSurfaces = computed(() =>
  selectPluginSurfaces(store.pluginSurfaces, "pet.drawer"),
);
let snapshotReceived = false;
const stateRequestTimers: Array<ReturnType<typeof setTimeout>> = [];

windowController.onSlideSettled = (phase) => {
  void sendPetWindowCommand({ type: "transition_done", phase });
};

function queueWindowUpdate() {
  windowController.schedule(
    store.petRuntime,
    store.localConfig.windowState,
  );
}

function handleProximityIntent(intent: ProximityIntent) {
  switch (intent) {
    case "peek":
      void sendPetWindowCommand({ type: "peek" });
      break;
    case "emerge":
      void sendPetWindowCommand({ type: "emerge" });
      break;
    case "hide":
      void sendPetWindowCommand({ type: "hide" });
      break;
    case "activity":
      void sendPetWindowCommand({ type: "pointer_activity" });
      break;
  }
}

function submitReply() {
  const trimmed = replyText.value.trim();
  if (!trimmed) return;
  void sendPetWindowCommand({ type: "submit_message", text: trimmed });
  replyText.value = "";
}

// The window only receives DOM events while interactive (chat mode);
// click-through double-clicks are caught by the native mouse hook.
function handleStageDoubleClick(event: MouseEvent) {
  const target = event.target as HTMLElement | null;
  if (
    target?.closest(
      ".pet-window__composer, .pet-window__motion-feedback, .pet-window__drawer, .pet-window__drawer-toggle, .pet-window__reading-toggle, .pet-window__plugin-surfaces",
    )
  ) {
    return;
  }
  void sendPetWindowCommand({ type: "open_main_window" });
}

function handleMotionExecuted(playback: MotionPlaybackSummary): void {
  store.rememberMotionPlayback(playback);
  void publishMotionPlayback(playback).catch(() => undefined);
}

watch(
  () => [
    store.petRuntime.status,
    store.petRuntime.clickThrough,
    store.petRuntime.interactionMode,
    store.localConfig.windowState.width,
    store.localConfig.windowState.height,
    store.localConfig.windowState.edge,
    store.localConfig.windowState.exposedPx,
    store.localConfig.windowState.alwaysOnTop,
  ] as const,
  () => queueWindowUpdate(),
  { immediate: true },
);

watch(
  () => [interactive.value, drawerSurfaces.value.length] as const,
  ([isInteractive, surfaceCount]) => {
    if (!isInteractive || surfaceCount === 0) drawerOpen.value = false;
  },
);

watch(interactive, async (isInteractive) => {
  if (!isInteractive) return;
  await nextTick();
  replyInput.value?.focus();
});

onMounted(async () => {
  unlistenLipSyncEnergy = await listenForLipSyncEnergy((energy) => {
    lipSyncEnergy.value = energy;
  });
  unlistenRuntimeSnapshots = await listenForRuntimeSnapshots((snapshot) => {
    snapshotReceived = true;
    store.applyRuntimeSnapshot(snapshot);
  });
  await sendPetWindowCommand({ type: "request_state" });
  for (const delay of [250, 1000]) {
    stateRequestTimers.push(
      setTimeout(() => {
        if (!snapshotReceived) {
          void sendPetWindowCommand({ type: "request_state" });
        }
      }, delay),
    );
  }
  proximityWatcher.start(
    () => store.petRuntime.status,
    () => store.localConfig.petTriggers,
    handleProximityIntent,
  );
});

onBeforeUnmount(() => {
  windowController.dispose();
  proximityWatcher.stop();
  for (const timer of stateRequestTimers) clearTimeout(timer);
  unlistenRuntimeSnapshots?.();
  unlistenLipSyncEnergy?.();
});
</script>

<template>
  <main
    class="pet-window"
    :data-status="store.petRuntime.status"
    :data-interactive="interactive"
    @dblclick="handleStageDoubleClick"
  >
    <Live2DStage
      :emotion="store.currentEmotion"
      :expression-key="store.currentExpressionKey"
      :motion="store.currentMotion"
      :render-mode="petRenderMode"
      renderer-profile="pet"
      :model="store.model"
      :speaking="store.speaking"
      :motion-duration-ms="store.petRuntime.segmentDurationMs"
      :segment-playback="store.petRuntime.segmentPlayback"
      :lip-sync-energy="lipSyncEnergy"
      :motion-data-collection-enabled="store.localConfig.motionDataCollectionEnabled"
      playback-surface="pet"
      :caption-text="store.petRuntime.bubbleText"
      :expression-map-version="store.expressionMapVersion"
      :motion-map-version="store.motionMapVersion"
      :debug-enabled="false"
      :dev-chrome="false"
      @motion-executed="handleMotionExecuted"
      @motion-ready="sendPetWindowCommand({ type: 'motion_ready', requestId: $event })"
    />

    <ReadingBubble
      v-if="store.readingBubble"
      :notification="store.readingBubble"
      @close="sendPetWindowCommand({ type: 'close_reading' })"
    />
    <button
      v-if="interactive && store.readingInbox.length && !store.readingBubble"
      class="pet-window__reading-toggle" type="button"
      @click="sendPetWindowCommand({ type: 'open_reading', notification: store.readingInbox[store.readingInbox.length - 1]! })"
    >重新打开最近通知</button>

    <PluginSurfaceHost
      class="pet-window__plugin-surfaces"
      :surfaces="store.pluginSurfaces"
      target="pet.overlay"
    />

    <button
      v-if="interactive && drawerSurfaces.length"
      type="button"
      class="pet-window__drawer-toggle"
      :aria-expanded="drawerOpen"
      aria-controls="pet-plugin-drawer"
      @click="drawerOpen = !drawerOpen"
    >
      {{ drawerOpen ? "收起插件" : `插件 ${drawerSurfaces.length}` }}
    </button>

    <aside
      v-if="interactive && drawerSurfaces.length && drawerOpen"
      id="pet-plugin-drawer"
      class="pet-window__drawer"
      aria-label="桌宠插件抽屉"
    >
      <header class="pet-window__drawer-header">
        <strong>插件</strong>
        <button type="button" @click="drawerOpen = false">关闭</button>
      </header>
      <PluginSurfaceHost
        class="pet-window__drawer-surfaces"
        :surfaces="store.pluginSurfaces"
        target="pet.drawer"
      />
    </aside>

    <MotionFeedbackPanel
      v-if="interactive && latestPlayback"
      class="pet-window__motion-feedback"
      :playback="latestPlayback"
      :enabled="store.localConfig.motionDataCollectionEnabled"
      compact
      collapsible
      initially-collapsed
    />

    <form
      v-if="interactive"
      class="pet-window__composer"
      @submit.prevent="submitReply"
    >
      <span
        v-if="latestTurn && latestTurn.status !== 'completed'"
        class="pet-window__message-status"
        :data-status="latestTurn.status"
      >
        {{ latestTurn.status === "failed" ? (latestTurn.error || turnStatusLabel(latestTurn.status)) : turnStatusLabel(latestTurn.status) }}
      </span>
      <input
        ref="replyInput"
        v-model="replyText"
        type="text"
        :disabled="!store.connected"
        placeholder="回复纳西妲"
        aria-label="回复纳西妲"
      />
      <button
        type="submit"
        :disabled="!store.connected || !replyText.trim()"
      >
        发送
      </button>
      <button
        type="button"
        aria-label="关闭对话"
        @click="sendPetWindowCommand({ type: 'exit_chat' })"
      >
        关闭
      </button>
    </form>
  </main>
</template>
