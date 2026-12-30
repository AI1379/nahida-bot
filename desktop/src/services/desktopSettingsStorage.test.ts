import { describe, expect, it } from "vitest";

import { availableModelManifests } from "@/config/live2dModelManifests";
import {
  createDefaultLocalDesktopConfig,
  pomodoroDefaults,
} from "@/domain/config";
import { defaultGatewayConnectionSettings } from "@/domain/gatewayConnection";
import { POMODORO_PLUGIN_ID } from "@/plugins/builtin/pomodoro/manifest";
import {
  createPersistedDesktopSettings,
  sanitizeDesktopPluginSettings,
  sanitizeLocalDesktopConfig,
} from "./desktopSettingsStorage";

function defaultLocalConfig() {
  const selected = availableModelManifests[0];
  if (!selected) throw new Error("A Live2D model manifest is required");
  return createDefaultLocalDesktopConfig(selected, availableModelManifests);
}

describe("desktop settings persistence", () => {
  it("round-trips standing positions and validates per-screen data without losing legacy offsets", () => {
    const fallback = defaultLocalConfig();
    const restored = sanitizeLocalDesktopConfig({
      windowState: {
        mode: "stand", monitorId: "offline", y: 180,
        placements: {
          a: { edge: "left", offset: -1, standingX: 0.7 },
          b: { edge: "top", offset: 0.2, standingX: 9 },
          invalid: { edge: "unknown", offset: null },
        },
      },
    }, fallback);
    const saved = createPersistedDesktopSettings(restored, defaultGatewayConnectionSettings, {});
    expect(saved.localConfig.windowState).toMatchObject({ mode: "stand", monitorId: "offline", y: 180 });
    expect(saved.localConfig.windowState.placements).toEqual({
      a: { edge: "left", offset: 0, standingX: 0.7 },
      b: { edge: "top", offset: 0.2, standingX: 1 },
    });
    expect(sanitizeLocalDesktopConfig({ windowState: { edge: "top", x: 120 } }, fallback).windowState)
      .toMatchObject({ mode: "dock", monitorId: null, placements: {}, x: 120, edge: "top" });
  });

  it("never includes credentials in the ordinary settings snapshot", () => {
    const snapshot = createPersistedDesktopSettings(
      defaultLocalConfig(),
      {
        ...defaultGatewayConnectionSettings,
        mode: "gateway",
        nodeToken: "nt_secret.value",
        adminBearerToken: "admin-secret",
      },
      { [POMODORO_PLUGIN_ID]: pomodoroDefaults },
    );

    expect(snapshot.gatewayConnection.nodeToken).toBe("");
    expect(snapshot.gatewayConnection.adminBearerToken).toBe("");
    expect(JSON.stringify(snapshot)).not.toContain("nt_secret.value");
    expect(JSON.stringify(snapshot)).not.toContain("admin-secret");
  });

  it("restores all desktop config categories and rejects unsafe values", () => {
    const fallback = defaultLocalConfig();
    const selectedModelId = fallback.selectedModelId;
    const restored = sanitizeLocalDesktopConfig(
      {
        ...fallback,
        performanceMode: "active",
        motionDataCollectionEnabled: false,
        windowState: {
          ...fallback.windowState,
          width: 99999,
          x: 320,
        },
        modelConfigs: {
          [selectedModelId]: {
            ...fallback.modelConfigs[selectedModelId],
            scale: 1.75,
            offsetX: 28,
            performanceProfile: {
              ...fallback.modelConfigs[selectedModelId]?.performanceProfile,
              intensityScale: 1.35,
            },
          },
        },
        ttsSettings: {
          ...fallback.ttsSettings,
          rate: 1.25,
        },
        petTriggers: {
          ...fallback.petTriggers,
          wakeDistancePx: 140,
          autoRetreatMs: 30000,
        },
      },
      fallback,
    );

    expect(restored.performanceMode).toBe("active");
    expect(restored.motionDataCollectionEnabled).toBe(false);
    expect(restored.windowState.width).toBe(2400);
    expect(restored.windowState.x).toBe(320);
    expect(restored.modelConfigs[selectedModelId]?.scale).toBe(1.75);
    expect(restored.modelConfigs[selectedModelId]?.offsetX).toBe(28);
    expect(
      restored.modelConfigs[selectedModelId]?.performanceProfile.intensityScale,
    ).toBe(1.35);
    expect(restored.ttsSettings.rate).toBe(1.25);
    expect(restored.petTriggers.wakeDistancePx).toBe(140);
    expect(restored.petTriggers.autoRetreatMs).toBe(30000);
  });

  it("migrates legacy pomodoro config into namespaced plugin settings", () => {
    const settings = sanitizeDesktopPluginSettings(
      undefined,
      {},
      {
        pomodoro: {
          ...pomodoroDefaults,
          enabled: true,
          workDurationMinutes: 45,
          dynamicText: true,
          dynamicTextModel: "  zai/glm-5.2  ",
        },
      },
    );

    expect(settings[POMODORO_PLUGIN_ID]).toMatchObject({
      enabled: true,
      workDurationMinutes: 45,
      dynamicText: true,
      dynamicTextModel: "zai/glm-5.2",
    });
  });

  it("keeps fallback coordinates and nested settings for partial snapshots", () => {
    const fallback = defaultLocalConfig();
    fallback.windowState.x = null;
    fallback.ttsSettings.rate = 1.15;

    const restored = sanitizeLocalDesktopConfig({}, fallback);

    expect(restored.windowState.x).toBeNull();
    expect(restored.ttsSettings.rate).toBe(1.15);
    expect(restored.petTriggers).toEqual(fallback.petTriggers);
  });

  it("clamps unsafe pet trigger values and keeps the hysteresis gap", () => {
    const fallback = defaultLocalConfig();
    const restored = sanitizeLocalDesktopConfig(
      {
        petTriggers: {
          wakeDistancePx: 9999,
          hideDistancePx: 10,
          autoRetreatMs: 50,
          chatIdleTimeoutMs: Number.NaN,
        },
      },
      fallback,
    );

    expect(restored.petTriggers.wakeDistancePx).toBe(240);
    expect(restored.petTriggers.hideDistancePx).toBeGreaterThan(
      restored.petTriggers.wakeDistancePx,
    );
    expect(restored.petTriggers.autoRetreatMs).toBe(1000);
    expect(restored.petTriggers.chatIdleTimeoutMs).toBe(
      fallback.petTriggers.chatIdleTimeoutMs,
    );
  });
});
