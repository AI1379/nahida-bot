import { describe, expect, it } from "vitest";
import { createDefaultLocalDesktopConfig } from "./config";
import { defaultModelManifest } from "@/config/live2dModelManifests";
import {
  isSharedEdgeAt, petDragTarget, petSize, placementForDisplay, resolvePetDisplay, restingPosition,
  type PetDisplay,
} from "./petDisplays";
import { PetProximityGate, type PetProximityLayout } from "./petProximity";
import { petSlideOffset } from "./petWindow";

const left: PetDisplay = {
  id: "A", name: "A", primary: true, scaleFactor: 1.25,
  bounds: { x: 0, y: 0, width: 2560, height: 1440 },
  workArea: { x: 0, y: 0, width: 2560, height: 1440 },
};
const right: PetDisplay = {
  id: "B", name: "B", primary: false, scaleFactor: 1.5,
  bounds: { x: 2560, y: 0, width: 2560, height: 1600 },
  workArea: { x: 2560, y: 0, width: 2560, height: 1540 },
};
const displays = [left, right];
const state = createDefaultLocalDesktopConfig(defaultModelManifest).windowState;
const grab = { x: 0.5, y: 0.5 };
const thresholds = { wakeDistancePx: 96, hideDistancePx: 220 };

describe("mixed-DPI pet placement", () => {
  it("recognizes the 160px outer section of an otherwise shared edge", () => {
    expect(isSharedEdgeAt(right, displays, "left", { x: 2570, y: 1439 })).toBe(true);
    expect(isSharedEdgeAt(right, displays, "left", { x: 2570, y: 1440 })).toBe(false);
    expect(isSharedEdgeAt(left, displays, "left", { x: 0, y: 70 })).toBe(false);
  });

  it("uses monitor bounds for seams and work areas for positioning above a taskbar", () => {
    const above = { ...right, bounds: { x: -500, y: -1600, width: 2560, height: 1600 },
      workArea: { x: -500, y: -1600, width: 2560, height: 1500 } };
    expect(isSharedEdgeAt(above, [left, above], "bottom", { x: 0, y: -101 })).toBe(true);
    expect(isSharedEdgeAt(left, [above, left], "top", { x: 2060, y: 0 })).toBe(false);
    expect(restingPosition(above, petSize(state, above), placementForDisplay(state, above), true))
      .toEqual({ x: 465, y: -1030 });
  });

  it("retains the axis of a legacy logical anchor on the primary", () => {
    const old = { ...state, y: 180 };
    expect(restingPosition(left, petSize(old, left), placementForDisplay(old, left), false))
      .toEqual({ x: 2035, y: 225 });
    expect(placementForDisplay(old, right).offset).toBeNull();
  });

  it.each([
    [2560, 770, "left"], [5100, 770, "right"], [3740, 20, "top"], [3740, 1550, "bottom"],
  ] as const)("binds a drop at %i,%i to the nearest edge %s", (x, y, edge) => {
    const drop = petDragTarget(state, displays, { x, y }, grab)!;
    expect(drop.bind).toBe(true);
    expect(drop.display).toBe(right);
    expect(drop.size).toEqual({ width: 630, height: 930 });
    expect(drop.placement.edge).toBe(edge);
  });

  it("restores a fractional position when screen size and DPI change", () => {
    const drop = petDragTarget(state, displays, { x: 2563, y: 770 }, grab)!;
    expect(drop.placement.offset).toBe(0.5);
    const changed = { ...right, scaleFactor: 1, workArea: { ...right.workArea, height: 1080 } };
    expect(restingPosition(changed, petSize(state, changed), drop.placement, false))
      .toEqual({ x: 2560, y: 230 });
  });

  it("keeps independent standing and docking positions on each screen", () => {
    const saved = { edge: "top" as const, offset: 0.25, standingX: null };
    const stand = { ...state, mode: "stand" as const, placements: { B: saved } };
    const drop = petDragTarget(stand, displays, { x: 5000, y: 100 }, grab)!;
    expect(drop.placement).toEqual({ ...saved, standingX: 1 });
    expect(drop.position).toEqual({ x: 4490, y: 610 });
    expect(restingPosition(right, drop.size, drop.placement, false)).toEqual({ x: 3043, y: 0 });
    expect(petSlideOffset("left", "hidden", drop.size, 42, true)).toEqual({ x: 0, y: 930 });
  });

  it("uses the primary without rebinding during a temporary disconnect", () => {
    const bound = { ...state, monitorId: "B" };
    expect(resolvePetDisplay([left], bound.monitorId)).toBe(left);
    expect(petDragTarget(bound, [left], { x: 12, y: 900 }, grab)?.bind).toBe(false);
    expect(resolvePetDisplay(displays, bound.monitorId)).toBe(right);
    expect(resolvePetDisplay([right, left], null)).toBe(left);
  });
});

describe("seam proximity", () => {
  const layout: PetProximityLayout = {
    display: right, displays, mode: "dock", edge: "left",
    position: { x: 1993, y: 610 }, physicalSize: { width: 630, height: 930 },
  };
  it("requires a 350ms dwell, ignoring fast passes and samples from the other side", () => {
    const gate = new PetProximityGate();
    const sample = (x: number, now: number) =>
      gate.sample("hidden", { x, y: 1000 }, layout, thresholds, now);
    expect(sample(2590, 0)).toBeNull();
    expect(sample(2559, 110)).toBeNull();
    expect(sample(2559, 600)).toBeNull();
    expect(sample(2560, 680)).toBeNull();
    expect(sample(2563, 1029)).toBeNull();
    expect(sample(2562, 1030)).toBe("peek");
    expect(gate.sample("peek", { x: 2595, y: 1020 }, layout, thresholds, 1100)).toBe("emerge");
    expect(gate.sample("peek", { x: 2559, y: 1000 }, layout, thresholds, 1150)).toBe("hide");
  });
  it("resets on movement or leaving the wake zone and responds immediately along outer sections", () => {
    const gate = new PetProximityGate();
    const sample = (x: number, y: number, now: number) =>
      gate.sample("hidden", { x, y }, layout, thresholds, now);
    expect(sample(2600, 900, 0)).toBeNull();
    expect(sample(2600, 1200, 360)).toBeNull();
    expect(sample(2900, 1200, 500)).toBeNull();
    expect(sample(2600, 1200, 760)).toBeNull();
    expect(sample(2700, 1450, 775)).toBe("peek");
  });
  it("never opens a manually hidden standing pet from a hover", () => {
    const gate = new PetProximityGate();
    expect(gate.sample("hidden", { x: 2570, y: 1500 }, { ...layout, mode: "stand" }, thresholds, 1000)).toBeNull();
  });
});
