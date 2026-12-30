import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { invoke } from "@tauri-apps/api/core";
import type { PetDisplay } from "@/domain/petDisplays";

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
  PhysicalSize: class {
    width: number;
    height: number;
    constructor(width: number, height: number) {
      this.width = width;
      this.height = height;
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

vi.mock("@tauri-apps/api/window", () => ({
  getCurrentWindow: () => windowMock,
}));

const primary: PetDisplay = {
  id: "left", name: "Primary", scaleFactor: 1, primary: true,
  bounds: { x: 0, y: 0, width: 1920, height: 1080 },
  workArea: { x: 0, y: 0, width: 1920, height: 1080 },
};
const second: PetDisplay = {
  id: "right", name: "Second", scaleFactor: 1.5, primary: false,
  bounds: { x: 1920, y: 0, width: 2560, height: 1600 },
  workArea: { x: 1920, y: 0, width: 2560, height: 1540 },
};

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
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("serializes position writes during a slide", async () => {
    let now = 0;
    vi.spyOn(performance, "now").mockImplementation(() => {
      now += 160;
      return now;
    });
    const controller = new PetWindowController(() => [primary]);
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
    const controller = new PetWindowController(() => [primary]);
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

  it("keeps the native frame on the owner while tucking the content at a seam", async () => {
    const controller = new PetWindowController(() => [primary, second]);
    const hidden = createInitialPetRuntimeState();
    const onOffset = vi.fn();
    controller.onOffset = onOffset;
    controller.schedule(hidden, windowState);
    await vi.waitFor(() => expect(windowMock.show).toHaveBeenCalled());
    expect(windowMock.state.position).toEqual({ x: 1500, y: 460 });
    expect(controller.getLastMetrics()?.position).toEqual({ x: 1878, y: 460 });
    expect(onOffset).toHaveBeenLastCalledWith({ x: 378, y: 0 });
    controller.schedule({ ...hidden, status: "emerged" }, windowState);
    await vi.waitFor(() => expect(onOffset).toHaveBeenLastCalledWith({ x: 0, y: 0 }));
    expect(windowMock.setPosition.mock.calls.every(([point]) => point.x === 1500)).toBe(true);
    controller.dispose();
  });

  it("retains the final physical cursor on immediate release and serializes native moves", async () => {
    const controller = new PetWindowController(() => [primary, second]);
    const runtime = { ...createInitialPetRuntimeState(), status: "emerged" as const };
    controller.schedule(runtime, windowState);
    await vi.waitFor(() => expect(windowMock.show).toHaveBeenCalled());
    controller.beginDrag({ x: 0.5, y: 0.5 });
    controller.dragTo({ x: 1420, y: 360 });
    controller.dragTo({ x: 1850, y: 250 });
    const dropped = controller.endDrag({ x: 2100, y: 770 });
    expect(dropped).toMatchObject({
      bind: true, display: { id: "right" }, placement: { edge: "left", offset: 0.5 },
    });
    await vi.waitFor(() => expect(windowMock.state.position).toEqual({ x: 1920, y: 305 }));
    expect(windowMock.setSize).toHaveBeenLastCalledWith(expect.objectContaining({ width: 630, height: 930 }));
    expect(windowMock.state.maxConcurrentPositions).toBe(1);
    controller.dispose();
  });

  it("temporarily falls back and restores the selected screen and standing position", async () => {
    let screens = [primary, second];
    const controller = new PetWindowController(() => screens);
    const runtime = { ...createInitialPetRuntimeState(), status: "emerged" as const };
    const state = {
      ...windowState, mode: "stand" as const, monitorId: second.id,
      placements: { right: { edge: "top" as const, standingX: 1, offset: null } },
    };
    controller.schedule(runtime, state);
    await vi.waitFor(() => expect(windowMock.state.position).toEqual({ x: 3850, y: 610 }));
    screens = [primary];
    controller.schedule(runtime, state);
    await vi.waitFor(() => expect(windowMock.state.position).toEqual({ x: 750, y: 460 }));
    screens = [primary, second];
    controller.schedule(runtime, state);
    await vi.waitFor(() => expect(windowMock.state.position).toEqual({ x: 3850, y: 610 }));
    expect(state.monitorId).toBe(second.id);
    controller.dispose();
  });

  it("updates a hidden clip when resizing in place", async () => {
    const controller = new PetWindowController(() => [primary]);
    const hidden = createInitialPetRuntimeState();
    controller.schedule(hidden, { ...windowState, y: 0 });
    await vi.waitFor(() => expect(windowMock.show).toHaveBeenCalled());
    controller.schedule(hidden, { ...windowState, height: 720, y: 0 });
    await vi.waitFor(() => expect(invoke).toHaveBeenCalledWith("clip_pet_window_to_rect", {
      left: 378, top: 0, right: 420, bottom: 720,
    }));
    controller.dispose();
  });

  it("drops a superseded update before it can settle", async () => {
    const controller = new PetWindowController(() => [primary]);
    const hidden = createInitialPetRuntimeState();
    const emerging = transitionPetRuntime(hidden, "emerge", "balanced");
    const settled = vi.fn();
    controller.onSlideSettled = settled;

    controller.schedule(emerging, windowState);
    controller.schedule(hidden, windowState);

    await vi.waitFor(() => {
      expect(controller.getLastMetrics()?.position).toEqual({ x: 1878, y: 460 });
    });
    expect(settled).not.toHaveBeenCalled();
    controller.dispose();
  });

  it("skips redundant native resize/style calls when state changes without geometry change", async () => {
    const controller = new PetWindowController(() => [primary]);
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
    const controller = new PetWindowController(() => [primary]);
    const hidden = createInitialPetRuntimeState();
    const peek = transitionPetRuntime(hidden, "peek", "balanced");
    const settled = vi.fn();
    controller.onSlideSettled = settled;

    controller.schedule(hidden, windowState);
    await vi.waitFor(() => {
      expect(controller.getLastMetrics()?.position).toEqual({ x: 1878, y: 460 });
    });

    const offsets = vi.fn();
    controller.onOffset = offsets;
    controller.schedule(peek, windowState);
    await vi.waitFor(() => {
      expect(controller.getLastMetrics()?.position).toEqual({ x: 1794, y: 460 });
    });
    expect(offsets.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(settled).not.toHaveBeenCalled();
    controller.dispose();
  });
});
