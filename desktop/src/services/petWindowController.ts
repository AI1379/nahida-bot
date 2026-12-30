import { invoke, isTauri } from "@tauri-apps/api/core";
import { LogicalSize, PhysicalPosition } from "@tauri-apps/api/dpi";
import {
  currentMonitor,
  getCurrentWindow,
  primaryMonitor,
} from "@tauri-apps/api/window";

import { desktopWindowDefaults } from "@/config/desktopRuntimeDefaults";
import type { DesktopWindowState } from "@/domain/config";
import {
  petWindowPosition,
  windowClipRectInWindowCoords,
  type LocalClipRect,
  type PhysicalPoint,
  type PhysicalRect,
  type PhysicalSize,
} from "@/domain/petWindow";
import type { PetRuntimeState, PetRuntimeStatus } from "@/domain/runtime";

interface SlideRequest {
  appWindow: ReturnType<typeof getCurrentWindow>;
  workArea: PhysicalRect;
  physicalSize: PhysicalSize;
  target: PhysicalPoint;
  phase: "emerge" | "retreat" | "peek";
  durationMs: number;
  token: number;
}

interface PetWindowUpdate {
  runtime: PetRuntimeState;
  windowState: DesktopWindowState;
  focusOnInteractive: boolean;
}

function easeOutCubic(t: number): number {
  return 1 - (1 - t) ** 3;
}

function easeInQuad(t: number): number {
  return t * t;
}

function clipKey(clip: LocalClipRect | null): string {
  return clip
    ? `${clip.left},${clip.top},${clip.right},${clip.bottom}`
    : "none";
}

export class PetWindowController {
  private initialized = false;
  private animationToken = 0;
  private pendingUpdate: PetWindowUpdate | null = null;
  private applyingUpdate = false;
  private disposed = false;
  private dragging = false;

  // Cached native window state to skip redundant Win32/Tauri mutations.
  private lastSizeKey = "";
  private lastAlwaysOnTop: boolean | null = null;
  private lastClickThrough: boolean | null = null;
  private lastClipKey: string | null = null;
  private lastStatus: PetRuntimeStatus | null = null;
  private lastPosition: PhysicalPoint | null = null;
  private lastWorkArea: PhysicalRect | null = null;
  private lastPhysicalSize: PhysicalSize | null = null;
  private lastScaleFactor = 1;
  private activeSlide: {
    phase: "emerge" | "retreat" | "peek";
    target: PhysicalPoint;
  } | null = null;

  /**
   * Invoked when an emerging/retreating slide finishes without being
   * superseded by a newer state, so the runtime can settle the transition.
   */
  onSlideSettled: ((phase: "emerge" | "retreat") => void) | null = null;

  schedule(
    runtime: PetRuntimeState,
    windowState: DesktopWindowState,
    options: { focusOnInteractive?: boolean } = {},
  ): void {
    if (this.disposed) return;

    // Avoid canceling an active slide that is already heading to the same
    // phase/status with unchanged window geometry.
    if (
      this.activeSlide &&
      this.lastWorkArea &&
      this.lastPhysicalSize &&
      (runtime.status === "emerging" || runtime.status === "retreating")
    ) {
      const incomingPhase =
        runtime.status === "emerging" ? "emerge" : "retreat";
      const exposedPx = windowState.exposedPx * this.lastScaleFactor;
      const incomingTarget = petWindowPosition(
        this.lastWorkArea,
        this.lastPhysicalSize,
        windowState.edge,
        runtime.status,
        exposedPx,
        { x: windowState.x, y: windowState.y },
        this.lastScaleFactor,
      );
      if (
        this.activeSlide.phase === incomingPhase &&
        this.activeSlide.target.x === incomingTarget.x &&
        this.activeSlide.target.y === incomingTarget.y &&
        this.lastSizeKey === `${windowState.width}x${windowState.height}` &&
        this.lastAlwaysOnTop === windowState.alwaysOnTop &&
        this.lastClickThrough === runtime.clickThrough
      ) {
        return;
      }
    }

    this.pendingUpdate = {
      runtime: { ...runtime },
      windowState: { ...windowState },
      focusOnInteractive: options.focusOnInteractive ?? true,
    };
    this.cancelCurrentUpdate();
    if (!this.applyingUpdate) {
      void this.drainUpdates();
    }
  }

  /**
   * Toggles OS click-through directly without re-running layout/position work.
   * Used by silhouette hit-testing so transparent margins stay click-through
   * while hovering the character immediately enables direct interaction.
   */
  async setDynamicClickThrough(ignore: boolean): Promise<void> {
    if (this.disposed || !isTauri() || !this.initialized) return;
    if (this.lastClickThrough === ignore) return;
    this.lastClickThrough = ignore;
    await this.applyClickThroughNative(getCurrentWindow(), ignore);
  }

