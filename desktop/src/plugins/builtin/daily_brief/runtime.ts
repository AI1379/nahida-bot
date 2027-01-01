import { ref, shallowRef, type Ref, type ShallowRef } from "vue";

import type {
  DesktopPluginDefinition,
  DesktopPluginRuntime,
} from "@/plugins/desktopPluginHost";
import DailyBriefSettingsPanel from "./DailyBriefSettingsPanel.vue";
import DailyBriefTodayWidget from "./DailyBriefTodayWidget.vue";
import DailyBriefWorkspacePage from "./DailyBriefWorkspacePage.vue";
import {
  defaultBriefPreferences,
  fetchBriefHistory,
  fetchBriefPreferences,
  fetchTodayBrief,
  generateTodayBrief,
  saveBriefPreferences,
  type DailyBriefPreferences,
  type DailyBriefSnapshot,
} from "./service";

export const DAILY_BRIEF_PLUGIN_ID = "daily-brief";

export interface DailyBriefDesktopPluginRuntime extends DesktopPluginRuntime {
  todayBrief: ShallowRef<DailyBriefSnapshot | null>;
  history: ShallowRef<DailyBriefSnapshot[]>;
  preferences: Ref<DailyBriefPreferences>;
  loaded: Ref<boolean>;
  loading: Ref<boolean>;
  generating: Ref<boolean>;
  savingPrefs: Ref<boolean>;
  error: Ref<string>;
  refresh(): Promise<void>;
  generateToday(force?: boolean): Promise<DailyBriefSnapshot | null>;
  savePreferences(patch: Partial<DailyBriefPreferences>): Promise<boolean>;
}

export function createDailyBriefDesktopPlugin(): DesktopPluginDefinition {
  return {
    manifest: {
      id: DAILY_BRIEF_PLUGIN_ID,
      name: "Daily Brief",
      version: "0.1.0",
      entrypoint: "builtin:daily-brief",
      builtin: true,
      contributes: {
        capabilities: [],
        actions: ["refresh", "generate"],
        surfaces: [],
        settingsPanels: [
          {
            id: "brief-preferences",
            section: {
              id: "briefing",
              label: "早报与通知",
              hint: "定时早报与投递路由",
              order: 45,
            },
            placements: ["settings"],
            component: DailyBriefSettingsPanel,
          },
        ],
        workspacePages: [
          {
            id: "brief",
            label: "早报",
            hint: "今日与历史个人简报",
            icon: "newspaper",
            order: 20,
            component: DailyBriefWorkspacePage,
          },
        ],
        todayWidgets: [
          {
            id: "today-brief",
            title: "今日早报",
            order: 20,
            size: "compact",
            supersedesHomeSurfaceIds: ["brief"],
            component: DailyBriefTodayWidget,
          },
        ],
      },
    },
    activate(): DailyBriefDesktopPluginRuntime {
      const todayBrief = shallowRef<DailyBriefSnapshot | null>(null);
      const history = shallowRef<DailyBriefSnapshot[]>([]);
      const preferences = ref<DailyBriefPreferences>({
        ...defaultBriefPreferences,
      });
      const loaded = ref(false);
      const loading = ref(false);
      const generating = ref(false);
      const savingPrefs = ref(false);
      const error = ref("");

      async function refresh(): Promise<void> {
        if (loading.value) return;
        loading.value = true;
        error.value = "";
        try {
          const [today, prefs, hist] = await Promise.all([
            fetchTodayBrief(),
            fetchBriefPreferences(),
            fetchBriefHistory(20).catch(() => [] as DailyBriefSnapshot[]),
          ]);
          todayBrief.value = today;
          preferences.value = prefs;
          history.value = hist;
          loaded.value = true;
        } catch (reason) {
          error.value = reason instanceof Error ? reason.message : String(reason);
        } finally {
          loading.value = false;
        }
      }

      async function generateToday(
        force = true,
      ): Promise<DailyBriefSnapshot | null> {
        if (generating.value) return null;
        generating.value = true;
        error.value = "";
        try {
          const generated = await generateTodayBrief(force);
          todayBrief.value = generated;
          if (generated) {
            history.value = [
              generated,
              ...history.value.filter((item) => item.date !== generated.date),
            ];
          }
          loaded.value = true;
          return generated;
        } catch (reason) {
          error.value = reason instanceof Error ? reason.message : String(reason);
          return null;
        } finally {
          generating.value = false;
        }
      }

      async function savePreferences(
        patch: Partial<DailyBriefPreferences>,
      ): Promise<boolean> {
        if (savingPrefs.value) return false;
        savingPrefs.value = true;
        error.value = "";
        try {
          preferences.value = await saveBriefPreferences(patch);
          return true;
        } catch (reason) {
          error.value = reason instanceof Error ? reason.message : String(reason);
          return false;
        } finally {
          savingPrefs.value = false;
        }
      }

      return {
        todayBrief,
        history,
        preferences,
        loaded,
        loading,
        generating,
        savingPrefs,
        error,
        refresh,
        generateToday,
        savePreferences,
        actions: {
          refresh: () => {
            void refresh();
            return { ok: true, result: { refreshed: true } };
          },
          generate: () => {
            void generateToday(true);
            return { ok: true, result: { started: true } };
          },
        },
        dispose(): void {},
      };
    },
  };
}
