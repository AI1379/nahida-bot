<script setup lang="ts">
import { computed, ref, watch } from "vue";
import {
  CalendarDays,
  ChevronLeft,
  ChevronRight,
  MapPin,
  Plus,
  RefreshCw,
  Trash2,
  X,
} from "lucide-vue-next";

import type {
  DesktopPluginHost,
  DesktopPluginRuntime,
} from "@/plugins/desktopPluginHost";
import { useDesktopStore } from "@/stores/desktop";
import type { CalendarDesktopPluginRuntime } from "./runtime";
import {
  eventDayKey,
  formatEventTimeRange,
  formatOffsetDatetime,
  isEventOngoing,
  type CalendarEventItem,
} from "./service";

const props = defineProps<{
  host: DesktopPluginHost;
  pluginId: string;
  runtime: DesktopPluginRuntime;
}>();

const store = useDesktopStore();
const calRuntime = props.runtime as CalendarDesktopPluginRuntime;

const viewMode = ref<"day" | "week">("week");
const anchorDate = ref(new Date());
const selectedEventId = ref<string | null>(null);
const draftRevision = ref<string>();
const creatingNew = ref(false);
const confirmingDelete = ref(false);
const saving = ref(false);

const draft = ref({
  title: "",
  allDay: false,
  startDate: "",
  endDate: "",
  startDateTime: "",
  endDateTime: "",
  location: "",
  description: "",
  busy: true,
  allowConflicts: false,
});

const canSyncGateway = computed(
  () => store.connected && store.gatewayConnection.mode === "gateway",
);

const groupedEvents = computed(() => {
  const groups = new Map<string, CalendarEventItem[]>();
  for (const event of calRuntime.rangeEvents.value) {
    const key = eventDayKey(event);
    const list = groups.get(key) ?? [];
    list.push(event);
    groups.set(key, list);
  }
  return [...groups.entries()].toSorted(([a], [b]) => a.localeCompare(b));
});

const selectedEvent = computed<CalendarEventItem | null>(
  () =>
    calRuntime.rangeEvents.value.find(
      (item) => item.id === selectedEventId.value,
    ) ?? null,
);

const rangeTitle = computed(() => {
  const base = anchorDate.value;
  if (viewMode.value === "day") {
    return base.toLocaleDateString("zh-CN", {
      year: "numeric",
      month: "long",
      day: "numeric",
      weekday: "short",
    });
  }
  const start = new Date(base);
  start.setDate(start.getDate() - ((start.getDay() + 6) % 7));
  const end = new Date(start);
  end.setDate(end.getDate() + 6);
  const fmt: Intl.DateTimeFormatOptions = { month: "short", day: "numeric" };
  return `${start.toLocaleDateString("zh-CN", fmt)} – ${end.toLocaleDateString("zh-CN", fmt)}`;
});

watch(
  () => [canSyncGateway.value, viewMode.value, anchorDate.value.getTime()] as const,
  ([online]) => {
    if (online) {
      void calRuntime.loadRange(anchorDate.value, viewMode.value);
    }
  },
  { immediate: true },
);

function pad(n: number): string {
  return String(n).padStart(2, "0");
}

