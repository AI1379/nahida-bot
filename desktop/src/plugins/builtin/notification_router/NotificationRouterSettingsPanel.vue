<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { RefreshCw } from "lucide-vue-next";

import type {
  DesktopPluginHost,
  DesktopPluginRuntime,
} from "@/plugins/desktopPluginHost";
import { useDesktopStore } from "@/stores/desktop";
import type { NotificationRouterDesktopPluginRuntime } from "./runtime";
import { deliveryReasonLabel, deliveryStatusLabel } from "./service";

const props = defineProps<{
  host: DesktopPluginHost;
  pluginId: string;
  runtime: DesktopPluginRuntime;
}>();

const store = useDesktopStore();
const routerRuntime = props.runtime as NotificationRouterDesktopPluginRuntime;
const savedNotice = ref("");

const draft = ref({
  desktop_enabled: routerRuntime.preferences.value.desktop_enabled,
  fallback_enabled: routerRuntime.preferences.value.fallback_enabled,
  primary_node_id: routerRuntime.preferences.value.primary_node_id,
  do_not_disturb: routerRuntime.preferences.value.do_not_disturb,
});

const canSyncGateway = computed(
  () => store.connected && store.gatewayConnection.mode === "gateway",
);

watch(
  () => routerRuntime.preferences.value,
  (prefs) => {
    draft.value = { ...prefs };
  },
  { deep: true },
);

watch(
  canSyncGateway,
  (online) => {
    if (online && !routerRuntime.loaded.value) {
      void routerRuntime.refresh();
    }
  },
  { immediate: true },
);

function useCurrentNode() {
  if (store.gatewayConnection.nodeId) {
    draft.value.primary_node_id = store.gatewayConnection.nodeId;
  }
}

async function save() {
  savedNotice.value = "";
  const ok = await routerRuntime.savePreferences({
    desktop_enabled: draft.value.desktop_enabled,
    fallback_enabled: draft.value.fallback_enabled,
    primary_node_id: draft.value.primary_node_id.trim(),
    do_not_disturb: draft.value.do_not_disturb,
  });
  if (ok) savedNotice.value = "通知路由策略已保存到服务器。";
}

function formatTime(iso: string): string {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  return parsed.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}
</script>

<template>
  <section class="panel router-panel" aria-label="通知路由与投递记录">
    <header class="panel__header">
      <h2>通知投递路由</h2>
      <button
        type="button"
        class="btn-icon btn-sm"
        :disabled="!canSyncGateway || routerRuntime.loading.value"
        @click="routerRuntime.refresh()"
      >
        <RefreshCw
          :size="13"
          :class="{ 'is-spinning': routerRuntime.loading.value }"
          aria-hidden="true"
        />
        <span>刷新</span>
      </button>
    </header>

    <div class="router-panel__body">
      <form class="router-panel__form" @submit.prevent="save">
        <label class="router-panel__check">
          <input
            v-model="draft.desktop_enabled"
            type="checkbox"
            :disabled="!canSyncGateway || routerRuntime.saving.value"
          />
          <span>优先投递到在线且活跃的桌面端</span>
        </label>

        <label class="router-panel__check">
          <input
            v-model="draft.fallback_enabled"
            type="checkbox"
            :disabled="!canSyncGateway || routerRuntime.saving.value"
          />
          <span>桌面端离线或锁屏时，允许兜底发送到个人私聊（不发往群聊）</span>
        </label>

        <label class="router-panel__check">
          <input
            v-model="draft.do_not_disturb"
            type="checkbox"
            :disabled="!canSyncGateway || routerRuntime.saving.value"
          />
          <span>服务端全局勿扰（暂停所有个人通知投递，覆盖多设备）</span>
        </label>

        <label class="router-panel__field">
          <span>首选桌面节点 ID（多设备时优先）</span>
          <div class="router-panel__node-row">
            <input
              v-model="draft.primary_node_id"
              type="text"
              maxlength="128"
              placeholder="留空按稳定顺序选择"
              :disabled="!canSyncGateway || routerRuntime.saving.value"
            />
            <button
              type="button"
              class="btn-ghost btn-sm"
              :disabled="!store.gatewayConnection.nodeId"
              @click="useCurrentNode"
            >
              设为当前设备
            </button>
          </div>
        </label>

        <p v-if="!canSyncGateway" class="router-panel__note">
          请先连接 Gateway 后查看和修改服务端通知路由策略。
        </p>
        <p v-if="routerRuntime.error.value" class="router-panel__error" role="alert">
          {{ routerRuntime.error.value }}
        </p>
        <p v-else-if="savedNotice" class="router-panel__ok" role="status">
          {{ savedNotice }}
        </p>

        <div class="router-panel__actions">
          <button
            type="submit"
            class="settings-button settings-button--primary"
            :disabled="!canSyncGateway || routerRuntime.saving.value"
          >
            {{ routerRuntime.saving.value ? "保存中…" : "保存路由策略" }}
          </button>
        </div>
      </form>

      <div v-if="routerRuntime.deliveries.value.length" class="router-panel__history">
        <h3>最近服务端投递记录（{{ routerRuntime.deliveries.value.length }}）</h3>
        <ul>
          <li
            v-for="record in routerRuntime.deliveries.value.slice(0, 12)"
            :key="record.id"
          >
            <div class="delivery-row__top">
              <strong>{{ record.request.title }}</strong>
              <span class="delivery-badge" :data-status="record.status">
                {{ deliveryStatusLabel(record.status) }}
              </span>
            </div>
            <div class="delivery-row__meta">
              <span>{{ deliveryReasonLabel(record.reason) }}</span>
              <span v-if="record.target">目标：{{ record.target }}</span>
              <time>{{ formatTime(record.created_at) }}</time>
            </div>
          </li>
        </ul>
      </div>
    </div>
  </section>
