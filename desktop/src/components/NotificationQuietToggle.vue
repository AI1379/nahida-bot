<script setup lang="ts">
import { onMounted, ref } from "vue";
import { invoke, isTauri } from "@tauri-apps/api/core";

const inTauri = isTauri();
const quiet = ref(false);
const error = ref("");
onMounted(async () => {
  if (!inTauri) return;
  try {
    const state = await invoke<{ do_not_disturb: boolean }>("desktop_context_read");
    quiet.value = state.do_not_disturb;
  } catch (reason) { error.value = String(reason); }
});
async function toggle() {
  try {
    await invoke("desktop_context_set_quiet", { quiet: !quiet.value });
    quiet.value = !quiet.value;
    error.value = "";
  } catch (reason) { error.value = String(reason); }
}
</script>

<template>
  <div class="notification-quiet-toggle">
    <div class="notification-quiet-toggle__info">
      <strong>通知勿扰模式</strong>
      <span>
        {{
          !inTauri
            ? "仅在原生桌面客户端中可用"
            : quiet
              ? "已开启：暂停主动通知打扰"
              : "未开启：允许桌宠推送提醒"
        }}
      </span>
    </div>
    <button
      type="button"
      class="settings-button"
      :disabled="!inTauri"
      :aria-pressed="quiet"
      :title="!inTauri ? '仅在 Tauri 桌面客户端中支持切换勿扰模式' : undefined"
      @click="toggle"
    >
      {{ quiet ? "关闭勿扰" : "开启勿扰" }}
    </button>
    <small v-if="error" class="notification-quiet-toggle__error" role="alert">
      {{ error }}
    </small>
  </div>
</template>
