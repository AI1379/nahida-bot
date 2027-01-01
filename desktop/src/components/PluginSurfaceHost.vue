<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from "vue";
import { BookOpen, X } from "lucide-vue-next";

import type {
  PluginSurfaceAction,
  PluginSurfaceContribution,
  PluginSurfaceTarget,
} from "@/domain/pluginSurface";
import { selectPluginSurfaces } from "@/domain/pluginSurface";
import { sendPetWindowCommand } from "@/services/desktopWindowBridge";
import { callPluginService } from "@/services/pluginServiceClient";
import { useDesktopStore } from "@/stores/desktop";

const props = defineProps<{
  surfaces: PluginSurfaceContribution[];
  target: PluginSurfaceTarget;
  /** Optional surface identities ("pluginId:surfaceId") suppressed by richer native widgets. */
  excludeKeys?: ReadonlySet<string>;
}>();

const store = useDesktopStore();

const visibleSurfaces = computed(() =>
  selectPluginSurfaces(props.surfaces, props.target).filter((surface) =>
    props.excludeKeys
      ? !props.excludeKeys.has(`${surface.ownerPluginId}:${surface.id}`)
      : true,
  ),
);

const isMainWindowTarget = computed(
  () => props.target === "desktop.home" || props.target === "desktop.sidebar",
);

const hasCountdown = computed(() =>
  visibleSurfaces.value.some((surface) => surface.kind === "countdown"),
);

const pending = ref(new Set<string>());
const actionError = ref("");

async function runAction(
  surface: PluginSurfaceContribution,
  action: PluginSurfaceAction,
  index: number,
) {
  const key = `${surface.ownerPluginId}:${surface.id}:${index}`;
  if (pending.value.has(key)) return;
  pending.value.add(key);
  actionError.value = "";
  try {
    await callPluginService(
      `${surface.ownerPluginId}:${action.service}`,
      action.operation,
      { ...action.arguments, operation_id: crypto.randomUUID() },
    );
  } catch (error) {
    actionError.value = error instanceof Error ? error.message : String(error);
  } finally {
    pending.value.delete(key);
  }
}

function openBody(surface: PluginSurfaceContribution) {
  if (!surface.view.body) return;
  const notification = {
    id: `${surface.ownerPluginId}:${surface.id}:${surface.view.status}`,
    title: surface.view.title || "插件内容",
    body: surface.view.body,
    receivedAt: new Date().toISOString(),
  };
  if (isMainWindowTarget.value) {
    store.openHostReading(notification);
    return;
  }
  void sendPetWindowCommand({
    type: "open_reading",
    notification,
  });
}

const nowMs = ref(Date.now());
let ticker: ReturnType<typeof setInterval> | null = null;

function stopTicker() {
  if (ticker !== null) {
    clearInterval(ticker);
    ticker = null;
  }
}

watch(
  hasCountdown,
  (active) => {
    if (!active) {
      stopTicker();
      return;
    }
    nowMs.value = Date.now();
    if (ticker === null) {
      ticker = setInterval(() => {
        nowMs.value = Date.now();
      }, 1000);
    }
  },
  { immediate: true },
);

onUnmounted(stopTicker);

function countdownLabel(surface: PluginSurfaceContribution): string {
  if (!surface.view.expiresAt) return "--:--";
  const deadline = Date.parse(surface.view.expiresAt);
  if (!Number.isFinite(deadline)) return "--:--";
  const remaining = Math.max(0, Math.round((deadline - nowMs.value) / 1000));
  const minutes = Math.floor(remaining / 60);
  const seconds = remaining % 60;
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
}
</script>

<template>
  <div
    v-if="visibleSurfaces.length"
    class="plugin-surface-host"
    :data-target="target"
  >
    <div v-if="actionError" class="plugin-surface-host__error" role="alert">
      <span>{{ actionError }}</span>
      <button
        type="button"
        class="plugin-surface-host__dismiss"
        aria-label="关闭错误提示"
        @click="actionError = ''"
      >
        <X :size="12" aria-hidden="true" />
      </button>
    </div>

    <article
      v-for="surface in visibleSurfaces"
      :key="`${surface.ownerPluginId}:${surface.id}`"
      class="plugin-surface"
      :data-kind="surface.kind"
      :data-tone="surface.view.tone"
    >
      <span
        v-if="surface.kind === 'badge' || surface.kind === 'countdown'"
        class="plugin-surface__dot"
      />
      <div class="plugin-surface__body">
        <div
          v-if="surface.view.title || surface.view.status"
          class="plugin-surface__head"
        >
          <strong v-if="surface.view.title">{{ surface.view.title }}</strong>
          <span v-if="surface.view.status" class="plugin-surface__status">
            {{ surface.view.status }}
          </span>
        </div>

        <p v-if="surface.view.text" class="plugin-surface__text">
          {{ surface.view.text }}
        </p>

        <button
          v-if="surface.view.body"
          type="button"
          class="plugin-surface__read-btn"
          @click="openBody(surface)"
        >
          <BookOpen :size="13" aria-hidden="true" />
          <span>{{ isMainWindowTarget ? "阅读全文" : "在气泡中阅读" }}</span>
        </button>

        <ul v-if="surface.view.items.length" class="plugin-surface__items">
          <li
            v-for="(item, index) in surface.view.items"
            :key="`${surface.id}-${index}`"
            :data-completed="item.completed"
          >
            <div class="plugin-surface__item-copy">
              <span>{{ item.text }}</span>
              <small v-if="item.detail">{{ item.detail }}</small>
            </div>
            <button
              v-if="item.action"
              type="button"
              class="plugin-surface__item-btn"
              :disabled="pending.has(`${surface.ownerPluginId}:${surface.id}:${index}`)"
              @click="runAction(surface, item.action!, index)"
            >
              {{ item.action.label }}
            </button>
          </li>
        </ul>

        <div
          v-if="surface.kind === 'progress' && surface.view.progress !== null"
          class="plugin-surface__progress"
          role="progressbar"
          aria-valuemin="0"
          aria-valuemax="100"
          :aria-valuenow="Math.round(surface.view.progress * 100)"
        >
          <span :style="{ width: `${surface.view.progress * 100}%` }" />
        </div>

        <small
          v-if="surface.view.detail && surface.kind !== 'badge' && surface.kind !== 'countdown'"
          class="plugin-surface__footer"
        >
          {{ surface.view.detail }}
        </small>
      </div>

      <span
        v-if="surface.kind === 'countdown'"
        class="plugin-surface__countdown"
      >
        {{ countdownLabel(surface) }}
      </span>
      <small
        v-if="surface.view.detail && (surface.kind === 'badge' || surface.kind === 'countdown')"
        class="plugin-surface__detail"
      >
        {{ surface.view.detail }}
      </small>
    </article>
  </div>
</template>
