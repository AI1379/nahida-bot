import { isTauri } from "@tauri-apps/api/core";
import {
  currentMonitor,
  cursorPosition,
  getCurrentWindow,
  primaryMonitor,
} from "@tauri-apps/api/window";

import { petProximityDefaults } from "@/config/desktopRuntimeDefaults";
import {
  proximityIntent,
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

/**
 * Watches the global cursor while the pet window is running.
 *
 * The OS never delivers mouse events to click-through regions, so polling the
 * OS cursor drives three behaviors from a single lightweight loop:
 * 1. Proximity wake / peek / hide intents (scaled cleanly for HiDPI displays).
 * 2. Silhouette-aware hover hit-testing for dynamic click-through.
 * 3. Gentle cursor gaze tracking while the pet is visible.
 *
 * Runs at a responsive ~80ms cadence while visible and drops back to 250ms
 * when hidden so background overhead stays minimal.
 */
export class PetProximityWatcher {
  private timer: ReturnType<typeof setTimeout> | null = null;
  private stopped = true;
  private polling = false;
  private lastActivityAt = 0;

  start(
    getStatus: () => PetRuntimeStatus,
    getThresholds: () => ProximityThresholds,
    onIntent: (intent: ProximityIntent) => void,
    onCursorSample?: (sample: PetCursorSample) => void,
  ): void {
    if (!isTauri() || !this.stopped) return;
    this.stopped = false;

    const scheduleNext = () => {
      if (this.stopped) return;
      const status = getStatus();
      const delayMs =
        status === "hidden"
          ? petProximityDefaults.pollIntervalMs
          : 80;
      this.timer = setTimeout(() => {
        this.timer = null;
        if (this.stopped) return;
        if (this.polling) {
          scheduleNext();
          return;
        }
        this.polling = true;
        void this.poll(getStatus, getThresholds, onCursorSample)
          .then((intent) => {
            if (intent === null || this.stopped) return;
            if (intent === "activity") {
              const now = Date.now();
              if (
                now - this.lastActivityAt <
                petProximityDefaults.activityThrottleMs
              ) {
                return;
              }
              this.lastActivityAt = now;
            }
            onIntent(intent);
          })
          .catch(() => {})
          .finally(() => {
            this.polling = false;
            scheduleNext();
          });
      }, delayMs);
    };

    scheduleNext();
  }

  stop(): void {
    this.stopped = true;
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
  }

  private async poll(
    getStatus: () => PetRuntimeStatus,
    getThresholds: () => ProximityThresholds,
    onCursorSample?: (sample: PetCursorSample) => void,
  ): Promise<ProximityIntent | null> {
    const status = getStatus();
    const appWindow = getCurrentWindow();
    const [cursor, position, size, monitor] = await Promise.all([
      cursorPosition(),
      appWindow.outerPosition(),
      appWindow.outerSize(),
      currentMonitor().then((found) => found ?? primaryMonitor()),
    ]);
    if (!monitor) return null;

    const scaleFactor =
      Number.isFinite(monitor.scaleFactor) && monitor.scaleFactor > 0
        ? monitor.scaleFactor
        : 1;
    const windowRect: PhysicalRect = {
      x: position.x,
      y: position.y,
      width: size.width,
      height: size.height,
    };
    const workArea: PhysicalRect = {
      x: monitor.workArea.position.x,
      y: monitor.workArea.position.y,
      width: monitor.workArea.size.width,
      height: monitor.workArea.size.height,
    };
    const latestStatus = getStatus();
    onCursorSample?.({
      cursor: { x: cursor.x, y: cursor.y },
      windowRect,
      workArea,
      scaleFactor,
      status: latestStatus,
    });

    if (
      status === "emerging" ||
      status === "retreating" ||
      status === "error"
    ) {
      return null;
    }

    const rawThresholds = getThresholds();
    // Scale logical pixel thresholds into physical pixels so HiDPI monitors
    // keep the same comfortable wake/hide feel as 100% displays.
    const scaledThresholds: ProximityThresholds = {
      wakeDistancePx: rawThresholds.wakeDistancePx * scaleFactor,
      hideDistancePx: rawThresholds.hideDistancePx * scaleFactor,
    };

    return proximityIntent(
      latestStatus,
      { x: cursor.x, y: cursor.y },
      windowRect,
      workArea,
      scaledThresholds,
    );
  }
}
