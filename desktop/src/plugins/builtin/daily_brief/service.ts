import { callPluginService } from "@/services/pluginServiceClient";

export interface DailyBriefSnapshot {
  owner: string;
  date: string;
  body: string;
  created_at: string;
  expires_at: string;
  submitted: boolean;
}

export interface DailyBriefPreferences {
  enabled: boolean;
  time: string;
  timezone: string;
  catchup_minutes: number;
}

export const defaultBriefPreferences: DailyBriefPreferences = {
  enabled: false,
  time: "08:00",
  timezone: "Asia/Shanghai",
  catchup_minutes: 240,
};

export const commonTimezones = [
  "Asia/Shanghai",
  "Asia/Tokyo",
  "Asia/Singapore",
  "Asia/Hong_Kong",
  "UTC",
  "Europe/London",
  "America/New_York",
  "America/Los_Angeles",
] as const;

export async function fetchTodayBrief(): Promise<DailyBriefSnapshot | null> {
  const payload = await callPluginService("daily-brief:briefs.v1", "today", {});
  return (payload.brief as DailyBriefSnapshot | null) ?? null;
}

export async function generateTodayBrief(
  force = true,
): Promise<DailyBriefSnapshot | null> {
  const payload = await callPluginService("daily-brief:briefs.v1", "generate", {
    force,
  });
  return (payload.brief as DailyBriefSnapshot | null) ?? null;
}

export async function fetchBriefHistory(
  limit = 14,
): Promise<DailyBriefSnapshot[]> {
  const payload = await callPluginService("daily-brief:briefs.v1", "history", {
    limit,
  });
  return Array.isArray(payload.items)
    ? (payload.items as DailyBriefSnapshot[])
    : [];
}

export async function fetchBriefPreferences(): Promise<DailyBriefPreferences> {
  const payload = await callPluginService(
    "daily-brief:briefs.v1",
    "preferences",
    {},
  );
  return {
    enabled: Boolean(payload.enabled),
    time: typeof payload.time === "string" ? payload.time : "08:00",
    timezone:
      typeof payload.timezone === "string"
        ? payload.timezone
        : "Asia/Shanghai",
    catchup_minutes:
      typeof payload.catchup_minutes === "number"
        ? payload.catchup_minutes
        : 240,
  };
}

export async function saveBriefPreferences(
  patch: Partial<DailyBriefPreferences>,
): Promise<DailyBriefPreferences> {
  const payload = await callPluginService(
    "daily-brief:briefs.v1",
    "configure",
    patch,
  );
  return {
    enabled: Boolean(payload.enabled),
    time: typeof payload.time === "string" ? payload.time : "08:00",
    timezone:
      typeof payload.timezone === "string"
        ? payload.timezone
        : "Asia/Shanghai",
    catchup_minutes:
      typeof payload.catchup_minutes === "number"
        ? payload.catchup_minutes
        : 240,
  };
}
