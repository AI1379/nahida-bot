import { computed, onBeforeUnmount, onMounted, ref, watchEffect } from "vue";

import type { ThemePreference } from "@/domain/config";
import { useDesktopStore } from "@/stores/desktop";

export type ResolvedTheme = "light" | "dark";

const THEME_ORDER: readonly ThemePreference[] = ["system", "light", "dark"];

export function themePreferenceLabel(preference: ThemePreference): string {
  switch (preference) {
    case "light":
      return "浅色主题";
    case "dark":
      return "深色主题";
    default:
      return "跟随系统";
  }
}

export function resolveDesktopTheme(
  preference: ThemePreference,
  prefersDark: boolean,
): ResolvedTheme {
  if (preference === "light" || preference === "dark") return preference;
  return prefersDark ? "dark" : "light";
}

export function nextThemePreference(
  current: ThemePreference,
): ThemePreference {
  const index = THEME_ORDER.indexOf(current);
  return THEME_ORDER[(index + 1) % THEME_ORDER.length] ?? "system";
}

export function useDesktopTheme() {
  const store = useDesktopStore();
  const mediaQuery =
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia("(prefers-color-scheme: dark)")
      : null;
  const systemDark = ref(mediaQuery?.matches ?? false);

  const preference = computed<ThemePreference>(
    () => store.localConfig.themePreference ?? "system",
  );
  const resolved = computed<ResolvedTheme>(() =>
    resolveDesktopTheme(preference.value, systemDark.value),
  );
  const label = computed(() => themePreferenceLabel(preference.value));

  function handleMediaChange(event: MediaQueryListEvent) {
    systemDark.value = event.matches;
  }

  onMounted(() => {
    if (!mediaQuery) return;
    systemDark.value = mediaQuery.matches;
    mediaQuery.addEventListener("change", handleMediaChange);
  });

  onBeforeUnmount(() => {
    mediaQuery?.removeEventListener("change", handleMediaChange);
  });

  watchEffect(() => {
    if (typeof document === "undefined") return;
    document.documentElement.dataset.theme = resolved.value;
    document.documentElement.style.colorScheme = resolved.value;
  });

  function setPreference(next: ThemePreference) {
    store.updateThemePreference(next);
  }

  function cycleTheme() {
    setPreference(nextThemePreference(preference.value));
  }

  return {
    preference,
    resolved,
    label,
    setPreference,
    cycleTheme,
  };
}
