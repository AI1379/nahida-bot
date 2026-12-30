import * as PIXI from "pixi.js";
import { Live2DModel } from "pixi-live2d-display/cubism4";

import {
  live2dRendererProfiles,
  live2dRuntimeDefaults,
  resolveLive2DTargetFps,
  type Live2DRendererProfile,
} from "@/config/desktopRuntimeDefaults";
import type { RenderMode } from "@/domain/runtime";
import type { Live2DModelManifest } from "@/domain/live2d";
import {
  neutralNormalizedPose,
  normalizedPoseChannels,
  type NormalizedMotionClip,
  type NormalizedPoseChannel,
  type NormalizedPoseValues,
} from "@/domain/normalizedPose";

import {
  createLive2DDebugSnapshot,
  readLive2DIdList,
  type CubismCoreModelDebugApi,
  type DebugOverride,
  type Live2DDebugSnapshot,
  type ModelSettingsDebugApi,
} from "./live2dDebug";
import {
  buildTextLipSyncEnvelope,
  lipSyncParameterIdsForManifest,
  lipSyncValueForNaturalCadence,
  sampleTextLipSyncEnvelope,
  scaleLipSyncParameterValue,
  type TextLipSyncEnvelope,
} from "./live2dLipSync";
import { clamp } from "./live2dMath";
import {
  createRuntimeParameterOverride,
  releaseRuntimeParameterOverride,
  runtimeParameterValueAt,
  type RuntimeParameterOverride,
} from "./live2dProceduralMotion";
import {
  live2dParameterIdsByPoseChannel,
  live2DValueToNormalizedPose,
} from "./live2dRetargeting";
import {
  buildModelSilhouetteProfile,
  hitTestSilhouetteProfile,
  type ModelSilhouetteProfile,
} from "./live2dSilhouette";

declare global {
  interface Window {
    PIXI?: typeof PIXI;
    Live2DCubismCore?: unknown;
  }
}

export interface Live2DVisibleBounds {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface Live2DRenderer {
  loadModel(manifest: Live2DModelManifest): Promise<void>;
  updateModelConfig(manifest: Live2DModelManifest): void;
  applyExpression(expressionName: string): Promise<boolean>;
  resetExpression?(): void;
  playModelMotion(group: string, index: number): Promise<boolean>;
  prepareModelMotion?(group: string, index: number): Promise<boolean>;
  playNormalizedMotion(clip: NormalizedMotionClip): boolean;
  getNormalizedPose(): NormalizedPoseValues;
  clearRuntimeMotion(): void;
  setLipSync(value: number): void;
  setSpeechContext?(text: string, durationMs?: number): void;
  setGazeTarget?(x: number | null, y: number | null): void;
  hitTestClientPoint?(clientX: number, clientY: number): boolean;
  getVisibleModelBounds?(): Live2DVisibleBounds | null;
  setFpsMode(mode: RenderMode): void;
  dispose(): void;
}

export interface Live2DRendererOptions {
  profile?: Live2DRendererProfile;
}

type Live2DModelInstance = Awaited<ReturnType<typeof Live2DModel.from>>;

interface BreathParameterLike {
  parameterId?: string;
  peak?: number;
  weight?: number;
}

interface InternalModelExtras {
  coreModel?: CubismCoreModelDebugApi;
  settings?: ModelSettingsDebugApi;
  pixelsPerUnit?: number;
  originalWidth?: number;
  originalHeight?: number;
  localTransform?: PIXI.Matrix;
  breath?: {
    getParameters?: () => BreathParameterLike[];
  };
  focusController?: {
    focus?: (x: number, y: number, instant?: boolean) => void;
  };
  motionManager?: {
    loadMotion?: (group: string, index: number) => Promise<unknown>;
  };
}

export type {
  Live2DDebugSnapshot,
  Live2DDrawableDebugInfo,
  Live2DExpressionDebugInfo,
  Live2DKeyParameterDebugInfo,
  Live2DMotionDebugInfo,
  Live2DParameterDebugInfo,
  Live2DPartDebugInfo,
} from "./live2dDebug";

function applyDeadzone(value: number, deadzone: number): number {
  const abs = Math.abs(value);
  if (abs <= deadzone) return 0;
  return Math.sign(value) * ((abs - deadzone) / (1 - deadzone));
}

export class WebLive2DRenderer implements Live2DRenderer {
  private app: PIXI.Application | null = null;
  private model: Live2DModelInstance | null = null;
  private manifest: Live2DModelManifest | null = null;
  private resizeObserver: ResizeObserver | null = null;
  private renderMode: RenderMode = "idle";
  private motionBoostUntil = 0;
  private wasSuspended = false;
  private justResumedFromSuspend = false;
  private externalLipSyncActive = false;
  private lastExternalLipSyncAt = 0;
  private externalLipSyncValue = 0;
  private currentLipSyncValue = 0;
  private lastLipSyncTickAt = 0;
  private textLipSyncEnvelope: TextLipSyncEnvelope | null = null;
  private speechStartedAt = 0;
  private gazeTarget: { x: number; y: number } | null = null;
  private activeMotionClipId: string | null = null;
  private activeMotionIsIdleOnly = true;
  private silhouette: ModelSilhouetteProfile | null = null;
  private readonly host: HTMLElement;
  private readonly profile: Live2DRendererProfile;
  private readonly parameterOverrides = new Map<number, DebugOverride>();
  private readonly partOpacityOverrides = new Map<number, DebugOverride>();
  private readonly runtimeParameterOverrides = new Map<
    number,
    RuntimeParameterOverride
  >();
  private readonly baseBreathWeights = new Map<BreathParameterLike, number>();

