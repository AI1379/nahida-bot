<script setup lang="ts">
import { ref, computed, watch } from "vue";
import {
  DialogRoot,
  DialogPortal,
  DialogOverlay,
  DialogContent,
  DialogTitle,
  DialogDescription,
  DialogClose,
} from "reka-ui";
import Button from "@/components/ui/Button.vue";
import Input from "@/components/ui/Input.vue";
import Textarea from "@/components/ui/Textarea.vue";
import Spinner from "@/components/ui/Spinner.vue";
import type { CronJob, CreateCronRequest, UpdateCronRequest } from "@/api/schemas";

const props = withDefaults(
  defineProps<{
    open: boolean;
    job?: CronJob | null;
    loading?: boolean;
  }>(),
  {
    job: null,
    loading: false,
  },
);

const emit = defineEmits<{
  "update:open": [value: boolean];
  submit: [];
}>();

const isCreate = computed(() => !props.job);

const target = ref("");
const prompt = ref("");
const mode = ref<"once" | "interval" | "cron">("once");
const fireAt = ref("");
const intervalSeconds = ref("");
const cronExpression = ref("");
const maxRuns = ref("");
const sessionMode = ref<"main" | "isolated" | "fresh" | "named">("main");
const sessionName = ref("");
const executorType = ref<"agent" | "script_then_agent">("agent");
const scriptCommand = ref("");
const scriptWorkingDir = ref("");
const scriptTimeoutSeconds = ref("30");
const timeoutSeconds = ref("");
const canSubmit = computed(() => (
  (!isCreate.value || !!target.value.trim())
  && !!prompt.value.trim()
  && (!timeoutSeconds.value.trim() || (Number.isInteger(Number(timeoutSeconds.value)) && Number(timeoutSeconds.value) > 0))
  && (sessionMode.value !== "named" || !!sessionName.value.trim())
  && (
    executorType.value !== "script_then_agent"
    || (
      !!scriptCommand.value.trim()
      && Number(scriptTimeoutSeconds.value) > 0
    )
  )
));

watch(
  () => props.open,
  (open) => {
    if (!open) return;
    if (props.job) {
      prompt.value = props.job.prompt;
      mode.value = props.job.mode as "once" | "interval" | "cron";
      fireAt.value = props.job.fire_at ?? "";
      intervalSeconds.value = props.job.interval_seconds != null ? String(props.job.interval_seconds) : "";
      cronExpression.value = props.job.cron_expression ?? "";
      maxRuns.value = props.job.max_runs != null ? String(props.job.max_runs) : "";
      sessionMode.value = props.job.session_mode as "main" | "isolated" | "fresh" | "named";
      sessionName.value = props.job.session_name ?? "";
      executorType.value = props.job.executor_type;
      scriptCommand.value = props.job.script_command;
      scriptWorkingDir.value = props.job.script_working_dir;
      scriptTimeoutSeconds.value = String(props.job.script_timeout_seconds);
      timeoutSeconds.value = props.job.timeout_seconds == null ? "" : String(props.job.timeout_seconds);
      target.value = "";
    } else {
      target.value = "";
      prompt.value = "";
      mode.value = "once";
      fireAt.value = "";
      intervalSeconds.value = "";
      cronExpression.value = "";
      maxRuns.value = "";
      sessionMode.value = "main";
      sessionName.value = "";
      executorType.value = "agent";
      scriptCommand.value = "";
      scriptWorkingDir.value = "";
      scriptTimeoutSeconds.value = "30";
      timeoutSeconds.value = "";
    }
  },
);

function buildCreatePayload(): CreateCronRequest {
  return {
    target: target.value.trim(),
    prompt: prompt.value,
    mode: mode.value,
    fire_at: fireAt.value || null,
    interval_seconds: intervalSeconds.value ? Number(intervalSeconds.value) : null,
    cron_expression: cronExpression.value || null,
    max_runs: maxRuns.value ? Number(maxRuns.value) : null,
    session_mode: sessionMode.value,
    session_name: sessionMode.value === "named" ? sessionName.value : null,
    timeout_seconds: timeoutSeconds.value.trim() ? Number(timeoutSeconds.value) : null,
    executor_type: executorType.value,
    script_command: executorType.value === "script_then_agent" ? scriptCommand.value : "",
    script_working_dir: executorType.value === "script_then_agent" ? scriptWorkingDir.value : "",
    script_timeout_seconds: executorType.value === "script_then_agent"
      ? Number(scriptTimeoutSeconds.value)
      : 30,
  };
}

