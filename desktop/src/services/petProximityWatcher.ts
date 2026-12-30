import { isTauri } from "@tauri-apps/api/core";
import { cursorPosition } from "@tauri-apps/api/window";

import { petProximityDefaults } from "@/config/desktopRuntimeDefaults";
import {
  PetProximityGate,
  type PetProximityLayout,
  type ProximityIntent,
  type ProximityThresholds,
} from "@/domain/petProximity";
import type { PhysicalPoint, PhysicalRect } from "@/domain/petWindow";
import type { PetRuntimeStatus } from "@/domain/runtime";

export interface PetCursorSample {
  cursor: PhysicalPoint;
  windowRect: PhysicalRect;
  workArea: PhysicalRect;
  scaleFactor: number;
  status: PetRuntimeStatus;
}

/** One cursor poll drives proximity, gaze and click-through, even outside the WebView. */
export class PetProximityWatcher {
  private timer: ReturnType<typeof setTimeout> | null = null;
  private stopped = true;
  private lastActivityAt = 0;
  private readonly gate = new PetProximityGate();
  private readonly getMetrics: () => PetProximityLayout | null;

  constructor(getMetrics: () => PetProximityLayout | null) {
    this.getMetrics = getMetrics;
  }

  start(
    getStatus: () => PetRuntimeStatus,
    getThresholds: () => ProximityThresholds,
    onIntent: (intent: ProximityIntent) => void,
    onCursorSample?: (sample: PetCursorSample) => void,
  ): void {
    if (!isTauri() || !this.stopped) return;
    this.stopped = false;
    const poll = async () => {
      try {
        const cursor = await cursorPosition();
        const layout = this.getMetrics();
        if (this.stopped || !layout) return;
        const status = getStatus();
        const { position, physicalSize, display } = layout;
        onCursorSample?.({
          cursor, status, windowRect: { ...position, ...physicalSize },
          workArea: display.workArea, scaleFactor: display.scaleFactor,
        });
        const now = performance.now();
        const intent = this.gate.sample(status, cursor, layout, getThresholds(), now);
        if (!intent) return;
        if (intent === "activity") {
          const at = Date.now();
          if (at - this.lastActivityAt < petProximityDefaults.activityThrottleMs) return;
          this.lastActivityAt = at;
        }
        onIntent(intent);
      } catch {
        this.gate.reset();
      } finally {
        if (!this.stopped) {
          const delay = this.gate.pending ? 50
            : getStatus() === "hidden" ? petProximityDefaults.pollIntervalMs : 80;
          this.timer = setTimeout(poll, delay);
        }
      }
    };
    void poll();
  }

  stop(): void {
    this.stopped = true;
    this.gate.reset();
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = null;
  }
}
