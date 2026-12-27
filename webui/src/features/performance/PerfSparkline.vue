<script setup lang="ts">
import { computed, ref, useId, watch } from "vue";

interface Point {
  at: string;
  value: number | null;
}

interface Coord {
  x: number;
  y: number;
  at: string;
  value: number;
}

const props = withDefaults(
  defineProps<{
    title: string;
    points: Point[];
    baselinePoints?: Point[];
    windowMinutes: number;
    currentEndIso: string;
    baselineEndIso?: string | null;
    formatValue: (v: number | null | undefined) => string;
    secondaryLabel?: string;
    secondaryValue?: string;
    tone?: "primary" | "warning" | "neutral";
  }>(),
  {
    baselinePoints: () => [],
    baselineEndIso: null,
    secondaryLabel: undefined,
    secondaryValue: undefined,
    tone: "primary",
  },
);

const W = 280;
const H = 74;
const PX = 4;
const PY = 6;
const IW = W - PX * 2;
const IH = H - PY * 2;
const BOTTOM = PY + IH;

const gradId = `sp-${useId()}`;
const svgEl = ref<SVGSVGElement | null>(null);
const hovered = ref<Coord | null>(null);

watch(() => [props.points, props.windowMinutes, props.currentEndIso], () => {
  hovered.value = null;
});

const finite = (list: Point[]) =>
  list.map((p) => p.value).filter((v): v is number => typeof v === "number" && Number.isFinite(v));

const stats = computed(() => {
  const lastRaw = props.points.at(-1)?.value;
  const latest = typeof lastRaw === "number" && Number.isFinite(lastRaw) ? lastRaw : null;
  const vals = finite(props.points);
  if (!vals.length) return { n: 0, latest, min: null, max: null, avg: null };
  let min = vals[0], max = vals[0], sum = 0;
  for (const v of vals) {
    if (v < min) min = v;
    if (v > max) max = v;
    sum += v;
  }
  return { n: vals.length, latest, min, max, avg: sum / vals.length };
});

const baseAvg = computed<number | null>(() => {
  const vals = finite(props.baselinePoints);
  return vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : null;
});

const bounds = computed(() => {
  const vals = [...finite(props.points), ...finite(props.baselinePoints)];
  if (!vals.length) return { min: 0, max: 1 };
  let min = vals[0], max = vals[0];
  for (const v of vals) {
    if (v < min) min = v;
    if (v > max) max = v;
  }
  if (min === max) return min === 0 ? { min: 0, max: 1 } : { min: Math.max(0, min * 0.85), max: max * 1.15 };
  const pad = (max - min) * 0.12;
  return { min: Math.max(0, min - pad), max: max + pad };
});

function resolveEnd(list: Point[], endIso: string | null | undefined): number {
  const parsed = endIso ? Date.parse(endIso) : NaN;
  if (Number.isFinite(parsed)) return parsed;
  return list.length ? Date.parse(list[list.length - 1].at) : NaN;
}

function observedSpanMs(list: Point[], endIso: string | null | undefined): number {
  const endMs = resolveEnd(list, endIso);
  if (!Number.isFinite(endMs) || !list.length) return 0;
  const first = Date.parse(list[0].at);
  return Number.isFinite(first) ? Math.max(0, endMs - first) : 0;
}

const plotSpanMs = computed(() => {
  const winMs = props.windowMinutes * 60_000;
  if (!props.points.length && !props.baselinePoints.length) return winMs;
  const cSpan = observedSpanMs(props.points, props.currentEndIso);
  const bSpan = observedSpanMs(props.baselinePoints, props.baselineEndIso);
  return Math.min(winMs, Math.max(15_000, cSpan, bSpan));
});

