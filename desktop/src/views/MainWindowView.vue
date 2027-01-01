<script setup lang="ts">
import {
  computed,
  defineAsyncComponent,
  onBeforeUnmount,
  onMounted,
  ref,
  watch,
} from "vue";
import type { UnlistenFn } from "@tauri-apps/api/event";
import {
  Bell,
  BellOff,
  LayoutDashboard,
  MessageCircle,
  Monitor,
  Moon,
  PanelRight,
  Settings,
  Sparkles,
  Sun,
  Wrench,
} from "lucide-vue-next";

import DesktopPluginHeaderHost from "@/components/DesktopPluginHeaderHost.vue";
import DesktopPluginPageHost from "@/components/DesktopPluginPageHost.vue";
import HostReadingDrawer from "@/components/HostReadingDrawer.vue";
import PluginIcon from "@/components/PluginIcon.vue";
import PluginSurfaceHost from "@/components/PluginSurfaceHost.vue";
import { selectPluginSurfaces } from "@/domain/pluginSurface";
import { useDesktopRuntimeController } from "@/runtime/desktopRuntimeController";
import { useDesktopTheme } from "@/runtime/useDesktopTheme";
import {
  subscribeNotificationQuiet,
  useNotificationQuiet,
} from "@/runtime/useNotificationQuiet";
import { listenForMotionPlaybacks } from "@/services/desktopWindowBridge";
import { readRecentMotionPlaybacks } from "@/services/motionPlaybackHistory";
import { useDesktopStore } from "@/stores/desktop";
import NotificationsView from "@/views/NotificationsView.vue";
import OnboardingView from "@/views/OnboardingView.vue";
import PetRuntimeView from "@/views/PetRuntimeView.vue";
import SettingsView from "@/views/SettingsView.vue";
import TodayView from "@/views/TodayView.vue";

const WorkbenchView = defineAsyncComponent(
  () => import("@/views/WorkbenchView.vue"),
);

const store = useDesktopStore();
const runtime = useDesktopRuntimeController(store);
const theme = useDesktopTheme();
const quietControl = useNotificationQuiet();

type CoreView = "today" | "runtime" | "notifications" | "workbench" | "settings";
const activeView = ref<string>("today");
const developerToolsAvailable = import.meta.env.DEV;
const sidebarOpen = ref(true);
let unlistenMotionPlaybacks: UnlistenFn | null = null;
let unsubscribeQuiet: (() => void) | null = null;

const sidebarSurfaces = computed(() =>
  selectPluginSurfaces(store.pluginSurfaces, "desktop.sidebar"),
);

const pluginWorkspacePages = computed(() =>
  runtime.desktopPlugins.workspacePages(),
);

const remoteDesktopPages = computed(() =>
  runtime.desktopPlugins.runtimePages("desktop.main"),
);

function pluginPageViewId(ownerPluginId: string, pageId: string): string {
  return `plugin:${ownerPluginId}:${pageId}`;
}

function remotePageViewId(pluginId: string, pageId: string): string {
  return `remote-page:${pluginId}:${pageId}`;
}

const activePluginWorkspacePage = computed(() =>
  pluginWorkspacePages.value.find(
    (item) =>
      pluginPageViewId(item.ownerPluginId, item.contribution.id) ===
      activeView.value,
  ) ?? null,
);

const activeRemoteDesktopPage = computed(() =>
  remoteDesktopPages.value.find(
    (item) => remotePageViewId(item.pluginId, item.page.id) === activeView.value,
  ) ?? null,
);

watch([pluginWorkspacePages, remoteDesktopPages], ([pages, remotes]) => {
  if (activeView.value.startsWith("plugin:")) {
    const stillExists = pages.some(
      (item) =>
        pluginPageViewId(item.ownerPluginId, item.contribution.id) ===
        activeView.value,
    );
    if (!stillExists) activeView.value = "today";
  } else if (activeView.value.startsWith("remote-page:")) {
    const stillExists = remotes.some(
      (item) =>
        remotePageViewId(item.pluginId, item.page.id) === activeView.value,
    );
    if (!stillExists) activeView.value = "today";
  }
});

const needsOnboarding = computed(
  () =>
    !store.connected &&
    store.gatewayConnection.mode === "gateway" &&
    !store.gatewayConnection.nodeToken,
);

const petIsRetracted = computed(() =>
  ["hidden", "retreating"].includes(store.petRuntime.status),
);

const connectionStatusLabel = computed(() => {
  if (store.connected) {
    return store.gatewayConnection.mode === "mock" ? "离线体验" : "已连接";
  }
  if (store.gatewayConnectionStatus === "connecting") return "连接中";
  if (store.gatewayConnectionStatus === "auth-required") return "待配对";
  if (store.gatewayConnectionError) return "连接异常";
  return "未连接";
});

const connectionStatusState = computed(() => {
  if (store.connected) return "connected";
  if (store.gatewayConnectionStatus === "connecting") return "connecting";
  if (store.gatewayConnectionError) return "error";
  return "offline";
});