  constructor(host: HTMLElement, options: Live2DRendererOptions = {}) {
    this.host = host;
    this.profile = options.profile ?? "pet";
    window.PIXI = PIXI;
  }

  async loadModel(manifest: Live2DModelManifest): Promise<void> {
    this.dispose();
    if (!window.Live2DCubismCore) {
      throw new Error("Live2D Cubism Core is not loaded");
    }

    this.manifest = manifest;
    const app = new PIXI.Application({
      autoDensity: true,
      backgroundAlpha: 0,
      antialias: live2dRuntimeDefaults.canvas.antialias,
      powerPreference: live2dRuntimeDefaults.canvas.powerPreference,
      resolution: Math.min(
        window.devicePixelRatio || 1,
        live2dRendererProfiles[this.profile].maxDevicePixelRatio,
      ),
      resizeTo: this.host,
    });

    app.view.className = "live2d-canvas";
    this.host.appendChild(app.view);
    this.app = app;

    // Disable autoUpdate so PIXI.Ticker.shared never spins in the background
    // or accumulates huge deltaTime spikes while the pet window is suspended.
    const model = await Live2DModel.from(manifest.entry, {
      autoInteract: false,
      autoUpdate: false,
    });
    model.anchor.set(
      live2dRuntimeDefaults.layout.anchorX,
      live2dRuntimeDefaults.layout.anchorY,
    );
    model.interactive = false;
    app.stage.addChild(model);
    this.model = model;
    this.silhouette = null;

    this.tameNaturalBreath();

    // Drive the model from the app's own ticker with clamped deltaTime.
    app.ticker.add?.(this.onAppTick);

    // Apply procedural pose channels once before expressions, natural breath,
    // gaze focus, and physics so expressions layer cleanly and hair physics
    // always reacts to the true final pose.
    model.internalModel.on(
      "afterMotionUpdate",
      this.applyRuntimeParameterMotion,
    );
    model.internalModel.on("beforeModelUpdate", this.applyPostPhysicsOverrides);

    this.resizeObserver = new ResizeObserver(() => this.fitModel());
    this.resizeObserver.observe(this.host);
    this.fitModel();
    this.setFpsMode("idle");
  }

  updateModelConfig(manifest: Live2DModelManifest): void {
    if (this.manifest?.id !== manifest.id) return;
    this.manifest = manifest;
    this.fitModel();
  }

  async applyExpression(expressionName: string): Promise<boolean> {
    if (!this.model || !expressionName) return false;
    try {
      const manager = this.model.internalModel.motionManager.expressionManager;
      const index = manager?.getExpressionIndex(expressionName) ?? -1;
      // The SDK returns false for both a missing expression and a repeat.
      // Only a missing expression should trigger the controller's fallback.
      if (manager && index >= 0 && manager.expressions[index] === manager.currentExpression) {
        manager.reserveExpressionIndex = -1;
        return true;
      }
      return await this.model.expression(expressionName);
    } catch {
      // Some user models have expression files that are not declared or compatible.
      return false;
    }
  }

