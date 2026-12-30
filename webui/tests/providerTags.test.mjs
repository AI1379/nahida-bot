import assert from "node:assert/strict";
import { test } from "node:test";
import { normalizeProviderTags } from "../src/features/config/providerTags.ts";

test("an empty editor row does not create a new tags field", () => {
  const original = { a: { models: ["simple", { name: "model" }] } };
  const submit = structuredClone(original);
  submit.a.models[1].tags = ["  "];
  normalizeProviderTags(submit, original);
  assert.deepEqual(submit, original);
});

test("only changed tags are normalized and deleting all tags is preserved", () => {
  const original = { a: { models: [{ tags: ["old"] }, { tags: ["  untouched "] }] } };
  const submit = structuredClone(original);
  submit.a.models[0].tags = [" new ", ""];
  normalizeProviderTags(submit, original);
  assert.deepEqual(submit.a.models[0].tags, ["new"]);
  assert.deepEqual(submit.a.models[1], original.a.models[1]);
  submit.a.models[0].tags = [""];
  normalizeProviderTags(submit, original);
  assert.deepEqual(submit.a.models[0].tags, []);
  assert.deepEqual(original.a.models[0].tags, ["old"]);
});
