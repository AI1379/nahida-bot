<script setup lang="ts">
import { useRoute, useRouter } from "vue-router";
import { computed } from "vue";
import {
  Wifi,
  WifiOff,
  LogOut,
  Radio,
  Sun,
  Moon,
  Monitor,
} from "lucide-vue-next";
import { useAppStore } from "@/stores/app";
import { useAuthStore } from "@/stores/auth";
import { useBootstrap } from "@/api/queries";
import { api } from "@/api/client";
import { connected, disconnectEventStream } from "@/api/events";

const route = useRoute();
const router = useRouter();
const app = useAppStore();
const auth = useAuthStore();
const { data: bootstrap } = useBootstrap();

const pageTitle = computed(() => {
  const matched = route.matched[route.matched.length - 1];
  return (matched?.meta?.label as string) ?? "Nahida Bot";
});

const authRequired = computed(() => bootstrap.value?.auth.required ?? false);
const connectionOk = computed(() => !authRequired.value || auth.authenticated);

const themeLabel = computed(() => {
  if (app.themePreference === "light") return "Theme: Light (click to switch to Dark)";
  if (app.themePreference === "dark") return "Theme: Dark (click to switch to System)";
  return `Theme: System (${app.resolvedTheme}) (click to switch to Light)`;
});

async function logout() {
  if (bootstrap.value?.auth.mode === "password") {
    try {
      await api.post("/auth/logout");
    } catch {
      /* local auth state is cleared below */
    }
  }
  auth.clear();
  disconnectEventStream();
  if (bootstrap.value?.auth.required) {
    router.push({ path: "/login", query: { redirect: route.fullPath } });
  }
}
</script>

<template>
  <header class="topbar">
    <h1 class="topbar-title">{{ pageTitle }}</h1>
    <div class="topbar-right">
      <span v-if="bootstrap" class="topbar-version">
        {{ bootstrap.version }}
      </span>
      <button
        type="button"
        class="topbar-action"
        :title="themeLabel"
        :aria-label="themeLabel"
        @click="app.cycleTheme()"
      >
        <Sun v-if="app.themePreference === 'light'" :size="14" />
        <Moon v-else-if="app.themePreference === 'dark'" :size="14" />
        <Monitor v-else :size="14" />
      </button>
      <span
        class="topbar-sse"
        :class="connected ? 'on' : 'off'"
        :title="connected ? 'Live updates connected' : 'Live updates disconnected'"
        :aria-label="connected ? 'Live updates connected' : 'Live updates disconnected'"
      >
        <Radio :size="12" />
      </span>
      <span
        class="topbar-status"
        :class="connectionOk ? 'ok' : 'off'"
        :title="authRequired ? (auth.authenticated ? 'Authenticated' : 'Not authenticated') : 'Local access (auth disabled)'"
        :aria-label="authRequired ? (auth.authenticated ? 'Authenticated' : 'Not authenticated') : 'Local access (auth disabled)'"
      >
        <Wifi v-if="connectionOk" :size="14" />
        <WifiOff v-else :size="14" />
      </span>
      <button
        v-if="authRequired && auth.authenticated"
        type="button"
        class="topbar-action"
        title="Logout"
        aria-label="Logout"
        @click="logout"
      >
        <LogOut :size="14" />
      </button>
    </div>
  </header>
</template>

<style scoped>
.topbar {
  height: 44px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 1.5rem;
  border-bottom: 1px solid var(--color-border);
  background: var(--color-card);
  flex-shrink: 0;
}

.topbar-title {
  font-size: 0.875rem;
  font-weight: 600;
  margin: 0;
}

.topbar-right {
  display: flex;
  align-items: center;
  gap: 0.75rem;
}

.topbar-version {
  font-size: 0.75rem;
  color: var(--color-muted-foreground);
}

.topbar-sse {
  display: flex;
  align-items: center;
  transition: color 0.3s;
}

.topbar-sse.on {
  color: var(--color-success);
  filter: drop-shadow(0 0 6px color-mix(in srgb, var(--color-success) 34%, transparent));
}

.topbar-sse.off {
  color: var(--color-muted-foreground);
}

.topbar-status {
  display: flex;
  align-items: center;
}

.topbar-status.ok {
  color: var(--color-success);
  filter: drop-shadow(0 0 6px color-mix(in srgb, var(--color-success) 30%, transparent));
}

.topbar-status.off {
  color: var(--color-destructive);
}

.topbar-action {
  display: flex;
  align-items: center;
  background: none;
  border: none;
  color: var(--color-muted-foreground);
  cursor: pointer;
  padding: 3px;
  border-radius: var(--radius-sm);
}

.topbar-action:hover {
  color: var(--color-foreground);
  background: var(--color-accent);
}
</style>
