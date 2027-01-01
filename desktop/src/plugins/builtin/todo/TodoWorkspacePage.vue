<script setup lang="ts">
import { computed, ref, watch } from "vue";
import {
  Check,
  CheckSquare,
  Plus,
  RefreshCw,
  RotateCcw,
  Search,
  X,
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
  localIsoWithOffset,
  priorityBadge,
  type PersonalTask,
  type TaskFilter,
  type TaskStatus,
} from "./service";

const props = defineProps<{
  host: DesktopPluginHost;
  pluginId: string;
  runtime: DesktopPluginRuntime;
}>();

const store = useDesktopStore();
const todoRuntime = props.runtime as TodoDesktopPluginRuntime;

const activeFilter = ref<TaskFilter>("today");
const searchQuery = ref("");
const quickTitle = ref("");
const selectedTaskId = ref<string | null>(null);
const draftRevision = ref<PersonalTask["revision"] | null>(null);
const creatingNew = ref(false);
const saving = ref(false);

const draft = ref({
  title: "",
  description: "",
  plannedOn: "",
  deadlineMode: "none" as "none" | "date" | "datetime",
  dueDate: "",
  dueDateTime: "",
  priority: 0,
  status: "open" as TaskStatus,
});

const canSyncGateway = computed(
  () => store.connected && store.gatewayConnection.mode === "gateway",
);

const filters: ReadonlyArray<{ id: TaskFilter; label: string }> = [
  { id: "today", label: "今日" },
  { id: "overdue", label: "已逾期" },
  { id: "inbox", label: "待办箱" },
  { id: "open", label: "全部进行中" },
  { id: "completed", label: "已完成" },
];

const counts = computed(() => {
  const all = todoRuntime.tasks.value;
  return {
    today: filterTasks(all, "today").length,
    overdue: filterTasks(all, "overdue").length,
    inbox: filterTasks(all, "inbox").length,
    open: filterTasks(all, "open").length,
    completed: filterTasks(all, "completed").length,
  };
});

const visibleTasks = computed(() =>
  filterTasks(todoRuntime.tasks.value, activeFilter.value, searchQuery.value),
);

const selectedTask = computed<PersonalTask | null>(
  () =>
    todoRuntime.tasks.value.find((task) => task.id === selectedTaskId.value) ??
    null,
);

watch(
  canSyncGateway,
  (online) => {
    if (online) void todoRuntime.refresh();
  },
  { immediate: true },
);

