import { callPluginService } from "@/services/pluginServiceClient";

export type TaskStatus = "open" | "done" | "cancelled";

export interface PersonalTask {
  id: string;
  owner: string;
  title: string;
  planned_on: string | null;
  due_date: string | null;
  due_at: string | null;
  remind_at: string | null;
  description: string;
  priority: number;
  timezone: string;
  source: string;
  editable: boolean;
  status: TaskStatus;
  revision: number | string;
  created_at: string;
  updated_at: string;
}

export interface CreateTaskInput {
  title: string;
  planned_on?: string | null;
  due_date?: string | null;
  due_at?: string | null;
  description?: string;
  priority?: number;
}

export interface UpdateTaskInput {
  task_id: string;
  expected_revision: number | string;
  title?: string;
  planned_on?: string | null;
  due_date?: string | null;
  due_at?: string | null;
  description?: string;
  priority?: number;
  status?: TaskStatus;
}

export type TaskFilter = "today" | "overdue" | "inbox" | "open" | "completed";

export function localDateIso(now = new Date()): string {
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, "0");
  const d = String(now.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

export function localIsoWithOffset(dateInput: string): string {
  const parsed = new Date(dateInput);
  if (Number.isNaN(parsed.getTime())) return dateInput;
  const offsetMinutes = -parsed.getTimezoneOffset();
  const sign = offsetMinutes >= 0 ? "+" : "-";
  const abs = Math.abs(offsetMinutes);
  const hh = String(Math.floor(abs / 60)).padStart(2, "0");
  const mm = String(abs % 60).padStart(2, "0");
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())}T${pad(parsed.getHours())}:${pad(parsed.getMinutes())}:00${sign}${hh}:${mm}`;
}

export function taskDeadlineDate(task: PersonalTask): string | null {
  if (task.due_date) return task.due_date;
  if (!task.due_at) return null;
  const parsed = new Date(task.due_at);
  return Number.isNaN(parsed.getTime()) ? null : localDateIso(parsed);
}

export function isTaskOverdue(
  task: PersonalTask,
  today = localDateIso(),
  nowMs = Date.now(),
): boolean {
  if (task.status !== "open") return false;
  if (task.due_at) {
    const deadlineMs = Date.parse(task.due_at);
    return Number.isFinite(deadlineMs) && deadlineMs < nowMs;
  }
  return Boolean(task.due_date && task.due_date < today);
}

export function isTaskForToday(
  task: PersonalTask,
  today = localDateIso(),
): boolean {
  if (task.status !== "open") return false;
  const deadline = taskDeadlineDate(task);
  return task.planned_on === today || Boolean(deadline && deadline <= today);
}

export function filterTasks(
  tasks: readonly PersonalTask[],
  filter: TaskFilter,
  query = "",
  today = localDateIso(),
): PersonalTask[] {
  const needle = query.trim().toLowerCase();
  const matched = tasks.filter((task) => {
    if (needle) {
      const hay = `${task.title} ${task.description}`.toLowerCase();
      if (!hay.includes(needle)) return false;
    }
    switch (filter) {
      case "today":
        return isTaskForToday(task, today);
      case "overdue":
        return isTaskOverdue(task, today);
      case "inbox":
        return (
          task.status === "open" &&
          !task.planned_on &&
          !task.due_date &&
          !task.due_at
        );
      case "open":
        return task.status === "open";
      case "completed":
        return task.status !== "open";
    }
  });
  return matched.toSorted((left, right) => {
    const leftOverdue = isTaskOverdue(left, today) ? 0 : 1;
    const rightOverdue = isTaskOverdue(right, today) ? 0 : 1;
    if (leftOverdue !== rightOverdue) return leftOverdue - rightOverdue;
    const leftPrio = left.priority === 0 ? 10 : left.priority;
    const rightPrio = right.priority === 0 ? 10 : right.priority;
    if (leftPrio !== rightPrio) return leftPrio - rightPrio;
    const leftDue = taskDeadlineDate(left) ?? "9999-12-31";
    const rightDue = taskDeadlineDate(right) ?? "9999-12-31";
    return leftDue.localeCompare(rightDue) || right.updated_at.localeCompare(left.updated_at);
  });
}

export function formatTaskDeadline(task: PersonalTask): string {
  if (task.due_at) {
    const parsed = new Date(task.due_at);
    if (!Number.isNaN(parsed.getTime())) {
      return `截止 ${parsed.toLocaleString("zh-CN", {
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      })}`;
    }
  }
  if (task.due_date) return `截止 ${task.due_date}`;
  if (task.planned_on) return `计划 ${task.planned_on}`;
  return "";
}

export function priorityBadge(priority: number): {
  label: string;
  tone: "danger" | "warning" | "info" | "neutral";
} | null {
  if (priority >= 1 && priority <= 3) return { label: "高优", tone: "danger" };
  if (priority >= 4 && priority <= 6) return { label: "中优", tone: "warning" };
  if (priority >= 7 && priority <= 9) return { label: "低优", tone: "info" };
  return null;
}

export async function listAllTasks(): Promise<PersonalTask[]> {
  const payload = await callPluginService("todo:tasks.v1", "list", {});
  return Array.isArray(payload.items) ? (payload.items as PersonalTask[]) : [];
}

export async function createPersonalTask(
  input: CreateTaskInput,
): Promise<PersonalTask> {
  const args: Record<string, unknown> = {
    title: input.title.trim(),
    operation_id: crypto.randomUUID(),
  };
  if (input.planned_on) args.planned_on = input.planned_on;
  if (input.due_at) args.due_at = input.due_at;
  else if (input.due_date) args.due_date = input.due_date;
  if (input.description !== undefined) args.description = input.description;
  if (input.priority !== undefined) args.priority = input.priority;
  const payload = await callPluginService("todo:tasks.v1", "create", args);
  return payload.task as PersonalTask;
}

export async function updatePersonalTask(
  input: UpdateTaskInput,
): Promise<PersonalTask> {
  const args: Record<string, unknown> = {
    task_id: input.task_id,
    expected_revision: input.expected_revision,
    operation_id: crypto.randomUUID(),
  };
  if (input.title !== undefined) args.title = input.title.trim();
  if (input.planned_on !== undefined) args.planned_on = input.planned_on;
  if (input.due_at !== undefined) args.due_at = input.due_at;
  if (input.due_date !== undefined) args.due_date = input.due_date;
  if (input.description !== undefined) args.description = input.description;
  if (input.priority !== undefined) args.priority = input.priority;
  if (input.status !== undefined) args.status = input.status;
  const payload = await callPluginService("todo:tasks.v1", "update", args);
  return payload.task as PersonalTask;
}
