import { callPluginService } from "@/services/pluginServiceClient";

export interface CalendarEventItem {
  id: string;
  title: string;
  start: string;
  end: string;
  all_day?: boolean;
  description?: string;
  location?: string;
  calendar?: string;
  status?: string;
  busy?: boolean;
  editable?: boolean;
  revision?: string;
}

export interface CalendarEventCreateInput {
  title: string;
  start: string;
  end: string;
  description?: string;
  location?: string;
  busy?: boolean;
  allow_conflicts?: boolean;
}

export interface CalendarEventUpdateInput {
  event_id: string;
  expected_revision: string;
  title?: string;
  start?: string;
  end?: string;
  description?: string;
  location?: string;
  busy?: boolean;
  allow_conflicts?: boolean;
}

export function formatOffsetDatetime(date: Date): string {
  const offsetMinutes = -date.getTimezoneOffset();
  const sign = offsetMinutes >= 0 ? "+" : "-";
  const abs = Math.abs(offsetMinutes);
  const hh = String(Math.floor(abs / 60)).padStart(2, "0");
  const mm = String(abs % 60).padStart(2, "0");
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}${sign}${hh}:${mm}`;
}

export function buildDateRange(
  anchorDate: Date,
  mode: "day" | "week",
): { start: string; end: string } {
  const start = new Date(
    anchorDate.getFullYear(),
    anchorDate.getMonth(),
    anchorDate.getDate(),
    0,
    0,
    0,
  );
  if (mode === "week") {
    const dayOfWeek = (start.getDay() + 6) % 7;
    start.setDate(start.getDate() - dayOfWeek);
  }
  const end = new Date(start);
  end.setDate(end.getDate() + (mode === "week" ? 7 : 1));
  return {
    start: formatOffsetDatetime(start),
    end: formatOffsetDatetime(end),
  };
}

export function formatEventTimeRange(event: CalendarEventItem): string {
  if (event.all_day) return "全天";
  const start = new Date(event.start);
  const end = new Date(event.end);
  if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime())) {
    return `${event.start} – ${event.end}`;
  }
  const sameDay =
    start.getFullYear() === end.getFullYear() &&
    start.getMonth() === end.getMonth() &&
    start.getDate() === end.getDate();
  const timeFmt: Intl.DateTimeFormatOptions = {
    hour: "2-digit",
    minute: "2-digit",
  };
  if (sameDay) {
    return `${start.toLocaleTimeString("zh-CN", timeFmt)} – ${end.toLocaleTimeString("zh-CN", timeFmt)}`;
  }
  const dateTimeFmt: Intl.DateTimeFormatOptions = {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  };
  return `${start.toLocaleString("zh-CN", dateTimeFmt)} – ${end.toLocaleString("zh-CN", dateTimeFmt)}`;
}

export function eventDayKey(event: CalendarEventItem): string {
  if (event.all_day && event.start.length >= 10) return event.start.slice(0, 10);
  const parsed = new Date(event.start);
  if (Number.isNaN(parsed.getTime())) return event.start.slice(0, 10);
  const y = parsed.getFullYear();
  const m = String(parsed.getMonth() + 1).padStart(2, "0");
  const d = String(parsed.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

export function isEventOngoing(
  event: CalendarEventItem,
  nowMs = Date.now(),
): boolean {
  if (event.all_day) return false;
  const startMs = Date.parse(event.start);
  const endMs = Date.parse(event.end);
  return (
    Number.isFinite(startMs) &&
    Number.isFinite(endMs) &&
    startMs <= nowMs &&
    nowMs < endMs
  );
}

export async function fetchTodayCalendarEvents(): Promise<CalendarEventItem[]> {
  const payload = await callPluginService("calendar:events.v1", "today", {});
  return Array.isArray(payload.items)
    ? (payload.items as CalendarEventItem[])
    : [];
}

export async function fetchCalendarRange(
  start: string,
  end: string,
): Promise<CalendarEventItem[]> {
  const payload = await callPluginService("calendar:events.v1", "list", {
    start,
    end,
  });
  return Array.isArray(payload.items)
    ? (payload.items as CalendarEventItem[])
    : [];
}

export async function createCalendarEvent(
  input: CalendarEventCreateInput,
): Promise<CalendarEventItem> {
  const payload = await callPluginService("calendar:events.v1", "create", {
    ...input,
    title: input.title.trim(),
    operation_id: crypto.randomUUID(),
  });
  return (payload.event ?? payload) as CalendarEventItem;
}

export async function updateCalendarEvent(
  input: CalendarEventUpdateInput,
): Promise<CalendarEventItem> {
  const payload = await callPluginService("calendar:events.v1", "update", {
    ...input,
    ...(input.title !== undefined ? { title: input.title.trim() } : {}),
    operation_id: crypto.randomUUID(),
  });
  return (payload.event ?? payload) as CalendarEventItem;
}

export async function deleteCalendarEvent(
  eventId: string,
  expectedRevision: string,
): Promise<void> {
  await callPluginService("calendar:events.v1", "delete", {
    event_id: eventId,
    expected_revision: expectedRevision,
    operation_id: crypto.randomUUID(),
  });
}
