import { computed, onUnmounted, ref, watch, type Ref } from "vue";

import type { PomodoroSettings } from "@/domain/config";
import type { PomodoroState } from "@/services/pomodoroService";

export function formatPomodoroSeconds(totalSeconds: number): string {
  const safe = Math.max(0, Math.round(totalSeconds));
  const minutes = Math.floor(safe / 60);
  const seconds = safe % 60;
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
}

export function usePomodoroCountdown(
  state: Ref<PomodoroState>,
  settings: Ref<PomodoroSettings>,
) {
  const nowMs = ref(Date.now());
  let ticker: ReturnType<typeof setInterval> | null = null;

  function stopTicker() {
    if (ticker !== null) {
      clearInterval(ticker);
      ticker = null;
    }
  }

  watch(
    () => [state.value.phase, state.value.paused] as const,
    ([phase, paused]) => {
      if (phase === "idle" || paused) {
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

  const running = computed(() => state.value.phase !== "idle");
  const paused = computed(() => running.value && Boolean(state.value.paused));

  const remainingSeconds = computed(() => {
    const current = state.value;
    if (current.phase === "idle") {
      return settings.value.workDurationMinutes * 60;
    }
    if (current.paused) {
      return Math.max(0, current.remainingSeconds);
    }
    if (!current.expiresAt) return Math.max(0, current.remainingSeconds);
    const deadline = Date.parse(current.expiresAt);
    if (!Number.isFinite(deadline)) return Math.max(0, current.remainingSeconds);
    return Math.max(0, Math.round((deadline - nowMs.value) / 1000));
  });

  const totalPhaseSeconds = computed(() => {
    if (state.value.phase === "breaking") {
      return Math.max(60, settings.value.breakDurationMinutes * 60);
    }
    return Math.max(60, settings.value.workDurationMinutes * 60);
  });

  const progressRatio = computed(() => {
    if (!running.value) return 0;
    const total = totalPhaseSeconds.value;
    return Math.min(1, Math.max(0, 1 - remainingSeconds.value / total));
  });

  const countdownLabel = computed(() =>
    formatPomodoroSeconds(remainingSeconds.value),
  );

  const phaseLabel = computed(() => {
    if (state.value.phase === "working") {
      return paused.value ? "专注已暂停" : "专注中";
    }
    if (state.value.phase === "breaking") {
      return paused.value ? "休息已暂停" : "休息中";
    }
    return "准备专注";
  });

  const roundLabel = computed(() => {
    const { round, totalRounds } = state.value;
    if (round <= 0 || totalRounds <= 0) return "";
    return `${round}/${totalRounds}`;
  });

  return {
    running,
    paused,
    remainingSeconds,
    progressRatio,
    countdownLabel,
    phaseLabel,
    roundLabel,
  };
}
