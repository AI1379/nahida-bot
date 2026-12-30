import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { invoke } from "@tauri-apps/api/core";
import { PhysicalPosition } from "@tauri-apps/api/dpi";
import { currentMonitor, monitorFromPoint } from "@tauri-apps/api/window";

import { createDefaultLocalDesktopConfig } from "@/domain/config";
import { transitionPetRuntime } from "@/domain/petRuntimeMachine";
import { createInitialPetRuntimeState } from "@/domain/runtime";
import { defaultModelManifest } from "@/config/live2dModelManifests";

const windowMock = vi.hoisted(() => {
  const state = {
    position: { x: 0, y: 0 },
    concurrentPositions: 0,
    maxConcurrentPositions: 0,
  };

  return {
    state,
    setSize: vi.fn(async () => {}),
    setAlwaysOnTop: vi.fn(async () => {}),
    setIgnoreCursorEvents: vi.fn(async () => {}),
    setPosition: vi.fn(async (position: { x: number; y: number }) => {
      state.concurrentPositions += 1;
      state.maxConcurrentPositions = Math.max(
        state.maxConcurrentPositions,
        state.concurrentPositions,
      );
      await Promise.resolve();
      state.position = { x: position.x, y: position.y };
      state.concurrentPositions -= 1;
    }),
    outerPosition: vi.fn(async () => ({ ...state.position })),
    show: vi.fn(async () => {}),
    setFocus: vi.fn(async () => {}),
  };
});

vi.mock("@tauri-apps/api/core", () => ({
  invoke: vi.fn(async () => {}),
  isTauri: () => true,
}));

vi.mock("@tauri-apps/api/dpi", () => ({
  LogicalSize: class {
    readonly width: number;
    readonly height: number;

    constructor(width: number, height: number) {
      this.width = width;
      this.height = height;
    }

    toPhysical(scaleFactor: number) {
      return {
        width: this.width * scaleFactor,
        height: this.height * scaleFactor,
      };
    }
  },
  PhysicalPosition: class {
    readonly x: number;
    readonly y: number;

    constructor(x: number, y: number) {
      this.x = x;
      this.y = y;
    }
  },
}));

vi.mock("@tauri-apps/api/window", () => {
  const display = {
    scaleFactor: 1,
    workArea: {
      position: { x: 0, y: 0 },
      size: { width: 1920, height: 1080 },
    },
  };
  return {
    currentMonitor: vi.fn(async () => display),
    monitorFromPoint: vi.fn(async () => display),
    getCurrentWindow: () => windowMock,
    primaryMonitor: vi.fn(async () => null),
  };
});

import { PetWindowController } from "./petWindowController";

const windowState = createDefaultLocalDesktopConfig(
  defaultModelManifest,
).windowState;