  resetExpression(): void {
    const manager = this.model?.internalModel.motionManager.expressionManager;
    if (!manager) return;
    // SDK reset alone is temporary. It keeps the previous expression for
    // restoration after authored motions and rejects replay of the same face.
    manager.reserveExpressionIndex = -1;
    manager.currentExpression = manager.defaultExpression;
    manager.resetExpression();
  }

  async playModelMotion(group: string, index: number): Promise<boolean> {
    if (!this.model || !group) return false;
    try {
      return await this.model.motion(group, index);
    } catch {
      // User models often expose semantic motions in UI but omit .motion3.json.
      return false;
    }
  }

  // Gesture expiry and authored-motion switches can happen mid-sentence.
  // Keep lip sync active until the segment changes or speech ends.
  clearRuntimeMotion(): void {
    this.releaseRuntimeChannels(new Set());
    this.activeMotionClipId = null;
    this.activeMotionIsIdleOnly = true;
  }

  async prepareModelMotion(group: string, index: number): Promise<boolean> {
    if (!this.model || !group) return false;
    try {
      return Boolean(
        await this.getInternalModel()?.motionManager?.loadMotion?.(
          group,
          index,
        ),
      );
    } catch {
      return false;
    }
  }

  private releaseRuntimeChannels(retained: Set<number>): void {
    const coreModel = this.getCoreModel();
    const now = performance.now();
    for (const [index, override] of this.runtimeParameterOverrides) {
      if (retained.has(index)) continue;
      this.runtimeParameterOverrides.set(
        index,
        releaseRuntimeParameterOverride(
          override,
          coreModel?.getParameterValueByIndex?.(index) ?? override.finalValue,
          now,
        ),
      );
    }
  }

  setLipSync(value: number): void {
    // Cubism saves the base pose before the expression/physics pass. Writing
    // additive mouth form here would bake each audio sample into that pose.
    this.externalLipSyncActive = true;
    this.externalLipSyncValue = clamp(value, 0, 1);
    this.lastExternalLipSyncAt = performance.now();
  }

  setSpeechContext(text: string, durationMs?: number): void {
    this.externalLipSyncActive = false;
    this.currentLipSyncValue = 0;
    this.speechStartedAt = performance.now();
    this.textLipSyncEnvelope =
      text.trim() && durationMs && durationMs > 0
        ? buildTextLipSyncEnvelope(text, durationMs)
        : null;
  }

  setGazeTarget(x: number | null, y: number | null): void {
    if (x === null || y === null || !Number.isFinite(x) || !Number.isFinite(y)) {
      this.gazeTarget = null;
      return;
    }
    const deadzone = live2dRuntimeDefaults.gaze.deadzone;
    this.gazeTarget = {
      x: applyDeadzone(clamp(x, -1, 1), deadzone),
      y: applyDeadzone(clamp(y, -1, 1), deadzone),
    };
  }

  hitTestClientPoint(clientX: number, clientY: number): boolean {
    if (!this.model || !this.app) return false;
    const view = this.app.view as HTMLCanvasElement | undefined;
    const rect = view?.getBoundingClientRect?.();
    if (!rect || rect.width <= 0 || rect.height <= 0) return false;

    const stageX = clientX - rect.left;
    const stageY = clientY - rect.top;
    if (stageX < 0 || stageY < 0 || stageX > rect.width || stageY > rect.height) {
      return false;
    }

    const silhouette = this.ensureSilhouetteProfile();
    if (silhouette) {
      const modelPoint = this.model.toModelPosition(new PIXI.Point(stageX, stageY));
      const padding = Math.max(
        10,
        (silhouette.maxX - silhouette.minX) * 0.035,
      );
      return hitTestSilhouetteProfile(
        silhouette,
        modelPoint.x,
        modelPoint.y,
        padding,
      );
    }

    const bounds = this.getVisibleModelBounds();
    if (!bounds) return false;
    return (
      stageX >= bounds.x &&
      stageX <= bounds.x + bounds.width &&
      stageY >= bounds.y &&
      stageY <= bounds.y + bounds.height
    );
  }

