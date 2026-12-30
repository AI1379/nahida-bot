import { computed, ref } from "vue";
import { defineStore } from "pinia";

export type ThemePreference = "system" | "light" | "dark";
export type ResolvedTheme = "light" | "dark";

const THEME_STORAGE_KEY = "nahida-webui:theme";

function readStoredTheme(): ThemePreference {
  try {
    const raw = window.localStorage.getItem(THEME_STORAGE_KEY);
    return raw === "light" || raw === "dark" ? raw : "system";
  } catch {
    // Storage can be disabled even when window is available.
    return "system";
  }
}

function systemPrefersDark(): boolean {
  return (
    typeof window !== "undefined"
    && typeof window.matchMedia === "function"
    && window.matchMedia("(prefers-color-scheme: dark)").matches
  );
}

export const useAppStore = defineStore("app", () => {
  const restartRequired = ref(false);
  const lastBackupPath = ref<string | null>(null);
  const themePreference = ref<ThemePreference>(readStoredTheme());
  const systemDark = ref(systemPrefersDark());
  let mediaBound = false;

  const resolvedTheme = computed<ResolvedTheme>(() => {
    if (themePreference.value === "system") {
      return systemDark.value ? "dark" : "light";
    }
    return themePreference.value;
  });

  function applyThemeToDocument() {
    if (typeof document === "undefined") return;
    const root = document.documentElement;
    if (themePreference.value === "system") {
      root.removeAttribute("data-theme");
    } else {
      root.dataset.theme = themePreference.value;
    }
  }

  function initTheme() {
    if (!mediaBound && typeof window !== "undefined" && typeof window.matchMedia === "function") {
      mediaBound = true;
      const mq = window.matchMedia("(prefers-color-scheme: dark)");
      systemDark.value = mq.matches;
      mq.addEventListener("change", (event) => {
        systemDark.value = event.matches;
      });
    }
    applyThemeToDocument();
  }

  function setTheme(next: ThemePreference) {
    themePreference.value = next;
    applyThemeToDocument();
    try {
      if (next === "system") window.localStorage.removeItem(THEME_STORAGE_KEY);
      else window.localStorage.setItem(THEME_STORAGE_KEY, next);
    } catch {
      // Keep the active theme usable for this tab without persistence.
    }
  }

  function cycleTheme() {
    const order: ThemePreference[] = ["system", "light", "dark"];
    const next = order[(order.indexOf(themePreference.value) + 1) % order.length] ?? "system";
    setTheme(next);
  }

  function setRestartRequired(backupPath?: string | null) {
    restartRequired.value = true;
    lastBackupPath.value = backupPath ?? null;
  }

  function dismissRestartRequired() {
    restartRequired.value = false;
  }

  return {
    restartRequired,
    lastBackupPath,
    themePreference,
    resolvedTheme,
    initTheme,
    setTheme,
    cycleTheme,
    setRestartRequired,
    dismissRestartRequired,
  };
});