function buildGeom(list: Point[], endIso: string | null | undefined) {
  const endMs = resolveEnd(list, endIso);
  const spanMs = plotSpanMs.value;
  const startMs = endMs - spanMs;
  const { min, max } = bounds.value;
  const range = max - min || 1;
  const segs: Coord[][] = [];
  const valid: Coord[] = [];
  let seg: Coord[] = [];

  for (const p of list) {
    const ts = Date.parse(p.at);
    const inRange = Number.isFinite(ts) && ts >= startMs && ts <= endMs;
    if (typeof p.value === "number" && Number.isFinite(p.value) && inRange) {
      const ratio = Math.min(1, Math.max(0, (ts - startMs) / spanMs));
      const pt: Coord = {
        x: PX + ratio * IW,
        y: PY + IH - ((p.value - min) / range) * IH,
        at: p.at,
        value: p.value,
      };
      seg.push(pt);
      valid.push(pt);
    } else if (seg.length) {
      segs.push(seg);
      seg = [];
    }
  }
  if (seg.length) segs.push(seg);

  const strokes: string[] = [];
  const areas: string[] = [];
  const dots: Coord[] = [];
  for (const s of segs) {
    if (s.length === 1) {
      dots.push(s[0]);
    } else {
      const line = s.map((c, i) => `${i ? "L" : "M"}${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
      strokes.push(line);
      areas.push(`${line} L${s[s.length - 1].x.toFixed(1)},${BOTTOM} L${s[0].x.toFixed(1)},${BOTTOM} Z`);
    }
  }
  return { stroke: strokes.join(" "), area: areas.join(" "), dots, valid };
}

const curGeom = computed(() => buildGeom(props.points, props.currentEndIso));
const baseGeom = computed(() => buildGeom(props.baselinePoints, props.baselineEndIso));
const colorVar = computed(() =>
  props.tone === "warning" ? "var(--color-warning)" : props.tone === "neutral" ? "var(--color-foreground)" : "var(--color-primary)",
);
const spanTag = computed(() => {
  const ms = plotSpanMs.value;
  if (ms < 60_000) return `-${Math.round(ms / 1000)}s`;
  if (ms < 3_600_000) {
    const m = ms / 60_000;
    return m < 10 ? `-${m.toFixed(1)}m` : `-${Math.round(m)}m`;
  }
  const h = ms / 3_600_000;
  return Number.isInteger(h) ? `-${h}h` : `-${h.toFixed(1)}h`;
});

const fmtClock = (iso: string) => {
  const d = new Date(iso);
  return Number.isFinite(d.getTime()) ? d.toTimeString().slice(0, 8) : "—";
};

function onMove(e: PointerEvent) {
  const valid = curGeom.value.valid;
  const rect = svgEl.value?.getBoundingClientRect();
  if (!rect || rect.width <= 0 || !valid.length) {
    hovered.value = null;
    return;
  }
  const rx = ((e.clientX - rect.left) / rect.width) * W;
  let best = valid[0];
  let dist = Math.abs(best.x - rx);
  for (let i = 1; i < valid.length; i++) {
    const d = Math.abs(valid[i].x - rx);
    if (d < dist) {
      dist = d;
      best = valid[i];
    }
  }
  hovered.value = best;
}
</script>

<template>
  <div class="sp-card">
    <div class="sp-head">
      <div>
        <div class="sp-title">{{ title }}</div>
        <div v-if="hovered" class="sp-time">{{ fmtClock(hovered.at) }}</div>
      </div>
      <div class="sp-val-box">
        <div class="sp-val">{{ formatValue(hovered ? hovered.value : stats.latest) }}</div>
        <div v-if="secondaryLabel" class="sp-sub">{{ secondaryLabel }} {{ secondaryValue ?? "—" }}</div>
      </div>
    </div>

    <div class="sp-plot">
      <svg
        ref="svgEl"
        class="sp-svg"
        :viewBox="`0 0 ${W} ${H}`"
        preserveAspectRatio="none"
        role="img"
        :aria-label="`${title}: ${formatValue(stats.latest)}`"
        @pointermove="onMove"
        @pointerleave="hovered = null"
      >
        <defs>
          <linearGradient :id="gradId" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" :stop-color="colorVar" stop-opacity="0.22" />
            <stop offset="100%" :stop-color="colorVar" stop-opacity="0.01" />
          </linearGradient>
        </defs>
        <line v-for="y in [PY, PY + IH / 2, BOTTOM]" :key="y" :x1="PX" :x2="W - PX" :y1="y" :y2="y" class="sp-grid" />
        <path v-if="baseGeom.stroke" :d="baseGeom.stroke" fill="none" class="sp-base" vector-effect="non-scaling-stroke" />
        <circle v-for="(d, i) in baseGeom.dots" :key="`b${i}`" :cx="d.x" :cy="d.y" r="1.8" class="sp-base-dot" />
        <path v-if="curGeom.area" :d="curGeom.area" :fill="`url(#${gradId})`" />
        <path
          v-if="curGeom.stroke"
          :d="curGeom.stroke"
          fill="none"
          :stroke="colorVar"
          stroke-width="1.75"
          stroke-linecap="round"
          stroke-linejoin="round"
          vector-effect="non-scaling-stroke"
        />
        <circle v-for="(d, i) in curGeom.dots" :key="`c${i}`" :cx="d.x" :cy="d.y" r="2.2" :fill="colorVar" />
        <template v-if="hovered">
          <line :x1="hovered.x" :x2="hovered.x" :y1="PY" :y2="BOTTOM" class="sp-cross" vector-effect="non-scaling-stroke" />
          <circle :cx="hovered.x" :cy="hovered.y" r="2.8" :fill="colorVar" class="sp-dot" />
        </template>
      </svg>
      <div v-if="!stats.n" class="sp-empty">No samples</div>
    </div>

    <div class="sp-axis">
      <span>{{ spanTag }}</span>
      <span>window end</span>
    </div>
    <div class="sp-foot" title="Computed from sampled points in view, not full-window raw peaks">
      <span>Min {{ formatValue(stats.min) }}</span>
      <span>Avg {{ formatValue(stats.avg) }}</span>
      <span>Max {{ formatValue(stats.max) }}</span>
      <span v-if="baseAvg !== null" class="sp-bavg">Base {{ formatValue(baseAvg) }}</span>
    </div>
  </div>
</template>

<style scoped>
.sp-card { background: var(--color-card); border: 1px solid var(--color-border); border-radius: var(--radius-lg); box-shadow: var(--shadow-card); padding: 0.7rem 0.85rem; display: flex; flex-direction: column; gap: 0.35rem; min-width: 0; }
.sp-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 0.5rem; }
.sp-title { font-size: 0.6875rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; color: var(--color-muted-foreground); }
.sp-time { font-size: 0.6875rem; font-family: var(--font-mono); font-variant-numeric: tabular-nums; color: var(--color-primary); }
.sp-val-box { text-align: right; flex-shrink: 0; }
.sp-val { font-size: 0.95rem; font-weight: 600; line-height: 1.2; font-variant-numeric: tabular-nums; }
.sp-sub { font-size: 0.6875rem; color: var(--color-muted-foreground); font-variant-numeric: tabular-nums; }
.sp-plot { position: relative; height: 74px; }
.sp-svg { width: 100%; height: 100%; display: block; cursor: crosshair; overflow: visible; }
.sp-grid { stroke: var(--color-border); stroke-width: 0.75; stroke-dasharray: 2 3; opacity: 0.5; vector-effect: non-scaling-stroke; }
.sp-base { stroke: var(--color-muted-foreground); stroke-width: 1.25; stroke-dasharray: 3 3; opacity: 0.58; }
.sp-base-dot { fill: var(--color-muted-foreground); opacity: 0.58; }
.sp-cross { stroke: var(--color-muted-foreground); stroke-width: 1; stroke-dasharray: 2 2; opacity: 0.7; }
.sp-dot { stroke: var(--color-card); stroke-width: 1.5; }
.sp-empty { position: absolute; inset: 0; display: grid; place-items: center; font-size: 0.75rem; color: var(--color-muted-foreground); opacity: 0.75; pointer-events: none; }
.sp-axis { display: flex; justify-content: space-between; font-size: 0.625rem; color: var(--color-muted-foreground); opacity: 0.72; font-variant-numeric: tabular-nums; }
.sp-foot { display: flex; flex-wrap: wrap; gap: 0.25rem 0.6rem; font-size: 0.6875rem; color: var(--color-muted-foreground); font-variant-numeric: tabular-nums; border-top: 1px solid color-mix(in srgb, var(--color-border) 55%, transparent); padding-top: 0.3rem; }
.sp-bavg { margin-left: auto; }
</style>