  getVisibleModelBounds(): Live2DVisibleBounds | null {
    if (!this.model) return null;
    const silhouette = this.ensureSilhouetteProfile();
    const internalModel = this.getInternalModel();
    const worldTransform = (
      this.model as unknown as { worldTransform?: PIXI.Matrix }
    ).worldTransform;

    if (
      silhouette &&
      internalModel?.localTransform &&
      worldTransform &&
      typeof internalModel.localTransform.apply === "function" &&
      typeof worldTransform.apply === "function"
    ) {
      const corners = [
        new PIXI.Point(silhouette.minX, silhouette.minY),
        new PIXI.Point(silhouette.maxX, silhouette.minY),
        new PIXI.Point(silhouette.minX, silhouette.maxY),
        new PIXI.Point(silhouette.maxX, silhouette.maxY),
      ].map((pt) => worldTransform.apply(internalModel.localTransform!.apply(pt)));
      const xs = corners.map((pt) => pt.x);
      const ys = corners.map((pt) => pt.y);
      const minX = Math.min(...xs);
      const maxX = Math.max(...xs);
      const minY = Math.min(...ys);
      const maxY = Math.max(...ys);
      if (maxX > minX && maxY > minY) {
        return {
          x: minX,
          y: minY,
          width: maxX - minX,
          height: maxY - minY,
        };
      }
    }

    const getBounds = (
      this.model as unknown as {
        getBounds?: (skipUpdate?: boolean) => {
          x: number;
          y: number;
          width: number;
          height: number;
        };
      }
    ).getBounds;
    if (typeof getBounds !== "function") return null;
    const raw = getBounds.call(this.model, true);
    if (!raw || raw.width <= 0 || raw.height <= 0) return null;
    const insetX = raw.width * 0.16;
    const insetY = raw.height * 0.06;
    return {
      x: raw.x + insetX,
      y: raw.y + insetY,
      width: Math.max(1, raw.width - insetX * 2),
      height: Math.max(1, raw.height - insetY * 2),
    };
  }

  setFpsMode(mode: RenderMode): void {
    if (!this.app) return;
    this.renderMode = mode;
    if (mode !== "speaking") {
      this.externalLipSyncActive = false;
      this.textLipSyncEnvelope = null;
      this.currentLipSyncValue = 0;
      this.applyLipSyncValue(0);
    }
    this.applyTickerFps();
  }

  private applyTickerFps(): void {
    if (!this.app) return;
    const fps = resolveLive2DTargetFps(
      this.profile,
      this.renderMode,
      this.motionBoostUntil > performance.now(),
    );
    if (fps <= 0) {
      this.wasSuspended = true;
      this.app.ticker.stop();
      return;
    }
    if (this.wasSuspended) {
      this.wasSuspended = false;
      this.justResumedFromSuspend = true;
    }
    this.app.ticker.maxFPS = fps;
    if (!this.app.ticker.started) {
      this.app.ticker.start();
    }
  }

  getDebugSnapshot(): Live2DDebugSnapshot | null {
    const coreModel = this.getCoreModel();
    if (!coreModel || !this.manifest) return null;

    return createLive2DDebugSnapshot({
      coreModel,
      settings: this.getModelSettings(),
      manifest: this.manifest,
      isParameterOverridden: (index) => this.parameterOverrides.has(index),
      isRuntimeParameterOverridden: (index) =>
        this.runtimeParameterOverrides.has(index),
      isPartOpacityOverridden: (index) =>
        this.partOpacityOverrides.has(index),
    });
  }

  async setDebugExpression(name: string): Promise<void> {
    if (!this.model || !name) return;
    await this.model.expression(name);
  }

  resetDebugExpression(): void {
    this.resetExpression();
  }

  async playDebugMotion(group: string, index: number): Promise<void> {
    if (!this.model || !group) return;
    await this.model.motion(group, index, 3);
  }

