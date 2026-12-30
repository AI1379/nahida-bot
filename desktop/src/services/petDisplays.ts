import { invoke, isTauri } from "@tauri-apps/api/core";
import { availableMonitors, primaryMonitor, type Monitor } from "@tauri-apps/api/window";
import { onBeforeUnmount, onMounted, shallowRef } from "vue";

import { petProximityDefaults } from "@/config/desktopRuntimeDefaults";
import type { PetDisplay } from "@/domain/petDisplays";

type PetMonitor = Monitor & { id: string; primary: boolean };

export async function readPetDisplays(): Promise<PetDisplay[]> {
  let monitors: PetMonitor[];
  try {
    monitors = await invoke<PetMonitor[]>("pet_displays");
  } catch {
    // During development a new frontend may be paired with the previous host.
    const [all, primary] = await Promise.all([availableMonitors(), primaryMonitor()]);
    monitors = all.map((monitor) => ({
      ...monitor,
      id: monitor.name || [monitor.position.x, monitor.position.y].join(","),
      primary: primary?.position.x === monitor.position.x && primary.position.y === monitor.position.y,
    }));
  }
  const result: PetDisplay[] = [];
  for (const item of monitors) {
    const { id, name, primary, position, size, workArea, scaleFactor } = item;
    if (!id || !Number.isFinite(scaleFactor) || scaleFactor <= 0 ||
        workArea.size.width < 1 || workArea.size.height < 1) continue;
    result.push({
      id: result.some((d) => d.id === id) ? [id, position.x, position.y].join(":") : id,
      name, primary, scaleFactor,
      bounds: { x: position.x, y: position.y, width: size.width, height: size.height },
      workArea: {
        x: workArea.position.x, y: workArea.position.y,
        width: workArea.size.width, height: workArea.size.height,
      },
    });
  }
  return result.sort((a, b) => a.bounds.x - b.bounds.x || a.bounds.y - b.bounds.y);
}

// WebViews do not receive a move or scale event when an unrelated monitor is
// connected. Poll slowly, including while the pet is tucked on another screen.
export function usePetDisplays() {
  const displays = shallowRef<PetDisplay[]>([]);
  let timer: ReturnType<typeof setTimeout> | undefined;
  let stopped = false;
  async function refresh() {
    try {
      const next = await readPetDisplays();
      if (!stopped && next.length && JSON.stringify(next) !== JSON.stringify(displays.value)) {
        displays.value = next;
      }
    } catch {
      // Hold the last usable layout during a transient display reconfiguration.
    } finally {
      if (!stopped) timer = setTimeout(refresh, petProximityDefaults.displayRefreshMs);
    }
  }
  onMounted(() => { if (isTauri()) void refresh(); });
  onBeforeUnmount(() => {
    stopped = true;
    clearTimeout(timer);
  });
  return displays;
}
