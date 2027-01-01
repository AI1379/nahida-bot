<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import {
  Bell,
  BellOff,
  CheckCheck,
  ExternalLink,
  Inbox,
  Search,
  Trash2,
} from "lucide-vue-next";

import DesktopPluginSettingsHost from "@/components/DesktopPluginSettingsHost.vue";
import MarkdownContent from "@/components/MarkdownContent.vue";
import type { DesktopRuntimeActions } from "@/runtime/desktopRuntimeController";
import {
  subscribeNotificationQuiet,
  useNotificationQuiet,
} from "@/runtime/useNotificationQuiet";
import type { ReadingNotification } from "@/services/readingNotifications";
import {
  clearReadingNotificationInbox,
  removeReadingNotificationFromInbox,
} from "@/services/readingNotifications";
import { useDesktopStore } from "@/stores/desktop";

const props = defineProps<{
  runtime?: DesktopRuntimeActions;
}>();

const store = useDesktopStore();
const quietControl = useNotificationQuiet();
const searchQuery = ref("");
const selectedId = ref<string | null>(null);
const confirmingClear = ref(false);
const activeTab = ref<"inbox" | "routing">("inbox");

const hasRoutingPanels = computed(
  () =>
    (props.runtime?.desktopPlugins.settingsPanels("notifications").length ??
      0) > 0,
);

let unsubscribeQuiet: (() => void) | null = null;

onMounted(() => {
  unsubscribeQuiet = subscribeNotificationQuiet((value) => {
    quietControl.quiet.value = value;
  });
  void quietControl.refresh();
});

onBeforeUnmount(() => {
  unsubscribeQuiet?.();
});

const notificationsNewestFirst = computed(() =>
  [...store.readingInbox].reverse(),
);

const filteredNotifications = computed(() => {
  const query = searchQuery.value.trim().toLowerCase();
  if (!query) return notificationsNewestFirst.value;
  return notificationsNewestFirst.value.filter(
    (item) =>
      item.title.toLowerCase().includes(query) ||
      item.body.toLowerCase().includes(query),
  );
});

const selectedNotification = computed<ReadingNotification | null>(() => {
  if (!filteredNotifications.value.length) return null;
  const matched = filteredNotifications.value.find(
    (item) => item.id === selectedId.value,
  );
  return matched ?? filteredNotifications.value[0] ?? null;
});

watch(
  selectedNotification,
  (item) => {
    if (item) {
      selectedId.value = item.id;
      store.markNotificationRead(item.id);
    }
  },
  { immediate: true },
);

function scopeKey(): string {
  const { gatewayWsUrl, nodeId, nodeToken } = store.gatewayConnection;
  return JSON.stringify([gatewayWsUrl, nodeId, nodeToken]);
}

function isUnread(id: string): boolean {
  return store.unreadNotificationIds.includes(id);
}

function selectNotification(item: ReadingNotification) {
  selectedId.value = item.id;
  store.markNotificationRead(item.id);
}

function formatPreview(body: string): string {
  return body.replace(/\s+/g, " ").trim().slice(0, 90);
}

