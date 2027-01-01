import { invoke, isTauri } from "@tauri-apps/api/core";
import { PhysicalPosition, PhysicalSize } from "@tauri-apps/api/dpi";
import { getCurrentWindow } from "@tauri-apps/api/window";

import { desktopWindowDefaults } from "@/config/desktopRuntimeDefaults";
import type { DesktopWindowState } from "@/domain/config";
import {
  petDragTarget, petSize, placementForDisplay, resolvePetDisplay, restingPosition,
  type PetDisplay,
} from "@/domain/petDisplays";
import type { PetProximityLayout } from "@/domain/petProximity";
import {
  petSlideOffset, windowClipRectInWindowCoords,
  type LocalClipRect, type PhysicalPoint,
} from "@/domain/petWindow";
import type { PetRuntimeState, PetRuntimeStatus } from "@/domain/runtime";

interface PetWindowUpdate {
  runtime: PetRuntimeState;
  state: DesktopWindowState;
  focus: boolean;
}

type DragTarget = NonNullable<ReturnType<typeof petDragTarget>>;

function followsModelHover(status: PetRuntimeStatus | null): boolean {
  return status === "emerged" || status === "speaking";
}

export class PetWindowController {
  private readonly displays: () => PetDisplay[];
  private initialized = false;
  private generation = 0;
  private pending: PetWindowUpdate | null = null;
  private busy = false;
  private disposed = false;
  private grab: PhysicalPoint | null = null;
  private pendingDrag: DragTarget | null = null;
  private lastDrag: DragTarget | null = null;
  private latest: PetWindowUpdate | null = null;
  private lastAlwaysOnTop: boolean | null = null;
  private lastClickThrough: boolean | null = null;
  private pendingHover: boolean | null = null;
  private lastClipKey = "";
  private lastStatus: PetRuntimeStatus | null = null;
  private layout: PetProximityLayout | null = null;
  private offset = { x: 0, y: 0 };

  onSlideSettled: ((phase: "emerge" | "retreat") => void) | null = null;
  onOffset: ((logical: PhysicalPoint) => void) | null = null;

  constructor(displays: () => PetDisplay[]) {
    this.displays = displays;
  }

  schedule(
    runtime: PetRuntimeState,
    windowState: DesktopWindowState,
    options: { focusOnInteractive?: boolean } = {},
  ): void {
    if (this.disposed || !isTauri()) return;
    this.latest = {
      runtime: { ...runtime },
      state: { ...windowState },
      focus: options.focusOnInteractive ?? true,
    };
    this.pending = this.latest;
    this.generation++;
    if (!this.busy) void this.drainUpdates();
  }

  async setDynamicClickThrough(ignore: boolean): Promise<void> {
    if (this.disposed || !this.initialized || this.grab || this.pendingDrag) return;
    if (!this.busy && this.lastClickThrough === ignore) return;
    // Keep only the latest sample, including a reversal of an in-flight write.
    this.pendingHover = ignore;
    if (!this.busy) await this.drainUpdates();
  }

  private async applyClickThrough(ignore: boolean): Promise<void> {
    if (this.lastClickThrough === ignore) return;
    this.lastClickThrough = null;
    try {
      await invoke("set_pet_click_through", { ignore });
    } catch {
      await getCurrentWindow().setIgnoreCursorEvents(ignore);
      await invoke("polish_pet_window");
    }
    this.lastClickThrough = ignore;
  }

  async reportHitRect(rect: LocalClipRect | null): Promise<void> {
    if (this.disposed || !isTauri()) return;
    await invoke("set_pet_hit_rect", {
      left: rect?.left ?? null, top: rect?.top ?? null,
      right: rect?.right ?? null, bottom: rect?.bottom ?? null,
    }).catch(() => {});
  }

  beginDrag(grab: PhysicalPoint): void {
    if (this.disposed || !this.layout) return;
    this.pendingHover = null;
    this.grab = grab;
    this.lastDrag = null;
    this.generation++;
  }