  setDebugPartOpacity(index: number, opacity: number): void {
    const coreModel = this.getCoreModel();
    if (!coreModel?.setPartOpacityByIndex) return;

    const value = clamp(opacity, 0, 1);
    if (!this.partOpacityOverrides.has(index)) {
      this.partOpacityOverrides.set(index, {
        value,
        original: coreModel.getPartOpacityByIndex?.(index) ?? 1,
      });
    } else {
      const current = this.partOpacityOverrides.get(index);
      if (current) {
        this.partOpacityOverrides.set(index, {
          ...current,
          value,
        });
      }
    }
    coreModel.setPartOpacityByIndex(index, value);
  }

  setDebugParameterValue(index: number, value: number): void {
    const coreModel = this.getCoreModel();
    if (!coreModel?.setParameterValueByIndex) return;

    const minimum = coreModel.getParameterMinimumValue?.(index) ?? value;
    const maximum = coreModel.getParameterMaximumValue?.(index) ?? value;
    const clamped = clamp(value, minimum, maximum);

    if (!this.parameterOverrides.has(index)) {
      this.parameterOverrides.set(index, {
        value: clamped,
        original: coreModel.getParameterValueByIndex?.(index) ?? clamped,
      });
    } else {
      const current = this.parameterOverrides.get(index);
      if (current) {
        this.parameterOverrides.set(index, {
          ...current,
          value: clamped,
        });
      }
    }
    coreModel.setParameterValueByIndex(index, clamped, 1);
  }

  resetDebugPartOpacity(index: number): void {
    const coreModel = this.getCoreModel();
    const override = this.partOpacityOverrides.get(index);
    if (!coreModel?.setPartOpacityByIndex || !override) return;

    coreModel.setPartOpacityByIndex(index, override.original);
    this.partOpacityOverrides.delete(index);
  }

  resetDebugParameterValue(index: number): void {
    const coreModel = this.getCoreModel();
    const override = this.parameterOverrides.get(index);
    if (!coreModel?.setParameterValueByIndex || !override) return;

    coreModel.setParameterValueByIndex(index, override.original, 1);
    this.parameterOverrides.delete(index);
  }

  resetDebugOverrides(): void {
    for (const index of this.partOpacityOverrides.keys()) {
      this.resetDebugPartOpacity(index);
    }
    for (const index of this.parameterOverrides.keys()) {
      this.resetDebugParameterValue(index);
    }
  }

  dispose(): void {
    this.resetDebugOverrides();
    this.resizeObserver?.disconnect();
    this.resizeObserver = null;
    this.motionBoostUntil = 0;
    this.wasSuspended = false;
    this.justResumedFromSuspend = false;
    this.externalLipSyncActive = false;
    this.lastExternalLipSyncAt = 0;
    this.externalLipSyncValue = 0;
    this.currentLipSyncValue = 0;
    this.textLipSyncEnvelope = null;
    this.gazeTarget = null;
    this.silhouette = null;
    this.parameterOverrides.clear();
    this.partOpacityOverrides.clear();
    this.runtimeParameterOverrides.clear();
    this.baseBreathWeights.clear();

    if (this.app) {
      this.app.ticker.remove?.(this.onAppTick);
    }

    if (this.model) {
      this.model.internalModel.off(
        "afterMotionUpdate",
        this.applyRuntimeParameterMotion,
      );
      this.model.internalModel.off(
        "beforeModelUpdate",
        this.applyPostPhysicsOverrides,
      );
      this.model.destroy({ children: true, texture: true, baseTexture: true });
      this.model = null;
    }

    if (this.app) {
      this.app.destroy(true, {
        children: true,
        texture: true,
        baseTexture: true,
      });
      this.app = null;
    }
  }

  private readonly onAppTick = (): void => {
    if (!this.model || !this.app) return;
    const rawDeltaMs = Number.isFinite(this.app.ticker.deltaMS)
      ? this.app.ticker.deltaMS
      : live2dRuntimeDefaults.motion.resumeFrameDeltaMs;
    const clampedDeltaMs = this.justResumedFromSuspend
      ? live2dRuntimeDefaults.motion.resumeFrameDeltaMs
      : clamp(rawDeltaMs, 0, live2dRuntimeDefaults.motion.maxFrameDeltaMs);
    this.justResumedFromSuspend = false;
    const updatable = this.model as unknown as {
      update?: (dt: number) => void;
    };
    updatable.update?.(clampedDeltaMs);
  };