function formatTime(iso?: string): string {
  if (!iso) return "";
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return "";
  return parsed.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

async function deleteItem(item: ReadingNotification) {
  const scope = scopeKey();
  try {
    await removeReadingNotificationFromInbox(scope, item.id);
    if (scope === scopeKey()) store.removeReadingNotification(item.id);
  } catch (error) {
    store.persistenceError = `删除通知失败：${String(error)}`;
  }
}

async function clearAll() {
  confirmingClear.value = false;
  const scope = scopeKey();
  try {
    await clearReadingNotificationInbox(scope);
    if (scope !== scopeKey()) return;
    store.clearReadingInbox();
    selectedId.value = null;
  } catch (error) {
    store.persistenceError = `清空通知失败：${String(error)}`;
  }
}

function openOnPet(item: ReadingNotification) {
  store.openReadingBubble(item);
}
</script>

<template>
  <section class="notifications-view" aria-label="通知中心">
    <header class="notifications-view__header">
      <div class="notifications-view__title">
        <h2>通知中心</h2>
        <span>
          已保存 {{ store.readingInbox.length }} 条
          <template v-if="store.unreadNotificationCount">
            · {{ store.unreadNotificationCount }} 条未读
          </template>
        </span>
      </div>

      <div class="notifications-view__toolbar">
        <div v-if="hasRoutingPanels" class="notifications-view__tabs" role="tablist">
          <button
            type="button"
            role="tab"
            :aria-selected="activeTab === 'inbox'"
            :class="{ 'is-active': activeTab === 'inbox' }"
            @click="activeTab = 'inbox'"
          >
            本地收件箱
          </button>
          <button
            type="button"
            role="tab"
            :aria-selected="activeTab === 'routing'"
            :class="{ 'is-active': activeTab === 'routing' }"
            @click="activeTab = 'routing'"
          >
            服务端路由与记录
          </button>
        </div>

        <button
          type="button"
          class="btn-pill"
          :class="{ 'is-active-warn': store.quietMode }"
          :disabled="quietControl.inTauri && quietControl.pending.value"
          @click="
            quietControl.inTauri
              ? quietControl.quiet.value === null
                ? quietControl.refresh()
                : quietControl.toggle()
              : store.setQuietMode(!store.quietMode)
          "
        >
          <BellOff v-if="store.quietMode" :size="14" aria-hidden="true" />
          <Bell v-else :size="14" aria-hidden="true" />
          <span>{{ store.quietMode ? "勿扰已开启" : "开启勿扰" }}</span>
        </button>

        <button
          v-if="store.unreadNotificationCount"
          type="button"
          class="btn-ghost"
          @click="store.markAllNotificationsRead()"
        >
          <CheckCheck :size="14" aria-hidden="true" />
          <span>全部已读</span>
        </button>

        <template v-if="store.readingInbox.length">
          <button
            v-if="!confirmingClear"
            type="button"
            class="btn-ghost"
            @click="confirmingClear = true"
          >
            <Trash2 :size="14" aria-hidden="true" />
            <span>清空</span>
          </button>
          <div v-else class="notifications-view__confirm">
            <span>确认清空？</span>
            <button type="button" class="btn-danger" @click="clearAll">
              确认清空
            </button>
            <button
              type="button"
              class="btn-ghost"
              @click="confirmingClear = false"
            >
              取消
            </button>
          </div>
        </template>
      </div>
    </header>

    <p v-if="quietControl.error.value" class="notifications-view__error" role="alert">
      {{ quietControl.error.value }}
    </p>

    <div
      v-if="activeTab === 'routing' && props.runtime && hasRoutingPanels"
      class="notifications-view__routing"
    >
      <DesktopPluginSettingsHost
        :host="props.runtime.desktopPlugins"
        placement="notifications"
      />
    </div>

    <div v-else-if="store.readingInbox.length" class="notifications-view__split">
      <aside class="notifications-view__list-pane" aria-label="通知列表">
        <label class="notifications-view__search">
          <Search :size="14" aria-hidden="true" />
          <input
            v-model="searchQuery"
            type="search"
            placeholder="搜索通知标题或正文…"
            aria-label="搜索通知"
          />
        </label>

        <ul v-if="filteredNotifications.length" class="notifications-view__list">
          <li v-for="item in filteredNotifications" :key="item.id">
            <button
              type="button"
              class="notification-row"
              :class="{
                'is-selected': selectedNotification?.id === item.id,
                'is-unread': isUnread(item.id),
              }"
              @click="selectNotification(item)"
            >
              <div class="notification-row__top">
                <strong>{{ item.title || "无标题通知" }}</strong>
                <span v-if="isUnread(item.id)" class="notification-row__dot" aria-label="未读" />
              </div>
              <p>{{ formatPreview(item.body) }}</p>
              <time v-if="item.receivedAt">{{ formatTime(item.receivedAt) }}</time>
            </button>
          </li>
        </ul>
        <p v-else class="notifications-view__empty-search">
          没有匹配“{{ searchQuery }}”的通知。
        </p>
      </aside>

      <article
        v-if="selectedNotification"
        class="notifications-view__reader"
        aria-label="通知详情"
      >
        <header class="notifications-view__reader-header">
          <div>
            <h3>{{ selectedNotification.title || "通知正文" }}</h3>
            <span v-if="selectedNotification.receivedAt">
              {{ formatTime(selectedNotification.receivedAt) }}
            </span>
          </div>
          <div class="notifications-view__reader-actions">
            <button
              type="button"
              class="btn-ghost"
              title="在桌宠气泡中阅读"
              @click="openOnPet(selectedNotification)"
            >
              <ExternalLink :size="14" aria-hidden="true" />
              <span>桌宠气泡</span>
            </button>
            <button
              type="button"
              class="btn-ghost"
              title="删除该条通知"
              @click="deleteItem(selectedNotification)"
            >
              <Trash2 :size="14" aria-hidden="true" />
              <span>删除</span>
            </button>
          </div>
        </header>

        <div class="notifications-view__reader-body">
          <MarkdownContent :content="selectedNotification.body" />
        </div>

        <footer class="notifications-view__reader-footer">
          <span>本地最多保留最近 200 条通知；阅读或删除通知不会影响服务端待办状态。</span>
        </footer>
      </article>
    </div>

    <div v-else class="notifications-view__empty">
      <Inbox :size="36" aria-hidden="true" />
      <h3>暂时还没有收到通知</h3>
      <p>
        每日早报、个人静音长文通知，以及勿扰模式下暂存的提醒都会汇总在这里，方便随时回看。
      </p>
    </div>
  </section>
</template>

<style scoped>
.notifications-view {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-rows: auto auto minmax(0, 1fr);
  gap: 12px;
}

.notifications-view__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
}

