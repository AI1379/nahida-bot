import type { MotionIntent, MotionIntentName } from "@/domain/motionIntent";
import type { MotionPlan } from "@/domain/motionPlan";
import type {
  MotionSynthesizer,
  MotionSynthesisContext,
} from "@/domain/motionRuntime";
import {
  motionPrimitiveDefaultDurationMs,
  type MotionPrimitiveName,
} from "@/domain/motionPrimitives";

export const intentPrimitiveMap: Readonly<
  Record<MotionIntentName, MotionPrimitiveName>
> = {
  idle: "idle-breathe",
  greet: "wave",
  thinking: "think-loop",
  explain: "explain-small",
  agree: "nod",
  deny: "shake",
  surprised: "surprised-pop",
  concerned: "sad-drop",
  celebrate: "celebrate",
  apology: "sad-drop",
  error: "notify",
  retreat: "retreat",
  emerge: "emerge",
};

function clamp(value: number, minimum: number, maximum: number): number {
  return Math.max(minimum, Math.min(maximum, value));
}

export class PrimitiveMotionSynthesizer implements MotionSynthesizer {
  readonly id = "primitive-motion-synthesizer";
  readonly version = "1.1.0";

  async synthesize(
    intent: Parameters<MotionSynthesizer["synthesize"]>[0],
    context: MotionSynthesisContext,
  ): Promise<MotionPlan> {
    return createPrimitiveMotionPlan(intent, context, context.primitiveHint);
  }
}

export function createPrimitiveMotionPlan(
  intent: MotionIntent,
  context: MotionSynthesisContext,
  primitive: MotionPrimitiveName = intentPrimitiveMap[intent.intent],
): MotionPlan {
  // A discrete gesture keeps its own tempo instead of stretching across speech.
  const gestureDurationMs = intent.loopable
    ? intent.durationMs
    : Math.min(intent.durationMs, motionPrimitiveDefaultDurationMs(primitive));
  const repeat = intent.loopable
    ? clamp(
        Math.round(
          intent.durationMs / motionPrimitiveDefaultDurationMs(primitive),
        ),
        1,
        8,
      )
    : 1;
  const segments: MotionPlan["segments"] = [
    {
      type: "primitive",
      name: primitive,
      atMs: 0,
      durationMs: gestureDurationMs,
      params: {
        intensity: clamp(
          intent.intensity +
            (primitive === "speaking" ? context.audioEnergy * 0.25 : 0),
          0,
          1,
        ),
        repeat,
        loopable: intent.loopable,
        audioEnergy: clamp(context.audioEnergy, 0, 1),
        profileVersion: context.modelProfile.profileVersion,
      },
    },
  ];

  // For longer spoken sentences, follow the opening gesture with a gentle
  // conversational rhythm so the character stays alive until speech finishes.
  const cadenceGapMs = 240;
  const minTailDurationMs = 700;
  if (
    !intent.loopable &&
    intent.priority === "speech" &&
    primitive !== "speaking" &&
    intent.durationMs - (gestureDurationMs + cadenceGapMs) >= minTailDurationMs
  ) {
    const tailStartMs = gestureDurationMs + cadenceGapMs;
    const tailDurationMs = intent.durationMs - tailStartMs;
    const speakingCycleMs = motionPrimitiveDefaultDurationMs("speaking");
    segments.push({
      type: "primitive",
      name: "speaking",
      atMs: tailStartMs,
      durationMs: tailDurationMs,
      params: {
        intensity: clamp(Math.min(0.28, intent.intensity * 0.72), 0.14, 0.35),
        repeat: clamp(Math.round(tailDurationMs / speakingCycleMs), 1, 8),
        loopable: false,
        audioEnergy: clamp(context.audioEnergy, 0, 1),
        profileVersion: context.modelProfile.profileVersion,
      },
    });
  }

  return {
    schemaVersion: 1,
    id: `${intent.id}:plan:${primitive}`,
    intent,
    createdAt: new Date().toISOString(),
    durationMs: intent.durationMs,
    segments,
    validationWarnings: [],
    telemetryId: intent.id,
  };
}
