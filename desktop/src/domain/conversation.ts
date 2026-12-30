export type TurnStatus =
  | "submitting"
  | "accepted"
  | "generating"
  | "synthesizing"
  | "playing"
  | "completed"
  | "failed";

export const TURN_STATUS_LABELS: Record<TurnStatus, string> = {
  submitting: "正在发送",
  accepted: "已进入队列",
  generating: "正在生成回复",
  synthesizing: "正在准备语音",
  playing: "正在播放",
  completed: "已完成",
  failed: "失败",
};

export function turnStatusLabel(status: TurnStatus): string {
  return TURN_STATUS_LABELS[status];
}

/**
 * A durable, user-facing conversation unit. Unlike the diagnostic transcript,
 * a turn remains visible while the Gateway and speech pipeline advance it.
 */
export interface TurnRecord {
  id: string;
  sessionId: string;
  userText: string;
  assistantText: string;
  status: TurnStatus;
  createdAt: string;
  updatedAt: string;
  presentationId?: string;
  error?: string;
}
