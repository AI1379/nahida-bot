import type { RenderMode } from "@/domain/runtime";

export type Live2DRendererProfile = "pet" | "preview";

export const live2dRuntimeDefaults = {
  fpsByMode: {
    suspended: 0,
    idle: 30,
    speaking: 45,
    active: 60,
  } satisfies Record<RenderMode, number>,
  canvas: {
    maxDevicePixelRatio: 2,
    antialias: true,
    powerPreference: "low-power" as const,
  },
  layout: {
    anchorX: 0.5,
    anchorY: 0.5,
    fitScale: 0.82,
    positionXRatio: 0.5,
    positionYRatio: 0.58,
  },
  motion: {
    boostTailMs: 240,
    /** Clamp single-frame delta so physics never explodes after sleep/resume. */
    maxFrameDeltaMs: 50,
    /** First tick after waking from suspended mode uses a calm 60fps step. */
    resumeFrameDeltaMs: 16.67,
  },
  /** Gentle ambient breath peaks replacing pixi-live2d-display's ±15° sway. */
  breath: {
    angleXPeak: 3.2,
    angleYPeak: 1.8,
    angleZPeak: 2.2,
    bodyAngleXPeak: 1.4,
    breathPeak: 0.5,
  },
  gaze: {
    /** Scale applied to Cubism FocusController so head turns stay soft (~±9°). */
    focusScaleX: 0.3,
    focusScaleY: 0.24,
    deadzone: 0.06,
    /** Attenuate gaze follow while explicit gestures are playing. */
    gestureAttenuation: 0.35,
  },
  lipSync: {
    pulsePeriodMs: 150,
    minimumOpen: 0.12,
    openRange: 0.32,
    mouthFormScale: 0.25,
    /** Smooth decay constant when audio energy drops to silence. */
    releaseTauMs: 85,
    /** Time without external energy updates before fading to silence. */
    externalSilenceAfterMs: 180,
  },
} as const;

export const live2dRendererProfiles = {
  pet: {
    maxDevicePixelRatio: live2dRuntimeDefaults.canvas.maxDevicePixelRatio,
    fpsByMode: live2dRuntimeDefaults.fpsByMode,
  },
  preview: {
    maxDevicePixelRatio: 1,
    fpsByMode: {
      suspended: 0,
      idle: 15,
      speaking: 24,
      active: 30,
    },
  },
} as const satisfies Record<
  Live2DRendererProfile,
  {
    maxDevicePixelRatio: number;
    fpsByMode: Record<RenderMode, number>;
  }
>;

export function resolveLive2DTargetFps(
  profile: Live2DRendererProfile,
  mode: RenderMode,
  motionBoosted: boolean,
): number {
  if (mode === "suspended") return 0;
  const fpsByMode = live2dRendererProfiles[profile].fpsByMode;
  return motionBoosted ? fpsByMode.active : fpsByMode[mode];
}

export const presentationTimingDefaults = {
  minimumSegmentDurationMs: 1400,
  millisecondsPerCharacter: 85,
  /** Keep the final subtitle visible briefly so short replies stay readable. */
  subtitleLingerMs: 2600,
  /** Gently return non-neutral facial expressions to neutral after speech ends. */
  expressionResetDelayMs: 3200,
} as const;

export const motionPlaybackTimingDefaults = {
  readinessTimeoutMs: 2000,
  startLeadMs: 50,
  releaseBlendMs: 180,
} as const;

export const desktopWindowDefaults = {
  width: 420,
  height: 620,
  edge: "right" as const,
  exposedPx: 42,
  alwaysOnTop: true,
  clickThrough: true,
  interactionMode: "click_through" as const,
  performanceMode: "balanced" as const,
  /** Duration of the emerge/retreat window slide animation. */
  slideDurationMs: 300,
  /** Duration of the subtle hidden <-> peek edge glide. */
  peekSlideDurationMs: 200,
  /**
   * Fallback for advancing emerging/retreating when the pet window never
   * reports `transition_done` (e.g. browser dev mode without Tauri).
   */
  transitionFallbackMs: 1200,
  errorRetreatMs: 10000,
} as const;

/**
 * User-tunable pet trigger parameters (surfaced in desktop settings and
 * persisted with LocalDesktopConfig). Everything else — poll cadence,
 * throttles, animation timing — stays an internal constant.
 */
export const petTriggerDefaults = {
  /** Cursor distance (physical px) that wakes the hidden pet into peek. */
  wakeDistancePx: 96,
  /** Cursor distance (physical px) beyond which a peeking pet hides again. */
  hideDistancePx: 220,
  /** Retreat to the edge after the pet stayed emerged for this long. */
  autoRetreatMs: 8000,
  /** Exit chat (and click-through again) after this much inactivity. */
  chatIdleTimeoutMs: 45000,
} as const;

export const ttsDefaults = {
  language: "zh-CN",
  voiceUri: "",
  preferFemale: true,
  rate: 1,
  pitch: 0,
  volume: 1,
} as const;

export const petProximityDefaults = {
  seamDwellMs: 350,
  seamTolerancePx: 12,
  displayRefreshMs: 2500,
  // Only the cursor crosses IPC on each poll. Sample a seam promptly enough
  // to distinguish a short pass-through from a deliberate hover.
  pollIntervalMs: 100,
  wakeDistancePx: 96,
  hideDistancePx: 220,
  /** Minimum gap between pointer_activity commands sent to the main window. */
  activityThrottleMs: 2000,
} as const;
