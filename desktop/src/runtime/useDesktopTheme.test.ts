import { describe, expect, it } from "vitest";

import {
  nextThemePreference,
  resolveDesktopTheme,
  themePreferenceLabel,
} from "./useDesktopTheme";

describe("useDesktopTheme helpers", () => {
  it("resolves explicit and system themes", () => {
    expect(resolveDesktopTheme("light", true)).toBe("light");
    expect(resolveDesktopTheme("dark", false)).toBe("dark");
    expect(resolveDesktopTheme("system", true)).toBe("dark");
    expect(resolveDesktopTheme("system", false)).toBe("light");
  });

  it("cycles theme preferences predictably", () => {
    expect(nextThemePreference("system")).toBe("light");
    expect(nextThemePreference("light")).toBe("dark");
    expect(nextThemePreference("dark")).toBe("system");
  });

  it("formats Chinese labels for each preference", () => {
    expect(themePreferenceLabel("system")).toBe("跟随系统");
    expect(themePreferenceLabel("light")).toBe("浅色主题");
    expect(themePreferenceLabel("dark")).toBe("深色主题");
  });
});
