<script setup lang="ts">
import { toRef } from "vue";

import type { PomodoroSettings } from "@/domain/config";
import type { PomodoroState } from "@/services/pomodoroService";
import { usePomodoroCountdown } from "@/plugins/builtin/pomodoro/usePomodoroCountdown";

const props = defineProps<{
  settings: PomodoroSettings;
  state: PomodoroState;
}>();

const emit = defineEmits<{
  update: [settings: PomodoroSettings];
  start: [];
  pause: [];
  resume: [];
  skip: [];
  stop: [];
}>();

const { running, paused, countdownLabel, phaseLabel, roundLabel } =
  usePomodoroCountdown(toRef(props, "state"), toRef(props, "settings"));

function update(patch: Partial<PomodoroSettings>) {
  emit("update", {
    ...props.settings,
    ...patch,
  });
}

function toggleEnabled() {
  const enabled = !props.settings.enabled;
  update({ enabled });
}

function changeNumber(
  key: "workDurationMinutes" | "breakDurationMinutes" | "totalRounds",
  event: Event,
) {
  update({ [key]: Number((event.target as HTMLInputElement).value) });
}

function changeText(
  key:
    | "workStartText"
    | "breakStartText"
    | "breakEndText"
    | "roundsDoneText"
    | "dynamicTextModel",
  event: Event,
) {
  update({ [key]: (event.target as HTMLInputElement).value });
}
</script>

<template>
  <section class="panel pomodoro-settings" aria-label="番茄钟设置">
    <header class="panel__header">
      <h2>专注计时</h2>
      <span>本地番茄钟插件</span>
    </header>

    <div class="pomodoro-settings__body">
      <div
        class="pomodoro-settings__status"
        :data-phase="props.state.phase"
        :data-paused="paused ? 'true' : 'false'"
      >
        <span class="pomodoro-settings__phase">
          {{ phaseLabel }}<template v-if="roundLabel"> · {{ roundLabel }}</template>
        </span>
        <span v-if="running" class="pomodoro-settings__countdown">
          {{ countdownLabel }}
        </span>
      </div>

      <div class="pomodoro-settings__controls">
        <div class="pomodoro-settings__buttons">
          <button
            v-if="!running"
            class="settings-button settings-button--primary"
            type="button"
            @click="emit('start')"
          >
            开始专注
          </button>
          <template v-else>
            <button
              class="settings-button settings-button--primary"
              type="button"
              @click="paused ? emit('resume') : emit('pause')"
            >
              {{ paused ? "继续" : "暂停" }}
            </button>
            <button
              class="settings-button"
              type="button"
              @click="emit('skip')"
            >
              跳过阶段
            </button>
            <button
              class="settings-button settings-button--quiet"
              type="button"
              @click="emit('stop')"
            >
              停止
            </button>
          </template>
        </div>

        <div class="pomodoro-settings__switches">
          <label class="pomodoro-settings__check">
            <input
              type="checkbox"
              :checked="props.settings.enabled"
              @change="toggleEnabled"
            />
            <span>阶段切换时发送提醒</span>
          </label>
          <label class="pomodoro-settings__check">
            <input
              type="checkbox"
              :checked="props.settings.speakReminders"
              @change="update({ speakReminders: !props.settings.speakReminders })"
            />
            <span>朗读提醒（TTS）</span>
          </label>
          <label class="pomodoro-settings__check">
            <input
              type="checkbox"
              :checked="props.settings.dynamicText"
              @change="update({ dynamicText: !props.settings.dynamicText })"
            />
            <span>动态文案（Gateway 模型）</span>
          </label>
        </div>
      </div>

      <p v-if="!props.settings.enabled" class="pomodoro-settings__note">
        当前处于静音计时模式：仍可随时开始/暂停计时，但阶段切换时不会弹出提醒或播报语音。
      </p>

      <div class="pomodoro-settings__durations">
        <label class="pomodoro-settings__field">
          <span>专注时长（分钟）</span>
          <input
            type="number"
            min="1"
            max="120"
            :value="props.settings.workDurationMinutes"
            @change="(e) => changeNumber('workDurationMinutes', e)"
          />
        </label>

        <label class="pomodoro-settings__field">
          <span>休息时长（分钟）</span>
          <input
            type="number"
            min="1"
            max="60"
            :value="props.settings.breakDurationMinutes"
            @change="(e) => changeNumber('breakDurationMinutes', e)"
          />
        </label>

        <label class="pomodoro-settings__field">
          <span>轮数</span>
          <input
            type="number"
            min="1"
            max="16"
            :value="props.settings.totalRounds"
            @change="(e) => changeNumber('totalRounds', e)"
          />
        </label>
      </div>

      <label v-if="props.settings.dynamicText" class="pomodoro-settings__field">
        <span>动态文案模型</span>
        <input
          type="text"
          :value="props.settings.dynamicTextModel"
          maxlength="128"
          placeholder="primary / cheap / provider-model；留空使用 Gateway 默认值"
          @change="(e) => changeText('dynamicTextModel', e)"
        />
      </label>

      <details class="pomodoro-settings__advanced">
        <summary>自定义提醒文案</summary>
        <div class="pomodoro-settings__advanced-body">
          <label class="pomodoro-settings__field">
            <span>开始专注文案</span>
            <input
              type="text"
              :value="props.settings.workStartText"
              maxlength="200"
              @change="(e) => changeText('workStartText', e)"
            />
          </label>

          <label class="pomodoro-settings__field">
            <span>开始休息文案</span>
            <input
              type="text"
              :value="props.settings.breakStartText"
              maxlength="200"
              @change="(e) => changeText('breakStartText', e)"
            />
          </label>

          <label class="pomodoro-settings__field">
            <span>休息结束文案（仍有下一轮）</span>
            <input
              type="text"
              :value="props.settings.breakEndText"
              maxlength="200"
              @change="(e) => changeText('breakEndText', e)"
            />
          </label>

          <label class="pomodoro-settings__field">
            <span>全部完成文案</span>
            <input
              type="text"
              :value="props.settings.roundsDoneText"
              maxlength="200"
              @change="(e) => changeText('roundsDoneText', e)"
            />
          </label>
        </div>
      </details>

      <p class="pomodoro-settings__note">
        开始后会按设定轮数交替执行专注和休息，并在最后一轮后自动停止；也可在顶栏或「今日」页随时暂停、继续或跳过当前阶段。
      </p>
    </div>
  </section>
</template>
