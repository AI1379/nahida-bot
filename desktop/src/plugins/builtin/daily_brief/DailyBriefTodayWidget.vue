<script setup lang="ts">
import { computed, watch } from "vue";
import { BookOpen, Newspaper, RefreshCw, Sparkles } from "lucide-vue-next";

import type {
  DesktopPluginHost,
  DesktopPluginRuntime,
} from "@/plugins/desktopPluginHost";
import { useDesktopStore } from "@/stores/desktop";
import type { DailyBriefDesktopPluginRuntime } from "./runtime";

const props = defineProps<{
  host: DesktopPluginHost;
  pluginId: string;
  runtime: DesktopPluginRuntime;
}>();

const store = useDesktopStore();
const briefRuntime = props.runtime as DailyBriefDesktopPluginRuntime;

const canSyncGateway = computed(
  () => store.connected && store.gatewayConnection.mode === "gateway",
);

const brief = computed(() => briefRuntime.todayBrief.value);
const prefs = computed(() => briefRuntime.preferences.value);

const excerpt = computed(() => {
  if (!brief.value) return "";
  return brief.value.body
    .split("\n")
    .filter((line) => line.trim())
    .slice(0, 5)
    .join("\n");
});

watch(
  canSyncGateway,
  (online) => {
    if (online && !briefRuntime.loaded.value) {
      void briefRuntime.refresh();
    }
  },
  { immediate: true },
);

function openFullBrief() {
  if (!brief.value) return;
  store.openHostReading({
    id: `daily-brief:${brief.value.date}`,
    title: `今日简报 · ${brief.value.date}`,
    body: brief.value.body,
    receivedAt: brief.value.created_at,
  });
}
</script>

<template>
  <article class="today-card brief-widget" aria-label="今日早报">
    <header class="today-card__header">
      <div class="today-card__title">
        <span class="today-card__icon">
          <Newspaper :size="16" aria-hidden="true" />
        </span>
        <div>
          <h3>今日早报</h3>
          <p v-if="brief">{{ brief.date }} · 已生成</p>
          <p v-else-if="prefs.enabled">
            每日 {{ prefs.time }}（{{ prefs.timezone }}）自动推送
          </p>
          <p v-else>定时推送尚未开启</p>
        </div>
      </div>

      <button
        type="button"
        class="btn-icon btn-icon--square"
        :disabled="!canSyncGateway || briefRuntime.generating.value"
        :title="brief ? '重新生成今日早报' : '立即生成今日早报'"
        :aria-label="brief ? '重新生成今日早报' : '立即生成今日早报'"
        @click="briefRuntime.generateToday(true)"
      >
        <RefreshCw
          :size="14"
          :class="{ 'is-spinning': briefRuntime.generating.value }"
          aria-hidden="true"
        />
      </button>
    </header>

    <p v-if="briefRuntime.error.value" class="brief-widget__error" role="alert">
      {{ briefRuntime.error.value }}
    </p>

    <template v-if="brief">
      <pre class="brief-widget__excerpt">{{ excerpt }}</pre>
      <div class="brief-widget__actions">
        <button type="button" class="btn-primary btn-sm" @click="openFullBrief">
          <BookOpen :size="13" aria-hidden="true" />
          <span>阅读全文</span>
        </button>
      </div>
    </template>

    <template v-else>
      <p class="brief-widget__empty">
        {{
          !canSyncGateway
            ? "连接 Gateway 后可查看每日早报与定时配置。"
            : prefs.enabled
              ? `今日简报尚未到 ${prefs.time} 自动生成时间，你也可以现在手动生成一份。`
              : "目前未开启定时早报，可随时手动生成今日摘要或在早报页开启定时推送。"
        }}
      </p>
      <div v-if="canSyncGateway" class="brief-widget__actions">
        <button
          type="button"
          class="btn-primary btn-sm"
          :disabled="briefRuntime.generating.value"
          @click="briefRuntime.generateToday(false)"
        >
          <Sparkles :size="13" aria-hidden="true" />
          <span>{{ briefRuntime.generating.value ? "生成中…" : "立即生成今日早报" }}</span>
        </button>
      </div>
    </template>
  </article>
</template>

<style scoped>
.brief-widget {
  display: grid;
  gap: 12px;
}

.brief-widget__error {
  margin: 0;
  border: 1px solid var(--danger-border);
  border-radius: 8px;
  padding: 7px 10px;
  background: var(--danger-bg);
  color: var(--danger-text);
  font-size: 12px;
}

.brief-widget__excerpt {
  margin: 0;
  border: 1px solid var(--line-subtle);
  border-radius: 10px;
  padding: 10px 12px;
  background: var(--surface-elevated);
  color: var(--text-secondary);
  font-family: inherit;
  font-size: 12.5px;
  line-height: 1.6;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.brief-widget__empty {
  margin: 0;
  color: var(--text-muted);
  font-size: 12.5px;
  line-height: 1.55;
}

.brief-widget__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.is-spinning {
  animation: spin 900ms linear infinite;
}

@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
