/**
 * Local pomodoro timer that fires DesktopEvent notifications when work/break
 * intervals complete. Timer state is entirely local; no Gateway round-trip.
 *
 * `settings.enabled` is the reminder master switch: while it is off no
 * `notification.reminder` events are emitted. Starting the timer itself is
 * always allowed so the UI can drive it from the actual run state instead of
 * guessing from persisted settings.
 */

import type { DesktopEvent } from "@/domain/runtime";
import type { PomodoroSettings } from "@/domain/config";

export type PomodoroPhase = "idle" | "working" | "breaking";

export type PomodoroReminderKind =
  | "work-start"
  | "break-start"
  | "break-end"
  | "rounds-done";

export interface PomodoroState {
  phase: PomodoroPhase;
  /** True while the active phase timer is paused with remaining time preserved. */
  paused?: boolean;
  /** 1-based round number of the current run; 0 when idle. */
  round: number;
  /** Rounds captured from settings when the run started; 0 when idle. */
  totalRounds: number;
  startedAt: string | null;
  /** ISO timestamp when the current phase will end (null when idle or paused). */
  expiresAt: string | null;
  remainingSeconds: number;
}

export const idlePomodoroState: PomodoroState = {
  phase: "idle",
  paused: false,
  round: 0,
  totalRounds: 0,
  startedAt: null,
  expiresAt: null,
  remainingSeconds: 0,
};

export interface PomodoroServiceCallbacks {
  onTick: (event: DesktopEvent) => void;
  onStateChange?: (state: PomodoroState) => void;
  getSettings: () => PomodoroSettings;
  /**
   * Returns a dynamically generated reminder line when one is available
   * (Gateway model, prefetched during the phase runway); null falls back
   * to the static settings texts.
   */
  getReminderText?: (kind: PomodoroReminderKind) => string | null;
}

function localDateKey(date = new Date()): string {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

export class PomodoroService {
  private phase: PomodoroPhase = "idle";
  private paused = false;
  private pausedRemainingMs = 0;
  private round = 0;
  private totalRounds = 0;
  private startedAt: string | null = null;
  private expiresAt: string | null = null;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private completedDateKey = "";
  private completedWorkCount = 0;
  private readonly callbacks: PomodoroServiceCallbacks;

  constructor(callbacks: PomodoroServiceCallbacks) {
    this.callbacks = callbacks;
  }

  get completedRoundsToday(): number {
    const today = localDateKey();
    if (this.completedDateKey !== today) {
      this.completedDateKey = today;
      this.completedWorkCount = 0;
    }
    return this.completedWorkCount;
  }

  get state(): PomodoroState {
    const now = Date.now();
    const remaining =
      this.phase === "idle"
        ? 0
        : this.paused
          ? Math.max(0, Math.round(this.pausedRemainingMs / 1000))
          : this.expiresAt
            ? Math.max(
                0,
                Math.round((new Date(this.expiresAt).getTime() - now) / 1000),
              )
            : 0;
    return {
      phase: this.phase,
      paused: this.paused,
      round: this.round,
      totalRounds: this.totalRounds,
      startedAt: this.startedAt,
      expiresAt: this.expiresAt,
      remainingSeconds: remaining,
    };
  }

  start(): void {
    if (this.phase !== "idle") return;

    const settings = this.callbacks.getSettings();
    this.round = 0;
    this.paused = false;
    this.pausedRemainingMs = 0;
    // Snapshot the configured rounds so mid-run setting edits do not
    // retroactively change how long this run goes.
    this.totalRounds = settings.totalRounds;
    this.beginRound();
  }

  pause(): void {
    if (this.phase === "idle" || this.paused) return;
    const deadline = this.expiresAt ? new Date(this.expiresAt).getTime() : Date.now();
    this.pausedRemainingMs = Math.max(1000, deadline - Date.now());
    this.clearTimer();
    this.paused = true;
    this.expiresAt = null;
    this.notifyStateChange();
  }

  resume(): void {
    if (this.phase === "idle" || !this.paused) return;
    const remainingMs = Math.max(1000, this.pausedRemainingMs);
    this.paused = false;
    this.pausedRemainingMs = 0;
    this.expiresAt = new Date(Date.now() + remainingMs).toISOString();
    this.timer = setTimeout(() => this.onPhaseEnd(false), remainingMs);
    this.notifyStateChange();
  }

  togglePause(): void {
    if (this.phase === "idle") {
      this.start();
      return;
    }
    if (this.paused) {
      this.resume();
    } else {
      this.pause();
    }
  }

  skip(): void {
    if (this.phase === "idle") return;
    this.clearTimer();
    this.paused = false;
    this.pausedRemainingMs = 0;
    this.onPhaseEnd(true);
  }

  stop(): void {
    this.clearTimer();
    this.phase = "idle";
    this.paused = false;
    this.pausedRemainingMs = 0;
    this.round = 0;
    this.totalRounds = 0;
    this.startedAt = null;
    this.expiresAt = null;
    this.notifyStateChange();
  }

  toggle(): void {
    if (this.phase === "idle") {
      this.start();
    } else {
      this.stop();
    }
  }

  dispose(): void {
    this.clearTimer();
  }

  private beginRound(): void {
    const settings = this.callbacks.getSettings();
    this.round += 1;
    this.beginPhase("working", settings.workDurationMinutes);
    this.emitReminder("work-start", settings.workStartText);
  }

  private beginPhase(phase: PomodoroPhase, durationMinutes: number): void {
    this.clearTimer();
    const now = new Date();
    this.phase = phase;
    this.paused = false;
    this.pausedRemainingMs = 0;
    this.startedAt = now.toISOString();
    this.expiresAt = new Date(now.getTime() + durationMinutes * 60_000).toISOString();
    this.timer = setTimeout(
      () => this.onPhaseEnd(false),
      durationMinutes * 60_000,
    );
    this.notifyStateChange();
  }

  private onPhaseEnd(skipped: boolean): void {
    const settings = this.callbacks.getSettings();

    if (this.phase === "working") {
      if (!skipped) {
        const today = localDateKey();
        if (this.completedDateKey !== today) {
          this.completedDateKey = today;
          this.completedWorkCount = 0;
        }
        this.completedWorkCount += 1;
      }
      this.beginPhase("breaking", settings.breakDurationMinutes);
      this.emitReminder("break-start", settings.breakStartText);
    } else if (this.phase === "breaking") {
      if (this.round < this.totalRounds) {
        this.emitReminder("break-end", settings.breakEndText);
        this.beginRound();
      } else {
        this.emitReminder("rounds-done", settings.roundsDoneText);
        this.phase = "idle";
        this.paused = false;
        this.pausedRemainingMs = 0;
        this.round = 0;
        this.totalRounds = 0;
        this.startedAt = null;
        this.expiresAt = null;
        this.notifyStateChange();
      }
    }
  }

  private emitReminder(
    kind: PomodoroReminderKind,
    fallbackMessage: string,
  ): void {
    const settings = this.callbacks.getSettings();
    if (!settings.enabled) return;

    const generated = this.callbacks.getReminderText?.(kind);
    const message = generated?.trim() ? generated.trim() : fallbackMessage;

    this.callbacks.onTick({
      type: "notification.reminder",
      source: "local",
      at: new Date().toISOString(),
      message,
      ttsEnabled: settings.speakReminders,
      dedupeKey: `pomodoro:${kind}:${this.startedAt ?? ""}`,
    });
  }

  private notifyStateChange(): void {
    this.callbacks.onStateChange?.(this.state);
  }

  private clearTimer(): void {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
  }
}