  /** Reports the tight visible character hit rect (screen physical px) to Rust. */
  async reportHitRect(rect: LocalClipRect | null): Promise<void> {
    if (this.disposed || !isTauri()) return;
    await invoke("set_pet_hit_rect", {
      left: rect?.left ?? null,
      top: rect?.top ?? null,
      right: rect?.right ?? null,
      bottom: rect?.bottom ?? null,
    }).catch(() => {});
  }

  beginDrag(): void {
    this.dragging = true;
    this.cancelCurrentUpdate();
  }

  async dragTo(
    edge: DesktopWindowState["edge"],
    logicalAxisOffset: number,
  ): Promise<{ x: number | null; y: number | null } | null> {
    if (this.disposed || !isTauri() || !this.lastWorkArea || !this.lastPhysicalSize) {
      return null;
    }
    const scale = this.lastScaleFactor;
    const anchor =
      edge === "left" || edge === "right"
        ? { x: null, y: logicalAxisOffset }
        : { x: logicalAxisOffset, y: null };
    const target = petWindowPosition(
      this.lastWorkArea,
      this.lastPhysicalSize,
      edge,
      "emerged",
      0,
      anchor,
      scale,
    );
    const appWindow = getCurrentWindow();
    this.lastPosition = target;
    await appWindow.setPosition(new PhysicalPosition(target.x, target.y));
    const clampedLogicalY = Math.round((target.y - this.lastWorkArea.y) / scale);
    const clampedLogicalX = Math.round((target.x - this.lastWorkArea.x) / scale);
    return edge === "left" || edge === "right"
      ? { x: null, y: clampedLogicalY }
      : { x: clampedLogicalX, y: null };
  }

  endDrag(): void {
    this.dragging = false;
  }

  getLastMetrics(): {
    workArea: PhysicalRect;
    physicalSize: PhysicalSize;
    scaleFactor: number;
    position: PhysicalPoint;
  } | null {
    if (!this.lastWorkArea || !this.lastPhysicalSize || !this.lastPosition) {
      return null;
    }
    return {
      workArea: this.lastWorkArea,
      physicalSize: this.lastPhysicalSize,
      scaleFactor: this.lastScaleFactor,
      position: this.lastPosition,
    };
  }

  dispose(): void {
    this.disposed = true;
    this.dragging = false;
    this.pendingUpdate = null;
    this.activeSlide = null;
    this.cancelCurrentUpdate();
  }

  private cancelCurrentUpdate(): void {
    this.animationToken += 1;
    this.activeSlide = null;
  }

  private async drainUpdates(): Promise<void> {
    this.applyingUpdate = true;
    try {
      while (!this.disposed && this.pendingUpdate) {
        const update = this.pendingUpdate;
        this.pendingUpdate = null;
        if (this.dragging) continue;
        await this.apply(
          update.runtime,
          update.windowState,
          update.focusOnInteractive,
        );
      }
    } catch (error) {
      console.error("Failed to update the pet window", error);
    } finally {
      this.applyingUpdate = false;
      if (!this.disposed && this.pendingUpdate && !this.dragging) {
        void this.drainUpdates();
      }
    }
  }

  private async applyClickThroughNative(
    appWindow: ReturnType<typeof getCurrentWindow>,
    ignore: boolean,
  ): Promise<void> {
    try {
      await invoke("set_pet_click_through", { ignore });
    } catch {
      await appWindow.setIgnoreCursorEvents(ignore);
      await invoke("polish_pet_window").catch(() => {});
    }
  }

  private async applyClipNative(
    workArea: PhysicalRect,
    position: PhysicalPoint,
    size: PhysicalSize,
  ): Promise<void> {
    const clip = windowClipRectInWindowCoords(workArea, position, size);
    const key = clipKey(clip);
    if (key === this.lastClipKey) return;
    this.lastClipKey = key;
    await invoke("clip_pet_window_to_rect", {
      left: clip?.left ?? null,
      top: clip?.top ?? null,
      right: clip?.right ?? null,
      bottom: clip?.bottom ?? null,
    }).catch(() => {});
  }

