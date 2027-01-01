import { ref, shallowRef, type Ref, type ShallowRef } from "vue";

import type {
  DesktopPluginDefinition,
  DesktopPluginRuntime,
} from "@/plugins/desktopPluginHost";
import CalendarTodayWidget from "./CalendarTodayWidget.vue";
import CalendarWorkspacePage from "./CalendarWorkspacePage.vue";
import {
  buildDateRange,
  createCalendarEvent,
  deleteCalendarEvent,
  fetchCalendarRange,
  fetchTodayCalendarEvents,
  updateCalendarEvent,
  type CalendarEventCreateInput,
  type CalendarEventItem,
  type CalendarEventUpdateInput,
} from "./service";

export const CALENDAR_PLUGIN_ID = "calendar";

export interface CalendarDesktopPluginRuntime extends DesktopPluginRuntime {
  todayEvents: ShallowRef<CalendarEventItem[]>;
  rangeEvents: ShallowRef<CalendarEventItem[]>;
  loaded: Ref<boolean>;
  loading: Ref<boolean>;
  unconfigured: Ref<boolean>;
  error: Ref<string>;
  refreshToday(): Promise<void>;
  loadRange(anchor: Date, mode: "day" | "week"): Promise<void>;
  createEvent(input: CalendarEventCreateInput): Promise<CalendarEventItem | null>;
  updateEvent(input: CalendarEventUpdateInput): Promise<CalendarEventItem | null>;
  deleteEvent(eventId: string, expectedRevision: string): Promise<boolean>;
}

function isUnconfiguredError(message: string): boolean {
  return /No calendar source configured/i.test(message);
}

export function createCalendarDesktopPlugin(): DesktopPluginDefinition {
  return {
    manifest: {
      id: CALENDAR_PLUGIN_ID,
      name: "Personal Calendar",
      version: "0.1.0",
      entrypoint: "builtin:calendar",
      builtin: true,
      contributes: {
        capabilities: [],
        actions: ["refresh"],
        surfaces: [],
        settingsPanels: [],
        workspacePages: [
          {
            id: "agenda",
            label: "日程",
            hint: "个人 CalDAV 日程与时间块",
            icon: "calendar",
            order: 30,
            component: CalendarWorkspacePage,
          },
        ],
        todayWidgets: [
          {
            id: "today-calendar",
            title: "今日日程",
            order: 25,
            size: "compact",
            supersedesHomeSurfaceIds: ["today"],
            component: CalendarTodayWidget,
          },
        ],
      },
    },
    activate(): CalendarDesktopPluginRuntime {
      const todayEvents = shallowRef<CalendarEventItem[]>([]);
      const rangeEvents = shallowRef<CalendarEventItem[]>([]);
      const loaded = ref(false);
      const loading = ref(false);
      const unconfigured = ref(false);
      const error = ref("");
      let rangeRevision = 0;
      let rangePending = false;
      let todayPending = false;

      function handleFailure(reason: unknown) {
        const message = reason instanceof Error ? reason.message : String(reason);
        if (isUnconfiguredError(message)) {
          unconfigured.value = true;
          error.value = "";
        } else {
          error.value = message;
        }
      }

      async function refreshToday(): Promise<void> {
        if (todayPending) return;
        todayPending = true;
        loading.value = true;
        error.value = "";
        unconfigured.value = false;
        try {
          todayEvents.value = await fetchTodayCalendarEvents();
          loaded.value = true;
        } catch (reason) {
          handleFailure(reason);
        } finally {
          todayPending = false;
          loading.value = rangePending;
        }
      }

      async function loadRange(
        anchor: Date,
        mode: "day" | "week",
      ): Promise<void> {
        const revision = ++rangeRevision;
        rangePending = true;
        loading.value = true;
        rangeEvents.value = [];
        error.value = "";
        unconfigured.value = false;
        try {
          const { start, end } = buildDateRange(anchor, mode);
          const events = await fetchCalendarRange(start, end);
          if (revision !== rangeRevision) return;
          rangeEvents.value = events;
          loaded.value = true;
        } catch (reason) {
          if (revision === rangeRevision) handleFailure(reason);
        } finally {
          if (revision === rangeRevision) {
            rangePending = false;
            loading.value = todayPending;
          }
        }
      }

      async function createEvent(
        input: CalendarEventCreateInput,
      ): Promise<CalendarEventItem | null> {
        error.value = "";
        try {
          const created = await createCalendarEvent(input);
          void refreshToday();
          return created;
        } catch (reason) {
          handleFailure(reason);
          return null;
        }
      }

      async function updateEvent(
        input: CalendarEventUpdateInput,
      ): Promise<CalendarEventItem | null> {
        error.value = "";
        try {
          const updated = await updateCalendarEvent(input);
          void refreshToday();
          return updated;
        } catch (reason) {
          handleFailure(reason);
          return null;
        }
      }

      async function deleteEvent(
        eventId: string,
        expectedRevision: string,
      ): Promise<boolean> {
        error.value = "";
        try {
          await deleteCalendarEvent(eventId, expectedRevision);
          void refreshToday();
          return true;
        } catch (reason) {
          handleFailure(reason);
          return false;
        }
      }

      return {
        todayEvents,
        rangeEvents,
        loaded,
        loading,
        unconfigured,
        error,
        refreshToday,
        loadRange,
        createEvent,
        updateEvent,
        deleteEvent,
        actions: {
          refresh: () => {
            void refreshToday();
            return { ok: true, result: { refreshed: true } };
          },
        },
        dispose(): void {},
      };
    },
  };
}
