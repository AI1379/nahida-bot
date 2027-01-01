import type { PomodoroSettings } from "@/domain/config";
import type { GatewayConnectionSettings } from "@/domain/gatewayConnection";
import type { DesktopPluginDefinition } from "@/plugins/desktopPluginHost";
import { sanitizePomodoroSettings } from "@/services/pomodoroSettingsStorage";
import { createCalendarDesktopPlugin } from "./calendar/runtime";
import { createDailyBriefDesktopPlugin } from "./daily_brief/runtime";
import { createNotificationRouterDesktopPlugin } from "./notification_router/runtime";
import { POMODORO_PLUGIN_ID } from "./pomodoro/manifest";
import { createPomodoroDesktopPlugin } from "./pomodoro/runtime";
import { createTodoDesktopPlugin } from "./todo/runtime";

export interface BuiltinDesktopPluginDependencies {
  getPluginSettings(pluginId: string): unknown;
  updatePluginSettings(pluginId: string, settings: unknown): void;
  getGatewayConnection(): GatewayConnectionSettings;
}

export function createBuiltinDesktopPlugins(
  dependencies: BuiltinDesktopPluginDependencies,
): DesktopPluginDefinition[] {
  return [
    createPomodoroDesktopPlugin({
      getSettings: () =>
        sanitizePomodoroSettings(
          dependencies.getPluginSettings(POMODORO_PLUGIN_ID),
        ),
      updateSettings: (settings: PomodoroSettings) =>
        dependencies.updatePluginSettings(POMODORO_PLUGIN_ID, settings),
      getGatewayConnection: dependencies.getGatewayConnection,
    }),
    createTodoDesktopPlugin(),
    createDailyBriefDesktopPlugin(),
    createCalendarDesktopPlugin(),
    createNotificationRouterDesktopPlugin(),
  ];
}
