export const POMODORO_PLUGIN_ID = "nahida.pomodoro";
export const POMODORO_CONTROL_CAPABILITY = "desktop.pomodoro.control";
export const POMODORO_TIMER_SURFACE_ID = "timer";

export const pomodoroPluginActions = [
  "start",
  "stop",
  "toggle",
  "pause",
  "resume",
  "togglePause",
  "skip",
] as const;
