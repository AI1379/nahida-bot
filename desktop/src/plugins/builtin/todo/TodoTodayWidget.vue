<script setup lang="ts">
import { computed, ref, watch } from "vue";
import {
  Check,
  CheckSquare,
  Plus,
  RefreshCw,
  RotateCcw,
} from "lucide-vue-next";

import type {
  DesktopPluginHost,
  DesktopPluginRuntime,
} from "@/plugins/desktopPluginHost";
import { useDesktopStore } from "@/stores/desktop";
import type { TodoDesktopPluginRuntime } from "./runtime";
import {
  filterTasks,
  formatTaskDeadline,
  isTaskOverdue,
  localDateIso,
  priorityBadge,
  type PersonalTask,
} from "./service";

const props = defineProps<{
  host: DesktopPluginHost;
  pluginId: string;
  runtime: DesktopPluginRuntime;
}>();

const store = useDesktopStore();
const todoRuntime = props.runtime as TodoDesktopPluginRuntime;
const quickTitle = ref("");
const adding = ref(false);

const canSyncGateway = computed(
  () => store.connected && store.gatewayConnection.mode === "gateway",
);

const todayTasks = computed(() =>
  filterTasks(todoRuntime.tasks.value, "today"),
);
const overdueCount = computed(
  () => todayTasks.value.filter((task) => isTaskOverdue(task)).length,
);

watch(
  canSyncGateway,
  (online) => {
    if (online && !todoRuntime.loaded.value) {
      void todoRuntime.refresh();
    }
  },
  { immediate: true },
);

async function submitQuickAdd() {
  const title = quickTitle.value.trim();
  if (!title || adding.value || !canSyncGateway.value) return;
  adding.value = true;
  const created = await todoRuntime.createTask({
    title,
    planned_on: localDateIso(),
  });
  adding.value = false;
  if (created) quickTitle.value = "";
}

async function completeTask(task: PersonalTask) {
  if (!task.editable) return;
  await todoRuntime.toggleComplete(task);
}
</script>

<template>
  <article class="today-card todo-widget" aria-label="今日待办">
    <header class="today-card__header">
      <div class="today-card__title">
        <span class="today-card__icon">
          <CheckSquare :size="16" aria-hidden="true" />
        </span>
        <div>
          <h3>今日待办</h3>
          <p>
            {{ todayTasks.length }} 项待完成
            <template v-if="overdueCount"> · {{ overdueCount }} 项已逾期</template>
          </p>
        </div>
      </div>
      <button
        type="button"
        class="btn-icon btn-icon--square"
        :disabled="!canSyncGateway || todoRuntime.loading.value"
        title="刷新待办"
        aria-label="刷新待办"
        @click="todoRuntime.refresh()"
      >
        <RefreshCw
          :size="14"
          :class="{ 'is-spinning': todoRuntime.loading.value }"
          aria-hidden="true"
        />
      </button>
    </header>

    <form class="todo-widget__quick" @submit.prevent="submitQuickAdd">
      <input
        v-model="quickTitle"
        type="text"
        maxlength="200"
        :disabled="!canSyncGateway || adding"
        :placeholder="
          canSyncGateway
            ? '快速添加今日待办，回车保存…'
            : '连接 Gateway 后可同步并添加待办'
        "
        aria-label="快速添加今日待办"
      />
      <button
        type="submit"
        class="btn-primary btn-sm"
        :disabled="!canSyncGateway || adding || !quickTitle.trim()"
        aria-label="添加待办"
      >
        <Plus :size="14" aria-hidden="true" />
      </button>
    </form>

    <p v-if="todoRuntime.error.value" class="todo-widget__error" role="alert">
      {{ todoRuntime.error.value }}
    </p>

    <div
      v-if="todoRuntime.undoCandidate.value"
      class="todo-widget__undo"
      role="status"
    >
      <span>已完成「{{ todoRuntime.undoCandidate.value.title }}」</span>
      <button
        type="button"
        class="btn-ghost btn-sm"
        @click="todoRuntime.undoLastCompletion()"
      >
        <RotateCcw :size="12" aria-hidden="true" />
        <span>撤销</span>
      </button>
    </div>

    <ul v-if="todayTasks.length" class="todo-widget__list">
      <li
        v-for="task in todayTasks.slice(0, 8)"
        :key="task.id"
        class="todo-widget__row"
        :data-overdue="isTaskOverdue(task) ? 'true' : 'false'"
      >
        <button
          type="button"
          class="todo-widget__check"
          :disabled="!task.editable || todoRuntime.busyIds.value.has(task.id)"
          :aria-label="`完成待办 ${task.title}`"
          @click="completeTask(task)"
        >
          <Check :size="12" aria-hidden="true" />
        </button>

        <div class="todo-widget__copy">
          <strong>{{ task.title }}</strong>
          <div class="todo-widget__tags">
            <span
              v-if="isTaskOverdue(task)"
              class="todo-tag"
              data-tone="danger"
            >
              已逾期
            </span>
            <span
              v-if="priorityBadge(task.priority)"
              class="todo-tag"
              :data-tone="priorityBadge(task.priority)!.tone"
            >
              {{ priorityBadge(task.priority)!.label }}
            </span>
            <small v-if="formatTaskDeadline(task)">
              {{ formatTaskDeadline(task) }}
            </small>
            <small v-if="task.source !== 'local'">{{ task.source }}</small>
          </div>
        </div>
      </li>
    </ul>

    <p v-else class="todo-widget__empty">
      {{
        !canSyncGateway
          ? "当前未连接 Gateway，已连接后自动同步个人任务。"
          : todoRuntime.loading.value
            ? "正在读取今日待办…"
            : "今天暂时没有未完成的待办。"
      }}
    </p>
  </article>
