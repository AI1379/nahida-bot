<script setup lang="ts">
import { computed } from "vue";
import { Pause, Play, Square, Timer } from "lucide-vue-next";

import type {
  DesktopPluginHost,
  DesktopPluginRuntime,
} from "@/plugins/desktopPluginHost";
import { sanitizePomodoroSettings } from "@/services/pomodoroSettingsStorage";
import { useDesktopStore } from "@/stores/desktop";
import { POMODORO_PLUGIN_ID } from "./manifest";
import type { PomodoroDesktopPluginRuntime } from "./runtime";
import { usePomodoroCountdown } from "./usePomodoroCountdown";

const props = defineProps<{
  host: DesktopPluginHost;
  pluginId: string;
  runtime: DesktopPluginRuntime;
}>();

const store = useDesktopStore();
const pomodoroRuntime = props.runtime as PomodoroDesktopPluginRuntime;
const state = computed(() => pomodoroRuntime.state.value);
const settings = computed(() =>
  sanitizePomodoroSettings(store.desktopPluginSettings[POMODORO_PLUGIN_ID]),
);

const { running, paused, countdownLabel, roundLabel } = usePomodoroCountdown(
  state,
  settings,
);

function invoke(action: "start" | "pause" | "resume" | "stop") {
  props.host.invokeAction(props.pluginId, action);
}
</script>

<template>
  <div
    class="pomo-header"
    :data-phase="state.phase"
    :data-paused="paused ? 'true' : 'false'"
    aria-label="番茄钟快捷控制"
  >
    <template v-if="running">
      <span class="pomo-header__badge">
        <Timer :size="14" aria-hidden="true" />
        <strong class="pomo-header__time">{{ countdownLabel }}</strong>
        <span v-if="roundLabel" class="pomo-header__round">{{ roundLabel }}</span>
      </span>
      <button
        type="button"
        class="pomo-header__icon-btn"
        :title="paused ? '继续专注' : '暂停专注'"
        :aria-label="paused ? '继续专注' : '暂停专注'"
        @click="invoke(paused ? 'resume' : 'pause')"
      >
        <Play v-if="paused" :size="13" aria-hidden="true" />
        <Pause v-else :size="13" aria-hidden="true" />
      </button>
      <button
        type="button"
        class="pomo-header__icon-btn"
        title="停止计时"
        aria-label="停止计时"
        @click="invoke('stop')"
      >
        <Square :size="12" aria-hidden="true" />
      </button>
    </template>
    <button
      v-else
      type="button"
      class="pomo-header__start"
      title="开始一轮番茄专注"
      @click="invoke('start')"
    >
      <Timer :size="14" aria-hidden="true" />
      <span>专注 {{ settings.workDurationMinutes }}m</span>
    </button>
  </div>
</template>

<style scoped>
.pomo-header {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-height: 32px;
  border: 1px solid var(--line);
  border-radius: 999px;
  padding: 2px 4px 2px 10px;
  background: var(--surface);
  font-size: 12px;
}

.pomo-header[data-phase="idle"] {
  padding: 0;
  border-color: transparent;
  background: transparent;
}

.pomo-header[data-phase="working"] {
  border-color: var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
}

.pomo-header[data-phase="breaking"] {
  border-color: var(--info-border);
  background: var(--info-bg);
  color: var(--info-text);
}

.pomo-header[data-paused="true"] {
  border-color: var(--warning-border);
  background: var(--warning-bg);
  color: var(--warning-text);
}

.pomo-header__badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding-right: 2px;
}

.pomo-header__time {
  font-variant-numeric: tabular-nums;
  letter-spacing: 0.03em;
}

.pomo-header__round {
  font-size: 11px;
  opacity: 0.8;
}

.pomo-header__icon-btn {
  display: inline-grid;
  place-items: center;
  width: 26px;
  height: 26px;
  min-height: 26px;
  border-radius: 999px;
  border-color: transparent;
  padding: 0;
  background: transparent;
  color: inherit;
}

.pomo-header__icon-btn:hover:not(:disabled) {
  background: var(--surface);
  border-color: var(--line);
}

.pomo-header__start {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 32px;
  border-radius: 999px;
  border-color: var(--line);
  padding: 0 11px;
  background: var(--surface);
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 600;
}

.pomo-header__start:hover:not(:disabled) {
  border-color: var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
}
</style>
