<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { Maximize2, Minimize2, RefreshCw } from "lucide-vue-next";

import type { GatewayConnectionSettings } from "@/domain/gatewayConnection";
import type { ActiveRemotePluginPage } from "@/plugins/desktopPluginContract";
import { useDesktopTheme } from "@/runtime/useDesktopTheme";
import {
  fetchDesktopPluginPage,
  parseDesktopPluginServiceRequest,
  sandboxPluginPageDocument,
  type PluginPageDocument,
} from "@/services/pluginPageService";
import { callPluginService } from "@/services/pluginServiceClient";

const props = defineProps<{
  connection: GatewayConnectionSettings;
  pluginPage: ActiveRemotePluginPage;
}>();

const theme = useDesktopTheme();
const loading = ref(false);
const error = ref("");
const document = ref<PluginPageDocument | null>(null);
const frame = ref<HTMLIFrameElement | null>(null);
const bridgeSession = ref("");
const expanded = ref(false);
const reloadNonce = ref(0);
let pendingRequests = 0;

const frameTitle = computed(
  () =>
    props.pluginPage.page.title ||
    `${props.pluginPage.pluginName} · ${props.pluginPage.page.id}`,
);

const initialTheme = ref(theme.resolved.value);

const srcdoc = computed(() =>
  document.value
    ? sandboxPluginPageDocument(document.value, {
        session: bridgeSession.value,
        theme: initialTheme.value,
      })
    : "",
);

function createSessionToken(): string {
  return Array.from(
    crypto.getRandomValues(new Uint8Array(16)),
    (byte) => byte.toString(16).padStart(2, "0"),
  ).join("");
}

function syncFrameTheme() {
  const target = frame.value?.contentWindow;
  if (!target || !bridgeSession.value) return;
  target.postMessage(
    {
      type: "nahida.plugin.theme",
      session: bridgeSession.value,
      theme: theme.resolved.value,
    },
    "*",
  );
}

watch(() => theme.resolved.value, syncFrameTheme);

watch(
  () => [
    props.pluginPage.pluginId,
    props.pluginPage.page.id,
    props.connection.gatewayWsUrl,
    props.connection.adminBearerToken,
    reloadNonce.value,
  ] as const,
  async (_value, _previous, onCleanup) => {
    const controller = new AbortController();
    onCleanup(() => controller.abort());
    loading.value = true;
    error.value = "";
    document.value = null;
    initialTheme.value = theme.resolved.value;
    bridgeSession.value = createSessionToken();
    try {
      const page = await fetchDesktopPluginPage(
        props.connection,
        props.pluginPage,
        controller.signal,
      );
      if (!controller.signal.aborted) document.value = page;
    } catch (reason) {
      if (!controller.signal.aborted) {
        error.value = reason instanceof Error ? reason.message : String(reason);
      }
    } finally {
      if (!controller.signal.aborted) loading.value = false;
    }
  },
  { immediate: true },
);

async function handleBridgeMessage(event: MessageEvent): Promise<void> {
  const source = frame.value?.contentWindow;
  const owner = document.value?.plugin_id;
  if (!source || event.source !== source || !owner || owner !== props.pluginPage.pluginId) return;
  const request = parseDesktopPluginServiceRequest(
    event.data,
    bridgeSession.value,
  );
  if (!request) return;

  const respond = (result?: unknown, err?: string) => {
    if (frame.value?.contentWindow !== source || request.session !== bridgeSession.value) return;
    source.postMessage(
      {
        type: "nahida.plugin.service.response",
        session: request.session,
        id: request.id,
        result,
        error: err,
      },
      "*",
    );
  };

  if (pendingRequests >= 8) {
    respond(undefined, "并发请求过多，请稍后再试。");
    return;
  }

  pendingRequests += 1;
  try {
    // Host unconditionally scopes service calls to this page's owning plugin.
    const scopedService = `${owner}:${request.service}`;
    const result = await callPluginService(
      scopedService,
      request.operation,
      request.arguments,
    );
    respond(result);
  } catch (reason) {
    respond(undefined, reason instanceof Error ? reason.message : String(reason));
  } finally {
    pendingRequests -= 1;
  }
}

onMounted(() => window.addEventListener("message", handleBridgeMessage));
onUnmounted(() => window.removeEventListener("message", handleBridgeMessage));
</script>

<template>
  <section
    class="panel plugin-page-panel"
    :class="{ 'is-expanded': expanded }"
  >
    <header class="panel__header">
      <div class="plugin-page-panel__title">
        <h2>{{ frameTitle }}</h2>
        <span>{{ props.pluginPage.pluginName }} · 沙箱插件页面</span>
      </div>
      <div class="plugin-page-panel__actions">
        <button
          type="button"
          class="btn-icon btn-icon--square"
          title="重新加载插件页面"
          aria-label="重新加载插件页面"
          :disabled="loading"
          @click="reloadNonce += 1"
        >
          <RefreshCw :size="14" aria-hidden="true" />
        </button>
        <button
          v-if="srcdoc"
          type="button"
          class="btn-icon btn-icon--square"
          :title="expanded ? '还原大小' : '全屏展开'"
          :aria-label="expanded ? '还原插件页面大小' : '展开插件页面'"
          @click="expanded = !expanded"
        >
          <Minimize2 v-if="expanded" :size="14" aria-hidden="true" />
          <Maximize2 v-else :size="14" aria-hidden="true" />
        </button>
      </div>
    </header>
    <div class="plugin-page-panel__body">
      <p v-if="loading" class="plugin-page-panel__status">正在加载插件页面…</p>
      <p v-else-if="error" class="plugin-page-panel__error" role="alert">
        {{ error }}
      </p>
      <iframe
        v-else-if="srcdoc"
        ref="frame"
        :key="bridgeSession"
        class="plugin-page-panel__frame"
        :title="frameTitle"
        :srcdoc="srcdoc"
        sandbox="allow-scripts"
        referrerpolicy="no-referrer"
        @load="syncFrameTheme"
      />
    </div>
  </section>
</template>

<style scoped>
.plugin-page-panel {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-rows: auto minmax(0, 1fr);
}

.plugin-page-panel.is-expanded {
  position: fixed;
  inset: 14px;
  z-index: 45;
  box-shadow: var(--shadow-lg);
}

.plugin-page-panel__title {
  display: grid;
  gap: 2px;
}

.plugin-page-panel__actions {
  display: inline-flex;
  gap: 6px;
}

.plugin-page-panel__body {
  min-height: 360px;
  padding: 12px;
  display: flex;
  flex-direction: column;
}

.plugin-page-panel__frame {
  flex: 1;
  display: block;
  width: 100%;
  min-height: 480px;
  border: 1px solid var(--line);
  border-radius: 10px;
  background: var(--surface);
}

.plugin-page-panel__status,
.plugin-page-panel__error {
  margin: 0;
  color: var(--text-muted);
  font-size: 13px;
}

.plugin-page-panel__error {
  color: var(--danger-text);
}
</style>
