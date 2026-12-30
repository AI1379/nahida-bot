import type { DesktopWindowState, PetPlacement, PetWindowEdge } from "./config";
import { petWindowPosition, type PhysicalPoint, type PhysicalRect, type PhysicalSize } from "./petWindow";

export interface PetDisplay {
  id: string;
  name: string | null;
  primary: boolean;
  bounds: PhysicalRect;
  workArea: PhysicalRect;
  scaleFactor: number;
}

export function resolvePetDisplay(displays: PetDisplay[], monitorId: string | null) {
  return displays.find((screen) => screen.id === monitorId)
    ?? displays.find((screen) => screen.primary)
    ?? displays[0] ?? null;
}

export function containsPoint(area: PhysicalRect, point: PhysicalPoint): boolean {
  return point.x >= area.x && point.x < area.x + area.width &&
    point.y >= area.y && point.y < area.y + area.height;
}

export function verticalEdge(edge: PetWindowEdge): boolean {
  return edge === "left" || edge === "right";
}

// Probe a physical pixel immediately across the edge at the pointer's coordinate.
// Monitor bounds determine adjacency. Taskbars change only the usable work area.
export function isSharedEdgeAt(
  display: PetDisplay,
  displays: PetDisplay[],
  edge: PetWindowEdge,
  cursor: PhysicalPoint,
): boolean {
  const { x, y, width, height } = display.bounds;
  const across = verticalEdge(edge)
    ? { x: edge === "left" ? x - 1 : x + width, y: cursor.y }
    : { x: cursor.x, y: edge === "top" ? y - 1 : y + height };
  return displays.some((other) => other.id !== display.id && containsPoint(other.bounds, across));
}

function fraction(value: number, travel: number): number {
  return travel > 0 ? Math.min(1, Math.max(0, value / travel)) : 0;
}

export function petSize(state: DesktopWindowState, display: PetDisplay): PhysicalSize {
  return {
    width: Math.min(display.workArea.width, Math.round(state.width * display.scaleFactor)),
    height: Math.min(display.workArea.height, Math.round(state.height * display.scaleFactor)),
  };
}

export function placementForDisplay(
  state: DesktopWindowState,
  display: PetDisplay,
): PetPlacement {
  const saved = state.placements[display.id];
  if (saved && Object.hasOwn(state.placements, display.id)) return saved;
  // Older installations stored a logical offset on the primary screen.
  const vertical = verticalEdge(state.edge);
  const value = vertical ? state.y : state.x;
  const size = petSize(state, display);
  const travel = vertical
    ? display.workArea.height - size.height
    : display.workArea.width - size.width;
  return {
    edge: state.edge,
    offset: display.primary && value !== null ? fraction(value * display.scaleFactor, travel) : null,
    standingX: null,
  };
}

export function restingPosition(
  display: PetDisplay,
  size: PhysicalSize,
  placement: PetPlacement,
  standing: boolean,
): PhysicalPoint {
  const { width, height } = display.workArea;
  const edge = standing ? "bottom" : placement.edge;
  const ratio = standing ? placement.standingX ?? 0.5 : placement.offset ?? 1;
  return petWindowPosition(display.workArea, size, edge, "emerged", 0, {
    x: (width - size.width) * ratio,
    y: (height - size.height) * ratio,
  });
}

function nearestEdge(area: PhysicalRect, cursor: PhysicalPoint, preferred: PetWindowEdge) {
  const distances: Record<PetWindowEdge, number> = {
    left: cursor.x - area.x, right: area.x + area.width - cursor.x,
    top: cursor.y - area.y, bottom: area.y + area.height - cursor.y,
  };
  let edge = preferred;
  for (const candidate of Object.keys(distances) as PetWindowEdge[]) {
    if (distances[candidate] < distances[edge]) edge = candidate;
  }
  return edge;
}

export function petDragTarget(
  state: DesktopWindowState,
  displays: PetDisplay[],
  cursor: PhysicalPoint,
  grab: PhysicalPoint,
) {
  const owner = resolvePetDisplay(displays, state.monitorId);
  const display = displays.find((d) => containsPoint(d.bounds, cursor)) ?? owner;
  if (!display) return null;
  const size = petSize(state, display);
  const area = display.workArea;
  const standing = state.mode === "stand";
  const x = fraction(cursor.x - area.x - grab.x * size.width, area.width - size.width);
  const y = fraction(cursor.y - area.y - grab.y * size.height, area.height - size.height);
  const saved = placementForDisplay(state, display);
  const edge = nearestEdge(area, cursor, saved.edge);
  const placement: PetPlacement = standing
    ? { ...saved, standingX: x }
    : { ...saved, edge, offset: verticalEdge(edge) ? y : x };
  return {
    display, size, placement,
    // Adjusting a temporary fallback must not forget the disconnected display.
    bind: display.id !== owner?.id,
    position: {
      x: area.x + Math.round(x * (area.width - size.width)),
      y: area.y + Math.round((standing ? 1 : y) * (area.height - size.height)),
    },
  };
}
