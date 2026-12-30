import { beforeEach, expect, it, vi } from "vitest";
import { invoke } from "@tauri-apps/api/core";
import { useNotificationQuiet } from "./useNotificationQuiet";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn(), isTauri: () => true }));
const command = vi.mocked(invoke);

beforeEach(() => {
  command.mockReset();
});

it("serializes native updates and keeps the acknowledged state after a double click", async () => {
  command.mockResolvedValueOnce({ do_not_disturb: false }).mockResolvedValueOnce(undefined);
  const state = useNotificationQuiet();
  const initial = state.refresh();
  await state.toggle();
  await initial;
  const first = state.toggle();
  const second = state.toggle();
  expect(state.pending.value).toBe(true);
  await Promise.all([first, second]);
  expect(command).toHaveBeenCalledTimes(2);
  expect(command).toHaveBeenLastCalledWith("desktop_context_set_quiet", { quiet: true });
  expect(state.quiet.value).toBe(true);
  expect(state.pending.value).toBe(false);
});

it("keeps unknown state on read failure and preserves the previous value on write failure", async () => {
  command.mockRejectedValueOnce(new Error("read failed"))
    .mockResolvedValueOnce({ do_not_disturb: true })
    .mockRejectedValueOnce(new Error("write failed"));
  const state = useNotificationQuiet();
  await state.refresh();
  expect(state.quiet.value).toBeNull();
  expect(state.error.value).toContain("read failed");
  await state.refresh();
  expect(state.error.value).toBe("");
  await state.toggle();
  expect(state.quiet.value).toBe(true);
  expect(state.error.value).toContain("write failed");
  expect(state.pending.value).toBe(false);
});
