<script setup lang="ts">
import { computed } from "vue";
import { Pause, Play, SkipForward, Square, Timer } from "lucide-vue-next";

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
const completedToday = computed(
  () => pomodoroRuntime.completedRoundsToday.value,
);
const settings = computed(() =>
  sanitizePomodoroSettings(store.desktopPluginSettings[POMODORO_PLUGIN_ID]),
);

const {
  running,
  paused,
  progressRatio,
  countdownLabel,
  phaseLabel,
  roundLabel,
} = usePomodoroCountdown(state, settings);

const presets = [
  { label: "25 / 5", work: 25, rest: 5 },
  { label: "45 / 10", work: 45, rest: 10 },
  { label: "15 / 3", work: 15, rest: 3 },
] as const;

function invoke(action: "start" | "pause" | "resume" | "skip" | "stop") {
  props.host.invokeAction(props.pluginId, action);
}

function applyPreset(work: number, rest: number) {
  store.updateDesktopPluginSettings(POMODORO_PLUGIN_ID, {
    ...settings.value,
    workDurationMinutes: work,
    breakDurationMinutes: rest,
  });
}
</script>

<template>
  <article
    class="today-card pomo-card"
    :data-phase="state.phase"
    :data-paused="paused ? 'true' : 'false'"
    aria-label="番茄专注"
  >
    <header class="today-card__header">
      <div class="today-card__title">
        <span class="today-card__icon"><Timer :size="16" aria-hidden="true" /></span>
        <div>
          <h3>专注计时</h3>
          <p>{{ phaseLabel }}<template v-if="roundLabel"> · 第 {{ roundLabel }} 轮</template></p>
        </div>
      </div>
      <span class="pomo-card__pill" title="今日已完成专注轮数">
        今日 {{ completedToday }} 轮
      </span>
    </header>

    <div class="pomo-card__display">
      <strong class="pomo-card__timer">{{ countdownLabel }}</strong>
      <div
        class="pomo-card__track"
        role="progressbar"
        aria-label="当前番茄进度"
        aria-valuemin="0"
        aria-valuemax="100"
        :aria-valuenow="Math.round(progressRatio * 100)"
      >
        <span :style="{ width: `${progressRatio * 100}%` }" />
      </div>
    </div>

    <div class="pomo-card__actions">
      <button
        v-if="!running"
        type="button"
        class="btn-primary"
        @click="invoke('start')"
      >
        <Play :size="14" aria-hidden="true" />
        开始专注
      </button>
      <template v-else>
        <button
          type="button"
          class="btn-primary"
          @click="invoke(paused ? 'resume' : 'pause')"
        >
          <Play v-if="paused" :size="14" aria-hidden="true" />
          <Pause v-else :size="14" aria-hidden="true" />
          {{ paused ? "继续" : "暂停" }}
        </button>
        <button
          type="button"
          class="btn-ghost"
          title="跳过当前阶段"
          @click="invoke('skip')"
        >
          <SkipForward :size="14" aria-hidden="true" />
          跳过
        </button>
        <button
          type="button"
          class="btn-ghost"
          title="停止并重置"
          @click="invoke('stop')"
        >
          <Square :size="13" aria-hidden="true" />
          结束
        </button>
      </template>
    </div>

    <div v-if="!running" class="pomo-card__presets" aria-label="快捷时长预设">
      <span>预设</span>
      <div class="pomo-card__preset-group">
        <button
          v-for="preset in presets"
          :key="preset.label"
          type="button"
          class="pomo-card__preset"
          :class="{
            'is-active':
              settings.workDurationMinutes === preset.work &&
              settings.breakDurationMinutes === preset.rest,
          }"
          @click="applyPreset(preset.work, preset.rest)"
        >
          {{ preset.label }}
        </button>
      </div>
    </div>
  </article>
</template>

<style scoped>
.pomo-card {
  display: grid;
  gap: 14px;
}

.pomo-card__pill {
  flex: none;
  border: 1px solid var(--line);
  border-radius: 999px;
  padding: 3px 9px;
  background: var(--surface-muted);
  color: var(--text-muted);
  font-size: 11px;
  font-weight: 700;
}

.pomo-card__display {
  display: grid;
  gap: 8px;
}

.pomo-card__timer {
  font-size: 34px;
  font-weight: 750;
  line-height: 1.05;
  letter-spacing: 0.03em;
  font-variant-numeric: tabular-nums;
  color: var(--text);
}

.pomo-card[data-phase="working"] .pomo-card__timer {
  color: var(--accent);
}

.pomo-card[data-phase="breaking"] .pomo-card__timer {
  color: var(--info-text);
}

.pomo-card[data-paused="true"] .pomo-card__timer {
  color: var(--warning-text);
}

.pomo-card__track {
  height: 6px;
  overflow: hidden;
  border-radius: 999px;
  background: var(--surface-muted);
}

.pomo-card__track span {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: var(--accent);
  transition: width 300ms ease;
}

.pomo-card[data-phase="breaking"] .pomo-card__track span {
  background: var(--info-text);
}

.pomo-card[data-paused="true"] .pomo-card__track span {
  background: var(--amber);
}

.pomo-card__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.pomo-card__actions button {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 650;
}

.pomo-card__presets {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  border-top: 1px solid var(--line-subtle);
  padding-top: 10px;
  color: var(--text-muted);
  font-size: 12px;
}

.pomo-card__preset-group {
  display: inline-flex;
  gap: 6px;
}

.pomo-card__preset {
  min-height: 28px;
  border-color: var(--line);
  border-radius: 999px;
  padding: 0 10px;
  background: var(--surface-muted);
  color: var(--text-secondary);
  font-size: 11px;
  font-weight: 650;
}

.pomo-card__preset.is-active {
  border-color: var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
}
</style>
