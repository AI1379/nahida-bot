import { describe, expect, it } from "vitest";

import { live2dRuntimeDefaults } from "@/config/desktopRuntimeDefaults";
import type { Live2DModelManifest } from "@/domain/live2d";

import {
  buildTextLipSyncEnvelope,
  lipSyncParameterIdsForManifest,
  lipSyncValueForNaturalCadence,
  lipSyncValueForSpeakingPulse,
  sampleTextLipSyncEnvelope,
  scaleLipSyncParameterValue,
} from "./live2dLipSync";
import { live2dParameterIdsByPoseChannel } from "./live2dRetargeting";

function manifestWithLipSync(parameterIds: string[]): Live2DModelManifest {
  return {
    id: "test",
    name: "Test",
    entry: "/model.model3.json",
    source: "bundled",
    layout: { scale: 1, offsetX: 0, offsetY: 0, edgeExposedPx: 160 },
    emotionMap: {},
    motionMap: {},
    lipSync: { enabled: true, parameterIds },
  };
}

describe("live2dLipSync", () => {
  it("uses manifest lip sync parameters and falls back to mouth open ids", () => {
    expect(
      lipSyncParameterIdsForManifest(manifestWithLipSync(["CustomMouth"])),
    ).toEqual(["CustomMouth"]);
    expect(lipSyncParameterIdsForManifest(manifestWithLipSync([]))).toEqual(
      live2dParameterIdsByPoseChannel.mouthOpen,
    );
  });

  it("scales mouth form values without touching mouth open values", () => {
    expect(scaleLipSyncParameterValue("ParamMouthOpenY", 0.5)).toBe(0.5);
    expect(scaleLipSyncParameterValue("ParamMouthForm", 0.5)).toBe(
      0.5 * live2dRuntimeDefaults.lipSync.mouthFormScale,
    );
  });

  it("derives the speaking pulse value from runtime defaults", () => {
    expect(lipSyncValueForSpeakingPulse(0)).toBeCloseTo(
      live2dRuntimeDefaults.lipSync.minimumOpen +
        (live2dRuntimeDefaults.lipSync.openRange / 2),
    );
  });

  it("closes the mouth on punctuation pauses and end of text in text-aware envelopes", () => {
    const envelope = buildTextLipSyncEnvelope("你好，世界。", 2000)!;
    expect(envelope).not.toBeNull();
    const pauseSlot = envelope.slots.find((slot) => slot.peak === 0)!;
    expect(
      sampleTextLipSyncEnvelope(
        envelope,
        (pauseSlot.startMs + pauseSlot.endMs) / 2,
      ),
    ).toBe(0);
    const spokenSlot = envelope.slots.find((slot) => slot.peak > 0)!;
    expect(
      sampleTextLipSyncEnvelope(
        envelope,
        (spokenSlot.startMs + spokenSlot.endMs) / 2,
      ),
    ).toBeGreaterThan(0.3);
    expect(sampleTextLipSyncEnvelope(envelope, 2000)).toBe(0);
    // Natural fallback cadence also includes breath closures instead of staying open.
    expect(lipSyncValueForNaturalCadence(2200)).toBe(0);
  });
});
