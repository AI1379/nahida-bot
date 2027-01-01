import { describe, expect, it } from "vitest";

import {
  buildDateRange,
  eventDayKey,
  formatEventTimeRange,
  isEventOngoing,
  type CalendarEventItem,
} from "./service";

describe("calendar builtin service helpers", () => {
  it("builds day and Monday-based week ranges with timezone offsets", () => {
    // 2026-10-28 is a Wednesday.
    const wednesday = new Date(2026, 9, 28, 15, 30, 0);
    const dayRange = buildDateRange(wednesday, "day");
    expect(dayRange.start).toMatch(/^2026-10-28T00:00:00[+-]\d{2}:\d{2}$/);
    expect(dayRange.end).toMatch(/^2026-10-29T00:00:00[+-]\d{2}:\d{2}$/);

    const weekRange = buildDateRange(wednesday, "week");
    expect(weekRange.start).toMatch(/^2026-10-26T00:00:00[+-]\d{2}:\d{2}$/);
    expect(weekRange.end).toMatch(/^2026-11-02T00:00:00[+-]\d{2}:\d{2}$/);
  });

  it("formats all-day, same-day, and multi-day event time ranges", () => {
    const allDay: CalendarEventItem = {
      id: "e-1",
      title: "休假",
      start: "2026-10-30",
      end: "2026-10-31",
      all_day: true,
    };
    expect(formatEventTimeRange(allDay)).toBe("全天");
    expect(eventDayKey(allDay)).toBe("2026-10-30");

    const sameDay: CalendarEventItem = {
      id: "e-2",
      title: "站会",
      start: "2026-10-30T09:30:00+08:00",
      end: "2026-10-30T10:00:00+08:00",
    };
    expect(formatEventTimeRange(sameDay)).toContain("–");
    expect(
      isEventOngoing(sameDay, Date.parse("2026-10-30T09:45:00+08:00")),
    ).toBe(true);
    expect(
      isEventOngoing(sameDay, Date.parse("2026-10-30T10:00:00+08:00")),
    ).toBe(false);
    expect(isEventOngoing(allDay, Date.parse("2026-10-30T12:00:00+08:00"))).toBe(
      false,
    );
  });
});
