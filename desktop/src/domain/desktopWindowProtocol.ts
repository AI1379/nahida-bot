import type { ReadingNotification } from "@/services/readingNotifications";
import type { LocalDesktopConfig, PetPlacement, PetPlacementMode, PetWindowEdge } from "./config";
import type { DisplayPlan } from "./displayPlan";
import type { PetRuntimeState, PresentationPlan } from "./runtime";
import type { TurnRecord } from "./conversation";
import type { PluginSurfaceContribution } from "./pluginSurface";

export interface DesktopRuntimeSnapshot {
  readingBubble?: ReadingNotification | null;
  readingInbox?: ReadingNotification[];
  connected: boolean;
  sessionId: string;
  activePlan: DisplayPlan | null;
  activePresentation: PresentationPlan | null;
  petRuntime: PetRuntimeState;
  localConfig: LocalDesktopConfig;
  localConfigVersion: number;
  expressionMapVersion: number;
  motionMapVersion: number;
  turns?: TurnRecord[];
  activeMotionFeedbackPlaybackId?: string | null;
  pluginSurfaces?: PluginSurfaceContribution[];
  pluginSurfaceRevision?: number;
}

export type PetWindowCommand =
  | { type: "open_reading"; notification: ReadingNotification }
  | { type: "close_reading" }
  | { type: "motion_ready"; requestId: string }
  | { type: "request_state" }
  | { type: "peek" }
  | { type: "emerge" }
  | { type: "retreat" }
  | { type: "hide" }
  | { type: "enter_chat" }
  | { type: "exit_chat" }
  | { type: "submit_message"; text: string }
  /** Cursor is over the visible pet; re-arms auto retreat / chat timeouts. */
  | { type: "pointer_activity" }
  /** The pet window finished its emerge/retreat slide animation. */
  | { type: "transition_done"; phase: "emerge" | "retreat" }
  /** The model was double-clicked while interactive; raise the main window. */
  | { type: "open_main_window" }
  /** Start or stop the built-in Pomodoro focus session from the system tray. */
  | { type: "toggle_pomodoro" }
  /** Pause or resume an active Pomodoro focus session from the system tray. */
  | { type: "toggle_pomodoro_pause" }
  /** Sync notification quiet mode changed from the native system tray. */
  | { type: "sync_quiet"; quiet: boolean }
  | { type: "set_placement_mode"; mode: PetPlacementMode }
  | { type: "place_pet"; displayId: string; placement: PetPlacement; bind: boolean }
  /** Persist a dragged edge offset or edge switch initiated from the pet window. */
  | {
      type: "update_window_anchor";
      x?: number | null;
      y?: number | null;
      edge?: PetWindowEdge;
    };