  dragTo(cursor: PhysicalPoint): void {
    if (!this.grab || !this.latest) return;
    const target = petDragTarget(this.latest.state, this.displays(), cursor, this.grab);
    if (!target) return;
    this.pendingDrag = this.lastDrag = target;
    if (!this.busy) void this.drainUpdates();
  }

  endDrag(cursor: PhysicalPoint | null) {
    if (!this.grab || !this.latest) return null;
    const screens = this.displays();
    const target = cursor
      ? petDragTarget(this.latest.state, screens, cursor, this.grab)
      : this.lastDrag && screens.includes(this.lastDrag.display) ? this.lastDrag : null;
    this.grab = null;
    this.lastDrag = null;
    if (target) {
      this.pendingDrag = {
        ...target,
        position: restingPosition(target.display, target.size, target.placement, this.latest.state.mode === "stand"),
      };
    } else {
      this.pendingDrag = null;
      this.pending = this.latest;
    }
    if (!this.busy) void this.drainUpdates();
    return target;
  }

  getLastMetrics(): PetProximityLayout | null {
    const layout = this.layout;
    if (!layout || !this.initialized) return null;
    return {
      ...layout,
      position: {
        x: layout.position.x + this.offset.x,
        y: layout.position.y + this.offset.y,
      },
    };
  }

  dispose(): void {
    this.disposed = true;
    this.pendingHover = null;
    this.grab = null;
    this.pendingDrag = this.pending = null;
    this.generation++;
  }

  // Geometry and click-through share a single writer. Finish the final snap
  // before accepting hit tests for the new position.
  private async drainUpdates(): Promise<void> {
    this.busy = true;
    try {
      while (!this.disposed) {
        if (this.pendingDrag && this.latest) {
          const target = this.pendingDrag;
          this.pendingDrag = null;
          if (this.lastClickThrough !== false) await this.applyClickThrough(false);
          if (this.disposed) break;
          await this.moveFrame({
            position: target.position, physicalSize: target.size, display: target.display,
            displays: this.displays(), edge: target.placement.edge, mode: this.latest.state.mode,
          });
          continue;
        }
        if (this.grab) break;
        if (this.pending) {
          const update = this.pending;
          this.pending = null;
          await this.apply(update, this.generation);
          continue;
        }
        if (this.pendingHover === null) break;
        const ignore = this.pendingHover;
        this.pendingHover = null;
        await this.applyClickThrough(ignore);
      }
    } catch (error) {
      console.error("Failed to update the pet window", error);
    } finally {
      this.busy = false;
      const waiting = this.pending || this.pendingHover !== null;
      if (!this.disposed && (this.pendingDrag || (!this.grab && waiting))) {
        void this.drainUpdates();
      }
    }
  }

  private async moveFrame(layout: PetProximityLayout) {
    const appWindow = getCurrentWindow();
    const { display, position, physicalSize } = layout;
    const previous = this.layout;
    const changedDisplay = previous?.display !== display;
    const resize = changedDisplay || previous?.physicalSize.width !== physicalSize.width ||
      previous?.physicalSize.height !== physicalSize.height;
    const move = () => appWindow.setPosition(new PhysicalPosition(position.x, position.y));
    // Move first on display changes so Windows has applied the target DPI
    // before setting the exact size in physical pixels.
    if (changedDisplay) await move();
    if (resize) await appWindow.setSize(new PhysicalSize(physicalSize.width, physicalSize.height));
    if (resize || previous?.position.x !== position.x || previous?.position.y !== position.y) {
      await move();
    }
    // Any hover received before the move completed used the previous frame.
    // Let the next cursor poll decide whether the new location is transparent.
    this.pendingHover = null;
    this.layout = layout;
  }

  private translate(offset: PhysicalPoint, scale: number) {
    this.offset = offset;
    this.onOffset?.({ x: offset.x / scale, y: offset.y / scale });
  }

