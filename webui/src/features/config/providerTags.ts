function record(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

/** Normalize only edited tag lists on the submit copy, never the live input. */
export function normalizeProviderTags(providers: unknown, previous: unknown) {
  if (!record(providers)) return;
  for (const [id, provider] of Object.entries(providers)) {
    if (!record(provider) || !Array.isArray(provider.models)) continue;
    const old = record(previous) ? previous[id] : undefined;
    const models = record(old) && Array.isArray(old.models) ? old.models : [];
    for (const [index, model] of provider.models.entries()) {
      if (!record(model) || !Array.isArray(model.tags)) continue;
      const before = models[index]?.tags;
      if (JSON.stringify(before) === JSON.stringify(model.tags)) continue;
      const tags = model.tags.map((tag) => String(tag).trim()).filter(Boolean);
      if (!tags.length && before === undefined) delete model.tags;
      else model.tags = tags;
    }
  }
}