function buildUpdatePayload(): UpdateCronRequest {
  return {
    prompt: prompt.value || null,
    mode: mode.value,
    fire_at: fireAt.value || null,
    interval_seconds: intervalSeconds.value ? Number(intervalSeconds.value) : null,
    cron_expression: cronExpression.value || null,
    max_runs: maxRuns.value ? Number(maxRuns.value) : null,
    session_mode: sessionMode.value,
    session_name: sessionMode.value === "named" ? sessionName.value : null,
    timeout_seconds: timeoutSeconds.value.trim() ? Number(timeoutSeconds.value) : null,
    executor_type: executorType.value,
    script_command: executorType.value === "script_then_agent" ? scriptCommand.value : "",
    script_working_dir: executorType.value === "script_then_agent" ? scriptWorkingDir.value : "",
    script_timeout_seconds: executorType.value === "script_then_agent"
      ? Number(scriptTimeoutSeconds.value)
      : 30,
  };
}

function submit() {
  emit("submit");
}

defineExpose({ buildCreatePayload, buildUpdatePayload });
</script>

<template>
  <DialogRoot :open="open" @update:open="emit('update:open', $event)">
    <DialogPortal>
      <DialogOverlay class="dialog-overlay" />
      <DialogContent class="dialog-content">
        <div class="dialog-header">
          <DialogTitle class="dialog-title">
            {{ isCreate ? "Create CRON Job" : "Edit CRON Job" }}
          </DialogTitle>
          <DialogClose as-child>
            <button class="dialog-close" aria-label="Close">&times;</button>
          </DialogClose>
        </div>
        <div class="dialog-body">
          <DialogDescription class="sr-only">
            {{ isCreate ? "Create a new scheduled task." : "Edit an existing scheduled task." }}
          </DialogDescription>

          <div v-if="isCreate" class="field">
            <label class="field-label">Target <span class="required">*</span></label>
            <Input v-model="target" placeholder="platform:type:id (e.g. milky:group:20001)" />
          </div>

          <div class="field">
            <label class="field-label">Prompt <span class="required">*</span></label>
            <Textarea v-model="prompt" placeholder="What should the bot do?" :rows="3" />
            <span v-if="executorType === 'script_then_agent'" class="field-help">
              Used as the Agent fallback request when the script does not exit successfully.
            </span>
          </div>

          <div class="field-row">
            <div class="field">
              <label class="field-label">Mode</label>
              <select v-model="mode" class="field-select">
                <option value="once">Once</option>
                <option value="interval">Interval</option>
                <option value="cron">Cron</option>
              </select>
            </div>
            <div class="field">
              <label class="field-label">Executor</label>
              <select v-model="executorType" class="field-select">
                <option value="agent">Agent</option>
                <option value="script_then_agent">Script, then Agent on failure</option>
              </select>
            </div>
          </div>

          <div class="field">
            <label class="field-label">Session Mode</label>
            <select v-model="sessionMode" class="field-select">
              <option value="main">Main</option>
              <option value="isolated">Isolated</option>
              <option value="fresh">Fresh</option>
              <option value="named">Named</option>
            </select>
            <span class="field-help">Used by Agent jobs and script failure fallback runs.</span>
          </div>

          <div class="field">
            <label class="field-label">Job Timeout (seconds)</label>
            <Input v-model="timeoutSeconds" type="number" min="1" step="1" placeholder="Scheduler default" />
            <span class="field-help">Total runtime for the script and Agent. Leave blank to use the scheduler default.</span>
          </div>

          <template v-if="executorType === 'script_then_agent'">
            <div class="field">
              <label class="field-label">Script Command <span class="required">*</span></label>
              <Textarea
                v-model="scriptCommand"
                placeholder="/path/to/venv/bin/python /path/to/script.py"
                :rows="2"
              />
              <span class="field-help">Exit code 0 completes the job; any failure falls back to the Agent prompt.</span>
            </div>

            <div class="field-row">
              <div class="field">
                <label class="field-label">Working Directory</label>
                <Input v-model="scriptWorkingDir" placeholder="Optional" />
              </div>
              <div class="field">
                <label class="field-label">Script Timeout (seconds)</label>
                <Input v-model="scriptTimeoutSeconds" type="number" min="1" />
              </div>
            </div>
          </template>

          <div v-if="mode === 'once'" class="field">
            <label class="field-label">Fire At</label>
            <Input v-model="fireAt" type="datetime-local" />
          </div>

          <div v-if="mode === 'interval'" class="field">
            <label class="field-label">Interval (seconds)</label>
            <Input v-model="intervalSeconds" type="number" placeholder="3600" />
          </div>

          <div v-if="mode === 'cron'" class="field">
            <label class="field-label">Cron Expression</label>
            <Input v-model="cronExpression" placeholder="0 9 * * *" />
          </div>

          <div class="field">
            <label class="field-label">Max Runs</label>
            <Input v-model="maxRuns" type="number" placeholder="Unlimited" />
          </div>

          <div v-if="sessionMode === 'named'" class="field">
            <label class="field-label">Session Name <span class="required">*</span></label>
            <Input v-model="sessionName" placeholder="e.g. daily-summary" />
          </div>
        </div>
        <div class="dialog-footer">
          <DialogClose as-child>
            <Button variant="outline" size="sm" :disabled="props.loading">Cancel</Button>
          </DialogClose>
          <Button size="sm" :disabled="props.loading || !canSubmit" @click="submit">
            <Spinner v-if="props.loading" size="sm" />
            {{ isCreate ? "Create" : "Save" }}
          </Button>
        </div>
      </DialogContent>
    </DialogPortal>
  </DialogRoot>
