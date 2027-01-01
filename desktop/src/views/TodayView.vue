<script setup lang="ts">
import { computed, ref } from "vue";
import {
  ArrowRight,
  Bell,
  BellOff,
  MessageCircle,
  SendHorizontal,
  Sparkles,
} from "lucide-vue-next";

import PluginSurfaceHost from "@/components/PluginSurfaceHost.vue";
import { selectPluginSurfaces } from "@/domain/pluginSurface";
import type { DesktopRuntimeActions } from "@/runtime/desktopRuntimeController";
import { useDesktopStore } from "@/stores/desktop";

const props = defineProps<{
  runtime: DesktopRuntimeActions;
}>();

const emit = defineEmits<{
  openChat: [];
  openNotifications: [];
  openSettings: [];
}>();

const store = useDesktopStore();
const quickMessage = ref("");
const sendingQuick = ref(false);

const todayWidgets = computed(() => props.runtime.desktopPlugins.todayWidgets());
const supersededKeys = computed(() =>
  props.runtime.desktopPlugins.supersededHomeSurfaceKeys(),
);

const visibleHomeSurfaces = computed(() =>
  selectPluginSurfaces(store.pluginSurfaces, "desktop.home").filter(
    (surface) =>
      !supersededKeys.value.has(`${surface.ownerPluginId}:${surface.id}`),
  ),
);

const recentNotifications = computed(() =>
  [...store.readingInbox].reverse().slice(0, 4),
);

const greeting = computed(() => {
  const hour = new Date().getHours();
  if (hour < 6) return "夜深了";
  if (hour < 11) return "早上好";
  if (hour < 14) return "中午好";
  if (hour < 18) return "下午好";
  return "晚上好";
});

const dateLabel = computed(() =>
  new Date().toLocaleDateString("zh-CN", {
    month: "long",
    day: "numeric",
    weekday: "long",
  }),
);

const petIsRetracted = computed(() =>
  ["hidden", "retreating"].includes(store.petRuntime.status),
);

function togglePet() {
  if (petIsRetracted.value) {
    store.requestPetEmerge();
  } else {
    store.requestPetRetreat();
  }
}

async function submitQuickMessage() {
  const trimmed = quickMessage.value.trim();
  if (!trimmed || sendingQuick.value || !store.connected) return;
  sendingQuick.value = true;
  const result = await props.runtime.submitUserMessage(trimmed);
  sendingQuick.value = false;
  if (result.ok) {
    quickMessage.value = "";
    emit("openChat");
  }
}
</script>

<template>
  <section class="today-view" aria-label="今日工作台">
    <header class="today-hero">
      <div class="today-hero__intro">
        <span class="today-hero__date">{{ dateLabel }}</span>
        <h2>{{ greeting }}，今天想先处理什么？</h2>
        <div class="today-hero__meta">
          <span
            class="today-chip"
            :data-tone="store.connected ? 'success' : 'neutral'"
          >
            {{
              store.connected
                ? store.gatewayConnection.mode === "mock"
                  ? "离线体验模式"
                  : "Gateway 在线"
                : "尚未连接 Gateway"
            }}
          </span>
          <span v-if="store.quietMode" class="today-chip" data-tone="warning">
            <BellOff :size="12" aria-hidden="true" />
            勿扰模式开启中
          </span>
        </div>
      </div>

      <div class="today-hero__actions">
        <button type="button" class="btn-ghost" @click="togglePet">
          <Sparkles :size="14" aria-hidden="true" />
          <span>{{ petIsRetracted ? "唤出桌宠" : "收起桌宠" }}</span>
        </button>
        <button type="button" class="btn-primary" @click="emit('openChat')">
          <MessageCircle :size="14" aria-hidden="true" />
          <span>打开对话</span>
        </button>
      </div>
    </header>

    <form class="today-quick-ask" @submit.prevent="submitQuickMessage">
      <input
        v-model="quickMessage"
        type="text"
        :disabled="!store.connected || sendingQuick"
        :placeholder="
          store.connected
            ? '快速给纳西妲发一句话，回车直达对话…'
            : '请先在设置中连接 Gateway 或开启离线体验'
        "
        aria-label="快速向纳西妲发消息"
      />
      <button
        type="submit"
        class="btn-primary"
        :disabled="!store.connected || sendingQuick || !quickMessage.trim()"
      >
        <SendHorizontal :size="14" aria-hidden="true" />
        <span>{{ sendingQuick ? "发送中…" : "发送" }}</span>
      </button>
    </form>

    <div class="today-grid" aria-label="今日插件卡片">
      <div
        v-for="widget in todayWidgets"
        :key="`${widget.ownerPluginId}:${widget.contribution.id}`"
        class="today-grid__slot"
        :class="{ 'today-grid__slot--wide': widget.contribution.size === 'wide' }"
      >
        <component
          :is="widget.contribution.component"
          :host="props.runtime.desktopPlugins"
          :plugin-id="widget.ownerPluginId"
          :runtime="widget.runtime"
        />
      </div>

      <PluginSurfaceHost
        v-if="visibleHomeSurfaces.length"
        class="today-grid__surfaces"
        :surfaces="store.pluginSurfaces"
        :exclude-keys="supersededKeys"
        target="desktop.home"
      />

      <article
        v-if="recentNotifications.length"
        class="today-card today-inbox-card"
        aria-label="最近通知"
      >
        <header class="today-card__header">
          <div class="today-card__title">
            <span class="today-card__icon">
              <Bell :size="16" aria-hidden="true" />
            </span>
            <div>
              <h3>最近通知</h3>
              <p>
                共 {{ store.readingInbox.length }} 条
                <template v-if="store.unreadNotificationCount">
                  · {{ store.unreadNotificationCount }} 条未读
                </template>
              </p>
            </div>
          </div>
          <button
            type="button"
            class="btn-ghost btn-sm"
            @click="emit('openNotifications')"
          >
            <span>全部</span>
            <ArrowRight :size="13" aria-hidden="true" />
          </button>
        </header>

        <ul class="today-inbox-card__list">
          <li v-for="item in recentNotifications" :key="item.id">
            <button
              type="button"
              class="today-inbox-card__row"
              @click="store.openHostReading(item)"
            >
              <strong>{{ item.title || "通知正文" }}</strong>
              <span>{{ item.body.replace(/\s+/g, " ").trim().slice(0, 64) }}</span>
            </button>
          </li>
        </ul>
      </article>

      <article
        v-if="!todayWidgets.length && !visibleHomeSurfaces.length"
        class="today-card today-placeholder-card"
      >
        <header class="today-card__header">
          <div class="today-card__title">
            <span class="today-card__icon">
              <Sparkles :size="16" aria-hidden="true" />
            </span>
            <div>
              <h3>个人插件卡片位</h3>
              <p>待办、早报、日程等插件启用后会自动出现在这里</p>
            </div>
          </div>
        </header>
        <p class="today-placeholder-card__copy">
          {{
            store.connected && store.gatewayConnection.mode === "gateway"
              ? "当前 Gateway 暂无推送到今日工作台的插件卡片。启用 todo、daily-brief 或 calendar 插件后会自动同步。"
              : "连接 Gateway 后，服务端启用的个人事务插件与扩展卡片会统一汇聚到今日画布。"
          }}
        </p>
        <div class="today-placeholder-card__actions">
          <button type="button" class="btn-ghost btn-sm" @click="emit('openSettings')">
            前往设置检查连接
          </button>
        </div>
      </article>
    </div>
  </section>
</template>
