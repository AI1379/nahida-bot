import type { LogEntry } from "@/api/schemas";

function signature(entry: LogEntry): string {
  return JSON.stringify([entry.timestamp, entry.level, entry.logger, entry.event, entry.fields]);
}

/** Keep the live tail that the HTTP snapshot has not acknowledged yet. */
export function mergeLogEntries(snapshot: LogEntry[], live: LogEntry[], limit: number): LogEntry[] {
  if (!live.length) return snapshot.slice(-limit);
  const seen = new Set(snapshot.map(signature));
  const tail: LogEntry[] = [];
  const latest = snapshot.at(-1)?.timestamp;
  for (const entry of live) {
    if (latest && entry.timestamp && entry.timestamp < latest) continue;
    const key = signature(entry);
    if (seen.has(key)) continue;
    seen.add(key);
    tail.push(entry);
  }
  return [...snapshot, ...tail].slice(-limit);
}
