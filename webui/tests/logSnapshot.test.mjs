import assert from "node:assert/strict";
import { test } from "node:test";
import { mergeLogEntries } from "../src/features/logs/logSnapshot.ts";

function log(second, event = "test") {
  return {
    timestamp: '2026-12-30T01:02:0' + second + 'Z',
    logger: "worker",
    event,
    level: "info",
    fields: {},
  };
}

test("a delayed empty or capped poll keeps the live tail", () => {
  const live = [log(2), log(3)];
  assert.deepEqual(mergeLogEntries([], live, 2), live);
  assert.deepEqual(mergeLogEntries([log(1), log(2)], live, 2), live);
  assert.deepEqual(mergeLogEntries([log(3), log(4)], live, 2), [log(3), log(4)]);
});

test("log overlap compares full records, including fields at identical timestamps", () => {
  const other = { ...log(1), fields: { count: 2 } };
  assert.deepEqual(mergeLogEntries([log(1)], [log(1), other, other], 5), [log(1), other]);
  assert.deepEqual(mergeLogEntries([log(1)], [log(2), log(1)], 5), [log(1), log(2)]);
});
