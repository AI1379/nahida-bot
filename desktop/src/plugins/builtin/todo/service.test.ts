import { describe, expect, it, vi } from "vitest";

import { callPluginService } from "@/services/pluginServiceClient";
import {
  filterTasks,
  formatTaskDeadline,
  isTaskOverdue,
  priorityBadge,
  updatePersonalTask,
  type PersonalTask,
} from "./service";

vi.mock("@/services/pluginServiceClient", () => ({ callPluginService: vi.fn() }));

function makeTask(overrides: Partial<PersonalTask> = {}): PersonalTask {
  return {
    id: overrides.id ?? "t-1",
    owner: "milky:user:123",
    title: overrides.title ?? "测试任务",
    planned_on: overrides.planned_on ?? null,
    due_date: overrides.due_date ?? null,
    due_at: overrides.due_at ?? null,
    remind_at: null,
    description: overrides.description ?? "",
    priority: overrides.priority ?? 0,
    timezone: "Asia/Shanghai",
    source: "local",
    editable: true,
    status: overrides.status ?? "open",
    revision: 1,
    created_at: "2026-10-30T00:00:00+08:00",
    updated_at: overrides.updated_at ?? "2026-10-30T00:00:00+08:00",
  };
}

describe("todo builtin service helpers", () => {
  it.each(["2026-10-30", null])("updates both deadline fields for a date of %s", async (date) => {
    vi.mocked(callPluginService).mockResolvedValueOnce({ task: makeTask() });
    const patch = {
      task_id: "t-1", expected_revision: 1, due_at: null, due_date: date,
    };
    await updatePersonalTask(patch);
    expect(callPluginService).toHaveBeenLastCalledWith(
      "todo:tasks.v1", "update", expect.objectContaining(patch),
    );
  });

  it("identifies overdue tasks by due_date and due_at while ignoring completed tasks", () => {
    const overdueDate = makeTask({ due_date: "2026-10-29" });
    const todayDate = makeTask({ due_date: "2026-10-30" });
    const overdueAt = makeTask({ due_at: "2026-10-30T08:00:00+08:00" });
    const doneOverdue = makeTask({ due_date: "2026-10-28", status: "done" });

    const nowMs = Date.parse("2026-10-30T09:00:00+08:00");
    expect(isTaskOverdue(overdueDate, "2026-10-30", nowMs)).toBe(true);
    expect(isTaskOverdue(todayDate, "2026-10-30", nowMs)).toBe(false);
    expect(isTaskOverdue(overdueAt, "2026-10-30", nowMs)).toBe(true);
    expect(isTaskOverdue(doneOverdue, "2026-10-30", nowMs)).toBe(false);
  });

  it("filters today, overdue, inbox, open, completed views and sorts by urgency and priority", () => {
    const tasks: PersonalTask[] = [
      makeTask({
        id: "today-low",
        title: "整理周报",
        planned_on: "2026-10-30",
        priority: 7,
      }),
      makeTask({
        id: "today-high",
        title: "提交版本",
        planned_on: "2026-10-30",
        priority: 1,
      }),
      makeTask({
        id: "overdue",
        title: "修复接口",
        due_date: "2026-10-29",
        priority: 5,
      }),
      makeTask({
        id: "inbox",
        title: "买咖啡豆",
        description: "浅烘",
      }),
      makeTask({
        id: "done",
        title: "已完成事项",
        status: "done",
      }),
    ];

    expect(
      filterTasks(tasks, "today", "", "2026-10-30").map((task) => task.id),
    ).toEqual(["overdue", "today-high", "today-low"]);
    expect(
      filterTasks(tasks, "overdue", "", "2026-10-30").map((task) => task.id),
    ).toEqual(["overdue"]);
    expect(
      filterTasks(tasks, "inbox", "", "2026-10-30").map((task) => task.id),
    ).toEqual(["inbox"]);
    expect(
      filterTasks(tasks, "open", "浅烘", "2026-10-30").map((task) => task.id),
    ).toEqual(["inbox"]);
    expect(
      filterTasks(tasks, "completed", "", "2026-10-30").map((task) => task.id),
    ).toEqual(["done"]);
  });

  it("formats deadlines and priority badges", () => {
    expect(formatTaskDeadline(makeTask({ due_date: "2026-10-30" }))).toBe(
      "截止 2026-10-30",
    );
    expect(formatTaskDeadline(makeTask({ planned_on: "2026-10-31" }))).toBe(
      "计划 2026-10-31",
    );
    expect(
      formatTaskDeadline(makeTask({ due_at: "2026-10-30T14:30:00+08:00" })),
    ).toContain("截止 ");
    expect(formatTaskDeadline(makeTask())).toBe("");

    expect(priorityBadge(1)).toEqual({ label: "高优", tone: "danger" });
    expect(priorityBadge(5)).toEqual({ label: "中优", tone: "warning" });
    expect(priorityBadge(8)).toEqual({ label: "低优", tone: "info" });
    expect(priorityBadge(0)).toBeNull();
  });
});
