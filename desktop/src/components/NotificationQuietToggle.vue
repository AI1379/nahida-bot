<script setup lang="ts">
import { onBeforeUnmount, onMounted } from "vue";
import {
  subscribeNotificationQuiet,
  useNotificationQuiet,
} from "@/runtime/useNotificationQuiet";

const { inTauri, quiet, pending, error, refresh, toggle } = useNotificationQuiet();
let unsubscribe: (() => void) | null = null;

onMounted(() => {
  unsubscribe = subscribeNotificationQuiet((value) => {
    quiet.value = value;
  });
  void refresh();
});

onBeforeUnmount(() => {
  unsubscribe?.();
});
</script>

<template>
  <div class="notification-quiet-toggle">
    <div class="notification-quiet-toggle__info">
      <strong>通知勿扰模式</strong>
      <span>
        {{
          !inTauri
            ? "仅在原生桌面客户端中可用"
            : quiet === null
              ? pending ? "正在读取勿扰状态" : "勿扰状态未知"
              : quiet ? "已开启，暂停主动通知打扰" : "未开启，允许桌宠推送提醒"
        }}
      </span>
    </div>
    <button
      type="button"
      class="settings-button"
      :disabled="!inTauri || pending"
      :aria-busy="pending"
      :aria-pressed="quiet ?? undefined"
      :title="!inTauri ? '仅在 Tauri 桌面客户端中支持切换勿扰模式' : undefined"
      @click="quiet === null ? refresh() : toggle()"
    >
      {{ inTauri && quiet === null ? "读取状态" : quiet ? "关闭勿扰" : "开启勿扰" }}
    </button>
    <small v-if="error" class="notification-quiet-toggle__error" role="alert">
      {{ error }}
    </small>
  </div>
</template>
