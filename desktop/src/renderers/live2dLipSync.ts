import { live2dRuntimeDefaults } from "@/config/desktopRuntimeDefaults";
import type { Live2DModelManifest } from "@/domain/live2d";

import { clamp } from "./live2dMath";
import { live2dParameterIdsByPoseChannel } from "./live2dRetargeting";

export interface TextLipSyncSlot {
  startMs: number;
  endMs: number;
  /** 0 for punctuation/whitespace pauses; > 0 for syllable peaks. */
  peak: number;
}

export interface TextLipSyncEnvelope {
  durationMs: number;
  slots: TextLipSyncSlot[];
}

const sentencePausePattern = /[。！？!?.…]/u;
const clausePausePattern = /[，、；：,:;—–-]/u;
const whitespacePattern = /\s/u;
const latinWordPattern = /[A-Za-z0-9]/u;

export function lipSyncParameterIdsForManifest(
  manifest: Live2DModelManifest,
): string[] {
  return manifest.lipSync.parameterIds.length
    ? manifest.lipSync.parameterIds
    : [...live2dParameterIdsByPoseChannel.mouthOpen];
}

export function lipSyncValueForSpeakingPulse(now: number): number {
  const pulse =
    (Math.sin(now / live2dRuntimeDefaults.lipSync.pulsePeriodMs) + 1) / 2;
  return (
    live2dRuntimeDefaults.lipSync.minimumOpen +
    pulse * live2dRuntimeDefaults.lipSync.openRange
  );
}

/**
 * Generates a natural fallback cadence with periodic breath closures when no
 * real audio envelope or text envelope is available.
 */
export function lipSyncValueForNaturalCadence(nowMs: number): number {
  const phraseCycleMs = 2300;
  const phase = (nowMs % phraseCycleMs) / phraseCycleMs;
  // Brief natural breath pause near the end of each phrase cycle.
  if (phase > 0.84) return 0;
  const envelope = Math.sin((phase / 0.84) * Math.PI);
  const syllable =
    0.55 +
    0.3 * Math.sin(nowMs / 68) +
    0.15 * Math.sin(nowMs / 113 + 1.3);
  return clamp(envelope * syllable * 0.68, 0, 1);
}

function deterministicSyllablePeak(seed: number): number {
  const normalized = ((seed * 1103515245 + 12345) >>> 16) % 1000 / 1000;
  return 0.38 + normalized * 0.34;
}

/**
 * Builds a punctuation-aware syllable envelope from spoken text so System TTS
 * and timed subtitles close the mouth on pauses instead of flapping uniformly.
 */
export function buildTextLipSyncEnvelope(
  text: string,
  durationMs: number,
): TextLipSyncEnvelope | null {
  const clean = text.trim();
  if (!clean || !Number.isFinite(durationMs) || durationMs <= 0) return null;

  interface WeightedUnit {
    weight: number;
    peak: number;
  }

  const units: WeightedUnit[] = [];
  const chars = Array.from(clean);
  let index = 0;

  while (index < chars.length) {
    const ch = chars[index]!;
    if (whitespacePattern.test(ch)) {
      units.push({ weight: 0.45, peak: 0 });
      index += 1;
      continue;
    }
    if (sentencePausePattern.test(ch)) {
      units.push({ weight: 2.6, peak: 0 });
      index += 1;
      continue;
    }
    if (clausePausePattern.test(ch)) {
      units.push({ weight: 1.5, peak: 0 });
      index += 1;
      continue;
    }
    if (latinWordPattern.test(ch)) {
      let end = index + 1;
      while (end < chars.length && latinWordPattern.test(chars[end]!)) {
        end += 1;
      }
      const wordLen = end - index;
      const syllableCount = Math.max(1, Math.min(4, Math.ceil(wordLen / 3)));
      for (let s = 0; s < syllableCount; s += 1) {
        units.push({
          weight: 0.9,
          peak: deterministicSyllablePeak(ch.charCodeAt(0) + s * 31 + index),
        });
      }
      index = end;
      continue;
    }
    units.push({
      weight: 1,
      peak: deterministicSyllablePeak(ch.charCodeAt(0) + index * 17),
    });
    index += 1;
  }

  // Trailing mouth closure cushion so speech finishes cleanly closed.
  units.push({ weight: 0.8, peak: 0 });

  const totalWeight = units.reduce((sum, unit) => sum + unit.weight, 0);
  if (totalWeight <= 0) return null;

  const slots: TextLipSyncSlot[] = [];
  let cursorMs = 0;
  for (const unit of units) {
    const spanMs = (unit.weight / totalWeight) * durationMs;
    slots.push({
      startMs: cursorMs,
      endMs: cursorMs + spanMs,
      peak: unit.peak,
    });
    cursorMs += spanMs;
  }

  return { durationMs, slots };
}

export function sampleTextLipSyncEnvelope(
  envelope: TextLipSyncEnvelope,
  elapsedMs: number,
): number {
  if (elapsedMs < 0 || elapsedMs >= envelope.durationMs) return 0;

  let low = 0;
  let high = envelope.slots.length - 1;
  while (low <= high) {
    const mid = (low + high) >> 1;
    const slot = envelope.slots[mid]!;
    if (elapsedMs < slot.startMs) {
      high = mid - 1;
    } else if (elapsedMs > slot.endMs) {
      low = mid + 1;
    } else {
      if (slot.peak <= 0) return 0;
      const span = Math.max(slot.endMs - slot.startMs, 1);
      const t = clamp((elapsedMs - slot.startMs) / span, 0, 1);
      // Smooth bell curve per syllable with natural closure at edges.
      return clamp(Math.sin(t * Math.PI) * slot.peak, 0, 1);
    }
  }
  return 0;
}

export function scaleLipSyncParameterValue(
  parameterId: string,
  value: number,
): number {
  return /form/i.test(parameterId)
    ? value * live2dRuntimeDefaults.lipSync.mouthFormScale
    : value;
}
