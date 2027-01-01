<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { cursorPosition } from "@tauri-apps/api/window";
import type { UnlistenFn } from "@tauri-apps/api/event";

import Live2DStage from "@/components/Live2DStage.vue";
import MotionFeedbackPanel from "@/components/MotionFeedbackPanel.vue";
import ReadingBubble from "@/components/ReadingBubble.vue";
import PluginSurfaceHost from "@/components/PluginSurfaceHost.vue";
import { placementForDisplay, resolvePetDisplay } from "@/domain/petDisplays";
import { usePetDisplays } from "@/services/petDisplays";
import { turnStatusLabel } from "@/domain/conversation";
import type { MotionPrimitiveName } from "@/domain/motionPrimitives";
import type { ProximityIntent } from "@/domain/petProximity";
import type { MotionPlaybackSummary } from "@/domain/motionTelemetry";
import { selectPluginSurfaces } from "@/domain/pluginSurface";
import type { Live2DVisibleBounds } from "@/renderers/live2dRenderer";
import {
  listenForLipSyncEnergy,
  listenForPluginSurfaces,
  listenForRuntimeSnapshots,
  publishMotionPlayback,
  sendPetWindowCommand,
} from "@/services/desktopWindowBridge";
import {
  PetProximityWatcher,
  type PetCursorSample,
} from "@/services/petProximityWatcher";
import { PetWindowController } from "@/services/petWindowController";
import { useDesktopStore } from "@/stores/desktop";

const INTERACTIVE_UI_SELECTOR = [
  ".pet-window__composer",
  ".pet-window__motion-feedback",
  ".pet-window__drawer",
  ".pet-window__drawer-toggle",
  ".pet-window__reading-toggle",
  ".pet-window__plugin-surfaces",
  ".pet-window__context-menu",
  ".reading-bubble",
].join(", ");

const PAT_REACTIONS: Array<{
  primitive: MotionPrimitiveName;
  expressionKey?: string;
  intensity: number;
}> = [
  { primitive: "happy-bounce", expressionKey: "happy", intensity: 0.55 },
  { primitive: "nod", expressionKey: "wink", intensity: 0.42 },
  { primitive: "wave", expressionKey: "shy", intensity: 0.48 },
];

const AMBIENT_IDLE_MICRO_MOTIONS: MotionPrimitiveName[] = [
  "glance",
  "glance-right",
  "nod",
];

const store = useDesktopStore();
const replyText = ref("");
const replyInput = ref<HTMLInputElement | null>(null);
const live2dStage = ref<{
  setGazeTarget: (x: number | null, y: number | null) => void;
  hitTestClientPoint: (clientX: number, clientY: number) => boolean;
  getVisibleModelBounds: () => Live2DVisibleBounds | null;
  playMicroReaction: (
    primitive: MotionPrimitiveName,
    options?: {
      intensity?: number;
      expressionKey?: string;
      restoreExpressionMs?: number;
    },
  ) => Promise<boolean>;
} | null>(null);
const latestTurn = computed(() => store.currentSessionTurns[0] ?? null);
const displays = usePetDisplays();
const windowState = computed(() => store.localConfig.windowState);
const standing = computed(() => windowState.value.mode === "stand");
const owner = computed(() => resolvePetDisplay(displays.value, windowState.value.monitorId));
const placement = computed(() => owner.value
  ? placementForDisplay(windowState.value, owner.value)
  : null);
const offset = ref({ x: 0, y: 0 });
const windowController = new PetWindowController(() => displays.value);
windowController.onOffset = (point) => { offset.value = point; };
const proximityWatcher = new PetProximityWatcher(() => windowController.getLastMetrics());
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
// Keep the developer motion rating widget out of production pet overlays and
// never let it overlap an active subtitle bubble.
const showMotionFeedback = computed(
  () =>
    import.meta.env.DEV &&
    interactive.value &&
    store.localConfig.motionDataCollectionEnabled &&
    Boolean(latestPlayback.value) &&
    !store.petRuntime.bubbleText,
);

