import { ref, shallowRef, type Ref, type ShallowRef } from "vue";

import type {
  DesktopPluginDefinition,
  DesktopPluginRuntime,
} from "@/plugins/desktopPluginHost";
import NotificationRouterSettingsPanel from "./NotificationRouterSettingsPanel.vue";
import {
  defaultRoutingPreferences,
  fetchDeliveryRecords,
  fetchRoutingPreferences,
  saveRoutingPreferences,
  type NotificationDeliveryRecord,
  type NotificationRoutingPreferences,
} from "./service";

export const NOTIFICATION_ROUTER_PLUGIN_ID = "notification-router";

export interface NotificationRouterDesktopPluginRuntime
  extends DesktopPluginRuntime {
  preferences: Ref<NotificationRoutingPreferences>;
  deliveries: ShallowRef<NotificationDeliveryRecord[]>;
  loaded: Ref<boolean>;
  loading: Ref<boolean>;
  saving: Ref<boolean>;
  error: Ref<string>;
  refresh(): Promise<void>;
  savePreferences(
    patch: Partial<NotificationRoutingPreferences>,
  ): Promise<boolean>;
}

export function createNotificationRouterDesktopPlugin(): DesktopPluginDefinition {
  return {
    manifest: {
      id: NOTIFICATION_ROUTER_PLUGIN_ID,
      name: "Personal Notification Router",
      version: "0.1.0",
      entrypoint: "builtin:notification-router",
      builtin: true,
      contributes: {
        capabilities: [],
        actions: ["refresh"],
        surfaces: [],
        settingsPanels: [
          {
            id: "routing-preferences",
            section: {
              id: "briefing",
              label: "早报与通知",
              hint: "定时早报与投递路由",
              order: 45,
            },
            placements: ["settings", "notifications"],
            component: NotificationRouterSettingsPanel,
          },
        ],
      },
    },
    activate(): NotificationRouterDesktopPluginRuntime {
      const preferences = ref<NotificationRoutingPreferences>({
        ...defaultRoutingPreferences,
      });
      const deliveries = shallowRef<NotificationDeliveryRecord[]>([]);
      const loaded = ref(false);
      const loading = ref(false);
      const saving = ref(false);
      const error = ref("");

      async function refresh(): Promise<void> {
        if (loading.value) return;
        loading.value = true;
        error.value = "";
        try {
          const [prefs, list] = await Promise.all([
            fetchRoutingPreferences(),
            fetchDeliveryRecords(),
          ]);
          preferences.value = prefs;
          deliveries.value = list;
          loaded.value = true;
        } catch (reason) {
          error.value = reason instanceof Error ? reason.message : String(reason);
        } finally {
          loading.value = false;
        }
      }

      async function savePreferences(
        patch: Partial<NotificationRoutingPreferences>,
      ): Promise<boolean> {
        if (saving.value) return false;
        saving.value = true;
        error.value = "";
        try {
          preferences.value = await saveRoutingPreferences(patch);
          return true;
        } catch (reason) {
          error.value = reason instanceof Error ? reason.message : String(reason);
          return false;
        } finally {
          saving.value = false;
        }
      }

      return {
        preferences,
        deliveries,
        loaded,
        loading,
        saving,
        error,
        refresh,
        savePreferences,
        actions: {
          refresh: () => {
            void refresh();
            return { ok: true, result: { refreshed: true } };
          },
        },
        dispose(): void {},
      };
    },
  };
}
