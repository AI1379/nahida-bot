import type { PetWindowEdge } from "./config";
import type { PetRuntimeStatus } from "./runtime";

export interface PhysicalRect {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface PhysicalSize {
  width: number;
  height: number;
}

export interface PhysicalPoint {
  x: number;
  y: number;
}

export interface LocalClipRect {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

export interface PetWindowAnchor {
  /** Logical coordinate along the top/bottom edge (null = default right-aligned). */
  x: number | null;
  /** Logical coordinate along the left/right edge (null = default bottom-aligned). */
  y: number | null;
}

function visibleLength(
  status: PetRuntimeStatus,
  axisLength: number,
  exposedPx: number,
): number {
  const exposed = Math.min(axisLength, Math.max(1, exposedPx));
  if (status === "hidden" || status === "retreating") return exposed;
  if (status === "peek") {
    return Math.min(axisLength, Math.max(exposed * 3, axisLength * 0.28));
  }
  return axisLength;
}

// The native window stays on its display. Move just the WebView content
// so a tucked window never changes monitor or DPI at a shared boundary.
export function petSlideOffset(
  edge: PetWindowEdge,
  status: PetRuntimeStatus,
  size: PhysicalSize,
  exposedPx: number,
  standing: boolean,
): PhysicalPoint {
  if (standing) {
    return { x: 0, y: status === "hidden" || status === "retreating" ? size.height : 0 };
  }
  const hiddenX = Math.round(size.width - visibleLength(status, size.width, exposedPx));
  const hiddenY = Math.round(size.height - visibleLength(status, size.height, exposedPx));
  return {
    x: edge === "left" ? -hiddenX : edge === "right" ? hiddenX : 0,
    y: edge === "top" ? -hiddenY : edge === "bottom" ? hiddenY : 0,
  };
}

function clampAxis(value: number, min: number, max: number): number {
  if (max < min) return min;
  return Math.max(min, Math.min(max, value));
}

export function petWindowPosition(
  workArea: PhysicalRect,
  windowSize: PhysicalSize,
  edge: PetWindowEdge,
  status: PetRuntimeStatus,
  exposedPx: number,
  customAnchor?: PetWindowAnchor,
  scaleFactor = 1,
): PhysicalPoint {
  const right = workArea.x + workArea.width;
  const bottom = workArea.y + workArea.height;
  const horizontalVisible = visibleLength(
    status,
    windowSize.width,
    exposedPx,
  );
  const verticalVisible = visibleLength(
    status,
    windowSize.height,
    exposedPx,
  );
  const safeScale =
    Number.isFinite(scaleFactor) && scaleFactor > 0 ? scaleFactor : 1;

  const customY =
    customAnchor?.y !== null &&
    customAnchor?.y !== undefined &&
    Number.isFinite(customAnchor.y)
      ? clampAxis(
          workArea.y + customAnchor.y * safeScale,
          workArea.y,
          bottom - windowSize.height,
        )
      : bottom - windowSize.height;

  const customX =
    customAnchor?.x !== null &&
    customAnchor?.x !== undefined &&
    Number.isFinite(customAnchor.x)
      ? clampAxis(
          workArea.x + customAnchor.x * safeScale,
          workArea.x,
          right - windowSize.width,
        )
      : right - windowSize.width;

  let point: PhysicalPoint;
  switch (edge) {
    case "left":
      point = {
        x: workArea.x - windowSize.width + horizontalVisible,
        y: customY,
      };
      break;
    case "right":
      point = {
        x: right - horizontalVisible,
        y: customY,
      };
      break;
    case "top":
      point = {
        x: customX,
        y: workArea.y - windowSize.height + verticalVisible,
      };
      break;
    case "bottom":
      point = {
        x: customX,
        y: bottom - verticalVisible,
      };
      break;
  }

  return {
    x: Math.round(point.x),
    y: Math.round(point.y),
  };
}

/**
 * Computes the window-local clip region that keeps the pet strictly inside its
 * own monitor's work area so tucked portions never bleed into adjacent screens.
 * Returns `null` when the entire window already fits inside `workArea`.
 */
export function windowClipRectInWindowCoords(
  workArea: PhysicalRect,
  windowPosition: PhysicalPoint,
  windowSize: PhysicalSize,
): LocalClipRect | null {
  const left = Math.max(0, Math.round(workArea.x - windowPosition.x));
  const top = Math.max(0, Math.round(workArea.y - windowPosition.y));
  const right = Math.min(
    Math.round(windowSize.width),
    Math.round(workArea.x + workArea.width - windowPosition.x),
  );
  const bottom = Math.min(
    Math.round(windowSize.height),
    Math.round(workArea.y + workArea.height - windowPosition.y),
  );

  if (
    left <= 0 &&
    top <= 0 &&
    right >= Math.round(windowSize.width) &&
    bottom >= Math.round(windowSize.height)
  ) {
    return null;
  }

  return {
    left: Math.max(0, left),
    top: Math.max(0, top),
    right: Math.max(left + 1, right),
    bottom: Math.max(top + 1, bottom),
  };
}
