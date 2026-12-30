import { describe, expect, it } from "vitest";

import {
  buildModelSilhouetteProfile,
  hitTestSilhouetteProfile,
} from "./live2dSilhouette";

describe("live2dSilhouette", () => {
  it("builds vertical silhouette bands ignoring invisible drawables and transparent margins", () => {
    // Drawable 0: narrow head near top (y = 0.8 => modelY = 200), x in [-0.2, 0.2] => [400, 600]
    // Drawable 1: wider skirt near bottom (y = -0.6 => modelY = 900), x in [-0.5, 0.5] => [250, 750]
    // Drawable 2: invisible background mesh that must be ignored
    const drawables = [
      { opacity: 1, visible: true, vertices: [-0.2, 0.8, 0.2, 0.8, -0.2, 0.4, 0.2, 0.4] },
      { opacity: 1, visible: true, vertices: [-0.5, -0.2, 0.5, -0.2, -0.5, -0.6, 0.5, -0.6] },
      { opacity: 0, visible: true, vertices: [-2, 2, 2, -2] },
    ];
    const coreModel = {
      getDrawableCount: () => drawables.length,
      getDrawableOpacity: (i: number) => drawables[i]!.opacity,
      getDrawableDynamicFlagIsVisible: (i: number) => drawables[i]!.visible,
      getDrawableVertexPositions: (i: number) => drawables[i]!.vertices,
    };

    const profile = buildModelSilhouetteProfile(coreModel, {
      pixelsPerUnit: 500,
      originalWidth: 1000,
      originalHeight: 1200,
    });

    expect(profile).not.toBeNull();
    // Point on the head hits.
    expect(hitTestSilhouetteProfile(profile!, 500, 250, 10)).toBe(true);
    // Point in empty space to the left of the narrow head misses, even though
    // it is inside the wider skirt's overall X bounding box.
    expect(hitTestSilhouetteProfile(profile!, 300, 250, 10)).toBe(false);
    // Point on the wider skirt hits.
    expect(hitTestSilhouetteProfile(profile!, 300, 850, 10)).toBe(true);
    // Point in outer transparent margin misses.
    expect(hitTestSilhouetteProfile(profile!, 100, 500, 10)).toBe(false);
  });
});
