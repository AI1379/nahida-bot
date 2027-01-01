import type { PluginSurfaceContribution } from "@/domain/pluginSurface";
import type { PomodoroState } from "@/services/pomodoroService";

export const localPomodoroSurfaceIdentity = {
  ownerPluginId: "nahida.pomodoro",
  id: "timer",
} as const;

function formatRemaining(seconds: number): string {
  const safe = Math.max(0, Math.round(seconds));
  const minutes = Math.floor(safe / 60);
  const secs = safe % 60;
  return `${String(minutes).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

export function surfaceFromPomodoroState(
  state: PomodoroState,
): PluginSurfaceContribution | null {
  if (state.phase === "idle") return null;
  const paused = Boolean(state.paused);
  const roundText =
    state.round > 0 && state.totalRounds > 0
      ? `${state.round}/${state.totalRounds}`
      : "";
  return {
    ...localPomodoroSurfaceIdentity,
    target: "pet.overlay",
    kind: paused ? "badge" : "countdown",
    priority: 50,
    source: "local",
    view: {
      title: state.phase === "breaking" ? "休息" : "专注",
      text: "",
      status: paused
        ? "已暂停"
        : state.phase === "breaking"
          ? "休息中"
          : "进行中",
      detail: paused
        ? [formatRemaining(state.remainingSeconds), roundText]
            .filter(Boolean)
            .join(" · ")
        : roundText,
      expiresAt: paused ? "" : state.expiresAt ?? "",
      progress: null,
      items: [],
      tone: paused
        ? "warning"
        : state.phase === "breaking"
          ? "success"
          : "info",
    },
  };
}