let unlistenRuntimeSnapshots: UnlistenFn | null = null;
let unlistenLipSyncEnergy: UnlistenFn | null = null;
let unlistenPluginSurfaces: UnlistenFn | null = null;
const lipSyncEnergy = ref<number | null>(null);
const drawerOpen = ref(false);
const dragging = ref(false);
const contextMenu = ref<{ open: boolean; x: number; y: number }>({
  open: false,
  x: 0,
  y: 0,
});
const drawerSurfaces = computed(() =>
  selectPluginSurfaces(store.pluginSurfaces, "pet.drawer"),
);
const hasCustomAnchor = computed(() =>
  standing.value ? placement.value?.standingX != null : placement.value?.offset != null,
);

let fullSnapshotReceived = false;
let patReactionIndex = 0;
let lastHitRectKey = "";
let ambientIdleTimer: ReturnType<typeof setTimeout> | null = null;
const stateRequestTimers: Array<ReturnType<typeof setTimeout>> = [];

let dragState: {
  pointerId: number;
  startScreenX: number;
  startScreenY: number;
  grab: { x: number; y: number };
  moved: boolean;
  sampling: boolean;
  lastActivity: number;
} | null = null;

windowController.onSlideSettled = (phase) => {
  void sendPetWindowCommand({ type: "transition_done", phase });
};