</template>

<style scoped>
.router-panel__body {
  display: grid;
  gap: 16px;
  padding: 16px 18px 18px;
}

.router-panel__form {
  display: grid;
  gap: 10px;
}

.router-panel__check {
  display: flex;
  align-items: center;
  gap: 8px;
  border: 1px solid var(--line);
  border-radius: 9px;
  padding: 9px 11px;
  background: var(--surface-elevated);
  color: var(--text);
  font-size: 13px;
  font-weight: 600;
}

.router-panel__field {
  display: grid;
  gap: 6px;
}

.router-panel__field > span {
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 700;
}

.router-panel__node-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 8px;
}

.router-panel__note,
.router-panel__error,
.router-panel__ok {
  margin: 0;
  border-radius: 9px;
  padding: 9px 11px;
  font-size: 12px;
}

.router-panel__note {
  background: var(--surface-muted);
  color: var(--text-muted);
}

.router-panel__error {
  background: var(--danger-bg);
  color: var(--danger-text);
}

.router-panel__ok {
  background: var(--accent-soft);
  color: var(--accent);
}

.router-panel__history {
  display: grid;
  gap: 8px;
  border-top: 1px solid var(--line-subtle);
  padding-top: 14px;
}

.router-panel__history h3 {
  margin: 0;
  color: var(--text-secondary);
  font-size: 13px;
}

.router-panel__history ul {
  display: grid;
  gap: 6px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.router-panel__history li {
  display: grid;
  gap: 4px;
  border: 1px solid var(--line-subtle);
  border-radius: 9px;
  padding: 8px 10px;
  background: var(--surface-elevated);
}

.delivery-row__top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12.5px;
}

.delivery-row__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  color: var(--text-muted);
  font-size: 11px;
}

.delivery-row__meta time {
  margin-left: auto;
}

.delivery-badge {
  border-radius: 999px;
  padding: 1px 7px;
  background: var(--surface-muted);
  color: var(--text-secondary);
  font-size: 11px;
  font-weight: 700;
}

.delivery-badge[data-status="accepted"] {
  background: var(--accent-soft);
  color: var(--accent);
}

.delivery-badge[data-status="pending"],
.delivery-badge[data-status="sending"] {
  background: var(--info-bg);
  color: var(--info-text);
}

.delivery-badge[data-status="expired"],
.delivery-badge[data-status="unknown"] {
  background: var(--warning-bg);
  color: var(--warning-text);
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
