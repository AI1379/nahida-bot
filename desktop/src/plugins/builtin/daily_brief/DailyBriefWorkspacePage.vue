<script setup lang="ts">
import { computed, ref, watch } from "vue";
import {
  ExternalLink,
  Newspaper,
  RefreshCw,
  SlidersHorizontal,
  Sparkles,
} from "lucide-vue-next";

import MarkdownContent from "@/components/MarkdownContent.vue";
import type {
  DesktopPluginHost,
  DesktopPluginRuntime,
} from "@/plugins/desktopPluginHost";
import { useDesktopStore } from "@/stores/desktop";
import DailyBriefSettingsPanel from "./DailyBriefSettingsPanel.vue";
import type { DailyBriefDesktopPluginRuntime } from "./runtime";
import type { DailyBriefSnapshot } from "./service";

const props = defineProps<{
  host: DesktopPluginHost;
  pluginId: string;
  runtime: DesktopPluginRuntime;
}>();

const store = useDesktopStore();
const briefRuntime = props.runtime as DailyBriefDesktopPluginRuntime;
const selectedDate = ref<string | null>(null);
const showSettings = ref(false);

const canSyncGateway = computed(
  () => store.connected && store.gatewayConnection.mode === "gateway",
);

const allBriefs = computed<DailyBriefSnapshot[]>(() => {
  const byDate = new Map<string, DailyBriefSnapshot>();
  for (const item of briefRuntime.history.value) {
    byDate.set(item.date, item);
  }
  if (briefRuntime.todayBrief.value) {
    byDate.set(briefRuntime.todayBrief.value.date, briefRuntime.todayBrief.value);
  }
  return [...byDate.values()].toSorted((a, b) => b.date.localeCompare(a.date));
});

const selectedBrief = computed<DailyBriefSnapshot | null>(() => {
  if (!allBriefs.value.length) return null;
  const matched = allBriefs.value.find((item) => item.date === selectedDate.value);
  return matched ?? allBriefs.value[0] ?? null;
});

watch(
  canSyncGateway,
  (online) => {
    if (online) void briefRuntime.refresh();
  },
  { immediate: true },
);

watch(
  selectedBrief,
  (item) => {
    if (item) selectedDate.value = item.date;
  },
  { immediate: true },
);

function openOnPet(item: DailyBriefSnapshot) {
  store.openReadingBubble({
    id: `daily-brief:${item.date}`,
    title: `今日简报 · ${item.date}`,
    body: item.body,
    receivedAt: item.created_at,
  });
}

function formatCreated(iso: string): string {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return "";
  return parsed.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}
</script>

<template>
  <section class="brief-page" aria-label="每日早报">
    <header class="brief-page__header">
      <div>
        <h2>每日早报</h2>
        <span>
          {{
            briefRuntime.preferences.value.enabled
              ? `定时推送已开启 · 每日 ${briefRuntime.preferences.value.time}（${briefRuntime.preferences.value.timezone}）`
              : "定时推送未开启 · 可手动生成或在右侧配置定时"
          }}
        </span>
      </div>
      <div class="brief-page__actions">
        <button
          type="button"
          class="btn-primary"
          :disabled="!canSyncGateway || briefRuntime.generating.value"
          @click="briefRuntime.generateToday(true)"
        >
          <Sparkles :size="14" aria-hidden="true" />
          <span>
            {{
              briefRuntime.generating.value
                ? "生成中…"
                : briefRuntime.todayBrief.value
                  ? "重新生成今日早报"
                  : "生成今日早报"
            }}
          </span>
        </button>
        <button
          type="button"
          class="btn-icon"
          :class="{ 'is-active-warn': showSettings }"
          @click="showSettings = !showSettings"
        >
          <SlidersHorizontal :size="14" aria-hidden="true" />
          <span>定时设置</span>
        </button>
        <button
          type="button"
          class="btn-icon"
          :disabled="!canSyncGateway || briefRuntime.loading.value"
          @click="briefRuntime.refresh()"
        >
          <RefreshCw
            :size="14"
            :class="{ 'is-spinning': briefRuntime.loading.value }"
            aria-hidden="true"
          />
          <span>刷新</span>
        </button>
      </div>
    </header>

    <p v-if="briefRuntime.error.value" class="brief-page__error" role="alert">
      {{ briefRuntime.error.value }}
    </p>

    <DailyBriefSettingsPanel
      v-if="showSettings"
      :host="props.host"
      :plugin-id="props.pluginId"
      :runtime="props.runtime"
    />

    <div v-if="allBriefs.length" class="brief-page__split">
      <aside class="brief-page__history" aria-label="历史早报">
        <header class="brief-page__history-head">
          <strong>最近早报</strong>
          <span>{{ allBriefs.length }} 份</span>
        </header>
        <ul>
          <li v-for="item in allBriefs" :key="item.date">
            <button
              type="button"
              class="brief-history-row"
              :class="{ 'is-selected': selectedBrief?.date === item.date }"
              @click="selectedDate = item.date"
            >
              <strong>{{ item.date }}</strong>
              <span>{{ formatCreated(item.created_at) }}</span>
            </button>
          </li>
        </ul>
      </aside>

      <article v-if="selectedBrief" class="brief-page__reader">
        <header class="brief-page__reader-head">
          <div>
            <h3>今日简报 · {{ selectedBrief.date }}</h3>
            <span>
              生成于 {{ formatCreated(selectedBrief.created_at) }}
              · {{ selectedBrief.submitted ? "已推送" : "仅本机快照" }}
            </span>
          </div>
          <button
            type="button"
            class="btn-ghost btn-sm"
            @click="openOnPet(selectedBrief)"
          >
            <ExternalLink :size="13" aria-hidden="true" />
            <span>桌宠气泡</span>
          </button>
        </header>
        <div class="brief-page__reader-body">
          <MarkdownContent :content="selectedBrief.body" />
        </div>
      </article>
    </div>

    <div v-else class="brief-page__empty">
      <Newspaper :size="36" aria-hidden="true" />
      <h3>暂时还没有早报记录</h3>
      <p>
        {{
          canSyncGateway
            ? "点击右上角「生成今日早报」立刻汇总今天的待办与日程，或开启每日定时推送。"
            : "请先在设置中连接 Gateway 后查看与配置每日早报。"
        }}
      </p>
    </div>
  </section>