function toLocalInput(date: Date): string {
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function toDateInput(date: Date): string {
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

function shiftAnchor(delta: number) {
  const next = new Date(anchorDate.value);
  next.setDate(next.getDate() + delta * (viewMode.value === "week" ? 7 : 1));
  anchorDate.value = next;
}

function goToday() {
  anchorDate.value = new Date();
}

function openCreateForm() {
  creatingNew.value = true;
  selectedEventId.value = null;
  confirmingDelete.value = false;
  const start = new Date(anchorDate.value);
  start.setHours(Math.max(9, new Date().getHours() + 1), 0, 0, 0);
  const end = new Date(start.getTime() + 60 * 60_000);
  const nextDay = new Date(start);
  nextDay.setDate(nextDay.getDate() + 1);
  draft.value = {
    title: "",
    allDay: false,
    startDate: toDateInput(start),
    endDate: toDateInput(nextDay),
    startDateTime: toLocalInput(start),
    endDateTime: toLocalInput(end),
    location: "",
    description: "",
    busy: true,
    allowConflicts: false,
  };
}

function selectEvent(item: CalendarEventItem) {
  creatingNew.value = false;
  confirmingDelete.value = false;
  selectedEventId.value = item.id;
  draftRevision.value = item.revision;
  const startParsed = new Date(item.start);
  const endParsed = new Date(item.end);
  draft.value = {
    title: item.title,
    allDay: Boolean(item.all_day),
    startDate: item.start.slice(0, 10),
    endDate: item.end.slice(0, 10),
    startDateTime: Number.isNaN(startParsed.getTime())
      ? ""
      : toLocalInput(startParsed),
    endDateTime: Number.isNaN(endParsed.getTime())
      ? ""
      : toLocalInput(endParsed),
    location: item.location ?? "",
    description: item.description ?? "",
    busy: item.busy !== false,
    allowConflicts: false,
  };
}

function closeEditor() {
  creatingNew.value = false;
  selectedEventId.value = null;
  confirmingDelete.value = false;
}

function formatDayHeading(dayIso: string): string {
  const parsed = new Date(`${dayIso}T00:00:00`);
  if (Number.isNaN(parsed.getTime())) return dayIso;
  return parsed.toLocaleDateString("zh-CN", {
    month: "long",
    day: "numeric",
    weekday: "short",
  });
}

async function saveEvent() {
  const title = draft.value.title.trim();
  if (!title || saving.value || !canSyncGateway.value) return;
  const start = draft.value.allDay
    ? draft.value.startDate
    : formatOffsetDatetime(new Date(draft.value.startDateTime));
  const end = draft.value.allDay
    ? draft.value.endDate
    : formatOffsetDatetime(new Date(draft.value.endDateTime));
  if (!start || !end) return;

  saving.value = true;
  if (creatingNew.value) {
    const created = await calRuntime.createEvent({
      title,
      start,
      end,
      location: draft.value.location,
      description: draft.value.description,
      busy: draft.value.busy,
      allow_conflicts: draft.value.allowConflicts,
    });
    if (created) {
      closeEditor();
      await calRuntime.loadRange(anchorDate.value, viewMode.value);
    }
  } else if (selectedEvent.value && draftRevision.value) {
    const updated = await calRuntime.updateEvent({
      event_id: selectedEvent.value.id,
      expected_revision: draftRevision.value,
      title,
      start,
      end,
      location: draft.value.location,
      description: draft.value.description,
      busy: draft.value.busy,
      allow_conflicts: draft.value.allowConflicts,
    });
    if (updated) {
      closeEditor();
      await calRuntime.loadRange(anchorDate.value, viewMode.value);
    }
  }
  saving.value = false;
}

async function removeSelectedEvent() {
  if (!selectedEvent.value || !draftRevision.value || saving.value) return;
  saving.value = true;
  const ok = await calRuntime.deleteEvent(
    selectedEvent.value.id,
    draftRevision.value,
  );
  saving.value = false;
  if (ok) {
    closeEditor();
    await calRuntime.loadRange(anchorDate.value, viewMode.value);
  }
}
</script>

<template>
  <section class="cal-page" aria-label="个人日程管理">
    <header class="cal-page__header">
      <div>
        <h2>个人日程</h2>
        <span>{{ rangeTitle }}</span>
      </div>

      <div class="cal-page__toolbar">
        <div class="cal-page__nav">
          <button
            type="button"
            class="btn-icon btn-icon--square"
            aria-label="上一周期"
            @click="shiftAnchor(-1)"
          >
            <ChevronLeft :size="15" aria-hidden="true" />
          </button>
          <button type="button" class="btn-ghost btn-sm" @click="goToday">
            今天
          </button>
          <button
            type="button"
            class="btn-icon btn-icon--square"
            aria-label="下一周期"
            @click="shiftAnchor(1)"
          >
            <ChevronRight :size="15" aria-hidden="true" />
          </button>
        </div>

        <div class="cal-page__mode">
          <button
            type="button"
            :class="{ 'is-active': viewMode === 'day' }"
            @click="viewMode = 'day'"
          >
            按日
          </button>
          <button
            type="button"
            :class="{ 'is-active': viewMode === 'week' }"
            @click="viewMode = 'week'"
          >
            按周
          </button>
        </div>

        <button
          type="button"
          class="btn-primary"
          :disabled="!canSyncGateway || calRuntime.unconfigured.value"
          @click="openCreateForm"
        >
          <Plus :size="14" aria-hidden="true" />
          <span>新建日程</span>
        </button>

        <button
          type="button"
          class="btn-icon btn-icon--square"
          :disabled="!canSyncGateway || calRuntime.loading.value"
          aria-label="刷新日程"
          @click="calRuntime.loadRange(anchorDate, viewMode)"
        >
          <RefreshCw
            :size="14"
            :class="{ 'is-spinning': calRuntime.loading.value }"
            aria-hidden="true"
          />
        </button>
      </div>
    </header>

    <p v-if="calRuntime.error.value" class="cal-page__error" role="alert">
      {{ calRuntime.error.value }}
    </p>

    <div
      class="cal-page__body"
      :data-editor-open="creatingNew || selectedEvent ? 'true' : 'false'"
    >
      <div class="cal-page__agenda">
        <template v-if="groupedEvents.length">
          <section
            v-for="[dayKey, items] in groupedEvents"
            :key="dayKey"
            class="cal-day-group"
          >
            <h3>{{ formatDayHeading(dayKey) }}</h3>
            <ul>
              <li v-for="item in items" :key="item.id">
                <button
                  type="button"
                  class="cal-event-row"
                  :class="{ 'is-selected': selectedEventId === item.id }"
                  :data-ongoing="isEventOngoing(item) ? 'true' : 'false'"
                  @click="selectEvent(item)"
                >
                  <span class="cal-event-row__time">
                    {{ formatEventTimeRange(item) }}
                  </span>
                  <div class="cal-event-row__copy">
                    <strong>{{ item.title }}</strong>
                    <div class="cal-event-row__meta">
                      <span v-if="item.location">
                        <MapPin :size="11" aria-hidden="true" />
                        {{ item.location }}
                      </span>
                      <span v-if="item.calendar">{{ item.calendar }}</span>
                    </div>
                  </div>
                </button>
              </li>
            </ul>
          </section>
        </template>

        <div v-else class="cal-page__empty">
          <CalendarDays :size="34" aria-hidden="true" />
          <p>
            {{
              !canSyncGateway
                ? "请先连接 Gateway 查看个人日程。"
                : calRuntime.unconfigured.value
                  ? "尚未给当前账号绑定 CalDAV 日历来源，请先在服务端配置 CalDAV。"
                  : "当前时间范围内没有日程安排。"
            }}
          </p>
        </div>
      </div>

      <aside
        v-if="creatingNew || selectedEvent"
        class="cal-editor"
        aria-label="日程编辑"
      >
        <header class="cal-editor__header">
          <strong>{{ creatingNew ? "新建个人日程" : "日程详情" }}</strong>
          <button
            type="button"
            class="btn-icon btn-icon--square"
            aria-label="关闭日程编辑"
            @click="closeEditor"
          >
            <X :size="15" aria-hidden="true" />
          </button>
        </header>

        <form class="cal-editor__form" @submit.prevent="saveEvent">
          <label class="cal-editor__field">
            <span>标题</span>
            <input
              v-model="draft.title"
              type="text"
              maxlength="200"
              required
              :disabled="Boolean(selectedEvent && selectedEvent.editable === false)"
            />
          </label>

          <label class="cal-editor__check">
            <input
              v-model="draft.allDay"
              type="checkbox"
              :disabled="Boolean(selectedEvent && selectedEvent.editable === false)"
            />
            <span>全天事件</span>
          </label>

          <template v-if="draft.allDay">
            <label class="cal-editor__field">
              <span>开始日期</span>
              <input v-model="draft.startDate" type="date" required />
            </label>
            <label class="cal-editor__field">
              <span>结束日期（不含当日）</span>
              <input v-model="draft.endDate" type="date" required />
            </label>
          </template>
          <template v-else>
            <label class="cal-editor__field">
              <span>开始时间</span>
              <input v-model="draft.startDateTime" type="datetime-local" required />
            </label>
            <label class="cal-editor__field">
              <span>结束时间</span>
              <input v-model="draft.endDateTime" type="datetime-local" required />
            </label>
          </template>

          <label class="cal-editor__field">
            <span>地点</span>
            <input v-model="draft.location" type="text" maxlength="300" />
          </label>

          <label class="cal-editor__field">
            <span>备注</span>
            <textarea v-model="draft.description" rows="3" maxlength="4000" />
          </label>

          <label class="cal-editor__check">
            <input v-model="draft.allowConflicts" type="checkbox" />
            <span>允许与已有日程时间冲突</span>
          </label>

          <div class="cal-editor__actions">
            <button
              type="submit"
              class="btn-primary"
              :disabled="
                saving ||
                !draft.title.trim() ||
                Boolean(selectedEvent && selectedEvent.editable === false)
              "
            >
              {{ saving ? "提交中…" : creatingNew ? "创建日程" : "保存修改" }}
            </button>

            <template v-if="selectedEvent && selectedEvent.editable !== false && selectedEvent.revision">
              <button
                v-if="!confirmingDelete"
                type="button"
                class="btn-ghost"
                @click="confirmingDelete = true"
              >
                <Trash2 :size="14" aria-hidden="true" />
                <span>删除</span>
              </button>
              <button
                v-else
                type="button"
                class="btn-danger"
                :disabled="saving"
                @click="removeSelectedEvent"
              >
                确认删除
              </button>
            </template>
          </div>
        </form>
      </aside>
    </div>
  </section>
</template>

<style scoped>
.cal-page {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
  overflow: hidden;
}

.cal-page__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
}

.cal-page__header h2 {
  margin: 0;
  font-size: 18px;
  color: var(--text);
}

.cal-page__header span {
  color: var(--text-muted);
  font-size: 12px;
}

.cal-page__toolbar {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.cal-page__nav {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.cal-page__mode {
  display: inline-grid;
  grid-auto-flow: column;
  border: 1px solid var(--line);
  border-radius: 9px;
  padding: 2px;
  background: var(--surface-muted);
}

.cal-page__mode button {
  min-height: 28px;
  border: 0;
  border-radius: 7px;
  padding: 0 10px;
  background: transparent;
  color: var(--text-muted);
  font-size: 12px;
  font-weight: 650;
}

.cal-page__mode button.is-active {
  background: var(--surface);
  color: var(--accent);
  box-shadow: var(--shadow-sm);
}

.cal-page__error {
  margin: 0;
  border: 1px solid var(--danger-border);
  border-radius: 10px;
  padding: 9px 12px;
  background: var(--danger-bg);
  color: var(--danger-text);
  font-size: 12px;
}

.cal-page__body {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 14px;
}

.cal-page__body[data-editor-open="true"] {
  grid-template-columns: minmax(0, 1fr) minmax(300px, 360px);
}

.cal-page__agenda,
.cal-editor {
  min-height: 0;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: 14px;
  background: var(--surface);
  box-shadow: var(--shadow-sm);
}

.cal-page__agenda {
  overflow-y: auto;
  padding: 14px;
  display: grid;
  align-content: start;
  gap: 16px;
}

.cal-day-group {
  display: grid;
  gap: 8px;
}

.cal-day-group h3 {
  margin: 0;
  color: var(--text-secondary);
  font-size: 13px;
  font-weight: 750;
}

.cal-day-group ul {
  display: grid;
  gap: 6px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.cal-event-row {
  width: 100%;
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  align-items: start;
  gap: 12px;
  border-color: var(--line-subtle);
  border-radius: 10px;
  padding: 10px 12px;
  background: var(--surface-elevated);
  text-align: left;
}

.cal-event-row.is-selected {
  border-color: var(--accent-border);
  background: var(--accent-soft);
}

.cal-event-row[data-ongoing="true"] .cal-event-row__time {
  background: var(--accent);
  color: var(--accent-contrast);
}

.cal-event-row__time {
  border-radius: 6px;
  padding: 3px 8px;
  background: var(--surface-muted);
  color: var(--text-secondary);
  font-size: 11.5px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}

.cal-event-row__copy {
  display: grid;
  gap: 4px;
  min-width: 0;
}

.cal-event-row__copy strong {
  color: var(--text);
  font-size: 13.5px;
}

.cal-event-row__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  color: var(--text-muted);
  font-size: 11.5px;
}

.cal-event-row__meta span {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.cal-page__empty {
  display: grid;
  place-items: center;
  align-content: center;
  gap: 10px;
  padding: 40px 24px;
  color: var(--text-muted);
  text-align: center;
  font-size: 13px;
}

.cal-editor {
  display: grid;
  grid-template-rows: auto minmax(0, 1fr);
}

.cal-editor__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  border-bottom: 1px solid var(--line-subtle);
  padding: 12px 14px;
  background: var(--surface-elevated);
}

.cal-editor__form {
  display: grid;
  align-content: start;
  gap: 11px;
  overflow-y: auto;
  padding: 14px;
}

.cal-editor__field {
  display: grid;
  gap: 5px;
}

.cal-editor__field > span {
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 700;
}

.cal-editor__field input[type="date"],
.cal-editor__field input[type="datetime-local"] {
  width: 100%;
  min-height: 36px;
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 6px 10px;
  background: var(--surface-input);
  color: var(--text);
}

.cal-editor__check {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--text-secondary);
  font-size: 12.5px;
  font-weight: 650;
}

.cal-editor__actions {
  display: flex;
  align-items: center;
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
  .cal-page__body[data-editor-open="true"] {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
