import { ref } from "vue";
import { invoke, isTauri } from "@tauri-apps/api/core";

type QuietListener = (quiet: boolean) => void;
const quietListeners = new Set<QuietListener>();

export function subscribeNotificationQuiet(listener: QuietListener): () => void {
  quietListeners.add(listener);
  return () => quietListeners.delete(listener);
}

export function broadcastNotificationQuiet(value: boolean) {
  for (const listener of quietListeners) {
    listener(value);
  }
}

export function useNotificationQuiet() {
  const inTauri = isTauri();
  const quiet = ref<boolean | null>(null);
  const pending = ref(false);
  const error = ref("");

  async function sync(next?: boolean) {
    if (!inTauri || pending.value) return;
    pending.value = true;
    error.value = "";
    try {
      if (next === undefined) {
        const state = await invoke<{ do_not_disturb: boolean }>(
          "desktop_context_read",
        );
        quiet.value = state.do_not_disturb;
        broadcastNotificationQuiet(state.do_not_disturb);
      } else {
        await invoke("desktop_context_set_quiet", { quiet: next });
        quiet.value = next;
        broadcastNotificationQuiet(next);
      }
    } catch (reason) {
      error.value = String(reason);
    } finally {
      pending.value = false;
    }
  }

  function toggle() {
    if (quiet.value !== null) return sync(!quiet.value);
  }

  return { inTauri, quiet, pending, error, refresh: () => sync(), toggle };
}
