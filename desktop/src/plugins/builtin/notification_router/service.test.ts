import { describe, expect, it } from "vitest";

import { deliveryReasonLabel, deliveryStatusLabel } from "./service";

describe("notification router service labels", () => {
  it("maps known delivery statuses and falls back to raw status", () => {
    expect(deliveryStatusLabel("accepted")).toBe("已送达");
    expect(deliveryStatusLabel("pending")).toBe("等待中");
    expect(deliveryStatusLabel("sending")).toBe("投递中");
    expect(deliveryStatusLabel("expired")).toBe("已过期");
    expect(deliveryStatusLabel("unknown")).toBe("状态未知");
    expect(deliveryStatusLabel("custom_state")).toBe("custom_state");
  });

  it("maps known routing reasons and falls back to raw reason", () => {
    expect(deliveryReasonLabel("desktop_accepted")).toBe("桌面端已接收");
    expect(deliveryReasonLabel("channel_accepted")).toBe("私聊备用渠道已接收");
    expect(deliveryReasonLabel("do_not_disturb")).toBe("勿扰模式暂缓");
    expect(deliveryReasonLabel("desktop_suppressed")).toBe("桌面端锁屏或勿扰暂缓");
    expect(deliveryReasonLabel("desktop_unavailable")).toBe("桌面端不在线或不活跃");
    expect(deliveryReasonLabel("no_allowed_endpoint")).toBe("无可用投递通道");
    expect(deliveryReasonLabel("validity_ended")).toBe("超过有效窗口");
    expect(deliveryReasonLabel("queued")).toBe("已入队等待投递");
    expect(deliveryReasonLabel("custom_reason")).toBe("custom_reason");
  });
});