.notifications-view__title {
  display: flex;
  align-items: baseline;
  gap: 10px;
}

.notifications-view__title h2 {
  margin: 0;
  font-size: 18px;
  color: var(--text);
}

.notifications-view__title span {
  color: var(--text-muted);
  font-size: 12px;
}

.notifications-view__toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.notifications-view__tabs {
  display: inline-grid;
  grid-auto-flow: column;
  border: 1px solid var(--line);
  border-radius: 9px;
  padding: 2px;
  background: var(--surface-muted);
}

.notifications-view__tabs button {
  min-height: 28px;
  border: 0;
  border-radius: 7px;
  padding: 0 10px;
  background: transparent;
  color: var(--text-muted);
  font-size: 12px;
  font-weight: 650;
}

.notifications-view__tabs button.is-active {
  background: var(--surface);
  color: var(--accent);
  box-shadow: var(--shadow-sm);
}

.notifications-view__routing {
  min-height: 0;
  overflow-y: auto;
}

.notifications-view__confirm {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-muted);
}

.notifications-view__error {
  margin: 0;
  border: 1px solid var(--danger-border);
  border-radius: 10px;
  padding: 9px 12px;
  background: var(--danger-bg);
  color: var(--danger-text);
  font-size: 12px;
}

.notifications-view__split {
  min-height: 0;
  display: grid;
  grid-template-columns: minmax(240px, 320px) minmax(0, 1fr);
  gap: 14px;
}

.notifications-view__list-pane,
.notifications-view__reader {
  min-height: 0;
  display: grid;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: 14px;
  background: var(--surface);
  box-shadow: var(--shadow-sm);
}

.notifications-view__list-pane {
  grid-template-rows: auto minmax(0, 1fr);
}

.notifications-view__search {
  display: flex;
  align-items: center;
  gap: 8px;
  border-bottom: 1px solid var(--line-subtle);
  padding: 10px 12px;
  color: var(--text-muted);
}

.notifications-view__search input {
  border: 0;
  padding: 2px 0;
  background: transparent;
  font-size: 13px;
}

.notifications-view__search input:focus-visible {
  outline: none;
}

.notifications-view__list {
  display: grid;
  align-content: start;
  gap: 4px;
  margin: 0;
  padding: 8px;
  overflow-y: auto;
  list-style: none;
}

.notification-row {
  width: 100%;
  display: grid;
  justify-items: start;
  gap: 4px;
  border-color: transparent;
  border-radius: 10px;
  padding: 10px 11px;
  background: transparent;
  text-align: left;
}

.notification-row:hover:not(:disabled) {
  border-color: var(--line-subtle);
  background: var(--surface-muted);
}

.notification-row.is-selected {
  border-color: var(--accent-border);
  background: var(--accent-soft);
}

.notification-row__top {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.notification-row__top strong {
  overflow: hidden;
  color: var(--text);
  font-size: 13px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.notification-row__dot {
  flex: none;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--accent);
}

.notification-row p {
  margin: 0;
  color: var(--text-muted);
  font-size: 12px;
  line-height: 1.4;
  display: -webkit-box;
  overflow: hidden;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}

.notification-row time {
  color: var(--text-muted);
  font-size: 11px;
}

.notifications-view__empty-search {
  margin: 0;
  padding: 18px 14px;
  color: var(--text-muted);
  font-size: 13px;
}

.notifications-view__reader {
  grid-template-rows: auto minmax(0, 1fr) auto;
}

.notifications-view__reader-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  border-bottom: 1px solid var(--line-subtle);
  padding: 14px 18px;
  background: var(--surface-elevated);
}

.notifications-view__reader-header h3 {
  margin: 0;
  font-size: 16px;
  color: var(--text);
}

.notifications-view__reader-header span {
  display: block;
  margin-top: 3px;
  color: var(--text-muted);
  font-size: 12px;
}

.notifications-view__reader-actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: none;
}

.notifications-view__reader-body {
  overflow-y: auto;
  padding: 18px 20px;
}

.notifications-view__reader-footer {
  border-top: 1px solid var(--line-subtle);
  padding: 9px 18px;
  color: var(--text-muted);
  background: var(--surface-elevated);
  font-size: 11px;
}

.notifications-view__empty {
  grid-row: 2 / -1;
  display: grid;
  place-items: center;
  align-content: center;
  gap: 10px;
  border: 1px dashed var(--line-strong);
  border-radius: 16px;
  padding: 40px 24px;
  color: var(--text-muted);
  background: var(--surface);
  text-align: center;
}

.notifications-view__empty h3 {
  margin: 0;
  color: var(--text);
  font-size: 16px;
}

.notifications-view__empty p {
  max-width: 420px;
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
}

@media (max-width: 780px) {
  .notifications-view__split {
    grid-template-columns: minmax(0, 1fr);
    grid-template-rows: minmax(180px, 0.42fr) minmax(0, 1fr);
  }
}
</style>