</template>

<style scoped>
.dialog-overlay {
  position: fixed;
  inset: 0;
  z-index: 50;
  background: oklch(0 0 0 / 0.4);
  animation: overlay-in 0.15s ease-out;
}

@keyframes overlay-in {
  from { opacity: 0; }
  to { opacity: 1; }
}

.dialog-content {
  position: fixed;
  top: 50%;
  left: 50%;
  transform: translate(-50%, -50%);
  z-index: 51;
  background: var(--color-card);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  width: min(520px, 90vw);
  max-height: 85vh;
  display: flex;
  flex-direction: column;
  box-shadow: 0 8px 32px oklch(0 0 0 / 0.2);
  animation: content-in 0.15s ease-out;
}

@media (max-width: 768px) {
  .dialog-content {
    top: auto;
    bottom: 0;
    left: 0;
    transform: none;
    width: 100%;
    max-height: 92dvh;
    border-radius: var(--radius-lg) var(--radius-lg) 0 0;
    animation: sheet-in 0.2s ease-out;
  }

  @keyframes sheet-in {
    from { transform: translateY(100%); }
    to { transform: translateY(0); }
  }

  @keyframes content-in {
    from { opacity: 0; transform: translate(-50%, -48%); }
    to { opacity: 1; transform: translate(-50%, -50%); }
  }
}

@keyframes content-in {
  from { opacity: 0; transform: translate(-50%, -48%); }
  to { opacity: 1; transform: translate(-50%, -50%); }
}

.dialog-content:focus {
  outline: none;
}

.dialog-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0.75rem 1rem;
  border-bottom: 1px solid var(--color-border);
}

.dialog-title {
  font-size: 0.875rem;
  font-weight: 600;
}

.dialog-close {
  background: none;
  border: none;
  font-size: 1.25rem;
  cursor: pointer;
  color: var(--color-muted-foreground);
  padding: 0 0.25rem;
  line-height: 1;
}

.dialog-close:hover {
  color: var(--color-foreground);
}

.dialog-body {
  padding: 1rem;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  -webkit-overflow-scrolling: touch;
}

.dialog-footer {
  display: flex;
  justify-content: flex-end;
  gap: 0.5rem;
  padding: 0.75rem 1rem;
  border-top: 1px solid var(--color-border);
}

.field {
  display: flex;
  flex-direction: column;
  gap: 0.25rem;
}

.field-row {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 0.75rem;
}

.field-label {
  font-size: 0.75rem;
  font-weight: 500;
  color: var(--color-muted-foreground);
}

.field-help {
  font-size: 0.6875rem;
  color: var(--color-muted-foreground);
}

.required {
  color: var(--color-destructive);
}

.field-select {
  width: 100%;
  height: 32px;
  padding: 0 0.5rem;
  font-size: 0.8125rem;
  background: var(--color-background);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  color: var(--color-foreground);
  cursor: pointer;
}

.field-select:focus {
  outline: none;
  border-color: var(--color-ring);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--color-ring) 25%, transparent);
}

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

@media (max-width: 768px) {
  .field-row {
    grid-template-columns: 1fr;
  }

  .dialog-body {
    padding: 1rem 0.875rem;
  }

  .dialog-header {
    padding: 0.875rem 1rem;
  }

  .dialog-footer {
    padding: 0.75rem 0.875rem;
    padding-bottom: max(0.75rem, env(safe-area-inset-bottom));
  }
}
</style>
