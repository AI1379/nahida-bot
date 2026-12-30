import { describe, expect, it } from "vitest";

import {
  TURN_STATUS_LABELS,
  turnStatusLabel,
  type TurnStatus,
} from "./conversation";

describe("turnStatusLabel", () => {
  it("maps every TurnStatus to a localized Chinese label", () => {
    const statuses: TurnStatus[] = [
      "submitting",
      "accepted",
      "generating",
      "synthesizing",
      "playing",
      "completed",
      "failed",
    ];
    for (const status of statuses) {
      const label = turnStatusLabel(status);
      expect(label).toBe(TURN_STATUS_LABELS[status]);
      expect(label.length).toBeGreaterThan(0);
      expect(label).not.toBe(status);
    }
  });
});
