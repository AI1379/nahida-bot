import { describe, expect, it, vi } from "vitest";

import { defaultGatewayConnectionSettings } from "@/domain/gatewayConnection";
import { DesktopPluginHost } from "@/plugins/desktopPluginHost";
import { callPluginService } from "@/services/pluginServiceClient";
import { createCalendarDesktopPlugin, type CalendarDesktopPluginRuntime } from "./calendar/runtime";
import { createTodoDesktopPlugin, type TodoDesktopPluginRuntime } from "./todo/runtime";
import type { PersonalTask } from "./todo/service";
import { createBuiltinDesktopPlugins } from "./index";

vi.mock("@/services/pluginServiceClient", () => ({ callPluginService: vi.fn() }));

describe("createBuiltinDesktopPlugins", () => {
  it("does not let a late response replace a more recently selected calendar range", async () => {
    const host = new DesktopPluginHost({
      emitEvent: vi.fn(), upsertSurface: vi.fn(), removeSurface: vi.fn(),
    });
    host.activate(createCalendarDesktopPlugin());
    const runtime = host.getRuntime("calendar") as CalendarDesktopPluginRuntime;
    let finish!: (reply: Record<string, unknown>) => void;
    vi.mocked(callPluginService)
      .mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce({ items: [{ id: "new" }] });
    const old = runtime.loadRange(new Date(2026, 9, 1), "day");
    await runtime.loadRange(new Date(2026, 9, 2), "day");
    finish({ items: [{ id: "old" }] });
    await old;
    expect(runtime.rangeEvents.value).toEqual([{ id: "new" }]);
    expect(runtime.loading.value).toBe(false);
    host.dispose();
  });

  it("rolls back only the failed todo when another completion succeeds", async () => {
    const host = new DesktopPluginHost({
      emitEvent: vi.fn(), upsertSurface: vi.fn(), removeSurface: vi.fn(),
    });
    host.activate(createTodoDesktopPlugin());
    const runtime = host.getRuntime("todo") as TodoDesktopPluginRuntime;
    const a = { id: "a", editable: true, status: "open", revision: 1 } as PersonalTask;
    const b = { ...a, id: "b" };
    runtime.tasks.value = [a, b];
    let fail!: (error: Error) => void;
    vi.mocked(callPluginService)
      .mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }))
      .mockResolvedValueOnce({ task: { ...b, status: "done", revision: 2 } });
    const first = runtime.toggleComplete(a);
    await runtime.toggleComplete(b);
    fail(new Error("stale revision"));
    await first;
    expect(runtime.tasks.value.find((item) => item.id === "a")).toEqual(a);
    expect(runtime.tasks.value.find((item) => item.id === "b")).toMatchObject({
      status: "done", revision: 2,
    });
    host.dispose();
  });

  it("activates all 5 builtin personal facets and registers expected slots", () => {
    const host = new DesktopPluginHost({
      emitEvent: vi.fn(),
      upsertSurface: vi.fn(),
      removeSurface: vi.fn(),
    });

    const records = host.activateAll(
      createBuiltinDesktopPlugins({
        getPluginSettings: () => undefined,
        updatePluginSettings: vi.fn(),
        getGatewayConnection: () => defaultGatewayConnectionSettings,
      }),
    );

    expect(records).toHaveLength(5);
    expect(records.every((record) => record.status === "active")).toBe(true);

    expect(
      host.workspacePages().map((page) => `${page.ownerPluginId}:${page.contribution.id}`),
    ).toEqual(["todo:tasks", "daily-brief:brief", "calendar:agenda"]);

    expect(
      host.todayWidgets().map((widget) => `${widget.ownerPluginId}:${widget.contribution.id}`),
    ).toEqual([
      "todo:today-tasks",
      "daily-brief:today-brief",
      "calendar:today-calendar",
      "nahida.pomodoro:focus-card",
    ]);

    expect(
      host.headerWidgets().map((widget) => `${widget.ownerPluginId}:${widget.contribution.id}`),
    ).toEqual(["nahida.pomodoro:timer-pill"]);

    expect(
      host.settingsPanels("notifications").map((panel) => panel.ownerPluginId),
    ).toEqual(["notification-router"]);

    expect(
      host.settingsPanels("settings").map((panel) => panel.ownerPluginId),
    ).toEqual(["nahida.pomodoro", "daily-brief", "notification-router"]);

    const superseded = host.supersededHomeSurfaceKeys();
    expect(superseded.has("todo:today")).toBe(true);
    expect(superseded.has("daily-brief:brief")).toBe(true);
    expect(superseded.has("calendar:today")).toBe(true);

    host.dispose();
    expect(host.workspacePages()).toEqual([]);
    expect(host.todayWidgets()).toEqual([]);
    expect(host.headerWidgets()).toEqual([]);
  });
});