</template>

<style scoped>
.brief-page {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
  overflow: hidden;
}

.brief-page__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
}

.brief-page__header h2 {
  margin: 0;
  font-size: 18px;
  color: var(--text);
}

.brief-page__header span {
  color: var(--text-muted);
  font-size: 12px;
}

.brief-page__actions {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 8px;
}

.brief-page__error {
  margin: 0;
  border: 1px solid var(--danger-border);
  border-radius: 10px;
  padding: 9px 12px;
  background: var(--danger-bg);
  color: var(--danger-text);
  font-size: 12px;
}

.brief-page__split {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: minmax(200px, 240px) minmax(0, 1fr);
  gap: 14px;
}

.brief-page__history,
.brief-page__reader {
  min-height: 0;
  display: grid;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: 14px;
  background: var(--surface);
  box-shadow: var(--shadow-sm);
}

.brief-page__history {
  grid-template-rows: auto minmax(0, 1fr);
}

.brief-page__history-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  border-bottom: 1px solid var(--line-subtle);
  padding: 11px 14px;
  background: var(--surface-elevated);
  font-size: 13px;
}

.brief-page__history-head span {
  color: var(--text-muted);
  font-size: 11.5px;
}

.brief-page__history ul {
  display: grid;
  align-content: start;
  gap: 4px;
  margin: 0;
  padding: 8px;
  overflow-y: auto;
  list-style: none;
}

.brief-history-row {
  width: 100%;
  display: grid;
  justify-items: start;
  gap: 2px;
  border-color: transparent;
  border-radius: 9px;
  padding: 9px 10px;
  background: transparent;
  text-align: left;
}

.brief-history-row:hover:not(:disabled) {
  background: var(--surface-muted);
}

.brief-history-row.is-selected {
  border-color: var(--accent-border);
  background: var(--accent-soft);
}

.brief-history-row strong {
  color: var(--text);
  font-size: 13px;
}

.brief-history-row span {
  color: var(--text-muted);
  font-size: 11px;
}

.brief-page__reader {
  grid-template-rows: auto minmax(0, 1fr);
}

.brief-page__reader-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  border-bottom: 1px solid var(--line-subtle);
  padding: 14px 18px;
  background: var(--surface-elevated);
}

.brief-page__reader-head h3 {
  margin: 0;
  font-size: 16px;
  color: var(--text);
}

.brief-page__reader-head span {
  display: block;
  margin-top: 3px;
  color: var(--text-muted);
  font-size: 12px;
}

.brief-page__reader-body {
  overflow-y: auto;
  padding: 18px 20px;
}

.brief-page__empty {
  flex: 1;
  display: grid;
  place-items: center;
  align-content: center;
  gap: 10px;
  border: 1px dashed var(--line-strong);
  border-radius: 16px;
  padding: 40px 24px;
  color: var(--text-muted);
  background: var(--surface);
  text-align: center;
}

.brief-page__empty h3 {
  margin: 0;
  color: var(--text);
  font-size: 16px;
}

.brief-page__empty p {
  max-width: 420px;
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
}

.is-spinning {
  animation: spin 900ms linear infinite;
}

@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}

@media (max-width: 780px) {
  .brief-page__split {
    grid-template-columns: minmax(0, 1fr);
    grid-template-rows: minmax(140px, 0.35fr) minmax(0, 1fr);
  }
}
</style>
