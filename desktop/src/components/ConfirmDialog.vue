<script setup lang="ts">
import { onBeforeUnmount, onMounted } from "vue";
import { AlertTriangle, X } from "lucide-vue-next";

const props = withDefaults(
  defineProps<{
    title: string;
    message: string;
    confirmLabel?: string;
    cancelLabel?: string;
    danger?: boolean;
  }>(),
  {
    confirmLabel: "确认",
    cancelLabel: "取消",
    danger: false,
  },
);

const emit = defineEmits<{
  confirm: [];
  cancel: [];
}>();

function onKeydown(event: KeyboardEvent) {
  if (event.key === "Escape") emit("cancel");
}

onMounted(() => window.addEventListener("keydown", onKeydown));
onBeforeUnmount(() => window.removeEventListener("keydown", onKeydown));
</script>

<template>
  <div
    class="confirm-backdrop"
    role="presentation"
    @click.self="emit('cancel')"
  >
    <div
      class="confirm-dialog"
      role="alertdialog"
      aria-modal="true"
      :aria-label="props.title"
    >
      <header class="confirm-dialog__header">
        <div class="confirm-dialog__title">
          <span
            class="confirm-dialog__icon"
            :data-danger="props.danger ? 'true' : 'false'"
          >
            <AlertTriangle :size="16" aria-hidden="true" />
          </span>
          <h3>{{ props.title }}</h3>
        </div>
        <button
          type="button"
          class="btn-icon btn-icon--square"
          aria-label="关闭确认框"
          @click="emit('cancel')"
        >
          <X :size="15" aria-hidden="true" />
        </button>
      </header>

      <p class="confirm-dialog__message">{{ props.message }}</p>

      <footer class="confirm-dialog__actions">
        <button type="button" class="btn-ghost" @click="emit('cancel')">
          {{ props.cancelLabel }}
        </button>
        <button
          type="button"
          :class="props.danger ? 'btn-danger' : 'btn-primary'"
          @click="emit('confirm')"
        >
          {{ props.confirmLabel }}
        </button>
      </footer>
    </div>
  </div>
</template>

<style scoped>
.confirm-backdrop {
  position: fixed;
  inset: 0;
  z-index: 50;
  display: grid;
  place-items: center;
  padding: 16px;
  background: var(--surface-backdrop);
  backdrop-filter: blur(4px);
}

.confirm-dialog {
  width: min(440px, 100%);
  display: grid;
  gap: 14px;
  border: 1px solid var(--line);
  border-radius: 14px;
  padding: 18px;
  background: var(--surface);
  box-shadow: var(--shadow-lg);
}

.confirm-dialog__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.confirm-dialog__title {
  display: flex;
  align-items: center;
  gap: 9px;
}

.confirm-dialog__icon {
  display: inline-grid;
  place-items: center;
  width: 30px;
  height: 30px;
  border-radius: 9px;
  background: var(--warning-bg);
  color: var(--warning-text);
}

.confirm-dialog__icon[data-danger="true"] {
  background: var(--danger-bg);
  color: var(--danger-text);
}

.confirm-dialog__title h3 {
  margin: 0;
  font-size: 15.5px;
  color: var(--text);
}

.confirm-dialog__message {
  margin: 0;
  color: var(--text-secondary);
  font-size: 13px;
  line-height: 1.6;
}

.confirm-dialog__actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
</style>