  private tameNaturalBreath(): void {
    const params = this.getInternalModel()?.breath?.getParameters?.();
    if (!Array.isArray(params)) return;
    const breathPeaks: Record<string, number> = {
      paramanglex: live2dRuntimeDefaults.breath.angleXPeak,
      paramangley: live2dRuntimeDefaults.breath.angleYPeak,
      paramanglez: live2dRuntimeDefaults.breath.angleZPeak,
      parambodyanglex: live2dRuntimeDefaults.breath.bodyAngleXPeak,
      parambreath: live2dRuntimeDefaults.breath.breathPeak,
    };
    this.baseBreathWeights.clear();
    for (const entry of params) {
      if (!entry || typeof entry !== "object") continue;
      const key = String(entry.parameterId ?? "").toLowerCase();
      if (key in breathPeaks) {
        entry.peak = breathPeaks[key];
      }
      this.baseBreathWeights.set(entry, entry.weight ?? 0.5);
    }
  }

  private syncNaturalBreathOwnership(activeIndices: Set<number>): void {
    const params = this.getInternalModel()?.breath?.getParameters?.();
    if (!Array.isArray(params) || !this.baseBreathWeights.size) return;

    const suppressOwned = !this.activeMotionIsIdleOnly && activeIndices.size > 0;
    for (const entry of params) {
      const baseWeight = this.baseBreathWeights.get(entry);
      if (baseWeight === undefined) continue;
      const paramIndex = entry.parameterId
        ? this.parameterIndexById(entry.parameterId)
        : null;
      const ownedByGesture =
        suppressOwned && paramIndex !== null && activeIndices.has(paramIndex);
      entry.weight = ownedByGesture ? 0 : baseWeight;
    }
  }

  private syncGazeFocus(hasActiveGesture: boolean): void {
    const focus = this.getInternalModel()?.focusController?.focus;
    if (typeof focus !== "function") return;
    const focusController = this.getInternalModel()!.focusController!;
    if (!this.gazeTarget) {
      focus.call(focusController, 0, 0);
      return;
    }
    const attenuation = hasActiveGesture
      ? live2dRuntimeDefaults.gaze.gestureAttenuation
      : 1;
    focus.call(
      focusController,
      this.gazeTarget.x * live2dRuntimeDefaults.gaze.focusScaleX * attenuation,
      this.gazeTarget.y * live2dRuntimeDefaults.gaze.focusScaleY * attenuation,
    );
  }

  private ensureSilhouetteProfile(): ModelSilhouetteProfile | null {
    if (this.silhouette) return this.silhouette;
    const coreModel = this.getCoreModel();
    const internalModel = this.getInternalModel();
    if (!coreModel || !internalModel) return null;
    const profile = buildModelSilhouetteProfile(coreModel, {
      pixelsPerUnit: internalModel.pixelsPerUnit ?? 0,
      originalWidth: internalModel.originalWidth ?? 0,
      originalHeight: internalModel.originalHeight ?? 0,
    });
    if (profile) {
      this.silhouette = profile;
    }
    return this.silhouette;
  }

  private readonly applyRuntimeParameterMotion = (): void => {
    const coreModel = this.getCoreModel();
    if (!coreModel) return;

    const now = performance.now();
    const activeIndices = new Set<number>();

    for (const [index, override] of this.runtimeParameterOverrides) {
      const elapsed = now - override.startedAt;
      if (elapsed >= override.durationMs && !override.loopable) {
        const debugOverride = this.parameterOverrides.get(index);
        coreModel.setParameterValueByIndex?.(
          index,
          debugOverride?.value ?? override.finalValue,
          1,
        );
        this.runtimeParameterOverrides.delete(index);
        continue;
      }
      coreModel.setParameterValueByIndex?.(
        index,
        runtimeParameterValueAt(override, elapsed),
        1,
      );
      if (!override.releasing) {
        activeIndices.add(index);
      }
    }

    if (activeIndices.size === 0) {
      this.activeMotionIsIdleOnly = true;
    }

    this.syncNaturalBreathOwnership(activeIndices);
    this.syncGazeFocus(!this.activeMotionIsIdleOnly && activeIndices.size > 0);

    if (this.motionBoostUntil > 0 && now >= this.motionBoostUntil) {
      this.motionBoostUntil = 0;
      this.applyTickerFps();
    }
  };

