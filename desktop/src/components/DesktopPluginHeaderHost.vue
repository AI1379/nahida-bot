<script setup lang="ts">
import { computed } from "vue";

import type { DesktopPluginHost } from "@/plugins/desktopPluginHost";

const props = defineProps<{
  host: DesktopPluginHost;
}>();

const widgets = computed(() => props.host.headerWidgets());
</script>

<template>
  <div v-if="widgets.length" class="plugin-header-host">
    <component
      :is="widget.contribution.component"
      v-for="widget in widgets"
      :key="`${widget.ownerPluginId}:${widget.contribution.id}`"
      :host="props.host"
      :plugin-id="widget.ownerPluginId"
      :runtime="widget.runtime"
    />
  </div>
</template>

<style scoped>
.plugin-header-host {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
</style>