function queueWindowUpdate() {
  // Background reading notifications enter chat mode so the user can close the
  // bubble, but must not steal keyboard focus away from whatever app they use.
  const focusOnInteractive = !store.readingBubble;
  windowController.schedule(
    store.petRuntime,
    store.localConfig.windowState,
    { focusOnInteractive },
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

function pointHitsInteractiveUi(localX: number, localY: number): boolean {
  if (typeof document === "undefined" || typeof document.elementsFromPoint !== "function") {
    return false;
  }
  const elements = document.elementsFromPoint(localX, localY);
  return elements.some((element) => Boolean(element.closest(INTERACTIVE_UI_SELECTOR)));
}

function syncNativeHitRect(sample: PetCursorSample): void {
  const visible =
    sample.status === "emerged" ||
    sample.status === "speaking" ||
    sample.status === "chat";
  const bounds = visible ? live2dStage.value?.getVisibleModelBounds() : null;
  if (!bounds) {
    if (lastHitRectKey !== "empty") {
      lastHitRectKey = "empty";
      // Report an empty hit rect while tucked/peeking so double-clicks near
      // the screen edge in other apps never pop up the main window.
      void windowController.reportHitRect(null);
    }
    return;
  }

  const left = Math.round(sample.windowRect.x + bounds.x * sample.scaleFactor);
  const top = Math.round(sample.windowRect.y + bounds.y * sample.scaleFactor);
  const right = Math.round(
    sample.windowRect.x + (bounds.x + bounds.width) * sample.scaleFactor,
  );
  const bottom = Math.round(
    sample.windowRect.y + (bounds.y + bounds.height) * sample.scaleFactor,
  );
  const key = `${left},${top},${right},${bottom}`;
  if (key === lastHitRectKey) return;
  lastHitRectKey = key;
  void windowController.reportHitRect({ left, top, right, bottom });
}

function updateGazeFromCursor(sample: PetCursorSample): void {
  const stage = live2dStage.value;
  if (!stage) return;

  const gazeActive =
    sample.status === "peek" ||
    sample.status === "emerged" ||
    sample.status === "speaking" ||
    sample.status === "chat";
  if (!gazeActive) {
    stage.setGazeTarget(null, null);
    return;
  }

  const bounds = stage.getVisibleModelBounds();
  const faceX = bounds
    ? sample.windowRect.x + (bounds.x + bounds.width * 0.5) * sample.scaleFactor
    : sample.windowRect.x + sample.windowRect.width * 0.5;
  const faceY = bounds
    ? sample.windowRect.y + (bounds.y + bounds.height * 0.28) * sample.scaleFactor
    : sample.windowRect.y + sample.windowRect.height * 0.34;

  const spanX = Math.max(sample.workArea.width * 0.35, 240);
  const spanY = Math.max(sample.workArea.height * 0.35, 200);
  const nx = Math.max(-1, Math.min(1, (sample.cursor.x - faceX) / spanX));
  // Live2D gazeY points up (+1), while OS screen Y grows downward.
  const ny = Math.max(-1, Math.min(1, (faceY - sample.cursor.y) / spanY));
  stage.setGazeTarget(nx, ny);
}

function handleCursorSample(sample: PetCursorSample): void {
  updateGazeFromCursor(sample);
  syncNativeHitRect(sample);

  const canInteract =
    sample.status === "emerged" ||
    sample.status === "speaking" ||
    sample.status === "chat";
  if (!canInteract) {
    void windowController.setDynamicClickThrough(true);
    return;
  }

  const localX = (sample.cursor.x - sample.windowRect.x) / sample.scaleFactor;
  const localY = (sample.cursor.y - sample.windowRect.y) / sample.scaleFactor;
  const insideWindow =
    localX >= 0 &&
    localY >= 0 &&
    localX <= sample.windowRect.width / sample.scaleFactor &&
    localY <= sample.windowRect.height / sample.scaleFactor;

  const composerFocused =
    interactive.value &&
    document.activeElement instanceof HTMLElement &&
    Boolean(document.activeElement.closest(".pet-window__composer"));

  const shouldCapturePointer =
    dragState !== null ||
    dragging.value ||
    contextMenu.value.open ||
    (insideWindow &&
      (pointHitsInteractiveUi(localX, localY) ||
        (live2dStage.value?.hitTestClientPoint(localX, localY) ?? false) ||
        composerFocused));

  void windowController.setDynamicClickThrough(!shouldCapturePointer);
}

function scheduleAmbientIdleBehavior(): void {
  if (ambientIdleTimer) {
    clearTimeout(ambientIdleTimer);
    ambientIdleTimer = null;
  }
  const status = store.petRuntime.status;
  if (status !== "emerged" && status !== "chat") return;

  const delayMs = 8500 + Math.round(Math.random() * 6500);
  ambientIdleTimer = setTimeout(() => {
    ambientIdleTimer = null;
    if (
      !store.speaking &&
      !dragging.value &&
      !contextMenu.value.open &&
      (store.petRuntime.status === "emerged" || store.petRuntime.status === "chat")
    ) {
      const primitive =
        AMBIENT_IDLE_MICRO_MOTIONS[
          Math.floor(Math.random() * AMBIENT_IDLE_MICRO_MOTIONS.length)
        ]!;
      void live2dStage.value?.playMicroReaction(primitive, { intensity: 0.22 });
    }
    scheduleAmbientIdleBehavior();
  }, delayMs);
}

function submitReply() {
  const trimmed = replyText.value.trim();
  if (!trimmed) return;
  void sendPetWindowCommand({ type: "submit_message", text: trimmed });
  replyText.value = "";
}

function closeContextMenu() {
  contextMenu.value.open = false;
}

function handleStagePointerDown(event: PointerEvent) {
  if (event.button !== 0 || dragState || dragging.value) return;
  const target = event.target as HTMLElement | null;
  if (target?.closest(INTERACTIVE_UI_SELECTOR)) return;
  closeContextMenu();
  const host = event.currentTarget as HTMLElement;
  dragState = {
    pointerId: event.pointerId,
    startScreenX: event.screenX,
    startScreenY: event.screenY,
    grab: { x: event.clientX / host.clientWidth, y: event.clientY / host.clientHeight },
    moved: false,
    sampling: false,
    lastActivity: 0,
  };
  host.setPointerCapture(event.pointerId);
  void windowController.setDynamicClickThrough(false);
}

async function handleStagePointerMove(event: PointerEvent) {
  const drag = dragState;
  if (!drag || drag.pointerId !== event.pointerId) return;
  if (!drag.moved) {
    if (Math.hypot(event.screenX - drag.startScreenX, event.screenY - drag.startScreenY) < 6) return;
    drag.moved = true;
    dragging.value = true;
    windowController.beginDrag(drag.grab);
  }
  if (drag.sampling) return;
  drag.sampling = true;
  try {
    // WebView screenX/Y change their coordinate scale on mixed-DPI boundaries.
    const point = await cursorPosition();
    if (dragState !== drag) return;
    windowController.dragTo(point);
    if (Date.now() - drag.lastActivity > 800) {
      drag.lastActivity = Date.now();
      void sendPetWindowCommand({ type: "pointer_activity" });
    }
  } catch {
    // A transient display change may interrupt a sample. Recheck at release.
  } finally {
    drag.sampling = false;
  }
}

async function handleStagePointerUp(event: PointerEvent) {
  if (!dragState || dragState.pointerId !== event.pointerId) return;
  const finished = dragState;
  dragState = null;
  const host = event.currentTarget as HTMLElement;
  if (host.hasPointerCapture(event.pointerId)) host.releasePointerCapture(event.pointerId);

  if (finished.moved) {
    const cursor = event.type === "pointerup" ? await cursorPosition().catch(() => null) : null;
    const dropped = windowController.endDrag(cursor);
    dragging.value = false;
    if (dropped) {
      void sendPetWindowCommand({
        type: "place_pet", displayId: dropped.display.id,
        placement: dropped.placement, bind: dropped.bind,
      });
    }
    void sendPetWindowCommand({ type: "pointer_activity" });
    return;
  }

  // Gentle tactile headpat / poke reaction on single click.
  if (event.type !== "pointerup") return;
  if (!store.speaking) {
    const reaction = PAT_REACTIONS[patReactionIndex % PAT_REACTIONS.length]!;
    patReactionIndex += 1;
    void live2dStage.value?.playMicroReaction(reaction.primitive, {
      intensity: reaction.intensity,
      expressionKey: reaction.expressionKey,
    });
  }
  void sendPetWindowCommand({ type: "pointer_activity" });
}

function handleStageContextMenu(event: MouseEvent) {
  const target = event.target as HTMLElement | null;
  if (target?.closest(INTERACTIVE_UI_SELECTOR)) return;
  event.preventDefault();

  const menuWidth = 166;
  const menuHeight = 228;
  const hostWidth = window.innerWidth;
  const hostHeight = window.innerHeight;
  contextMenu.value = {
    open: true,
    x: Math.max(8, Math.min(event.clientX, hostWidth - menuWidth - 8)),
    y: Math.max(8, Math.min(event.clientY, hostHeight - menuHeight - 8)),
  };
  void sendPetWindowCommand({ type: "pointer_activity" });
}

function handleStageDoubleClick(event: MouseEvent) {
  const target = event.target as HTMLElement | null;
  if (target?.closest(INTERACTIVE_UI_SELECTOR)) {
    return;
  }
  closeContextMenu();
  void sendPetWindowCommand({ type: "open_main_window" });
}

function togglePlacementMode() {
  closeContextMenu();
  void sendPetWindowCommand({
    type: "set_placement_mode", mode: standing.value ? "dock" : "stand",
  });
}

function updateContextAnchor(changeEdge = false) {
  closeContextMenu();
  const current = placement.value;
  if (!owner.value || !current) return;
  const edge = changeEdge ? (current.edge === "right" ? "left" : "right") : current.edge;
  void sendPetWindowCommand({
    type: "place_pet", displayId: owner.value.id, bind: false,
    placement: standing.value
      ? { ...current, standingX: null }
      : { ...current, edge, offset: null },
  });
}

function handleMotionExecuted(playback: MotionPlaybackSummary): void {
  store.rememberMotionPlayback(playback);
  void publishMotionPlayback(playback).catch(() => undefined);
}

function handleKeyDown(event: KeyboardEvent) {
  if (event.key === "Escape" && contextMenu.value.open) {
    closeContextMenu();
  }
}

// Snapshot delivery replaces petRuntime even when the layout hasn't changed.
// Compare individual values so a message can't reset hover or refocus chat.
watch(
  [
    () => store.petRuntime.status,
    () => store.petRuntime.clickThrough,
    () => store.petRuntime.interactionMode,
    () => displays.value,
    () => windowState.value.mode,
    () => windowState.value.monitorId,
    () => placement.value?.edge,
    () => placement.value?.offset,
    () => placement.value?.standingX,
    () => store.localConfig.windowState.width,
    () => store.localConfig.windowState.height,
    () => store.localConfig.windowState.exposedPx,
    () => store.localConfig.windowState.alwaysOnTop,
  ],
  () => queueWindowUpdate(),
  { immediate: true },
);

watch(
  () => store.petRuntime.status,
  (status) => {
    if (status === "hidden" || status === "retreating") {
      closeContextMenu();
      live2dStage.value?.setGazeTarget(null, null);
    }
    scheduleAmbientIdleBehavior();
  },
  { immediate: true },
);

watch(
  () => [interactive.value, drawerSurfaces.value.length] as const,
  ([isInteractive, surfaceCount]) => {
    if (!isInteractive || surfaceCount === 0) drawerOpen.value = false;
  },
);

watch(interactive, async (isInteractive) => {
  if (!isInteractive || store.readingBubble) return;
  await nextTick();
  replyInput.value?.focus();
});

onMounted(async () => {
  window.addEventListener("keydown", handleKeyDown);
  unlistenLipSyncEnergy = await listenForLipSyncEnergy((energy) => {
    lipSyncEnergy.value = energy;
  });
  unlistenPluginSurfaces = await listenForPluginSurfaces((update) => {
    store.pluginSurfaces = update.surfaces;
    store.pluginSurfaceRevision = update.revision;
  });
  unlistenRuntimeSnapshots = await listenForRuntimeSnapshots((snapshot) => {
    // A regular runtime update can arrive before the initial state response.
    // Keep retrying until the pet has also received the plugin surfaces.
    if (snapshot.pluginSurfaces !== undefined) fullSnapshotReceived = true;
    store.applyRuntimeSnapshot(snapshot);
  });
  await sendPetWindowCommand({ type: "request_state" });
  for (const delay of [250, 1000]) {
    stateRequestTimers.push(
      setTimeout(() => {
        if (!fullSnapshotReceived) {
          void sendPetWindowCommand({ type: "request_state" });
        }
      }, delay),
    );
  }
  proximityWatcher.start(
    () => store.petRuntime.status,
    () => store.localConfig.petTriggers,
    handleProximityIntent,
    handleCursorSample,
  );
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", handleKeyDown);
  if (ambientIdleTimer) clearTimeout(ambientIdleTimer);
  windowController.dispose();
  proximityWatcher.stop();
  for (const timer of stateRequestTimers) clearTimeout(timer);
  unlistenRuntimeSnapshots?.();
  unlistenLipSyncEnergy?.();
  unlistenPluginSurfaces?.();
});
</script>

<template>
  <main
    class="pet-window"
    :data-status="store.petRuntime.status"
    :data-interactive="interactive"
    :data-dragging="dragging"
    :data-mode="windowState.mode"
    :style="{ transform: `translate3d(${offset.x}px, ${offset.y}px, 0)` }"
    @pointerdown="handleStagePointerDown"
    @pointermove="handleStagePointerMove"
    @pointerup="handleStagePointerUp"
    @pointercancel="handleStagePointerUp"
    @lostpointercapture="handleStagePointerUp"
    @contextmenu="handleStageContextMenu"
    @dblclick="handleStageDoubleClick"
  >
    <Live2DStage
      ref="live2dStage"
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

    <menu
      v-if="contextMenu.open"
      class="pet-window__context-menu"
      role="menu"
      aria-label="桌宠快捷菜单"
      :style="{ left: `${contextMenu.x}px`, top: `${contextMenu.y}px` }"
      @pointerdown.stop
    >
      <li>
        <button
          type="button"
          role="menuitem"
          @click="
            closeContextMenu();
            sendPetWindowCommand({ type: interactive ? 'exit_chat' : 'enter_chat' });
          "
        >
          {{ interactive ? "收起对话栏" : "打开快捷对话" }}
        </button>
      </li>
      <li>
        <button
          type="button"
          role="menuitem"
          @click="
            closeContextMenu();
            sendPetWindowCommand({ type: 'open_main_window' });
          "
        >
          打开主窗口
        </button>
      </li>
      <li>
        <button
          type="button"
          role="menuitem"
          @click="
            closeContextMenu();
            sendPetWindowCommand({ type: 'retreat' });
          "
        >
          收起桌宠
        </button>
      </li>
      <li class="pet-window__context-divider" role="separator"></li>
      <li>
        <button type="button" role="menuitem" @click="togglePlacementMode">
          {{ standing ? "切换到智能贴边" : "切换到自由站立" }}
        </button>
      </li>
      <li v-if="!standing">
        <button type="button" role="menuitem" @click="updateContextAnchor(true)">
          {{ placement?.edge === "right" ? "贴到屏幕左侧" : "贴到屏幕右侧" }}
        </button>
      </li>
      <li v-if="hasCustomAnchor">
        <button type="button" role="menuitem" @click="updateContextAnchor()">
          {{ standing ? "回到屏幕底部中央" : "重置贴边位置" }}
        </button>
      </li>
    </menu>

    <MotionFeedbackPanel
      v-if="showMotionFeedback"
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
