<script setup lang="ts">
import { computed, ref, watch } from "vue";

import type {
  DesktopPluginHost,
  DesktopPluginRuntime,
} from "@/plugins/desktopPluginHost";
import { useDesktopStore } from "@/stores/desktop";
import type { DailyBriefDesktopPluginRuntime } from "./runtime";
import { commonTimezones } from "./service";

const props = defineProps<{
  host: DesktopPluginHost;
  pluginId: string;
  runtime: DesktopPluginRuntime;
}>();

const store = useDesktopStore();
const briefRuntime = props.runtime as DailyBriefDesktopPluginRuntime;
const savedNotice = ref("");

const draft = ref({
  enabled: briefRuntime.preferences.value.enabled,
  time: briefRuntime.preferences.value.time,
  timezone: briefRuntime.preferences.value.timezone,
  catchup_minutes: briefRuntime.preferences.value.catchup_minutes,
});

const canSyncGateway = computed(
  () => store.connected && store.gatewayConnection.mode === "gateway",
);

watch(
  () => briefRuntime.preferences.value,
  (prefs) => {
    draft.value = { ...prefs };
  },
  { deep: true },
);

watch(
  canSyncGateway,
  (online) => {
    if (online && !briefRuntime.loaded.value) {
      void briefRuntime.refresh();
    }
  },
  { immediate: true },
);

const timezoneOptions = computed(() => {
  const set = new Set<string>(commonTimezones);
  if (draft.value.timezone) set.add(draft.value.timezone);
  return [...set];
});

async function save() {
  savedNotice.value = "";
  const ok = await briefRuntime.savePreferences({
    enabled: draft.value.enabled,
    time: draft.value.time,
    timezone: draft.value.timezone,
    catchup_minutes: Number(draft.value.catchup_minutes) || 240,
  });
  if (ok) savedNotice.value = "早报配置已同步到服务器。";
}
</script>

<template>
  <section class="panel brief-settings" aria-label="每日早报配置">
    <header class="panel__header">
      <h2>每日早报定时</h2>
      <span>服务端个人账户配置</span>
    </header>

    <form class="brief-settings__body" @submit.prevent="save">
      <label class="brief-settings__check">
        <input
          v-model="draft.enabled"
          type="checkbox"
          :disabled="!canSyncGateway || briefRuntime.savingPrefs.value"
        />
        <span>启用固定时间每日早报（自动汇总待办与日程并静音投递）</span>
      </label>

      <div class="brief-settings__grid">
        <label class="brief-settings__field">
          <span>每日推送时间</span>
          <input
            v-model="draft.time"
            type="time"
            required
            :disabled="!canSyncGateway || briefRuntime.savingPrefs.value"
          />
        </label>

        <label class="brief-settings__field">
          <span>时区</span>
          <select
            v-model="draft.timezone"
            :disabled="!canSyncGateway || briefRuntime.savingPrefs.value"
          >
            <option v-for="tz in timezoneOptions" :key="tz" :value="tz">
              {{ tz }}
            </option>
          </select>
        </label>

        <label class="brief-settings__field">
          <span>补发窗口（分钟）</span>
          <input
            v-model.number="draft.catchup_minutes"
            type="number"
            min="1"
            max="720"
            :disabled="!canSyncGateway || briefRuntime.savingPrefs.value"
          />
        </label>
      </div>

      <p v-if="!canSyncGateway" class="brief-settings__note">
        请先连接 Gateway 后修改服务端每日早报配置。
      </p>
      <p v-if="briefRuntime.error.value" class="brief-settings__error" role="alert">
        {{ briefRuntime.error.value }}
      </p>
      <p v-else-if="savedNotice" class="brief-settings__ok" role="status">
        {{ savedNotice }}
      </p>

      <div class="brief-settings__actions">
        <button
          type="submit"
          class="settings-button settings-button--primary"
          :disabled="!canSyncGateway || briefRuntime.savingPrefs.value"
        >
          {{ briefRuntime.savingPrefs.value ? "保存中…" : "保存早报配置" }}
        </button>
      </div>
    </form>
  </section>
</template>

<style scoped>
.brief-settings__body {
  display: grid;
  gap: 14px;
  padding: 16px 18px 18px;
}

.brief-settings__check {
  display: flex;
  align-items: center;
  gap: 8px;
  border: 1px solid var(--line);
  border-radius: 9px;
  padding: 10px 12px;
  background: var(--surface-elevated);
  color: var(--text);
  font-size: 13px;
  font-weight: 650;
}

.brief-settings__grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

.brief-settings__field {
  display: grid;
  gap: 6px;
}

.brief-settings__field > span {
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 700;
}

.brief-settings__field input[type="time"] {
  width: 100%;
  min-height: 40px;
  border: 1px solid var(--line);
  border-radius: 9px;
  padding: 8px 10px;
  background: var(--surface-input);
  color: var(--text);
}

.brief-settings__note,
.brief-settings__error,
.brief-settings__ok {
  margin: 0;
  border-radius: 9px;
  padding: 9px 11px;
  font-size: 12px;
}

.brief-settings__note {
  background: var(--surface-muted);
  color: var(--text-muted);
}

.brief-settings__error {
  background: var(--danger-bg);
  color: var(--danger-text);
}

.brief-settings__ok {
  background: var(--accent-soft);
  color: var(--accent);
}

.brief-settings__actions {
  display: flex;
  gap: 8px;
}

@media (max-width: 680px) {
  .brief-settings__grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