function toLocalDatetimeInput(iso: string): string {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())}T${pad(parsed.getHours())}:${pad(parsed.getMinutes())}`;
}

function openCreateForm() {
  creatingNew.value = true;
  selectedTaskId.value = null;
  draft.value = {
    title: "",
    description: "",
    plannedOn: activeFilter.value === "today" ? localDateIso() : "",
    deadlineMode: "none",
    dueDate: "",
    dueDateTime: "",
    priority: 0,
    status: "open",
  };
}

function selectTask(task: PersonalTask) {
  creatingNew.value = false;
  selectedTaskId.value = task.id;
  draftRevision.value = task.revision;
  draft.value = {
    title: task.title,
    description: task.description || "",
    plannedOn: task.planned_on ?? "",
    deadlineMode: task.due_at ? "datetime" : task.due_date ? "date" : "none",
    dueDate: task.due_date ?? "",
    dueDateTime: task.due_at ? toLocalDatetimeInput(task.due_at) : "",
    priority: task.priority ?? 0,
    status: task.status,
  };
}

function closeEditor() {
  creatingNew.value = false;
  selectedTaskId.value = null;
}

async function submitQuickAdd() {
  const title = quickTitle.value.trim();
  if (!title || saving.value || !canSyncGateway.value) return;
  saving.value = true;
  const created = await todoRuntime.createTask({
    title,
    planned_on: activeFilter.value === "today" ? localDateIso() : null,
  });
  saving.value = false;
  if (created) quickTitle.value = "";
}

async function saveEditor() {
  const title = draft.value.title.trim();
  if (!title || saving.value || !canSyncGateway.value) return;
  saving.value = true;

  const dueDate =
    draft.value.deadlineMode === "date" && draft.value.dueDate
      ? draft.value.dueDate
      : null;
  const dueAt =
    draft.value.deadlineMode === "datetime" && draft.value.dueDateTime
      ? localIsoWithOffset(draft.value.dueDateTime)
      : null;

  if (creatingNew.value) {
    const created = await todoRuntime.createTask({
      title,
      description: draft.value.description,
      planned_on: draft.value.plannedOn || null,
      due_date: dueDate,
      due_at: dueAt,
      priority: Number(draft.value.priority) || 0,
    });
    if (created) selectTask(created);
  } else if (selectedTask.value && draftRevision.value !== null) {
    const updated = await todoRuntime.updateTask({
      task_id: selectedTask.value.id,
      expected_revision: draftRevision.value,
      title,
      description: draft.value.description,
      planned_on: draft.value.plannedOn || null,
      due_date: dueDate,
      due_at: dueAt,
      priority: Number(draft.value.priority) || 0,
      status: draft.value.status,
    });
    if (updated) selectTask(updated);
  }
  saving.value = false;
}
</script>

<template>
  <section class="todo-page" aria-label="个人待办管理">
    <header class="todo-page__header">
      <div>
        <h2>待办清单</h2>
        <span>服务端个人任务与 CalDAV 提醒同步</span>
      </div>
      <div class="todo-page__actions">
        <button
          type="button"
          class="btn-primary"
          :disabled="!canSyncGateway"
          @click="openCreateForm"
        >
          <Plus :size="14" aria-hidden="true" />
          <span>新建待办</span>
        </button>
        <button
          type="button"
          class="btn-icon"
          :disabled="!canSyncGateway || todoRuntime.loading.value"
          @click="todoRuntime.refresh()"
        >
          <RefreshCw
            :size="14"
            :class="{ 'is-spinning': todoRuntime.loading.value }"
            aria-hidden="true"
          />
          <span>刷新</span>
        </button>
      </div>
    </header>

    <div class="todo-page__controls">
      <div class="todo-page__tabs" role="tablist" aria-label="待办筛选">
        <button
          v-for="filter in filters"
          :key="filter.id"
          type="button"
          role="tab"
          class="todo-page__tab"
          :aria-selected="activeFilter === filter.id"
          :class="{ 'is-active': activeFilter === filter.id }"
          @click="activeFilter = filter.id"
        >
          <span>{{ filter.label }}</span>
          <small>{{ counts[filter.id] }}</small>
        </button>
      </div>

      <label class="todo-page__search">
        <Search :size="14" aria-hidden="true" />
        <input
          v-model="searchQuery"
          type="search"
          placeholder="搜索任务标题或备注…"
          aria-label="搜索任务"
        />
      </label>
    </div>

    <p v-if="todoRuntime.error.value" class="todo-page__error" role="alert">
      {{ todoRuntime.error.value }}
    </p>

    <div
      v-if="todoRuntime.undoCandidate.value"
      class="todo-page__undo"
      role="status"
    >
      <span>已完成「{{ todoRuntime.undoCandidate.value.title }}」</span>
      <button
        type="button"
        class="btn-ghost btn-sm"
        @click="todoRuntime.undoLastCompletion()"
      >
        <RotateCcw :size="13" aria-hidden="true" />
        <span>撤销完成</span>
      </button>
    </div>

    <div
      class="todo-page__body"
      :data-editor-open="creatingNew || selectedTask ? 'true' : 'false'"
    >
      <div class="todo-page__list-pane">
        <form class="todo-page__quick" @submit.prevent="submitQuickAdd">
          <input
            v-model="quickTitle"
            type="text"
            maxlength="200"
            :disabled="!canSyncGateway || saving"
            :placeholder="
              canSyncGateway
                ? activeFilter === 'today'
                  ? '输入今日待办并回车快速创建…'
                  : '输入新待办并回车存入待办箱…'
                : '请先连接 Gateway 后管理待办'
            "
            aria-label="快速新建待办"
          />
          <button
            type="submit"
            class="btn-primary btn-sm"
            :disabled="!canSyncGateway || saving || !quickTitle.trim()"
          >
            添加
          </button>
        </form>

        <ul v-if="visibleTasks.length" class="todo-page__list">
          <li
            v-for="task in visibleTasks"
            :key="task.id"
            class="todo-item"
            :class="{
              'is-selected': selectedTaskId === task.id,
              'is-done': task.status !== 'open',
            }"
            :data-overdue="isTaskOverdue(task) ? 'true' : 'false'"
          >
            <button
              type="button"
              class="todo-item__check"
              :data-checked="task.status === 'done' ? 'true' : 'false'"
              :disabled="!task.editable || todoRuntime.busyIds.value.has(task.id)"
              :aria-label="
                task.status === 'done'
                  ? `重新打开 ${task.title}`
                  : `完成 ${task.title}`
              "
              @click.stop="todoRuntime.toggleComplete(task)"
            >
              <Check :size="12" aria-hidden="true" />
            </button>

            <button
              type="button"
              class="todo-item__main"
              @click="selectTask(task)"
            >
              <strong>{{ task.title }}</strong>
              <p v-if="task.description">{{ task.description }}</p>
              <div class="todo-item__meta">
                <span v-if="isTaskOverdue(task)" class="pill pill--danger">
                  已逾期
                </span>
                <span
                  v-if="priorityBadge(task.priority)"
                  class="pill"
                  :data-tone="priorityBadge(task.priority)!.tone"
                >
                  {{ priorityBadge(task.priority)!.label }}
                </span>
                <span v-if="formatTaskDeadline(task)">
                  {{ formatTaskDeadline(task) }}
                </span>
                <span v-if="task.status === 'cancelled'" class="pill">
                  已取消
                </span>
                <span>{{ task.source === "local" ? "本地" : task.source }}</span>
              </div>
            </button>
          </li>
        </ul>

        <div v-else class="todo-page__empty">
          <CheckSquare :size="30" aria-hidden="true" />
          <p>
            {{
              !canSyncGateway
                ? "尚未连接 Gateway，连接后即可查看和编辑个人任务。"
                : "当前筛选条件下没有待办事项。"
            }}
          </p>
        </div>
      </div>

      <aside
        v-if="creatingNew || selectedTask"
        class="todo-editor"
        aria-label="编辑待办详情"
      >
        <header class="todo-editor__header">
          <strong>{{ creatingNew ? "新建待办" : "待办详情" }}</strong>
          <button
            type="button"
            class="btn-icon btn-icon--square"
            aria-label="关闭编辑面板"
            @click="closeEditor"
          >
            <X :size="15" aria-hidden="true" />
          </button>
        </header>

        <form class="todo-editor__form" @submit.prevent="saveEditor">
          <label class="todo-editor__field">
            <span>标题</span>
            <input
              v-model="draft.title"
              type="text"
              maxlength="200"
              required
              :disabled="Boolean(selectedTask && !selectedTask.editable)"
            />
          </label>

          <label class="todo-editor__field">
            <span>备注</span>
            <textarea
              v-model="draft.description"
              rows="4"
              maxlength="4000"
              placeholder="补充细节、链接或上下文…"
              :disabled="Boolean(selectedTask && !selectedTask.editable)"
            />
          </label>

          <div class="todo-editor__row">
            <label class="todo-editor__field">
              <span>计划日期</span>
              <input
                v-model="draft.plannedOn"
                type="date"
                :disabled="Boolean(selectedTask && !selectedTask.editable)"
              />
            </label>

            <label class="todo-editor__field">
              <span>优先级</span>
              <select
                v-model.number="draft.priority"
                :disabled="Boolean(selectedTask && !selectedTask.editable)"
              >
                <option :value="0">普通</option>
                <option :value="1">高优先级 (1)</option>
                <option :value="5">中优先级 (5)</option>
                <option :value="8">低优先级 (8)</option>
              </select>
            </label>
          </div>

          <label class="todo-editor__field">
            <span>截止时间类型</span>
            <select
              v-model="draft.deadlineMode"
              :disabled="Boolean(selectedTask && !selectedTask.editable)"
            >
              <option value="none">无截止时间</option>
              <option value="date">截止日期（按天）</option>
              <option value="datetime">精确截止时刻</option>
            </select>
          </label>

          <label
            v-if="draft.deadlineMode === 'date'"
            class="todo-editor__field"
          >
            <span>截止日期</span>
            <input
              v-model="draft.dueDate"
              type="date"
              :disabled="Boolean(selectedTask && !selectedTask.editable)"
            />
          </label>

          <label
            v-if="draft.deadlineMode === 'datetime'"
            class="todo-editor__field"
          >
            <span>截止时刻（本地时区）</span>
            <input
              v-model="draft.dueDateTime"
              type="datetime-local"
              :disabled="Boolean(selectedTask && !selectedTask.editable)"
            />
          </label>

          <label v-if="!creatingNew" class="todo-editor__field">
            <span>状态</span>
            <select
              v-model="draft.status"
              :disabled="Boolean(selectedTask && !selectedTask.editable)"
            >
              <option value="open">进行中</option>
              <option value="done">已完成</option>
              <option value="cancelled">已取消</option>
            </select>
          </label>

          <p
            v-if="selectedTask && !selectedTask.editable"
            class="todo-editor__readonly"
          >
            此任务来自只读外部来源（{{ selectedTask.source }}），不支持直接修改。
          </p>

          <div class="todo-editor__actions">
            <button
              type="submit"
              class="btn-primary"
              :disabled="
                saving ||
                !draft.title.trim() ||
                Boolean(selectedTask && !selectedTask.editable)
              "
            >
              {{ saving ? "保存中…" : creatingNew ? "创建待办" : "保存修改" }}
            </button>
            <button type="button" class="btn-ghost" @click="closeEditor">
              关闭
            </button>
          </div>
        </form>
      </aside>
    </div>
  </section>
</template>

<style scoped>
.todo-page {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-rows: auto auto auto auto minmax(0, 1fr);
  gap: 12px;
}

.todo-page__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
}

.todo-page__header h2 {
  margin: 0;
  font-size: 18px;
  color: var(--text);
}

.todo-page__header span {
  color: var(--text-muted);
  font-size: 12px;
}

.todo-page__actions {
  display: inline-flex;
  gap: 8px;
}

.todo-page__controls {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
}

.todo-page__tabs {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 5px;
}

.todo-page__tab {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 32px;
  border-color: var(--line);
  border-radius: 999px;
  padding: 0 11px;
  background: var(--surface);
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 650;
}

.todo-page__tab.is-active {
  border-color: var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
}

.todo-page__tab small {
  opacity: 0.78;
}

.todo-page__search {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-width: 220px;
  border: 1px solid var(--line);
  border-radius: 9px;
  padding: 0 10px;
  background: var(--surface);
  color: var(--text-muted);
}

.todo-page__search input {
  border: 0;
  background: transparent;
  padding: 7px 0;
  font-size: 12.5px;
}

.todo-page__search input:focus-visible {
  outline: none;
}

.todo-page__error {
  margin: 0;
  border: 1px solid var(--danger-border);
  border-radius: 10px;
  padding: 9px 12px;
  background: var(--danger-bg);
  color: var(--danger-text);
  font-size: 12px;
}

.todo-page__undo {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  border: 1px solid var(--accent-border);
  border-radius: 10px;
  padding: 6px 12px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 12.5px;
}

.todo-page__body {
  min-height: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 14px;
}

.todo-page__body[data-editor-open="true"] {
  grid-template-columns: minmax(0, 1fr) minmax(300px, 360px);
}

.todo-page__list-pane,
.todo-editor {
  min-height: 0;
  display: grid;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: 14px;
  background: var(--surface);
  box-shadow: var(--shadow-sm);
}

.todo-page__list-pane {
  grid-template-rows: auto minmax(0, 1fr);
}

.todo-page__quick {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 8px;
  border-bottom: 1px solid var(--line-subtle);
  padding: 10px 12px;
  background: var(--surface-elevated);
}

.todo-page__list {
  display: grid;
  align-content: start;
  gap: 6px;
  margin: 0;
  padding: 10px;
  overflow-y: auto;
  list-style: none;
}

.todo-item {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  border: 1px solid var(--line-subtle);
  border-radius: 11px;
  padding: 10px 12px;
  background: var(--surface-elevated);
}

.todo-item.is-selected {
  border-color: var(--accent-border);
  background: var(--accent-soft);
}

.todo-item[data-overdue="true"] {
  border-color: var(--danger-border);
}

.todo-item__check {
  display: inline-grid;
  place-items: center;
  flex: none;
  width: 20px;
  height: 20px;
  min-height: 20px;
  margin-top: 2px;
  border: 1.5px solid var(--line-strong);
  border-radius: 6px;
  padding: 0;
  background: var(--surface);
  color: transparent;
}

.todo-item__check[data-checked="true"] {
  border-color: var(--accent);
  background: var(--accent);
  color: var(--accent-contrast);
}

.todo-item__main {
  flex: 1 1 auto;
  min-width: 0;
  display: grid;
  justify-items: start;
  gap: 4px;
  min-height: 0;
  border: 0;
  padding: 0;
  background: transparent;
  text-align: left;
}

.todo-item__main:hover:not(:disabled) {
  background: transparent;
}

.todo-item__main strong {
  color: var(--text);
  font-size: 13.5px;
  font-weight: 650;
  overflow-wrap: anywhere;
}

.todo-item.is-done .todo-item__main strong {
  color: var(--text-muted);
  text-decoration: line-through;
}

.todo-item__main p {
  margin: 0;
  color: var(--text-muted);
  font-size: 12px;
  display: -webkit-box;
  overflow: hidden;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}

.todo-item__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  color: var(--text-muted);
  font-size: 11px;
}

.pill {
  border-radius: 999px;
  padding: 1px 7px;
  background: var(--surface-muted);
  font-weight: 700;
}

.pill--danger,
.pill[data-tone="danger"] {
  background: var(--danger-bg);
  color: var(--danger-text);
}

.pill[data-tone="warning"] {
  background: var(--warning-bg);
  color: var(--warning-text);
}

.pill[data-tone="info"] {
  background: var(--info-bg);
  color: var(--info-text);
}

.todo-page__empty {
  display: grid;
  place-items: center;
  align-content: center;
  gap: 8px;
  padding: 36px 20px;
  color: var(--text-muted);
  font-size: 13px;
}

.todo-editor {
  grid-template-rows: auto minmax(0, 1fr);
}

.todo-editor__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  border-bottom: 1px solid var(--line-subtle);
  padding: 12px 14px;
  background: var(--surface-elevated);
}

.todo-editor__form {
  display: grid;
  align-content: start;
  gap: 12px;
  overflow-y: auto;
  padding: 14px;
}

.todo-editor__row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.todo-editor__field {
  display: grid;
  gap: 5px;
}

.todo-editor__field > span {
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 700;
}

.todo-editor__field input[type="date"],
.todo-editor__field input[type="datetime-local"] {
  width: 100%;
  min-height: 36px;
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 6px 10px;
  background: var(--surface-input);
  color: var(--text);
}

.todo-editor__readonly {
  margin: 0;
  border-radius: 8px;
  padding: 8px 10px;
  background: var(--warning-bg);
  color: var(--warning-text);
  font-size: 12px;
}

.todo-editor__actions {
  display: flex;
  gap: 8px;
  padding-top: 4px;
}

.is-spinning {
  animation: spin 900ms linear infinite;
}

@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}

@media (max-width: 820px) {
  .todo-page__body[data-editor-open="true"] {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