  private async apply(
    runtime: PetRuntimeState,
    windowState: DesktopWindowState,
    focusOnInteractive: boolean,
  ): Promise<void> {
    if (!isTauri()) return;
    const token = ++this.animationToken;

    const appWindow = getCurrentWindow();
    const monitor = (await currentMonitor()) ?? (await primaryMonitor());
    if (!monitor || token !== this.animationToken) return;

    const logicalSize = new LogicalSize(windowState.width, windowState.height);
    const physicalSize = logicalSize.toPhysical(monitor.scaleFactor);
    const workArea: PhysicalRect = {
      x: monitor.workArea.position.x,
      y: monitor.workArea.position.y,
      width: monitor.workArea.size.width,
      height: monitor.workArea.size.height,
    };
    this.lastWorkArea = workArea;
    this.lastPhysicalSize = physicalSize;
    this.lastScaleFactor = monitor.scaleFactor;

    const exposedPx = windowState.exposedPx * monitor.scaleFactor;
    const anchor = { x: windowState.x, y: windowState.y };
    const target = petWindowPosition(
      workArea,
      physicalSize,
      windowState.edge,
      runtime.status,
      exposedPx,
      anchor,
      monitor.scaleFactor,
    );

    const nextSizeKey = `${windowState.width}x${windowState.height}`;
    if (nextSizeKey !== this.lastSizeKey) {
      await appWindow.setSize(logicalSize);
      if (token !== this.animationToken) return;
      this.lastSizeKey = nextSizeKey;
    }

    if (windowState.alwaysOnTop !== this.lastAlwaysOnTop) {
      await appWindow.setAlwaysOnTop(windowState.alwaysOnTop);
      if (token !== this.animationToken) return;
      this.lastAlwaysOnTop = windowState.alwaysOnTop;
    }

    if (runtime.clickThrough !== this.lastClickThrough) {
      await this.applyClickThroughNative(appWindow, runtime.clickThrough);
      if (token !== this.animationToken) return;
      this.lastClickThrough = runtime.clickThrough;
    }

    const previousStatus = this.lastStatus;
    this.lastStatus = runtime.status;

    if (!this.initialized) {
      const initialTarget =
        runtime.status === "emerging"
          ? petWindowPosition(
              workArea,
              physicalSize,
              windowState.edge,
              "hidden",
              exposedPx,
              anchor,
              monitor.scaleFactor,
            )
          : target;
      await appWindow.setPosition(
        new PhysicalPosition(initialTarget.x, initialTarget.y),
      );
      if (token !== this.animationToken) return;
      this.lastPosition = initialTarget;
      await this.applyClipNative(workArea, initialTarget, physicalSize);
      if (token !== this.animationToken) return;
      await appWindow.show();
      if (token !== this.animationToken) return;
      this.initialized = true;
    }

    const isPeekGlide =
      this.initialized &&
      ((previousStatus === "hidden" && runtime.status === "peek") ||
        (previousStatus === "peek" && runtime.status === "hidden"));

    if (runtime.status === "emerging" || runtime.status === "retreating") {
      await this.slideTo({
        appWindow,
        workArea,
        physicalSize,
        target,
        phase: runtime.status === "emerging" ? "emerge" : "retreat",
        durationMs: desktopWindowDefaults.slideDurationMs,
        token,
      });
    } else if (isPeekGlide) {
      await this.slideTo({
        appWindow,
        workArea,
        physicalSize,
        target,
        phase: "peek",
        durationMs: desktopWindowDefaults.peekSlideDurationMs,
        token,
      });
    } else if (
      !this.lastPosition ||
      this.lastPosition.x !== target.x ||
      this.lastPosition.y !== target.y
    ) {
      await appWindow.setPosition(new PhysicalPosition(target.x, target.y));
      if (token !== this.animationToken) return;
      this.lastPosition = target;
      await this.applyClipNative(workArea, target, physicalSize);
    }
    if (token !== this.animationToken) return;

    if (runtime.interactionMode === "interactive" && focusOnInteractive) {
      await appWindow.setFocus();
    }
  }

  private async slideTo(request: SlideRequest): Promise<void> {
    const {
      appWindow,
      workArea,
      physicalSize,
      target,
      phase,
      durationMs,
      token,
    } = request;
    const start = await appWindow.outerPosition();
    if (token !== this.animationToken) return;

    this.activeSlide = { phase, target };
    const ease = phase === "retreat" ? easeInQuad : easeOutCubic;
    const startedAt = performance.now();

    try {
      while (token === this.animationToken) {
        await new Promise<void>((resolve) => {
          requestAnimationFrame(() => resolve());
        });
        if (token !== this.animationToken) return;

        const progress = Math.min(
          (performance.now() - startedAt) / durationMs,
          1,
        );
        const eased = ease(progress);
        const nextPos = {
          x: Math.round(start.x + (target.x - start.x) * eased),
          y: Math.round(start.y + (target.y - start.y) * eased),
        };
        await appWindow.setPosition(new PhysicalPosition(nextPos.x, nextPos.y));
        if (token !== this.animationToken) return;
        this.lastPosition = nextPos;
        await this.applyClipNative(workArea, nextPos, physicalSize);
        if (token !== this.animationToken) return;
        if (progress >= 1) break;
      }
    } finally {
      if (token === this.animationToken) {
        this.activeSlide = null;
      }
    }

    if (phase === "emerge" || phase === "retreat") {
      this.onSlideSettled?.(phase);
    }
  }
}
