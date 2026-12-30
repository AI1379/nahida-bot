import { afterEach, describe, expect, it, vi } from "vitest";
import { Point } from "@pixi/math";
import { Live2DModel } from "pixi-live2d-display/cubism4";
import {
  createNormalizedPoseFrame,
  type NormalizedMotionClip,
} from "@/domain/normalizedPose";
import type { Live2DModelManifest } from "@/domain/live2d";
import { WebLive2DRenderer } from "./live2dRenderer";

const tickerMock = vi.hoisted(() => ({
  listeners: new Set<() => void>(),
  deltaMS: 16.67,
  started: true,
  maxFPS: 60,
}));

vi.mock("pixi.js", () => ({
  get Point() { return Point; },
  Ticker: {},
  Application: class {
    view = {
      className: "",
      getBoundingClientRect: () => ({
        left: 0,
        top: 0,
        width: 420,
        height: 620,
      }),
    };
    ticker = {
      get started() {
        return tickerMock.started;
      },
      set started(value: boolean) {
        tickerMock.started = value;
      },
      get maxFPS() {
        return tickerMock.maxFPS;
      },
      set maxFPS(value: number) {
        tickerMock.maxFPS = value;
      },
      get deltaMS() {
        return tickerMock.deltaMS;
      },
      start() {
        tickerMock.started = true;
      },
      stop() {
        tickerMock.started = false;
      },
      add(cb: () => void) {
        tickerMock.listeners.add(cb);
      },
      remove(cb: () => void) {
        tickerMock.listeners.delete(cb);
      },
    };
    stage = { addChild() {} };
    renderer = { resize() {} };
    destroy() {}
  },
}));
vi.mock("pixi-live2d-display/cubism4", () => ({
  Live2DModel: { from: vi.fn(), registerTicker: vi.fn() },
}));

const manifest: Live2DModelManifest = {
  id: "test",
  name: "test",
  entry: "/test.model3.json",
  source: "bundled",
  motionMap: {},
  emotionMap: {},
  lipSync: { enabled: true, parameterIds: ["ParamMouthOpenY", "ParamMouthForm"] },
  layout: { scale: 1, offsetX: 0, offsetY: 0, edgeExposedPx: 42 },
};

async function setup() {
  let now = 0;
  tickerMock.listeners.clear();
  tickerMock.deltaMS = 16.67;
  tickerMock.started = true;
  tickerMock.maxFPS = 60;
  vi.spyOn(performance, "now").mockImplementation(() => now);
  vi.stubGlobal("window", { Live2DCubismCore: {}, devicePixelRatio: 1 });
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    },
  );
  const values = [0, 0, 0, 0];
  const coreModel = {
    _parameterIds: [
      "ParamAngleX",
      "ParamAngleY",
      "ParamMouthOpenY",
      "ParamMouthForm",
    ],
    getParameterValueByIndex: (index: number) => values[index],
    getParameterDefaultValue: () => 0,
    getParameterMinimumValue: (index: number) => (index === 2 ? 0 : -30),
    getParameterMaximumValue: (index: number) => (index === 2 ? 1 : 30),
    setParameterValueByIndex: (index: number, value: number) => {
      values[index] = value;
    },
  };
  const breathParams = [
    { parameterId: "ParamAngleX", peak: 15, weight: 0.5 },
    { parameterId: "ParamAngleY", peak: 8, weight: 0.5 },
  ];
  const focusCalls: Array<[number, number]> = [];
  const hooks = new Map<string, Set<() => void>>();
  const resetExpression = vi.fn();
  const internalModel = {
    coreModel,
    breath: { getParameters: () => breathParams },
    focusController: {
      focus: (x: number, y: number) => focusCalls.push([x, y]),
    },
    motionManager: {
      loadMotion: vi.fn(async () => undefined),
      expressionManager: { resetExpression },
    },
    on(event: string, callback: () => void) {
      if (!hooks.has(event)) hooks.set(event, new Set());
      hooks.get(event)!.add(callback);
    },
    off(event: string, callback: () => void) {
      hooks.get(event)?.delete(callback);
    },
  };
  const updateCalls: number[] = [];
  const model = {
    internalModel,
    anchor: { set() {} },
    scale: { set() {} },
    position: { set() {} },
    width: 400,
    height: 600,
    update: vi.fn((dt: number) => updateCalls.push(dt)),
    destroy: vi.fn(),
    motion: vi.fn(async () => false),
  };
  vi.mocked(Live2DModel.from).mockResolvedValue(model as never);
  const host = {
    appendChild() {},
    clientWidth: 420,
    clientHeight: 620,
  } as unknown as HTMLElement;
  const renderer = new WebLive2DRenderer(host);
  await renderer.loadModel(manifest);
  return {
    renderer,
    values,
    hooks,
    model,
    breathParams,
    focusCalls,
    updateCalls,
    resetExpression,
    stepAppTicker(deltaMS: number) {
      tickerMock.deltaMS = deltaMS;
      tickerMock.listeners.forEach((cb) => cb());
    },
    tick(atMs: number, expressionMouthForm?: number) {
      now = atMs;
      hooks.get("afterMotionUpdate")?.forEach((callback) => callback());
      if (expressionMouthForm !== undefined) values[3] = expressionMouthForm;
      hooks.get("beforeModelUpdate")?.forEach((callback) => callback());
    },
  };
}