function selectCoreView(view: CoreView) {
  activeView.value = view;
}

function togglePet() {
  if (petIsRetracted.value) {
    store.requestPetEmerge();
  } else {
    store.requestPetRetreat();
  }
}

function toggleQuietMode() {
  if (quietControl.inTauri) {
    if (quietControl.quiet.value === null) {
      void quietControl.refresh();
    } else {
      void quietControl.toggle();
    }
    return;
  }
  store.setQuietMode(!store.quietMode);
}

onMounted(async () => {
  unsubscribeQuiet = subscribeNotificationQuiet((quiet) => {
    quietControl.quiet.value = quiet;
    store.setQuietMode(quiet);
  });
  void quietControl.refresh();
  unlistenMotionPlaybacks = await listenForMotionPlaybacks((playback) => {
    store.rememberMotionPlayback(playback);
  });
  try {
    store.mergeRecentMotionPlaybackHistory(await readRecentMotionPlaybacks());
  } catch {
    // Feedback remains available for new in-session playbacks.
  }
});

onBeforeUnmount(() => {
  unsubscribeQuiet?.();
  unlistenMotionPlaybacks?.();
});
</script>

<template>
  <main class="desktop-shell">
    <header class="app-topbar">
      <div class="app-topbar__left">
        <div class="app-brand" aria-label="Nahida Desktop">
          <span class="app-brand__mark" aria-hidden="true">
            <Sparkles :size="15" />
          </span>
          <strong class="app-brand__name">Nahida</strong>
        </div>

        <nav class="app-nav" role="tablist" aria-label="桌面端页面">
          <button
            type="button"
            role="tab"
            class="app-nav__tab"
            :aria-selected="activeView === 'today'"
            :class="{ 'is-active': activeView === 'today' }"
            @click="selectCoreView('today')"
          >
            <LayoutDashboard :size="15" aria-hidden="true" />
            <span>今日</span>
          </button>

          <button
            type="button"
            role="tab"
            class="app-nav__tab"
            :aria-selected="activeView === 'runtime'"
            :class="{ 'is-active': activeView === 'runtime' }"
            @click="selectCoreView('runtime')"
          >
            <MessageCircle :size="15" aria-hidden="true" />
            <span>对话</span>
          </button>

          <button
            v-for="page in pluginWorkspacePages"
            :key="pluginPageViewId(page.ownerPluginId, page.contribution.id)"
            type="button"
            role="tab"
            class="app-nav__tab"
            :aria-selected="
              activeView === pluginPageViewId(page.ownerPluginId, page.contribution.id)
            "
            :class="{
              'is-active':
                activeView === pluginPageViewId(page.ownerPluginId, page.contribution.id),
            }"
            @click="
              activeView = pluginPageViewId(page.ownerPluginId, page.contribution.id)
            "
          >
            <PluginIcon :name="page.contribution.icon" :size="15" />
            <span>{{ page.contribution.label }}</span>
          </button>

          <button
            v-for="remotePage in remoteDesktopPages"
            :key="remotePageViewId(remotePage.pluginId, remotePage.page.id)"
            type="button"
            role="tab"
            class="app-nav__tab"
            :aria-selected="
              activeView === remotePageViewId(remotePage.pluginId, remotePage.page.id)
            "
            :class="{
              'is-active':
                activeView === remotePageViewId(remotePage.pluginId, remotePage.page.id),
            }"
            @click="
              activeView = remotePageViewId(remotePage.pluginId, remotePage.page.id)
            "
          >
            <PluginIcon name="puzzle" :size="15" />
            <span>{{ remotePage.page.title || remotePage.pluginName }}</span>
          </button>

          <button
            type="button"
            role="tab"
            class="app-nav__tab"
            :aria-selected="activeView === 'notifications'"
            :class="{ 'is-active': activeView === 'notifications' }"
            @click="selectCoreView('notifications')"
          >
            <Bell :size="15" aria-hidden="true" />
            <span>通知</span>
            <span
              v-if="store.unreadNotificationCount"
              class="app-nav__badge"
              :aria-label="`${store.unreadNotificationCount} 条未读`"
            >
              {{ store.unreadNotificationCount > 99 ? "99+" : store.unreadNotificationCount }}
            </span>
          </button>

          <button
            type="button"
            role="tab"
            class="app-nav__tab"
            :aria-selected="activeView === 'settings'"
            :class="{ 'is-active': activeView === 'settings' }"
            @click="selectCoreView('settings')"
          >
            <Settings :size="15" aria-hidden="true" />
            <span>设置</span>
          </button>

          <button
            v-if="developerToolsAvailable"
            type="button"
            role="tab"
            class="app-nav__tab"
            :aria-selected="activeView === 'workbench'"
            :class="{ 'is-active': activeView === 'workbench' }"
            @click="selectCoreView('workbench')"
          >
            <Wrench :size="15" aria-hidden="true" />
            <span>开发</span>
          </button>
        </nav>
      </div>

      <div class="app-topbar__right">
        <DesktopPluginHeaderHost :host="runtime.desktopPlugins" />

        <button
          type="button"
          class="btn-icon btn-icon--square"
          :class="{ 'is-active-warn': store.quietMode }"
          :title="store.quietMode ? '通知勿扰已开启（点击关闭）' : '开启通知勿扰'"
          :aria-label="store.quietMode ? '关闭通知勿扰' : '开启通知勿扰'"
          :aria-pressed="store.quietMode"
          @click="toggleQuietMode"
        >
          <BellOff v-if="store.quietMode" :size="15" aria-hidden="true" />
          <Bell v-else :size="15" aria-hidden="true" />
        </button>

        <button
          type="button"
          class="btn-icon btn-icon--square"
          :title="`外观：${theme.label.value}（点击切换）`"
          :aria-label="`切换主题，当前为${theme.label.value}`"
          @click="theme.cycleTheme()"
        >
          <Sun v-if="theme.preference.value === 'light'" :size="15" aria-hidden="true" />
          <Moon v-else-if="theme.preference.value === 'dark'" :size="15" aria-hidden="true" />
          <Monitor v-else :size="15" aria-hidden="true" />
        </button>

        <button
          type="button"
          class="btn-icon"
          :title="petIsRetracted ? '唤出桌面宠物' : '收起桌面宠物'"
          @click="togglePet"
        >
          <Sparkles :size="14" aria-hidden="true" />
          <span class="app-topbar__pet-label">
            {{ petIsRetracted ? "唤出桌宠" : "收起桌宠" }}
          </span>
        </button>

        <button
          v-if="sidebarSurfaces.length"
          type="button"
          class="btn-icon"
          :aria-expanded="sidebarOpen"
          aria-controls="desktop-plugin-sidebar"
          title="切换插件侧栏"
          @click="sidebarOpen = !sidebarOpen"
        >
          <PanelRight :size="14" aria-hidden="true" />
          <span>{{ sidebarSurfaces.length }}</span>
        </button>

        <button
          type="button"
          class="status-pill status-pill--button"
          :data-state="connectionStatusState"
          title="查看连接状态与 Gateway 设置"
          @click="selectCoreView('settings')"
        >
          <span class="status-pill__dot" aria-hidden="true" />
          <span>{{ connectionStatusLabel }}</span>
        </button>
      </div>
    </header>

    <div
      class="desktop-shell__body"
      :data-sidebar="sidebarSurfaces.length && sidebarOpen ? 'open' : 'closed'"
    >
      <div class="desktop-shell__content">
        <OnboardingView
          v-if="(activeView === 'today' || activeView === 'runtime') && needsOnboarding"
          @open-settings="selectCoreView('settings')"
          @use-offline-demo="runtime.connectMockBackend()"
        />
        <TodayView
          v-else-if="activeView === 'today'"
          :runtime="runtime"
          @open-chat="selectCoreView('runtime')"
          @open-notifications="selectCoreView('notifications')"
          @open-settings="selectCoreView('settings')"
        />
        <PetRuntimeView
          v-else-if="activeView === 'runtime'"
          :runtime="runtime"
        />
        <component
          :is="activePluginWorkspacePage.contribution.component"
          v-else-if="activePluginWorkspacePage"
          :host="runtime.desktopPlugins"
          :plugin-id="activePluginWorkspacePage.ownerPluginId"
          :runtime="activePluginWorkspacePage.runtime"
        />
        <DesktopPluginPageHost
          v-else-if="activeRemoteDesktopPage"
          :connection="store.gatewayConnection"
          :plugin-page="activeRemoteDesktopPage"
        />
        <NotificationsView
          v-else-if="activeView === 'notifications'"
          :runtime="runtime"
        />
        <WorkbenchView
          v-else-if="activeView === 'workbench'"
          :runtime="runtime"
        />
        <SettingsView v-else :runtime="runtime" />
      </div>

      <aside
        v-if="sidebarSurfaces.length && sidebarOpen"
        id="desktop-plugin-sidebar"
        class="desktop-plugin-sidebar"
        aria-label="插件侧栏"
      >
        <header class="desktop-plugin-sidebar__header">
          <div>
            <strong>插件面板</strong>
            <span>{{ sidebarSurfaces.length }} 个组件</span>
          </div>
          <button
            type="button"
            class="btn-ghost btn-sm"
            aria-label="收起插件侧栏"
            @click="sidebarOpen = false"
          >
            收起
          </button>
        </header>
        <PluginSurfaceHost
          class="desktop-plugin-sidebar__surfaces"
          :surfaces="store.pluginSurfaces"
          target="desktop.sidebar"
        />
      </aside>
    </div>

    <HostReadingDrawer
      v-if="store.hostReadingNotification"
      :notification="store.hostReadingNotification"
      can-send-to-pet
      @close="store.closeHostReading()"
      @send-to-pet="
        store.openReadingBubble($event);
        store.closeHostReading();
      "
    />
  </main>
</template>
