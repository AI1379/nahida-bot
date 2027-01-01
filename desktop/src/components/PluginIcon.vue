<script setup lang="ts">
import { computed, type Component } from "vue";
import {
  Bell,
  CalendarDays,
  CheckSquare,
  FileText,
  FolderKanban,
  LayoutDashboard,
  MessageCircle,
  Newspaper,
  Puzzle,
  Sparkles,
  Timer,
} from "lucide-vue-next";

const props = withDefaults(
  defineProps<{
    name?: string;
    size?: number;
  }>(),
  {
    name: "puzzle",
    size: 16,
  },
);

const ICONS: Record<string, Component> = {
  bell: Bell,
  calendar: CalendarDays,
  "check-square": CheckSquare,
  "file-text": FileText,
  kanban: FolderKanban,
  dashboard: LayoutDashboard,
  message: MessageCircle,
  newspaper: Newspaper,
  puzzle: Puzzle,
  sparkles: Sparkles,
  timer: Timer,
};

const iconComponent = computed(() => ICONS[props.name] ?? Puzzle);
</script>

<template>
  <component :is="iconComponent" :size="props.size" aria-hidden="true" />
</template>
