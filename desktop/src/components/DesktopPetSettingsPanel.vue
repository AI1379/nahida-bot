<script setup lang="ts">
import { computed } from "vue";
import { petProximityDefaults } from "@/config/desktopRuntimeDefaults";
import NotificationQuietToggle from "@/components/NotificationQuietToggle.vue";
import type { PerformanceMode, PetWindowEdge } from "@/domain/config";
import { placementForDisplay, resolvePetDisplay, type PetDisplay } from "@/domain/petDisplays";
import { usePetDisplays } from "@/services/petDisplays";
import { useDesktopStore } from "@/stores/desktop";

const store = useDesktopStore();
const displays = usePetDisplays();
const state = computed(() => store.localConfig.windowState);
const standing = computed(() => state.value.mode === "stand");
const owner = computed(() => resolvePetDisplay(displays.value, state.value.monitorId));
const placement = computed(() => owner.value
  ? placementForDisplay(state.value, owner.value)
  : null);
const disconnected = computed(() => state.value.monitorId && owner.value &&
  owner.value.id !== state.value.monitorId);

function displayLabel(display: PetDisplay, index: number) {
  const number = display.name?.match(/DISPLAY(\d+)$/i)?.[1] ?? index + 1;
  const { width, height } = display.bounds;
  const primary = display.primary ? "（主屏）" : "";
  return `显示器 ${number}${primary} · ${width} × ${height} · ${Math.round(display.scaleFactor * 100)}%`;
}

function resetStandingPosition() {
  if (owner.value && placement.value) {
    store.placePet(owner.value.id, { ...placement.value, standingX: null });
  }
}

function selectModel(event: Event) {
  store.selectModel((event.target as HTMLSelectElement).value);
}

function updatePerformanceMode(event: Event) {
  store.updatePerformanceMode(
    (event.target as HTMLSelectElement).value as PerformanceMode,
  );
}

function updateEdge(event: Event) {
  const edge = (event.target as HTMLSelectElement).value as PetWindowEdge;
  if (owner.value && placement.value) {
    store.placePet(owner.value.id, { ...placement.value, edge, offset: null });
  } else {
    store.updateDesktopWindowState({ edge });
  }
}

function updateNumber(
  field: "width" | "height" | "exposedPx",
  event: Event,
) {
  store.updateDesktopWindowState({
    [field]: Number((event.target as HTMLInputElement).value),
  });
}
</script>

<template>
  <section class="panel desktop-pet-settings" aria-label="桌宠外观与性能">
    <header class="panel__header">
      <h2>桌宠外观</h2>
      <span>位置、尺寸与性能</span>
    </header>

    <div class="desktop-pet-settings__body">
      <NotificationQuietToggle class="desktop-pet-settings__field--wide" />
      <label class="desktop-pet-settings__field desktop-pet-settings__field--wide">
        <span>Live2D 模型</span>
        <select :value="store.selectedModelId" @change="selectModel">
          <option
            v-for="model in store.models"
            :key="model.id"
            :value="model.id"
          >
            {{ model.name }}
          </option>
        </select>
      </label>

      <div class="pet-placement desktop-pet-settings__field--wide">
        <div class="pet-placement__modes" role="group" aria-label="桌宠停靠方式">
          <button type="button" :aria-pressed="!standing"
            @click="store.updateDesktopWindowState({ mode: 'dock' })">
            智能贴边
          </button>
          <button type="button" :aria-pressed="standing"
            @click="store.updateDesktopWindowState({ mode: 'stand' })">
            自由站立
          </button>
        </div>
        <p v-if="standing">桌宠会站在任务栏上方。左右拖动调整位置，也可以直接拖到另一块屏幕。空闲时保持显示。</p>
        <p v-else>拖动桌宠，松手后吸附到最近的边缘。鼠标靠近外边缘时直接探头，在两屏接缝处需停留 {{ petProximityDefaults.seamDwellMs }} 毫秒。</p>
        <label class="desktop-pet-settings__field">
          <span>所在显示器</span>
          <select :value="state.monitorId ?? ''"
            @change="store.updateDesktopWindowState({ monitorId: ($event.target as HTMLSelectElement).value || null })">
            <option value="">跟随主显示器</option>
            <option v-if="disconnected" :value="state.monitorId" disabled>上次选择的显示器已断开</option>
            <option v-for="(display, index) in displays" :key="display.id" :value="display.id">
              {{ displayLabel(display, index) }}
            </option>
          </select>
        </label>
        <p v-if="disconnected" role="status">暂时在主屏显示。重新连接原显示器后，桌宠会自动回去。</p>
      </div>

      <label v-if="!standing" class="desktop-pet-settings__field">
        <span>贴边位置</span>
        <select :value="placement?.edge ?? state.edge" @change="updateEdge">
          <option value="right">右侧</option>
          <option value="left">左侧</option>
          <option value="bottom">底部</option>
          <option value="top">顶部</option>
        </select>
      </label>
      <div v-else class="desktop-pet-settings__field">
        <span>站立位置</span>
        <button type="button" :disabled="placement?.standingX == null" @click="resetStandingPosition">
          回到屏幕底部中央
        </button>
      </div>

      <label class="desktop-pet-settings__field">
        <span>性能模式</span>
        <select
          :value="store.localConfig.performanceMode"
          @change="updatePerformanceMode"
        >
          <option value="power_saver">省电</option>
          <option value="balanced">平衡</option>
          <option value="active">高流畅度</option>
        </select>
      </label>

      <label class="desktop-pet-settings__field">
        <span>窗口宽度</span>
        <div class="desktop-pet-settings__number">
          <input
            type="number"
            min="280"
            max="720"
            step="10"
            :value="store.localConfig.windowState.width"
            @change="updateNumber('width', $event)"
          />
          <small>px</small>
        </div>
      </label>

      <label class="desktop-pet-settings__field">
        <span>窗口高度</span>
        <div class="desktop-pet-settings__number">
          <input
            type="number"
            min="360"
            max="900"
            step="10"
            :value="store.localConfig.windowState.height"
            @change="updateNumber('height', $event)"
          />
          <small>px</small>
        </div>
      </label>

      <label v-if="!standing" class="desktop-pet-settings__field desktop-pet-settings__field--wide">
        <span>收起时露出 {{ store.localConfig.windowState.exposedPx }} px</span>
        <input
          type="range"
          min="16"
          max="160"
          step="2"
          :value="store.localConfig.windowState.exposedPx"
          @input="updateNumber('exposedPx', $event)"
        />
      </label>

      <label class="desktop-pet-settings__check desktop-pet-settings__field--wide">
        <input
          type="checkbox"
          :checked="store.localConfig.windowState.alwaysOnTop"
          @change="store.updateDesktopWindowState({
            alwaysOnTop: ($event.target as HTMLInputElement).checked,
          })"
        />
        <span>让桌宠始终显示在其他窗口上方</span>
      </label>

      <p class="desktop-pet-settings__note desktop-pet-settings__field--wide">
        每块屏幕会分别记住贴边和站立位置。右键点击桌宠可以切换模式或手动收起，在托盘菜单中可以重新唤出。
      </p>
    </div>
  </section>
</template>
