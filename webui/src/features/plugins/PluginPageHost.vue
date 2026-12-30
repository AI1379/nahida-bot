<script setup lang="ts">
import { computed, ref, watch, onMounted, onUnmounted } from "vue";
import { Maximize2, Minimize2 } from "lucide-vue-next";

import { api, toApiError } from "@/api/client";
import type { PluginPageContribution, PluginPageDocument } from "@/api/schemas";
import Button from "@/components/ui/Button.vue";
import { useAppStore } from "@/stores/app";
import { pageBridgeBootstrap, parsePageRequest } from "./pageBridge";

const props = defineProps<{
  pluginId: string;
  pluginName: string;
  page: PluginPageContribution;
}>();

const app = useAppStore();
const loading = ref(false);
const error = ref("");
const document = ref<PluginPageDocument | null>(null);
const frame = ref<HTMLIFrameElement | null>(null);
const bridgeSession = ref("");
const expanded = ref(false);
let pendingRequests = 0;
const frameTitle = computed(
  () => props.page.title || `${props.pluginName} · ${props.page.id}`,
);
const initialTheme = ref(app.resolvedTheme);
const srcdoc = computed(() =>
  document.value
    ? sandboxDocument(document.value, bridgeSession.value, initialTheme.value)
    : "",
);

watch(
  () => [props.pluginId, props.page.id] as const,
  async (_value, _previous, onCleanup) => {
    let active = true;
    onCleanup(() => {
      active = false;
    });
    loading.value = true;
    error.value = "";
    document.value = null;
    initialTheme.value = app.resolvedTheme;
    bridgeSession.value = Array.from(
      crypto.getRandomValues(new Uint8Array(16)),
      (value) => value.toString(16).padStart(2, "0"),
    ).join("");
    try {
      const response = await api.get<PluginPageDocument>(
        `/plugins/${encodeURIComponent(props.pluginId)}/pages/${encodeURIComponent(props.page.id)}`,
      );
      if (!active) return;
      if (response.target !== "webui.admin") {
        throw new Error(`Page target ${response.target} cannot run in WebUI`);
      }
      document.value = response;
    } catch (reason) {
      if (active) error.value = toApiError(reason).detail;
    } finally {
      if (active) loading.value = false;
    }
  },
  { immediate: true },
);

function syncFrameTheme() {
  const target = frame.value?.contentWindow;
  if (!target || !bridgeSession.value) return;
  target.postMessage(
    {
      type: "nahida.plugin.theme",
      session: bridgeSession.value,
      theme: app.resolvedTheme,
    },
    "*",
  );
}

watch(() => app.resolvedTheme, syncFrameTheme);

onMounted(() => window.addEventListener("message", handlePageRequest));
onUnmounted(() => window.removeEventListener("message", handlePageRequest));

async function handlePageRequest(event: MessageEvent): Promise<void> {
  const source = frame.value?.contentWindow;
  if (!source || event.source !== source) return;
  const request = parsePageRequest(event.data, bridgeSession.value);
  if (!request) return;
  const respond = (result?: unknown, error?: string) =>
    source.postMessage(
      {
        type: "nahida.plugin.page.response",
        session: request.session,
        id: request.id,
        result,
        error,
      },
      "*",
    );
  if (pendingRequests >= 8) {
    respond(undefined, "Too many pending page requests");
    return;
  }
  pendingRequests += 1;
  try {
    const result = await api.post(
      `/plugins/${encodeURIComponent(props.pluginId)}/pages/${encodeURIComponent(props.page.id)}/actions`,
      { action: request.action, payload: request.payload },
    );
    respond(result);
  } catch (reason) {
    respond(undefined, toApiError(reason).detail);
  } finally {
    pendingRequests -= 1;
  }
}

function sandboxDocument(
  page: PluginPageDocument,
  session: string,
  theme: "light" | "dark",
): string {
  const context = JSON.stringify({
    version: 1,
    plugin: { id: page.plugin_id, name: page.plugin_name },
    page: { id: page.page_id, target: page.target, title: page.title },
    theme,
  }).replaceAll("<", "\\u003c");
  const encodedSession = JSON.stringify(session).replaceAll("<", "\\u003c");
  const encodedTheme = JSON.stringify(theme);
  const head = `
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'none'; font-src data:; media-src data:; object-src 'none'; base-uri 'none'; form-action 'none'">
    <meta name="referrer" content="no-referrer">
    <script>(()=>{const value=${context};Object.freeze(value.plugin);Object.freeze(value.page);window.__NAHIDA_PLUGIN_CONTEXT__=Object.freeze(value);document.documentElement.dataset.theme=${encodedTheme};const s=${encodedSession};window.addEventListener("message",e=>{if(e.source!==window.parent||!e.data||e.data.type!=="nahida.plugin.theme"||e.data.session!==s)return;if(e.data.theme==="light"||e.data.theme==="dark")document.documentElement.dataset.theme=e.data.theme;});})()<\/script>
    <script>${pageBridgeBootstrap(session)}<\/script>
  `;
  if (/<head(?:\s[^>]*)?>/i.test(page.html)) {
    return page.html.replace(
      /<head(?:\s[^>]*)?>/i,
      (match) => `${match}${head}`,
    );
  }
  return `<!doctype html><html><head>${head}</head><body>${page.html}</body></html>`;
}
</script>

<template>
  <div class="plugin-page-host" :class="{ expanded }">
    <div v-if="srcdoc" class="plugin-page-bar">
      <span class="plugin-page-title">{{ frameTitle }}</span>
      <Button
        size="sm"
        variant="outline"
        :aria-label="expanded ? 'Restore plugin page size' : 'Expand plugin page'"
        @click="expanded = !expanded"
      >
        <Minimize2 v-if="expanded" :size="13" />
        <Maximize2 v-else :size="13" />
        {{ expanded ? "Restore" : "Expand" }}
      </Button>
    </div>
    <p v-if="loading" class="plugin-page-status">Loading plugin page…</p>
    <p v-else-if="error" class="plugin-page-error" role="alert">{{ error }}</p>
    <iframe
      v-else-if="srcdoc"
      ref="frame"
      :key="bridgeSession"
      class="plugin-page-frame"
      :title="frameTitle"
      :srcdoc="srcdoc"
      sandbox="allow-scripts"
      referrerpolicy="no-referrer"
      @load="syncFrameTheme"
    />
  </div>
</template>

<style scoped>
.plugin-page-host {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  min-height: 280px;
}

.plugin-page-host.expanded {
  position: fixed;
  inset: 1rem;
  z-index: 45;
  padding: 0.75rem;
  background: var(--color-card);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  box-shadow: 0 16px 48px oklch(0 0 0 / 0.28);
}

.plugin-page-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
}

.plugin-page-title {
  font-size: 0.75rem;
  font-weight: 600;
  color: var(--color-muted-foreground);
}

.plugin-page-frame {
  display: block;
  width: 100%;
  min-height: 640px;
  border: 1px solid var(--color-border);
  border-radius: 12px;
  background: var(--color-card);
}

.plugin-page-host.expanded .plugin-page-frame {
  flex: 1;
  min-height: 0;
}

.plugin-page-status,
.plugin-page-error {
  color: var(--color-muted-foreground);
}

.plugin-page-error {
  color: var(--color-destructive);
}
</style>
