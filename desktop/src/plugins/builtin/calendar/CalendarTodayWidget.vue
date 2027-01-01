<script setup lang="ts">
import { computed, watch } from "vue";
import { CalendarDays, MapPin, RefreshCw } from "lucide-vue-next";

import type {
  DesktopPluginHost,
  DesktopPluginRuntime,
} from "@/plugins/desktopPluginHost";
import { useDesktopStore } from "@/stores/desktop";
import type { CalendarDesktopPluginRuntime } from "./runtime";
import { formatEventTimeRange, isEventOngoing } from "./service";

const props = defineProps<{
  host: DesktopPluginHost;
  pluginId: string;
  runtime: DesktopPluginRuntime;
}>();

const store = useDesktopStore();
const calRuntime = props.runtime as CalendarDesktopPluginRuntime;

const canSyncGateway = computed(
  () => store.connected && store.gatewayConnection.mode === "gateway",
);

watch(
  canSyncGateway,
  (online) => {
    if (online && !calRuntime.loaded.value) {
      void calRuntime.refreshToday();
    }
  },
  { immediate: true },
);
</script>

<template>
  <article class="today-card cal-widget" aria-label="今日日程">
    <header class="today-card__header">
      <div class="today-card__title">
        <span class="today-card__icon">
          <CalendarDays :size="16" aria-hidden="true" />
        </span>
        <div>
          <h3>今日日程</h3>
          <p v-if="calRuntime.unconfigured.value">尚未绑定日历来源</p>
          <p v-else>{{ calRuntime.todayEvents.value.length }} 项日程</p>
        </div>
      </div>

      <button
        type="button"
        class="btn-icon btn-icon--square"
        :disabled="!canSyncGateway || calRuntime.loading.value"
        title="刷新日程"
        aria-label="刷新日程"
        @click="calRuntime.refreshToday()"
      >
        <RefreshCw
          :size="14"
          :class="{ 'is-spinning': calRuntime.loading.value }"
          aria-hidden="true"
        />
      </button>
    </header>

    <p v-if="calRuntime.error.value" class="cal-widget__error" role="alert">
      {{ calRuntime.error.value }}
    </p>

    <ul v-if="calRuntime.todayEvents.value.length" class="cal-widget__list">
      <li
        v-for="item in calRuntime.todayEvents.value.slice(0, 8)"
        :key="item.id"
        class="cal-widget__row"
        :data-ongoing="isEventOngoing(item) ? 'true' : 'false'"
      >
        <span class="cal-widget__time">{{ formatEventTimeRange(item) }}</span>
        <div class="cal-widget__copy">
          <strong>{{ item.title }}</strong>
          <small v-if="item.location">
            <MapPin :size="11" aria-hidden="true" />
            {{ item.location }}
          </small>
        </div>
      </li>
    </ul>

    <p v-else class="cal-widget__empty">
      {{
        !canSyncGateway
          ? "连接 Gateway 后自动同步今日日程。"
          : calRuntime.unconfigured.value
            ? "当前账号未配置 CalDAV 日历源，可在服务端配置后自动同步。"
            : calRuntime.loading.value
              ? "正在读取今日日程…"
              : "今天没有日程安排。"
      }}
    </p>
  </article>
</template>

<style scoped>
.cal-widget {
  display: grid;
  gap: 12px;
}

.cal-widget__error {
  margin: 0;
  border: 1px solid var(--danger-border);
  border-radius: 8px;
  padding: 7px 10px;
  background: var(--danger-bg);
  color: var(--danger-text);
  font-size: 12px;
}

.cal-widget__list {
  display: grid;
  gap: 6px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.cal-widget__row {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  align-items: start;
  gap: 10px;
  border: 1px solid var(--line-subtle);
  border-radius: 10px;
  padding: 8px 10px;
  background: var(--surface-elevated);
}

.cal-widget__row[data-ongoing="true"] {
  border-color: var(--accent-border);
  background: var(--accent-soft);
}

.cal-widget__time {
  flex: none;
  border-radius: 6px;
  padding: 2px 7px;
  background: var(--surface-muted);
  color: var(--text-secondary);
  font-size: 11px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}

.cal-widget__row[data-ongoing="true"] .cal-widget__time {
  background: var(--accent);
  color: var(--accent-contrast);
}

.cal-widget__copy {
  display: grid;
  gap: 3px;
  min-width: 0;
}

.cal-widget__copy strong {
  color: var(--text);
  font-size: 13px;
  overflow-wrap: anywhere;
}

.cal-widget__copy small {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--text-muted);
  font-size: 11.5px;
}

.cal-widget__empty {
  margin: 0;
  padding: 6px 2px;
  color: var(--text-muted);
  font-size: 12.5px;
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