describe("PetWindowController", () => {
  beforeEach(() => {
    windowMock.state.position = { x: 0, y: 0 };
    windowMock.state.concurrentPositions = 0;
    windowMock.state.maxConcurrentPositions = 0;
    vi.clearAllMocks();
    vi.stubGlobal(
      "requestAnimationFrame",
      (callback: FrameRequestCallback) => {
        queueMicrotask(() => callback(performance.now()));
        return 1;
      },
    );
  });

  afterEach(() => {
    vi.mocked(currentMonitor).mockReset();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("serializes position writes during a slide", async () => {
    let now = 0;
    vi.spyOn(performance, "now").mockImplementation(() => {
      now += 160;
      return now;
    });
    const controller = new PetWindowController();
    const emerging = transitionPetRuntime(
      createInitialPetRuntimeState(),
      "emerge",
      "balanced",
    );
    const settled = new Promise<void>((resolve) => {
      controller.onSlideSettled = () => resolve();
    });

    controller.schedule(emerging, windowState);
    await settled;

    expect(windowMock.state.maxConcurrentPositions).toBe(1);
    expect(windowMock.state.position).toEqual({ x: 1500, y: 460 });
    controller.dispose();
  });

  it("restores click-through after show and topmost changes rewrite native styles", async () => {
    const controller = new PetWindowController();
    const hidden = createInitialPetRuntimeState();
    controller.schedule(hidden, windowState);
    await vi.waitFor(() => expect(windowMock.show).toHaveBeenCalled());
    const lastToggle = () => vi.mocked(invoke).mock.invocationCallOrder[
      vi.mocked(invoke).mock.calls.findLastIndex(([cmd]) => cmd === "set_pet_click_through")
    ];
    expect(lastToggle()).toBeGreaterThan(windowMock.show.mock.invocationCallOrder[0]!);
    controller.schedule(hidden, { ...windowState, alwaysOnTop: false });
    await vi.waitFor(() => expect(windowMock.setAlwaysOnTop).toHaveBeenCalledWith(false));
    expect(lastToggle()).toBeGreaterThan(windowMock.setAlwaysOnTop.mock.invocationCallOrder.at(-1)!);
    controller.dispose();
  });

  it("keeps the original monitor when the tucked window mostly overlaps its neighbor", async () => {
    const controller = new PetWindowController();
    const hidden = createInitialPetRuntimeState();
    const original = await currentMonitor();
    controller.schedule(hidden, windowState);
    await vi.waitFor(() => expect(windowMock.show).toHaveBeenCalled());
    vi.mocked(currentMonitor).mockResolvedValueOnce({
      ...original!,
      workArea: { ...original!.workArea, position: new PhysicalPosition(1920, 0) },
    });
    controller.schedule({ ...hidden, status: "emerged" }, windowState);
    await vi.waitFor(() => expect(windowMock.state.position.x).toBe(1500));
    expect(monitorFromPoint).toHaveBeenCalledWith(960, 540);
    controller.dispose();
  });

  it("retains the final drag position on immediate release and serializes native moves", async () => {
    const controller = new PetWindowController();
    const runtime = { ...createInitialPetRuntimeState(), status: "emerged" as const };
    controller.schedule(runtime, windowState);
    await vi.waitFor(() => expect(windowMock.show).toHaveBeenCalled());
    controller.beginDrag();
    controller.dragTo("right", 360);
    controller.dragTo("right", 250);
    const finalAnchor = controller.dragTo("right", 100);
    controller.endDrag();
    expect(finalAnchor).toEqual({ x: null, y: 100 });
    await vi.waitFor(() => expect(windowMock.state.position.y).toBe(100));
    expect(windowMock.state.maxConcurrentPositions).toBe(1);
    controller.dispose();
  });

  it("updates a hidden clip when resizing in place", async () => {
    const controller = new PetWindowController();
    const hidden = createInitialPetRuntimeState();
    controller.schedule(hidden, { ...windowState, y: 0 });
    await vi.waitFor(() => expect(windowMock.show).toHaveBeenCalled());
    controller.schedule(hidden, { ...windowState, height: 720, y: 0 });
    await vi.waitFor(() => expect(invoke).toHaveBeenCalledWith("clip_pet_window_to_rect", {
      left: 0, top: 0, right: 42, bottom: 720,
    }));
    controller.dispose();
  });

  it("drops a superseded update before it can settle", async () => {
    const controller = new PetWindowController();
    const hidden = createInitialPetRuntimeState();
    const emerging = transitionPetRuntime(hidden, "emerge", "balanced");
    const settled = vi.fn();
    controller.onSlideSettled = settled;

    controller.schedule(emerging, windowState);
    controller.schedule(hidden, windowState);

    await vi.waitFor(() => {
      expect(windowMock.state.position).toEqual({ x: 1878, y: 460 });
    });
    expect(settled).not.toHaveBeenCalled();
    controller.dispose();
  });

  it("skips redundant native resize/style calls when state changes without geometry change", async () => {
    const controller = new PetWindowController();
    const emerged = transitionPetRuntime(
      transitionPetRuntime(createInitialPetRuntimeState(), "emerge", "balanced"),
      "emerged",
      "balanced",
    );
    const speaking = transitionPetRuntime(emerged, "speak", "balanced");

    controller.schedule(emerged, windowState);
    await vi.waitFor(() => {
      expect(windowMock.show).toHaveBeenCalledTimes(1);
    });
    expect(windowMock.setSize).toHaveBeenCalledTimes(1);
    expect(windowMock.setAlwaysOnTop).toHaveBeenCalledTimes(1);

    controller.schedule(speaking, windowState);
    await Promise.resolve();
    await Promise.resolve();
    expect(windowMock.setSize).toHaveBeenCalledTimes(1);
    expect(windowMock.setAlwaysOnTop).toHaveBeenCalledTimes(1);
    controller.dispose();
  });

  it("glides smoothly between hidden and peek without firing emerge/retreat settlement", async () => {
    let now = 0;
    vi.spyOn(performance, "now").mockImplementation(() => {
      now += 40;
      return now;
    });
    const controller = new PetWindowController();
    const hidden = createInitialPetRuntimeState();
    const peek = transitionPetRuntime(hidden, "peek", "balanced");
    const settled = vi.fn();
    controller.onSlideSettled = settled;

    controller.schedule(hidden, windowState);
    await vi.waitFor(() => {
      expect(windowMock.state.position).toEqual({ x: 1878, y: 460 });
    });

    windowMock.setPosition.mockClear();
    controller.schedule(peek, windowState);
    await vi.waitFor(() => {
      expect(windowMock.state.position).toEqual({ x: 1794, y: 460 });
    });
    expect(windowMock.setPosition.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(settled).not.toHaveBeenCalled();
    controller.dispose();
  });
});
