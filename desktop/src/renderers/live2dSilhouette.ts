import type { CubismCoreModelDebugApi } from "./live2dDebug";

export interface SilhouetteSlice {
  minX: number;
  maxX: number;
}

export interface ModelSilhouetteProfile {
  /** Model-space overall bounding box of visible drawables. */
  minX: number;
  minY: number;
  maxX: number;
  maxY: number;
  /** Horizontal span per vertical band from minY to maxY. */
  slices: Array<SilhouetteSlice | null>;
}

export interface ModelTransformMetrics {
  pixelsPerUnit: number;
  originalWidth: number;
  originalHeight: number;
}

const DEFAULT_SLICE_COUNT = 20;
const MIN_VISIBLE_OPACITY = 0.05;

/**
 * Builds a vertical-band silhouette profile from the model's visible drawables
 * in Live2D internal model space (`[0..originalWidth, 0..originalHeight]`).
 *
 * This lets pointer hit-testing ignore empty transparent margins around the
 * character without needing WebGL `readPixels` or `preserveDrawingBuffer`.
 */
export function buildModelSilhouetteProfile(
  coreModel: CubismCoreModelDebugApi,
  metrics: ModelTransformMetrics,
  sliceCount = DEFAULT_SLICE_COUNT,
): ModelSilhouetteProfile | null {
  const drawableCount = coreModel.getDrawableCount?.() ?? 0;
  if (
    drawableCount <= 0 ||
    !Number.isFinite(metrics.pixelsPerUnit) ||
    metrics.pixelsPerUnit <= 0 ||
    metrics.originalWidth <= 0 ||
    metrics.originalHeight <= 0
  ) {
    return null;
  }

  const halfW = metrics.originalWidth / 2;
  const halfH = metrics.originalHeight / 2;
  const points: Array<{ x: number; y: number }> = [];
  let minX = Number.POSITIVE_INFINITY;
  let minY = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  let maxY = Number.NEGATIVE_INFINITY;

  for (let index = 0; index < drawableCount; index += 1) {
    const opacity = coreModel.getDrawableOpacity?.(index) ?? 1;
    const visible = coreModel.getDrawableDynamicFlagIsVisible?.(index) ?? true;
    if (!visible || opacity < MIN_VISIBLE_OPACITY) continue;

    const vertices =
      coreModel.getDrawableVertexPositions?.(index) ??
      coreModel.getDrawableVertices?.(index);
    if (!vertices || vertices.length < 2) continue;

    for (let cursor = 0; cursor < vertices.length - 1; cursor += 2) {
      const vx = vertices[cursor];
      const vy = vertices[cursor + 1];
      if (!Number.isFinite(vx) || !Number.isFinite(vy)) continue;
      const x = vx * metrics.pixelsPerUnit + halfW;
      const y = -vy * metrics.pixelsPerUnit + halfH;
      points.push({ x, y });
      if (x < minX) minX = x;
      if (x > maxX) maxX = x;
      if (y < minY) minY = y;
      if (y > maxY) maxY = y;
    }
  }

  if (!points.length || maxX <= minX || maxY <= minY) return null;

  const bands = Math.max(4, Math.round(sliceCount));
  const slices: Array<SilhouetteSlice | null> = Array.from(
    { length: bands },
    () => null,
  );
  const height = maxY - minY;

  for (const point of points) {
    const ratio = (point.y - minY) / height;
    const band = Math.min(bands - 1, Math.max(0, Math.floor(ratio * bands)));
    const existing = slices[band];
    if (!existing) {
      slices[band] = { minX: point.x, maxX: point.x };
    } else {
      if (point.x < existing.minX) existing.minX = point.x;
      if (point.x > existing.maxX) existing.maxX = point.x;
    }
  }

  return { minX, minY, maxX, maxY, slices };
}

/**
 * Tests whether a model-space point hits the visible character silhouette,
 * applying a small padding margin so edges feel forgiving to click/drag.
 */
export function hitTestSilhouetteProfile(
  profile: ModelSilhouetteProfile,
  modelX: number,
  modelY: number,
  paddingModelPx = 12,
): boolean {
  if (
    modelX < profile.minX - paddingModelPx ||
    modelX > profile.maxX + paddingModelPx ||
    modelY < profile.minY - paddingModelPx ||
    modelY > profile.maxY + paddingModelPx
  ) {
    return false;
  }

  const height = profile.maxY - profile.minY;
  if (height <= 0 || !profile.slices.length) return true;

  const clampedY = Math.min(profile.maxY, Math.max(profile.minY, modelY));
  const band = Math.min(
    profile.slices.length - 1,
    Math.max(
      0,
      Math.floor(((clampedY - profile.minY) / height) * profile.slices.length),
    ),
  );

  // Check the target band plus its immediate neighbors so thin meshes or small
  // gaps between bands never cause flickering click-through edges.
  for (let delta = -1; delta <= 1; delta += 1) {
    const slice = profile.slices[band + delta];
    if (
      slice &&
      modelX >= slice.minX - paddingModelPx &&
      modelX <= slice.maxX + paddingModelPx
    ) {
      return true;
    }
  }

  return false;
}
