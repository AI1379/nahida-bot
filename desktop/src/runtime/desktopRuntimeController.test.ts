import { afterEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { createRenderer, h, ssrContextKey } from "vue";

import type { PetWindowCommand } from "@/domain/desktopWindowProtocol";
import { POMODORO_PLUGIN_ID } from "@/plugins/builtin/pomodoro/manifest";
import type { PomodoroDesktopPluginRuntime } from "@/plugins/builtin/pomodoro/runtime";
import { useDesktopStore } from "@/stores/desktop";
import { useDesktopRuntimeController } from "./desktopRuntimeController";

const bridgeState = vi.hoisted(() => ({
  petCommandHandler: null as ((command: PetWindowCommand) => void) | null,
}));

vi.mock("@/services/desktopWindowBridge", () => ({
  listenForPetCommands: vi.fn(async (handler: (command: PetWindowCommand) => void) => {
    bridgeState.petCommandHandler = handler;
    return () => {
      bridgeState.petCommandHandler = null;
    };
  }),
  publishLipSyncEnergy: vi.fn(async () => {}),
  publishRuntimeSnapshot: vi.fn(async () => {}),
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
});

describe("useDesktopRuntimeController pet commands", () => {
  it("toggles the built-in Pomodoro plugin when receiving toggle_pomodoro from the tray", async () => {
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

    try {
      await vi.waitFor(() => {
        expect(bridgeState.petCommandHandler).not.toBeNull();
      });

      const pomodoroRuntime = controller!.desktopPlugins.getRuntime(
        POMODORO_PLUGIN_ID,
      ) as PomodoroDesktopPluginRuntime;
      expect(pomodoroRuntime.state.value.phase).toBe("idle");

      bridgeState.petCommandHandler!({ type: "toggle_pomodoro" });
      expect(pomodoroRuntime.state.value.phase).toBe("working");
      expect(
        store.pluginSurfaces.some(
          (surface) =>
            surface.ownerPluginId === POMODORO_PLUGIN_ID &&
            surface.id === "timer",
        ),
      ).toBe(true);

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