  private readonly applyPostPhysicsOverrides = (): void => {
    const coreModel = this.getCoreModel();
    if (!coreModel) return;

    const now = performance.now();
    const deltaMs = this.lastLipSyncTickAt > 0
      ? clamp(now - this.lastLipSyncTickAt, 0, 100)
      : 16.67;
    this.lastLipSyncTickAt = now;

    if (this.renderMode === "speaking") {
      let target = 0;
      if (this.externalLipSyncActive) {
        const silenceCutoff =
          live2dRuntimeDefaults.lipSync.externalSilenceAfterMs;
        target =
          now - this.lastExternalLipSyncAt <= silenceCutoff
            ? this.externalLipSyncValue
            : 0;
      } else if (this.textLipSyncEnvelope) {
        target = sampleTextLipSyncEnvelope(
          this.textLipSyncEnvelope,
          now - this.speechStartedAt,
        );
      } else {
        target = lipSyncValueForNaturalCadence(now);
      }

      if (target >= this.currentLipSyncValue) {
        this.currentLipSyncValue = target;
      } else {
        const alpha =
          1 -
          Math.exp(-deltaMs / live2dRuntimeDefaults.lipSync.releaseTauMs);
        this.currentLipSyncValue =
          this.currentLipSyncValue +
          (target - this.currentLipSyncValue) * alpha;
        if (this.currentLipSyncValue < 0.005) {
          this.currentLipSyncValue = 0;
        }
      }
      this.applyLipSyncValue(this.currentLipSyncValue);
    } else if (this.currentLipSyncValue > 0) {
      const alpha =
        1 - Math.exp(-deltaMs / live2dRuntimeDefaults.lipSync.releaseTauMs);
      this.currentLipSyncValue =
        this.currentLipSyncValue * (1 - alpha);
      if (this.currentLipSyncValue < 0.005) {
        this.currentLipSyncValue = 0;
      }
      this.applyLipSyncValue(this.currentLipSyncValue);
    }

    for (const [index, override] of this.parameterOverrides) {
      coreModel.setParameterValueByIndex?.(index, override.value, 1);
    }
    for (const [index, override] of this.partOpacityOverrides) {
      coreModel.setPartOpacityByIndex?.(index, override.value);
    }
  };

  private fitModel(): void {
    if (!this.app || !this.model) return;

    const width = this.host.clientWidth;
    const height = this.host.clientHeight;
    if (width <= 0 || height <= 0) return;

    this.app.renderer.resize(width, height);
    this.model.scale.set(1);
    const modelWidth = Math.max(this.model.width, 1);
    const modelHeight = Math.max(this.model.height, 1);
    const layout = this.manifest?.layout;
    const scale =
      Math.min(width / modelWidth, height / modelHeight) *
      live2dRuntimeDefaults.layout.fitScale *
      (layout?.scale ?? 1);

    this.model.scale.set(scale);
    this.model.position.set(
      width * live2dRuntimeDefaults.layout.positionXRatio +
        (layout?.offsetX ?? 0),
      height * live2dRuntimeDefaults.layout.positionYRatio +
        (layout?.offsetY ?? 0),
    );
  }

  private getInternalModel(): InternalModelExtras | null {
    return (this.model?.internalModel as InternalModelExtras | undefined) ?? null;
  }

  private getCoreModel(): CubismCoreModelDebugApi | null {
    return this.getInternalModel()?.coreModel ?? null;
  }

  private getModelSettings(): ModelSettingsDebugApi | null {
    return this.getInternalModel()?.settings ?? null;
  }