function clip(
  channel: "headYaw" | "headPitch",
  id: string = channel,
): NormalizedMotionClip {
  return {
    id,
    intentId: channel,
    durationMs: 1000,
    loopable: false,
    restoreAtEnd: true,
    channels: [channel],
    frames: [
      createNormalizedPoseFrame(0),
      createNormalizedPoseFrame(500, { [channel]: 0.5 }),
      createNormalizedPoseFrame(1000),
    ],
  };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("WebLive2DRenderer", () => {
  it("passes a Pixi point to the SDK when testing the model silhouette", async () => {
    const { renderer, model } = await setup();
    Object.assign(model.internalModel, {
      pixelsPerUnit: 100, originalWidth: 420, originalHeight: 620,
    });
    Object.assign(model.internalModel.coreModel, {
      getDrawableCount: () => 1,
      getDrawableVertexPositions: () => [-1, 1, 1, 1, -1, -1, 1, -1],
    });
    // pixi-live2d-display defaults its output to a clone of the input.
    Object.assign(model, {
      toModelPosition: (point: Point, result = point.clone()) => result,
    });
    expect(renderer.hitTestClientPoint(210, 215)).toBe(true);
    expect(renderer.hitTestClientPoint(10, 215)).toBe(false);
    renderer.dispose();
  });

  it("keeps audio samples out of the base pose and resets their ownership for system speech", async () => {
    const { renderer, values, tick } = await setup();
    renderer.setFpsMode("speaking");
    renderer.setLipSync(0.8);
    renderer.setLipSync(0.8);
    expect(values[3]).toBe(0);
    tick(100, 0.4);
    expect(values[3]).toBeCloseTo(0.6);
    renderer.setLipSync(0);
    renderer.setSpeechContext("好", 1800);
    tick(600, 0);
    expect(values[2]).toBeGreaterThan(0.35);
    renderer.dispose();
  });

  it("drives model updates from app ticker with clamped dt after resume from suspend", async () => {
    const { renderer, updateCalls, stepAppTicker } = await setup();
    expect(Live2DModel.from).toHaveBeenCalledWith(
      manifest.entry,
      expect.objectContaining({ autoUpdate: false, autoInteract: false }),
    );

    // Normal spikes clamp to maxFrameDeltaMs (50ms).
    stepAppTicker(450);
    expect(updateCalls.at(-1)).toBe(50);

    // Resuming after a long suspend uses a calm 16.67ms first step.
    renderer.setFpsMode("suspended");
    expect(tickerMock.started).toBe(false);
    renderer.setFpsMode("idle");
    expect(tickerMock.started).toBe(true);
    stepAppTicker(120_000);
    expect(updateCalls.at(-1)).toBeCloseTo(16.67);

    renderer.dispose();
    expect(tickerMock.listeners.size).toBe(0);
  });

  it("tames SDK natural breath, yields owned gesture channels, and preserves expressions", async () => {
    const { renderer, values, breathParams, tick, hooks } = await setup();
    // Wild ±15° SDK defaults are tamed on load.
    expect(breathParams[0]!.peak).toBeLessThan(5);
    expect(breathParams[1]!.peak).toBeLessThan(3);

    renderer.playNormalizedMotion(clip("headYaw", "gesture:shake"));
    // Expression sets ParamMouthForm = 0.5 between afterMotionUpdate and beforeModelUpdate.
    tick(500, 0.5);
    expect(values[0]).toBe(15);
    // Breath yields on owned headYaw while remaining active on unowned headPitch.
    expect(breathParams[0]!.weight).toBe(0);
    expect(breathParams[1]!.weight).toBe(0.5);
    // Expression mouth form is preserved instead of overwritten.
    expect(values[3]).toBeCloseTo(0.5);

    renderer.dispose();
    expect([...hooks.values()].every((callbacks) => callbacks.size === 0)).toBe(
      true,
    );
  });

  it("anchors restored poses to neutral default instead of mid-sway drift", async () => {
    const { renderer, values, tick } = await setup();
    // Simulate mid-breath sway before gesture begins.
    values[0] = 11;
    renderer.playNormalizedMotion(clip("headYaw", "gesture:nod"));
    tick(1000);
    expect(values[0]).toBe(0);
    renderer.dispose();
  });

  it("returns omitted channels smoothly to their root pose across a motion switch", async () => {
    const { renderer, values, tick } = await setup();
    renderer.playNormalizedMotion(clip("headYaw", "gesture:a"));
    tick(500);
    expect(values[0]).toBe(15);
    renderer.playNormalizedMotion(clip("headPitch", "gesture:b"));
    tick(590);
    expect(values[0]).toBeCloseTo(7.5);
    // Clearing again must not restart an already pending release.
    renderer.clearRuntimeMotion();
    tick(680);
    expect(values[0]).toBe(0);
    renderer.dispose();
  });

  it("decays external lip sync smoothly to silence instead of falling back to fake flapping", async () => {
    const { renderer, values, tick } = await setup();
    renderer.setFpsMode("speaking");
    renderer.setLipSync(0.8);
    tick(100);
    expect(values[2]).toBeCloseTo(0.8);

    // Silence gap longer than externalSilenceAfterMs decays cleanly toward 0.
    tick(400);
    tick(500);
    tick(650);
    expect(values[2]).toBeLessThan(0.2);
    renderer.dispose();
  });

  it("maps soft gaze targets to focusController and attenuates during gestures", async () => {
    const { renderer, focusCalls, tick } = await setup();
    renderer.setGazeTarget(1, 0.5);
    tick(100);
    const idleFocus = focusCalls.at(-1)!;
    expect(idleFocus[0]).toBeCloseTo(0.3);
    expect(idleFocus[1]).toBeGreaterThan(0);

    renderer.playNormalizedMotion(clip("headYaw", "gesture:turn"));
    tick(200);
    const gestureFocus = focusCalls.at(-1)!;
    expect(gestureFocus[0]).toBeLessThan(idleFocus[0]);
    renderer.dispose();
  });

  it("distinguishes a repeated expression from a missing one and allows replay after reset", async () => {
    const { renderer, model } = await setup();
    const manager = Object.assign(model.internalModel.motionManager.expressionManager, {
      getExpressionIndex: (name: string) => name === "smile" ? 0 : -1,
      expressions: ["smile"], defaultExpression: "default", currentExpression: "smile",
      reserveExpressionIndex: 2,
    });
    Object.assign(model, {
      expression: async (name: string) => name === "smile" && manager.currentExpression !== name,
    });
    expect(await renderer.applyExpression("smile")).toBe(true);
    expect(await renderer.applyExpression("missing")).toBe(false);
    renderer.resetExpression();
    expect(manager.reserveExpressionIndex).toBe(-1);
    expect(await renderer.applyExpression("smile")).toBe(true);
    renderer.dispose();
  });

  it("resets expressions cleanly and reports missing authored motions", async () => {
    const { renderer, resetExpression } = await setup();
    renderer.resetExpression();
    expect(resetExpression).toHaveBeenCalledTimes(1);
    expect(await renderer.playModelMotion("Missing", 0)).toBe(false);
    expect(await renderer.prepareModelMotion("Missing", 0)).toBe(false);
    renderer.dispose();
  });
});
