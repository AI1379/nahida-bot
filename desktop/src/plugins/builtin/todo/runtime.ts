import { ref, shallowRef, type Ref, type ShallowRef } from "vue";

import type {
  DesktopPluginDefinition,
  DesktopPluginRuntime,
} from "@/plugins/desktopPluginHost";
import TodoTodayWidget from "./TodoTodayWidget.vue";
import TodoWorkspacePage from "./TodoWorkspacePage.vue";
import {
  createPersonalTask,
  listAllTasks,
  updatePersonalTask,
  type CreateTaskInput,
  type PersonalTask,
  type UpdateTaskInput,
} from "./service";

export const TODO_PLUGIN_ID = "todo";

export interface TodoDesktopPluginRuntime extends DesktopPluginRuntime {
  tasks: ShallowRef<PersonalTask[]>;
  loaded: Ref<boolean>;
  loading: Ref<boolean>;
  error: Ref<string>;
  busyIds: Ref<Set<string>>;
  undoCandidate: ShallowRef<PersonalTask | null>;
  refresh(): Promise<void>;
  createTask(input: CreateTaskInput): Promise<PersonalTask | null>;
  updateTask(input: UpdateTaskInput): Promise<PersonalTask | null>;
  toggleComplete(task: PersonalTask): Promise<void>;
  undoLastCompletion(): Promise<void>;
}

export function createTodoDesktopPlugin(): DesktopPluginDefinition {
  return {
    manifest: {
      id: TODO_PLUGIN_ID,
      name: "Personal TODO",
      version: "0.1.0",
      entrypoint: "builtin:todo",
      builtin: true,
      contributes: {
        capabilities: [],
        actions: ["refresh"],
        surfaces: [],
        settingsPanels: [],
        workspacePages: [
          {
            id: "tasks",
            label: "待办",
            hint: "个人待办与 CalDAV 提醒",
            icon: "check-square",
            order: 10,
            component: TodoWorkspacePage,
          },
        ],
        todayWidgets: [
          {
            id: "today-tasks",
            title: "今日待办",
            order: 10,
            size: "compact",
            supersedesHomeSurfaceIds: ["today"],
            component: TodoTodayWidget,
          },
        ],
      },
    },
    activate(): TodoDesktopPluginRuntime {
      const tasks = shallowRef<PersonalTask[]>([]);
      const loaded = ref(false);
      const loading = ref(false);
      const error = ref("");
      const busyIds = ref(new Set<string>());
      const undoCandidate = shallowRef<PersonalTask | null>(null);
      let undoTimer: ReturnType<typeof setTimeout> | null = null;

      function clearUndoTimer() {
        if (undoTimer !== null) {
          clearTimeout(undoTimer);
          undoTimer = null;
        }
      }

      function setBusy(id: string, active: boolean) {
        const next = new Set(busyIds.value);
        if (active) next.add(id);
        else next.delete(id);
        busyIds.value = next;
      }

      function upsertTask(task: PersonalTask) {
        tasks.value = [
          task,
          ...tasks.value.filter((item) => item.id !== task.id),
        ];
      }

      async function refresh(): Promise<void> {
        if (loading.value) return;
        loading.value = true;
        error.value = "";
        try {
          tasks.value = await listAllTasks();
          loaded.value = true;
        } catch (reason) {
          error.value = reason instanceof Error ? reason.message : String(reason);
        } finally {
          loading.value = false;
        }
      }

      async function createTask(
        input: CreateTaskInput,
      ): Promise<PersonalTask | null> {
        error.value = "";
        try {
          const created = await createPersonalTask(input);
          upsertTask(created);
          loaded.value = true;
          return created;
        } catch (reason) {
          error.value = reason instanceof Error ? reason.message : String(reason);
          return null;
        }
      }

      async function updateTask(
        input: UpdateTaskInput,
      ): Promise<PersonalTask | null> {
        error.value = "";
        setBusy(input.task_id, true);
        try {
          const updated = await updatePersonalTask(input);
          upsertTask(updated);
          return updated;
        } catch (reason) {
          error.value = reason instanceof Error ? reason.message : String(reason);
          return null;
        } finally {
          setBusy(input.task_id, false);
        }
      }

      async function toggleComplete(task: PersonalTask): Promise<void> {
        if (!task.editable || busyIds.value.has(task.id)) return;
        const targetStatus = task.status === "done" ? "open" : "done";
        const optimistic: PersonalTask = { ...task, status: targetStatus };
        upsertTask(optimistic);

        const updated = await updateTask({
          task_id: task.id,
          expected_revision: task.revision,
          status: targetStatus,
        });
        if (!updated) {
          // A different row may have been saved or the list refreshed meanwhile.
          if (tasks.value.includes(optimistic)) upsertTask(task);
          return;
        }
        if (targetStatus === "done") {
          clearUndoTimer();
          undoCandidate.value = updated;
          undoTimer = setTimeout(() => {
            undoCandidate.value = null;
          }, 6000);
        } else if (undoCandidate.value?.id === task.id) {
          clearUndoTimer();
          undoCandidate.value = null;
        }
      }

      async function undoLastCompletion(): Promise<void> {
        const candidate = undoCandidate.value;
        if (!candidate) return;
        clearUndoTimer();
        undoCandidate.value = null;
        await updateTask({
          task_id: candidate.id,
          expected_revision: candidate.revision,
          status: "open",
        });
      }

      return {
        tasks,
        loaded,
        loading,
        error,
        busyIds,
        undoCandidate,
        refresh,
        createTask,
        updateTask,
        toggleComplete,
        undoLastCompletion,
        actions: {
          refresh: () => {
            void refresh();
            return { ok: true, result: { refreshed: true } };
          },
        },
        dispose(): void {
          clearUndoTimer();
        },
      };
    },
  };
}