  playNormalizedMotion(clip: NormalizedMotionClip): boolean {
    const coreModel = this.getCoreModel();
    if (!coreModel || !clip.channels.length || !clip.frames.length) return false;

    const originalValues = new Map(
      [...this.runtimeParameterOverrides].map(([index, override]) => [
        index,
        override.original,
      ]),
    );
    const retained = new Set(
      clip.channels.flatMap((channel) =>
        this.parameterIndicesForChannel(channel),
      ),
    );
    this.releaseRuntimeChannels(retained);
    this.activeMotionClipId = clip.id;
    this.activeMotionIsIdleOnly =
      clip.loopable &&
      /(?:idle-breathe|safe-idle)/i.test(clip.id) &&
      !clip.id.includes("+");
    const now = performance.now();
    if (!this.activeMotionIsIdleOnly) {
      this.motionBoostUntil = Math.max(
        this.motionBoostUntil,
        now + clip.durationMs + live2dRuntimeDefaults.motion.boostTailMs,
      );
    }
    this.applyTickerFps();

    let applied = false;
    for (const channel of clip.channels) {
      for (const index of this.parameterIndicesForChannel(channel)) {
        const defaultValue =
          coreModel.getParameterDefaultValue?.(index) ?? 0;
        const current =
          coreModel.getParameterValueByIndex?.(index) ?? defaultValue;
        const minimum = coreModel.getParameterMinimumValue?.(index) ?? current;
        const maximum = coreModel.getParameterMaximumValue?.(index) ?? current;
        this.runtimeParameterOverrides.set(
          index,
          createRuntimeParameterOverride({
            clip,
            channel,
            current,
            // Anchor root restoration to the parameter's true neutral default
            // so mid-breath sway never permanently tilts the baseline pose.
            original: originalValues.get(index) ?? defaultValue,
            range: { minimum, maximum, defaultValue },
            startedAt: now,
          }),
        );
        applied = true;
      }
    }

    return applied;
  }

  getNormalizedPose(): NormalizedPoseValues {
    const coreModel = this.getCoreModel();
    const pose: NormalizedPoseValues = { ...neutralNormalizedPose };
    if (!coreModel) return pose;

    for (const channel of normalizedPoseChannels) {
      const values = this.parameterIndicesForChannel(channel).map((index) => {
        const defaultValue =
          coreModel.getParameterDefaultValue?.(index) ?? 0;
        return live2DValueToNormalizedPose(
          channel,
          coreModel.getParameterValueByIndex?.(index) ?? defaultValue,
          {
            minimum: coreModel.getParameterMinimumValue?.(index) ?? defaultValue,
            maximum: coreModel.getParameterMaximumValue?.(index) ?? defaultValue,
            defaultValue,
          },
        );
      });
      if (values.length) {
        pose[channel] =
          values.reduce((total, value) => total + value, 0) / values.length;
      }
    }
    return pose;
  }

  getActiveMotionClipId(): string | null {
    return this.activeMotionClipId;
  }

  private applyLipSyncValue(value: number): void {
    const coreModel = this.getCoreModel();
    if (!coreModel || !this.manifest?.lipSync.enabled) return;

    const parameterIds = lipSyncParameterIdsForManifest(this.manifest);

    for (const id of parameterIds) {
      const index = this.parameterIndexById(id);
      if (index === null || this.parameterOverrides.has(index)) continue;
      const minimum = coreModel.getParameterMinimumValue?.(index) ?? 0;
      const maximum = coreModel.getParameterMaximumValue?.(index) ?? 1;
      const nextValue = scaleLipSyncParameterValue(id, value);
      if (/form/i.test(id)) {
        // Blend mouth-form lip sync additively so it preserves active expressions.
        const existing = coreModel.getParameterValueByIndex?.(index) ?? 0;
        coreModel.setParameterValueByIndex?.(
          index,
          clamp(existing + nextValue, minimum, maximum),
          1,
        );
      } else {
        coreModel.setParameterValueByIndex?.(
          index,
          clamp(nextValue, minimum, maximum),
          1,
        );
      }
    }
  }

  private parameterIndicesForChannel(
    channel: NormalizedPoseChannel,
  ): number[] {
    const parameterIds =
      this.manifest?.performanceProfile?.poseParameterMap[channel] ??
      live2dParameterIdsByPoseChannel[channel];
    return parameterIds.flatMap((id) => {
      const index = this.parameterIndexById(id);
      return index === null ? [] : [index];
    });
  }

  private parameterIndexById(id: string): number | null {
    const coreModel = this.getCoreModel();
    if (!coreModel) return null;
    const ids = readLive2DIdList(coreModel._parameterIds);
    const index = ids.findIndex(
      (candidate) => candidate.toLowerCase() === id.toLowerCase(),
    );
    return index >= 0 ? index : null;
  }
}