  private async clip(clip: LocalClipRect | null) {
    const key = JSON.stringify(clip);
    if (this.lastClipKey === key) return;
    await invoke("clip_pet_window_to_rect", {
      left: clip?.left ?? null, top: clip?.top ?? null,
      right: clip?.right ?? null, bottom: clip?.bottom ?? null,
    }).then(() => { this.lastClipKey = key; }).catch(() => {});
  }

  private async apply({ runtime, state, focus }: PetWindowUpdate, token: number) {
    const displays = this.displays();
    const display = resolvePetDisplay(displays, state.monitorId);
    if (!display) return;
    const appWindow = getCurrentWindow();
    const size = petSize(state, display);
    const placement = placementForDisplay(state, display);
    const standing = state.mode === "stand";
    const position = restingPosition(display, size, placement, standing);
    const scale = display.scaleFactor;
    const offsetFor = (status: PetRuntimeStatus) =>
      petSlideOffset(placement.edge, status, size, state.exposedPx * scale, standing);
    const target = offsetFor(runtime.status);
    const oldStatus = this.lastStatus;
    // Speech does not change the hit target. If tao rewrites the style during
    // a topmost update, restore the actual hover decision, not the default.
    const keepInput = oldStatus === runtime.status ||
      (followsModelHover(oldStatus) && followsModelHover(runtime.status));
    const ignore = keepInput ? this.lastClickThrough ?? runtime.clickThrough : runtime.clickThrough;
    const previous = this.layout;
    const sameEdge = previous?.display.id === display.id &&
      previous.edge === placement.edge && previous.mode === state.mode;
    const transition = runtime.status === "emerging" || runtime.status === "retreating";
    const peek = sameEdge && ((oldStatus === "peek" && runtime.status === "hidden") ||
      (oldStatus === "hidden" && runtime.status === "peek"));
    const animate = transition || peek;
    const start = sameEdge ? this.offset
      : runtime.status === "emerging" ? offsetFor("hidden") : { x: 0, y: 0 };

    await this.moveFrame({
      display, displays, physicalSize: size, position, edge: placement.edge, mode: state.mode,
    });
    if (token !== this.generation) return;
    if (state.alwaysOnTop !== this.lastAlwaysOnTop) {
      await appWindow.setAlwaysOnTop(state.alwaysOnTop);
      this.lastAlwaysOnTop = state.alwaysOnTop;
      this.lastClickThrough = null;
      if (token !== this.generation) return;
    }
    this.translate(animate ? start : target, scale);
    if (animate) await this.clip(null);
    if (token !== this.generation) return;
    if (!this.initialized) {
      await appWindow.show();
      this.initialized = true;
      if (token !== this.generation) return;
    }
    await this.applyClickThrough(ignore);
    if (token !== this.generation) return;
    this.lastStatus = runtime.status;
    if (animate) {
      const duration = peek ? desktopWindowDefaults.peekSlideDurationMs : desktopWindowDefaults.slideDurationMs;
      const started = performance.now();
      while (token === this.generation) {
        await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
        if (token !== this.generation) return;
        const progress = Math.min((performance.now() - started) / duration, 1);
        const eased = runtime.status === "retreating" ? progress ** 2 : 1 - (1 - progress) ** 3;
        this.translate({
          x: Math.round(start.x + (target.x - start.x) * eased),
          y: Math.round(start.y + (target.y - start.y) * eased),
        }, scale);
        if (progress >= 1) break;
      }
    }
    if (token !== this.generation) return;
    // The viewport clips animation frames. Restrict the native region to
    // the same visible strip once it has settled.
    await this.clip(windowClipRectInWindowCoords({ ...target, ...size }, { x: 0, y: 0 }, size));
    if (token !== this.generation) return;
    if (transition) this.onSlideSettled?.(runtime.status === "emerging" ? "emerge" : "retreat");
    if (runtime.interactionMode === "interactive" && oldStatus !== "chat" && focus) {
      await appWindow.setFocus();
    }
  }
}
