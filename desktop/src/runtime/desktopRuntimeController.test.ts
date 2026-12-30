import { afterEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { createRenderer, h, nextTick, ssrContextKey } from "vue";
import { planFromText } from "@/domain/displayPlan";

import type { PetWindowCommand } from "@/domain/desktopWindowProtocol";
import { POMODORO_PLUGIN_ID } from "@/plugins/builtin/pomodoro/manifest";
import type { PomodoroDesktopPluginRuntime } from "@/plugins/builtin/pomodoro/runtime";
import { useDesktopStore } from "@/stores/desktop";
import { useDesktopRuntimeController } from "./desktopRuntimeController";

const bridgeState = vi.hoisted(() => ({
  petCommandHandler: null as ((command: PetWindowCommand) => void) | null,
  publishRuntimeSnapshot: vi.fn(async () => {}),
  publishPluginSurfaces: vi.fn(async () => {}),
}));

vi.mock("@/services/desktopWindowBridge", () => ({
  listenForPetCommands: vi.fn(async (handler: (command: PetWindowCommand) => void) => {
    bridgeState.petCommandHandler = handler;
    return () => {
      bridgeState.petCommandHandler = null;
    };
  }),
  publishLipSyncEnergy: vi.fn(async () => {}),
  publishRuntimeSnapshot: bridgeState.publishRuntimeSnapshot,
  publishPluginSurfaces: bridgeState.publishPluginSurfaces,
}));

interface HostNode {
  children: HostNode[];
  parent?: HostNode;
}

const hostRenderer = createRenderer<HostNode, HostNode>({
  createElement: () => ({ children: [] }),
  createText: () => ({ children: [] }),
  createComment: () => ({ children: [] }),
  setText: () => {},
  setElementText: () => {},
  patchProp: () => {},
  insert(node, parent) {
    node.parent = parent;
    parent.children.push(node);
  },
  remove(node) {
    if (node.parent) {
      node.parent.children = node.parent.children.filter((child) => child !== node);
    }
  },
  parentNode: (node) => node.parent ?? null,
  nextSibling: () => null,
});

afterEach(() => {
  vi.useRealTimers();
  bridgeState.petCommandHandler = null;
  bridgeState.publishRuntimeSnapshot.mockClear();
  bridgeState.publishPluginSurfaces.mockClear();
});

describe("useDesktopRuntimeController pet commands", () => {
  function mountRuntime() {
    vi.useFakeTimers();
    const pinia = createPinia();
    setActivePinia(pinia);
    const store = useDesktopStore();
    store.updateGatewayConnection({ mode: "mock" });

    let controller: ReturnType<typeof useDesktopRuntimeController> | null = null;
    const noopEventSource = {
      start: vi.fn(),
      stop: vi.fn(),
      submitUserMessage: vi.fn(async () => ({
        ok: true as const,
        sessionId: "test-session",
      })),
      submitMockLlmResult: vi.fn(),
    };

    const app = hostRenderer.createApp({
      setup() {
        controller = useDesktopRuntimeController(store, noopEventSource);
        return () => h("div");
      },
    });
    app.use(pinia);
    app.provide(ssrContextKey, { modules: new Set() });
    app.mount({ children: [] });
    return { app, store, controller: controller! };
  }

  it("leaves the next turn's thinking face and new bubble intact when recovery timers expire", async () => {
    const { app, store } = mountRuntime();
    try {
      store.requestPetEmerge();
      store.completePetEmerge();
      store.applyDesktopEvent({
        type: "message.completed", source: "local", sessionId: "test-session",
        at: new Date().toISOString(), displayPlan: planFromText("ok", "happy"),
      });
      await vi.advanceTimersByTimeAsync(2000);
      expect(store.activePresentation).toBeNull();
      expect(store.petRuntime.bubbleText).toBe("ok");
      store.applyDesktopEvent({
        type: "message.started", source: "local", sessionId: "test-session",
        at: new Date().toISOString(),
      });
      store.syncPetRuntime({ bubbleText: "new notice" });
      await vi.advanceTimersByTimeAsync(3500);
      expect(store.petRuntime.expressionKey).toBe("thinking");
      expect(store.petRuntime.bubbleText).toBe("new notice");
    } finally {
      app.unmount();
    }
  });

  it("does not count subtitle cleanup as fresh pointer or chat activity", async () => {
    const { app, store } = mountRuntime();
    try {
      store.requestPetEmerge();
      store.completePetEmerge();
      store.syncPetRuntime({ bubbleText: "ok" });
      await nextTick();
      await vi.advanceTimersByTimeAsync(1000);
      store.clearLingeringSubtitle();
      await nextTick();
      await vi.advanceTimersByTimeAsync(store.localConfig.petTriggers.autoRetreatMs - 1000);
      expect(store.petRuntime.status).toBe("retreating");
    } finally {
      app.unmount();
    }
  });

  it("toggles the built-in Pomodoro plugin when receiving toggle_pomodoro from the tray", async () => {
    const { app, store, controller } = mountRuntime();
    try {
      await vi.waitFor(() => {
        expect(bridgeState.petCommandHandler).not.toBeNull();
      });

      const pomodoroRuntime = controller.desktopPlugins.getRuntime(
        POMODORO_PLUGIN_ID,
      ) as PomodoroDesktopPluginRuntime;
      expect(pomodoroRuntime.state.value.phase).toBe("idle");

      bridgeState.publishRuntimeSnapshot.mockClear();
      bridgeState.publishPluginSurfaces.mockClear();
      bridgeState.petCommandHandler!({ type: "toggle_pomodoro" });
      expect(pomodoroRuntime.state.value.phase).toBe("working");
      expect(
        store.pluginSurfaces.some(
          (surface) =>
            surface.ownerPluginId === POMODORO_PLUGIN_ID &&
            surface.id === "timer",
        ),
      ).toBe(true);
      await nextTick();
      expect(bridgeState.publishPluginSurfaces).toHaveBeenCalled();
      expect(bridgeState.publishRuntimeSnapshot).not.toHaveBeenCalled();
      bridgeState.petCommandHandler!({ type: "request_state" });
      expect(bridgeState.publishRuntimeSnapshot).toHaveBeenCalledWith(
        expect.objectContaining({ pluginSurfaces: store.pluginSurfaces }),
      );

      // Persisting a dragged pet anchor updates windowState without losing size.
      bridgeState.petCommandHandler!({
        type: "update_window_anchor",
        x: null,
        y: 180,
      });
      expect(store.localConfig.windowState.y).toBe(180);

      bridgeState.petCommandHandler!({ type: "toggle_pomodoro" });
      expect(pomodoroRuntime.state.value.phase).toBe("idle");
      expect(
        store.pluginSurfaces.some(
          (surface) =>
            surface.ownerPluginId === POMODORO_PLUGIN_ID &&
            surface.id === "timer",
        ),
      ).toBe(false);
    } finally {
      app.unmount();
    }
  });
});
