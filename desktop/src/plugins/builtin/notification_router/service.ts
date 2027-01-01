import { callPluginService } from "@/services/pluginServiceClient";

export interface NotificationRoutingPreferences {
  desktop_enabled: boolean;
  fallback_enabled: boolean;
  primary_node_id: string;
  do_not_disturb: boolean;
}

export interface NotificationDeliveryRecord {
  id: string;
  source: string;
  status: "pending" | "sending" | "accepted" | "unknown" | "expired" | string;
  created_at: string;
  target: string;
  reason: string;
  request: {
    key: string;
    title: string;
    body: string;
    expires_at: string;
  };
  attempts?: Array<{ at: string; target: string }>;
}

export const defaultRoutingPreferences: NotificationRoutingPreferences = {
  desktop_enabled: true,
  fallback_enabled: false,
  primary_node_id: "",
  do_not_disturb: false,
};

export function deliveryStatusLabel(status: string): string {
  switch (status) {
    case "accepted":
      return "已送达";
    case "pending":
      return "等待中";
    case "sending":
      return "投递中";
    case "expired":
      return "已过期";
    case "unknown":
      return "状态未知";
    default:
      return status;
  }
}

export function deliveryReasonLabel(reason: string): string {
  switch (reason) {
    case "desktop_accepted":
      return "桌面端已接收";
    case "channel_accepted":
      return "私聊备用渠道已接收";
    case "do_not_disturb":
      return "勿扰模式暂缓";
    case "desktop_suppressed":
      return "桌面端锁屏或勿扰暂缓";
    case "desktop_unavailable":
      return "桌面端不在线或不活跃";
    case "no_allowed_endpoint":
      return "无可用投递通道";
    case "validity_ended":
      return "超过有效窗口";
    case "queued":
      return "已入队等待投递";
    default:
      return reason;
  }
}

export async function fetchRoutingPreferences(): Promise<NotificationRoutingPreferences> {
  const payload = await callPluginService(
    "notification-router:notifications.v1",
    "preferences",
    {},
  );
  return {
    desktop_enabled: payload.desktop_enabled !== false,
    fallback_enabled: Boolean(payload.fallback_enabled),
    primary_node_id:
      typeof payload.primary_node_id === "string"
        ? payload.primary_node_id
        : "",
    do_not_disturb: Boolean(payload.do_not_disturb),
  };
}

export async function saveRoutingPreferences(
  patch: Partial<NotificationRoutingPreferences>,
): Promise<NotificationRoutingPreferences> {
  const payload = await callPluginService(
    "notification-router:notifications.v1",
    "configure",
    patch,
  );
  return {
    desktop_enabled: payload.desktop_enabled !== false,
    fallback_enabled: Boolean(payload.fallback_enabled),
    primary_node_id:
      typeof payload.primary_node_id === "string"
        ? payload.primary_node_id
        : "",
    do_not_disturb: Boolean(payload.do_not_disturb),
  };
}

export async function fetchDeliveryRecords(): Promise<
  NotificationDeliveryRecord[]
> {
  const payload = await callPluginService(
    "notification-router:notifications.v1",
    "list",
    {},
  );
  return Array.isArray(payload.items)
    ? (payload.items as NotificationDeliveryRecord[])
    : [];
}