</template>

<style scoped>
.todo-widget {
  display: grid;
  gap: 12px;
}

.todo-widget__quick {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 6px;
}

.todo-widget__quick input {
  min-height: 34px;
  padding: 6px 10px;
  font-size: 13px;
}

.todo-widget__error {
  margin: 0;
  border: 1px solid var(--danger-border);
  border-radius: 8px;
  padding: 7px 10px;
  background: var(--danger-bg);
  color: var(--danger-text);
  font-size: 12px;
}

.todo-widget__undo {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  border: 1px solid var(--accent-border);
  border-radius: 9px;
  padding: 5px 10px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 12px;
}

.todo-widget__list {
  display: grid;
  gap: 6px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.todo-widget__row {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  border: 1px solid var(--line-subtle);
  border-radius: 10px;
  padding: 8px 10px;
  background: var(--surface-elevated);
}

.todo-widget__row[data-overdue="true"] {
  border-color: var(--danger-border);
}

.todo-widget__check {
  display: inline-grid;
  place-items: center;
  flex: none;
  width: 20px;
  height: 20px;
  min-height: 20px;
  margin-top: 1px;
  border-radius: 6px;
  border: 1.5px solid var(--line-strong);
  padding: 0;
  background: var(--surface);
  color: transparent;
}

.todo-widget__check:hover:not(:disabled) {
  border-color: var(--accent);
  background: var(--accent-soft);
  color: var(--accent);
}

.todo-widget__copy {
  display: grid;
  gap: 3px;
  min-width: 0;
  flex: 1 1 auto;
}

.todo-widget__copy strong {
  color: var(--text);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.35;
  overflow-wrap: anywhere;
}

.todo-widget__tags {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px;
  color: var(--text-muted);
  font-size: 11px;
}

.todo-tag {
  border-radius: 999px;
  padding: 1px 6px;
  font-size: 10.5px;
  font-weight: 700;
}

.todo-tag[data-tone="danger"] {
  background: var(--danger-bg);
  color: var(--danger-text);
}

.todo-tag[data-tone="warning"] {
  background: var(--warning-bg);
  color: var(--warning-text);
}

.todo-tag[data-tone="info"] {
  background: var(--info-bg);
  color: var(--info-text);
}

.todo-widget__empty {
  margin: 0;
  padding: 8px 2px;
  color: var(--text-muted);
  font-size: 12.5px;
}

.is-spinning {
  animation: spin 900ms linear infinite;
}

@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
