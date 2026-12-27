<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useQuery } from "@tanstack/vue-query";
import { Activity, Clock, Info, Pause, Play, RefreshCw } from "lucide-vue-next";
import { api } from "@/api/client";
import Alert from "@/components/ui/Alert.vue";
import Badge from "@/components/ui/Badge.vue";
import Button from "@/components/ui/Button.vue";
import Card from "@/components/ui/Card.vue";
import Spinner from "@/components/ui/Spinner.vue";
import PerfSparkline from "./PerfSparkline.vue";

type WindowMinutes = 15 | 60 | 360 | 1440;

interface PerfInstance {
  id: string;
  revision: string;
  host: "python" | "rust";
  runner: string;
  supervisor: string;
  started_at: string;
  last_seen: string;
}

interface PerfSample {
  at: string;
  cpu_percent: number | null;
  rss_bytes: number | null;
  uss_bytes: number | null;
  threads: number | null;
  handles: number | null;
  async_tasks: number | null;
  loop_lag_ms: number | null;
  wal_bytes: number | null;
  exec_running: number | null;
  exec_queued: number | null;
  exec_quarantined: number | null;
  tokio_tasks?: number | null;
  tokio_queue?: number | null;
  tokio_workers?: number | null;
}

interface PerfMetric {
  count: number;
  failed: number;
  p50_ms: number | null;
  p95_ms: number | null;
  max_ms: number | null;
}

interface PerfReport {
  instance: PerfInstance;
  samples: PerfSample[];
  metrics: Record<string, PerfMetric | undefined>;
  dropped: number;
  truncated?: boolean;
}

interface PerfResponse {
  enabled: boolean;
  persistent: boolean;
  interval_seconds: number;
  window_minutes: number;
  generated_at: string;
  available: PerfInstance[];
  current: PerfReport;
  baseline: PerfReport | null;
}

interface MetricDef {
  key: string;
  label: string;
  scope: string;
  tip: string;
}

const LOW_N = 20;
const MIN_POLL_MS = 15_000;
const WINDOWS: { value: WindowMinutes; label: string }[] = [
  { value: 15, label: "15m" },
  { value: 60, label: "1h" },
  { value: 360, label: "6h" },
  { value: 1440, label: "24h" },
];

const METRIC_DEFS: MetricDef[] = [
  { key: "first_reply_ms", label: "First Text Reply", scope: "Router → 1st ack · incl. queue", tip: "User input entering MessageRouter to first Agent text reply channel ack; includes queueing, excludes upstream platform ingest, commands, silent turns, and client read." },
  { key: "agent_ms", label: "Agent Turn", scope: "Agent loop · non-E2E", tip: "Internal agent loop duration; excludes platform transport and full end-to-end user latency." },
  { key: "agent_non_provider_ms", label: "Agent Non-Provider", scope: "Excl. LLM · not pure CPU", tip: "Agent turn minus main-loop LLM calls; includes tool runs, queueing & I/O — not pure CPU." },
  { key: "single_turn_ms", label: "Single-Step", scope: "1 LLM · no tools (ok)", tip: "Successful turn with a single model call and no tool execution." },
  { key: "multi_turn_ms", label: "Multi-Step", scope: "Multi LLM / tools (ok)", tip: "Successful turn with multiple model calls or tool invocations." },
  { key: "provider_ms", label: "LLM Provider", scope: "Model API", tip: "Upstream LLM provider request round-trip." },
  { key: "tool_ms", label: "Tool Execution", scope: "Tool call", tip: "Single tool call execution duration." },
  { key: "slice_first_ms", label: "First Slice Wait", scope: "Wait · not run", tip: "Wait time before the first turn slice starts (waiting, not execution)." },
  { key: "slice_resume_ms", label: "Resume Slice Wait", scope: "Wait · not run", tip: "Wait time before a resumed turn slice starts (waiting, not execution)." },
  { key: "exec_queue_ms", label: "Exec Queue Wait", scope: "Fairness queue", tip: "Wait time in the local execution fairness queue." },
  { key: "exec_ms", label: "Exec Total", scope: "Run incl. queue", tip: "Local command execution duration including queue wait." },
  { key: "delivery_ms", label: "Outbound Delivery", scope: "Outbound I/O", tip: "Outbound message delivery duration to external platform." },
  { key: "db_wait_ms", label: "DB Lock Wait", scope: "Wait for write lock", tip: "Time waiting for the application's SQLite write lock." },
  { key: "db_write_ms", label: "DB Write Hold", scope: "Holding write lock", tip: "Duration holding the SQLite write lock." },
  { key: "http_ms", label: "WebAPI HTTP", scope: "Gateway HTTP", tip: "Gateway HTTP request handling duration." },
  { key: "loop_lag_ms", label: "Event Loop Lag", scope: "Scheduler lag", tip: "Async event loop scheduling delay." },
];
const KNOWN_KEYS = new Set(METRIC_DEFS.map((m) => m.key));

const windowMinutes = ref<WindowMinutes>(60);
const baselineId = ref("");
const paused = ref(false);
const visible = ref(typeof document === "undefined" ? true : document.visibilityState === "visible");
const serverPollMs = ref(MIN_POLL_MS);
const serverDisabled = ref(false);

const autoRefreshActive = computed(() => visible.value && !paused.value && !serverDisabled.value);
const refetchInterval = computed<number | false>(() =>
  autoRefreshActive.value ? Math.max(MIN_POLL_MS, serverPollMs.value) : false,
);

const { data, isLoading, isFetching, error, dataUpdatedAt, refetch } = useQuery<PerfResponse>({
  queryKey: computed(() => ["performance", windowMinutes.value, baselineId.value]),
  queryFn: ({ queryKey }) => {
    const [, win, base] = queryKey as readonly [string, WindowMinutes, string];
    const q = new URLSearchParams({ window_minutes: String(win) });
    if (base) q.set("baseline_id", base);
    return api.get<PerfResponse>(`/performance?${q}`);
  },
  staleTime: 5_000,
  refetchInterval,
  refetchIntervalInBackground: false,
  refetchOnWindowFocus: false,
  refetchOnReconnect: autoRefreshActive,
});

watch(data, (resp) => {
  if (!resp) return;
  serverDisabled.value = !resp.enabled;
  if (Number.isFinite(resp.interval_seconds) && resp.interval_seconds > 0) {
    serverPollMs.value = Math.max(MIN_POLL_MS, Math.round(resp.interval_seconds * 1000));
  }
});

function onVisChange() {
  visible.value = document.visibilityState === "visible";
  if (visible.value && !paused.value && !serverDisabled.value && Date.now() - dataUpdatedAt.value >= 10_000) {
    void refetch();
  }
}
onMounted(() => document.addEventListener("visibilitychange", onVisChange));
onUnmounted(() => document.removeEventListener("visibilitychange", onVisChange));

const isNum = (v: number | null | undefined): v is number => typeof v === "number" && Number.isFinite(v);
const fmtPct = (v: number | null | undefined) => (isNum(v) ? `${v.toFixed(1)}%` : "—");
const fmtInt = (v: number | null | undefined) => (isNum(v) ? Math.round(v).toLocaleString() : "—");
const fmtMs = (v: number | null | undefined) => {
  if (!isNum(v)) return "—";
  if (v < 1) return `${v.toFixed(2)} ms`;
  if (v < 10) return `${v.toFixed(1)} ms`;
  if (v < 1000) return `${Math.round(v)} ms`;
  if (v < 60_000) return `${(v / 1000).toFixed(2)} s`;
  return `${Math.floor(v / 60_000)}m ${Math.round((v % 60_000) / 1000)}s`;
};
const fmtBytes = (v: number | null | undefined) => {
  if (!isNum(v) || v < 0) return "—";
  if (v === 0) return "0 B";
  const u = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.min(u.length - 1, Math.floor(Math.log(v) / Math.log(1024)));
  const n = v / Math.pow(1024, i);
  return `${n >= 100 ? n.toFixed(0) : n.toFixed(1)} ${u[i]}`;
};
const fmtTs = (iso: string | null | undefined) => {
  if (!iso) return "—";
  const d = new Date(iso);
  if (!Number.isFinite(d.getTime())) return "—";
  const p = (n: number) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
};
const fmtSpan = (a: string, b: string) => {
  const sec = Math.floor((Date.parse(b) - Date.parse(a)) / 1000);
  if (!Number.isFinite(sec) || sec < 0) return "—";
  if (sec >= 86400) return `${Math.floor(sec / 86400)}d ${Math.floor((sec % 86400) / 3600)}h`;
  if (sec >= 3600) return `${Math.floor(sec / 3600)}h ${Math.floor((sec % 3600) / 60)}m`;
  return sec >= 60 ? `${Math.floor(sec / 60)}m ${sec % 60}s` : `${sec}s`;
};
const shortRev = (r: string) => {
  if (!r) return "—";
  const dirty = r.endsWith("-dirty");
  const base = dirty ? r.slice(0, -6) : r;
  const match = base.match(/-g([0-9a-f]{7,})$/i);
  const hash = match ? match[1].slice(0, 8) : /^[0-9a-f]{10,}$/i.test(base) ? base.slice(0, 8) : base;
  return dirty ? `${hash}-dirty` : hash;
};
const winLabel = (m: number) => (m >= 60 ? `${m / 60}h` : `${m}m`);

const cur = computed(() => data.value?.current ?? null);
const base = computed(() => data.value?.baseline ?? null);
const curSamples = computed(() => cur.value?.samples ?? []);
const baseSamples = computed(() => base.value?.samples ?? []);
const available = computed(() => data.value?.available ?? []);

const latestOf = (samples: PerfSample[], pick: (s: PerfSample) => number | null | undefined) => {
  const last = samples.at(-1);
  const v = last ? pick(last) : null;
  return isNum(v) ? v : null;
};
const toSeries = (samples: PerfSample[], pick: (s: PerfSample) => number | null | undefined) =>
  samples.map((s) => {
    const v = pick(s);
    return { at: s.at, value: isNum(v) ? v : null };
  });

const showTokio = computed(() =>
  cur.value?.instance.host === "rust" ||
  base.value?.instance.host === "rust" ||
  curSamples.value.some((s) => isNum(s.tokio_tasks) || isNum(s.tokio_queue) || isNum(s.tokio_workers)),
);

const instanceCards = computed(() => {
  if (!data.value || !cur.value) return [];
  const w = winLabel(data.value.window_minutes);
  const list: { role: "Current" | "Baseline"; report: PerfReport; winTag: string }[] = [
    { role: "Current", report: cur.value, winTag: `Last ${w}` },
  ];
  if (base.value) list.push({ role: "Baseline", report: base.value, winTag: `Final ${w} of run` });
  return list;
});

const charts = computed(() => {
  const c = curSamples.value;
  const b = baseSamples.value;
  return [
    { id: "cpu", title: "CPU", points: toSeries(c, (s) => s.cpu_percent), base: toSeries(b, (s) => s.cpu_percent), fmt: fmtPct, tone: "primary" as const },
    { id: "rss", title: "Memory (RSS)", points: toSeries(c, (s) => s.rss_bytes), base: toSeries(b, (s) => s.rss_bytes), fmt: fmtBytes, subL: "USS", subV: fmtBytes(latestOf(c, (s) => s.uss_bytes)), tone: "primary" as const },
    { id: "lag", title: "Event Loop Lag", points: toSeries(c, (s) => s.loop_lag_ms), base: toSeries(b, (s) => s.loop_lag_ms), fmt: fmtMs, tone: "warning" as const },
    { id: "wal", title: "SQLite WAL", points: toSeries(c, (s) => s.wal_bytes), base: toSeries(b, (s) => s.wal_bytes), fmt: fmtBytes, tone: "primary" as const },
    { id: "tasks", title: "Async Tasks", points: toSeries(c, (s) => s.async_tasks), base: toSeries(b, (s) => s.async_tasks), fmt: fmtInt, subL: showTokio.value ? "Tokio" : undefined, subV: showTokio.value ? fmtInt(latestOf(c, (s) => s.tokio_tasks)) : undefined, tone: "primary" as const },
    { id: "threads", title: "Threads", points: toSeries(c, (s) => s.threads), base: toSeries(b, (s) => s.threads), fmt: fmtInt, subL: "Handles", subV: fmtInt(latestOf(c, (s) => s.handles)), tone: "neutral" as const },
  ];
});

const counters = computed(() => {
  const c = curSamples.value;
  const q = latestOf(c, (s) => s.exec_queued);
  const quar = latestOf(c, (s) => s.exec_quarantined);
  const tq = latestOf(c, (s) => s.tokio_queue);
  const items = [
    { k: "USS Memory", v: fmtBytes(latestOf(c, (s) => s.uss_bytes)), cls: "" },
    { k: "Handles / FDs", v: fmtInt(latestOf(c, (s) => s.handles)), cls: "" },
    { k: "Exec Running", v: fmtInt(latestOf(c, (s) => s.exec_running)), cls: "" },
    { k: "Exec Queued", v: fmtInt(q), cls: isNum(q) && q > 0 ? "warn" : "" },
    { k: "Exec Quarantined", v: fmtInt(quar), cls: isNum(quar) && quar > 0 ? "danger" : "" },
  ];
  if (showTokio.value) {
    items.push(
      { k: "Tokio Tasks", v: fmtInt(latestOf(c, (s) => s.tokio_tasks)), cls: "" },
      { k: "Tokio Queue", v: fmtInt(tq), cls: isNum(tq) && tq > 0 ? "warn" : "" },
      { k: "Tokio Workers", v: fmtInt(latestOf(c, (s) => s.tokio_workers)), cls: "" },
    );
  }
  return items;
});

function deltaOf(a: number | null | undefined, b: number | null | undefined, low: boolean) {
  if (!isNum(a) || !isNum(b) || b <= 0) return null;
  const pct = ((a - b) / b) * 100;
  if (Math.abs(pct) < 1) return { text: "0%", dir: "flat", low };
  const r = Math.round(pct);
  return { text: `${r > 0 ? "+" : ""}${r}%`, dir: r > 0 ? "up" : "down", low };
}

const metricRows = computed(() => {
  const cm = cur.value?.metrics ?? {};
  const bm = base.value?.metrics ?? {};
  const extras = [...new Set([...Object.keys(cm), ...Object.keys(bm)])]
    .filter((k) => !KNOWN_KEYS.has(k))
    .sort()
    .map((key): MetricDef => ({ key, label: key, scope: "Recorded", tip: `Metric ${key}` }));
  return [...METRIC_DEFS, ...extras].map((def) => {
    const c = cm[def.key];
    const b = bm[def.key];
    const low = c !== undefined && c.count > 0 && c.count < LOW_N;
    const lowAny = low || (b !== undefined && b.count > 0 && b.count < LOW_N);
    const failPct = c && c.count > 0 && c.failed > 0 ? `${((c.failed / c.count) * 100).toFixed(1)}%` : "";
    return {
      def,
      c,
      b,
      low,
      failPct,
      d50: deltaOf(c?.p50_ms, b?.p50_ms, lowAny),
      d95: deltaOf(c?.p95_ms, b?.p95_ms, lowAny),
    };
  });
});

const isEmpty = computed(
  () =>
    data.value?.enabled === true &&
    curSamples.value.length === 0 &&
    !Object.values(cur.value?.metrics ?? {}).some((m) => m && m.count > 0),
);
const pollStatus = computed(() =>
  serverDisabled.value
    ? "Disabled"
    : !visible.value
      ? "Hidden · paused"
      : paused.value
        ? "Paused"
        : `Live · ${Math.round(Math.max(MIN_POLL_MS, serverPollMs.value) / 1000)}s`,
);
</script>

<template>
  <div class="perf-page">
    <section class="toolbar">
      <div class="tb-left">
        <div class="ctrl">
          <span class="ctrl-lbl">Window</span>
          <div class="seg" role="group" aria-label="Time window">
            <button
              v-for="w in WINDOWS"
              :key="w.value"
              type="button"
              class="seg-btn"
              :class="{ active: windowMinutes === w.value }"
              @click="windowMinutes = w.value"
            >
              {{ w.label }}
            </button>
          </div>
        </div>
        <div class="ctrl ctrl-grow">
          <label class="ctrl-lbl" for="perf-base">Compare</label>
          <select id="perf-base" v-model="baselineId" class="sel">
            <option value="">{{ available.length ? "Previous run (auto)" : "Previous run (none)" }}</option>
            <option value="none">No comparison</option>
            <option v-if="baselineId && baselineId !== 'none' && !available.some((i) => i.id === baselineId)" :value="baselineId">
              Selected ({{ baselineId.slice(0, 10) }})
            </option>
            <option v-for="inst in available" :key="inst.id" :value="inst.id">
              {{ inst.host }} · {{ shortRev(inst.revision) }} · {{ fmtTs(inst.started_at) }}
            </option>
          </select>
        </div>
      </div>

      <div class="tb-right">
        <span class="poll-pill" :class="{ live: refetchInterval !== false }">
          <span class="dot" />{{ pollStatus }}
        </span>
        <Button variant="outline" size="sm" :disabled="serverDisabled"
          :aria-label="paused ? 'Resume auto refresh' : 'Pause auto refresh'"
          :title="paused ? 'Resume auto refresh' : 'Pause auto refresh'"
          @click="paused = !paused">
          <Play v-if="paused" :size="13" /><Pause v-else :size="13" />
          <span class="hide-xs">{{ paused ? "Resume" : "Pause" }}</span>
        </Button>
        <Button variant="outline" size="sm" :disabled="isFetching"
          aria-label="Refresh performance telemetry" title="Refresh performance telemetry" @click="refetch()">
          <RefreshCw :size="13" :class="{ spin: isFetching }" />
          <span class="hide-xs">Refresh</span>
        </Button>
      </div>
    </section>

    <Alert v-if="error" variant="destructive" class="row-alert">
      <span>Unable to load performance telemetry. Check service status or permissions and retry.</span>
      <Button variant="outline" size="sm" :disabled="isFetching" @click="refetch()">Retry</Button>
    </Alert>

    <div v-if="isLoading" class="loading-row"><Spinner /><span>Loading {{ winLabel(windowMinutes) }} telemetry…</span></div>

    <Card v-else-if="data && !data.enabled" class="state-card">
      <div class="disabled-row">
        <Activity :size="20" class="muted-icon" />
        <div>
          <div class="state-title">Performance telemetry is disabled</div>
          <div class="state-sub">Enable performance observability in configuration and restart to collect metrics.</div>
        </div>
        <Button variant="outline" size="sm" :disabled="isFetching" @click="refetch()">Check Again</Button>
      </div>
    </Card>

    <template v-else-if="data && cur">
      <Alert v-if="!data.persistent" variant="default" class="note-alert">
        <Info :size="14" class="note-ico" />
        <span><strong>Memory-only mode:</strong> History is not saved across restarts. Disk storage is disabled or unavailable.</span>
      </Alert>
      <Alert v-if="cur.dropped > 0 || (base && base.dropped > 0)" variant="warning" class="note-alert">
        <Info :size="14" class="note-ico" />
        <span>Dropped telemetry events — current: <strong>{{ fmtInt(cur.dropped) }}</strong><template v-if="base"> · baseline: <strong>{{ fmtInt(base.dropped) }}</strong></template>.</span>
      </Alert>

      <section class="sec">
        <div class="sec-head">
          <h2 class="sec-title">Runtime &amp; Comparison</h2>
          <span class="stamp"><Clock :size="12" />{{ fmtTs(data.generated_at) }} · {{ fmtInt(data.interval_seconds) }}s interval</span>
        </div>
        <div class="inst-grid">
          <Card v-for="c in instanceCards" :key="c.role" :class="c.role === 'Baseline' ? 'inst-card base-card' : 'inst-card'">
            <div class="inst-top">
              <div class="badges">
                <Badge :variant="c.role === 'Current' ? 'default' : 'outline'">{{ c.role }}</Badge>
                <Badge :variant="c.report.instance.host === 'rust' ? 'success' : 'secondary'">{{ c.report.instance.host }}</Badge>
                <Badge v-if="c.role === 'Current'" :variant="data.persistent ? 'outline' : 'warning'">{{ data.persistent ? "Persistent" : "Memory only" }}</Badge>
                <Badge v-if="c.report.truncated" variant="warning" title="History truncated by retention or point limit">Truncated</Badge>
              </div>
              <span class="win-tag">{{ c.winTag }}</span>
            </div>
            <div class="meta-grid">
              <div><span class="mk">Revision</span><code class="mv mono" :class="{ warn: c.report.instance.revision.endsWith('-dirty') }" :title="c.report.instance.revision">{{ shortRev(c.report.instance.revision) }}</code></div>
              <div><span class="mk">Runner / Supervisor</span><span class="mv">{{ c.report.instance.runner || "—" }} / {{ c.report.instance.supervisor || "—" }}</span></div>
              <div><span class="mk">Started → Last Seen</span><span class="mv tab">{{ fmtTs(c.report.instance.started_at) }} → {{ fmtTs(c.report.instance.last_seen) }}</span></div>
              <div><span class="mk">Span / Samples</span><span class="mv tab">{{ fmtSpan(c.report.instance.started_at, c.report.instance.last_seen) }} · {{ fmtInt(c.report.samples.length) }} pts</span></div>
            </div>
          </Card>
          <Card v-if="!base" class="inst-card empty-base">
            <span class="mk">Baseline</span>
            <p class="state-sub">{{ baselineId === "none" ? "Comparison disabled." : "No prior run recorded for comparison yet." }}</p>
          </Card>
        </div>
        <p v-if="base" class="caveat">
          <Info :size="12" class="note-ico" />
          Windows align to each run's end time. Observed differences across revisions or hosts reflect different workloads and do not prove causality.
        </p>
      </section>

      <Card v-if="isEmpty" class="state-card">
        <div class="state-title">No samples collected in this window yet</div>
        <div class="state-sub">Try a wider window or wait for the next {{ fmtInt(data.interval_seconds) }}s tick.</div>
      </Card>

      <section class="sec">
        <div class="sec-head">
          <h2 class="sec-title">Resource Trends</h2>
          <div class="legend" title="Min/Avg/Max are sampled values, not continuous peaks">
            <span class="stamp">Sampled points</span>
            <span><i class="sw-cur" />Current</span>
            <span v-if="base"><i class="sw-base" />Baseline</span>
          </div>
        </div>
        <div class="sp-grid">
          <PerfSparkline
            v-for="ch in charts"
            :key="ch.id"
            :title="ch.title"
            :points="ch.points"
            :baseline-points="ch.base"
            :window-minutes="data.window_minutes"
            :current-end-iso="data.generated_at"
            :baseline-end-iso="base?.instance.last_seen ?? null"
            :format-value="ch.fmt"
            :secondary-label="ch.subL"
            :secondary-value="ch.subV"
            :tone="ch.tone"
          />
        </div>
        <Card class="ctr-card">
          <div class="ctr-grid">
            <div v-for="item in counters" :key="item.k">
              <div class="mk">{{ item.k }}</div>
              <div class="ctr-v" :class="item.cls">{{ item.v }}</div>
            </div>
          </div>
        </Card>
      </section>

      <section class="sec">
        <div class="sec-head">
          <h2 class="sec-title">Latency Breakdown</h2>
          <span class="stamp">Low-sample caution when n &lt; {{ LOW_N }}</span>
        </div>
        <p class="caveat">
          <Info :size="12" class="note-ico" />
          <span><code>first_reply_ms</code> is router-to-first-text-ack, including queue time. <code>agent_ms</code> is internal turn time. Compare single-step and multi-step turns separately. Non-provider time includes tools, queueing and I/O, not just CPU.</span>
        </p>
        <Card class="tbl-card">
          <div class="tbl-wrap">
            <table class="tbl">
              <thead>
                <tr>
                  <th>Metric</th>
                  <th class="num">Samples</th>
                  <th class="num">Failed</th>
                  <th class="num">P50</th>
                  <th class="num">P95</th>
                  <th class="num">Max</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="r in metricRows" :key="r.def.key" :class="{ dim: !r.c && !r.b }">
                  <td :title="r.def.tip" class="m-col">
                    <div class="m-top">
                      <span class="m-name">{{ r.def.label }}</span>
                      <code class="m-key">{{ r.def.key }}</code>
                      <span v-if="r.low" class="low-n" :title="`Low sample count (< ${LOW_N})`">low n</span>
                    </div>
                    <div class="m-scope">{{ r.def.scope }}</div>
                  </td>
                  <td class="num">
                    <div>{{ r.c ? fmtInt(r.c.count) : "—" }}</div>
                    <div v-if="base" class="sub">base {{ r.b ? fmtInt(r.b.count) : "—" }}</div>
                  </td>
                  <td class="num">
                    <div :class="{ danger: r.c && r.c.failed > 0 }">
                      {{ r.c ? fmtInt(r.c.failed) : "—" }}<span v-if="r.failPct" class="fpct"> ({{ r.failPct }})</span>
                    </div>
                    <div v-if="base" class="sub">base {{ r.b ? fmtInt(r.b.failed) : "—" }}</div>
                  </td>
                  <td class="num">
                    <div class="val-line">
                      {{ fmtMs(r.c?.p50_ms) }}
                      <span v-if="base && r.d50" class="delta" :class="[`d-${r.d50.dir}`, { 'd-low': r.d50.low }]">{{ r.d50.text }}</span>
                    </div>
                    <div v-if="base" class="sub">base {{ fmtMs(r.b?.p50_ms) }}</div>
                  </td>
                  <td class="num">
                    <div class="val-line">
                      {{ fmtMs(r.c?.p95_ms) }}
                      <span v-if="base && r.d95" class="delta" :class="[`d-${r.d95.dir}`, { 'd-low': r.d95.low }]">{{ r.d95.text }}</span>
                    </div>
                    <div v-if="base" class="sub">base {{ fmtMs(r.b?.p95_ms) }}</div>
                  </td>
                  <td class="num">
                    <div>{{ fmtMs(r.c?.max_ms) }}</div>
                    <div v-if="base" class="sub">base {{ fmtMs(r.b?.max_ms) }}</div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </Card>
      </section>
    </template>
  </div>
</template>

<style scoped>
.perf-page { display: flex; flex-direction: column; gap: 1.15rem; }
.toolbar, .tb-left, .tb-right { display: flex; flex-wrap: wrap; align-items: flex-end; gap: 0.6rem 0.85rem; }
.toolbar { justify-content: space-between; }
.tb-left { flex: 1 1 360px; min-width: 0; }
.tb-right { align-items: center; gap: 0.45rem; }
.ctrl { display: flex; flex-direction: column; gap: 0.2rem; }
.ctrl-grow { min-width: 0; width: 240px; max-width: 100%; flex: 0 1 240px; }
.ctrl-lbl, .mk { font-size: 0.625rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; color: var(--color-muted-foreground); display: block; }
.seg { display: inline-flex; background: var(--color-card); border: 1px solid var(--color-border); border-radius: var(--radius-md); padding: 2px; gap: 2px; }
.seg-btn { border: none; background: transparent; color: var(--color-muted-foreground); font-size: 0.75rem; font-weight: 500; padding: 0.28rem 0.58rem; border-radius: var(--radius-sm); cursor: pointer; }
.seg-btn:hover { background: var(--color-accent); color: var(--color-foreground); }
.seg-btn.active { background: color-mix(in srgb, var(--color-primary) 16%, var(--color-card)); color: var(--color-primary); font-weight: 600; }
.sel { height: 29px; width: 100%; max-width: 100%; min-width: 0; padding: 0 0.55rem; font-size: 0.75rem; border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-card); color: var(--color-foreground); overflow: hidden; text-overflow: ellipsis; }
.poll-pill { display: inline-flex; align-items: center; gap: 0.35rem; padding: 0.22rem 0.5rem; border-radius: 9999px; font-size: 0.6875rem; border: 1px solid var(--color-border); background: var(--color-card); color: var(--color-muted-foreground); font-variant-numeric: tabular-nums; }
.poll-pill.live { border-color: color-mix(in srgb, var(--color-primary) 34%, var(--color-border)); color: var(--color-primary); }
.dot { width: 6px; height: 6px; border-radius: 9999px; background: currentColor; }
.spin { animation: sp 0.8s linear infinite; }
@keyframes sp { to { transform: rotate(360deg); } }
.row-alert { display: flex; align-items: center; justify-content: space-between; gap: 0.75rem; flex-wrap: wrap; }
.note-alert { display: flex; align-items: flex-start; gap: 0.45rem; }
.note-ico { flex-shrink: 0; margin-top: 2px; opacity: 0.85; }
.loading-row { display: flex; align-items: center; gap: 0.6rem; padding: 2rem 0.25rem; color: var(--color-muted-foreground); font-size: 0.8125rem; }
.state-card { padding: 1rem; }
.disabled-row { display: flex; align-items: center; justify-content: space-between; gap: 0.85rem; flex-wrap: wrap; }
.muted-icon { color: var(--color-muted-foreground); }
.state-title { font-size: 0.875rem; font-weight: 600; }
.state-sub { font-size: 0.75rem; color: var(--color-muted-foreground); margin: 0.2rem 0 0; }
.sec { display: flex; flex-direction: column; gap: 0.55rem; }
.sec-head { display: flex; justify-content: space-between; align-items: center; gap: 0.5rem; flex-wrap: wrap; }
.sec-title { font-size: 0.75rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; color: var(--color-muted-foreground); margin: 0; }
.stamp { display: inline-flex; align-items: center; gap: 0.3rem; font-size: 0.6875rem; color: var(--color-muted-foreground); font-variant-numeric: tabular-nums; }
.inst-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0.7rem; }
.inst-card { padding: 0.8rem 0.95rem; display: flex; flex-direction: column; gap: 0.55rem; }
.base-card { background: color-mix(in srgb, var(--color-card) 86%, var(--color-background)); }
.empty-base { justify-content: center; border-style: dashed; background: color-mix(in srgb, var(--color-card) 58%, var(--color-background)); }
.inst-top, .badges { display: flex; align-items: center; justify-content: space-between; gap: 0.35rem; flex-wrap: wrap; }
.win-tag { font-size: 0.6875rem; color: var(--color-muted-foreground); }
.meta-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0.45rem 0.7rem; }
.meta-grid > div { min-width: 0; }
.tab { font-variant-numeric: tabular-nums; }
.mv { font-size: 0.75rem; display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mono { font-family: var(--font-mono); }
.caveat { margin: 0; display: flex; align-items: flex-start; gap: 0.35rem; font-size: 0.75rem; color: var(--color-muted-foreground); line-height: 1.45; }
.caveat code { font-size: 0.6875rem; padding: 0 0.25rem; border-radius: var(--radius-sm); background: var(--color-muted); color: var(--color-foreground); }
.legend { display: flex; gap: 0.7rem; font-size: 0.6875rem; color: var(--color-muted-foreground); }
.legend span { display: inline-flex; align-items: center; gap: 0.35rem; }
.sw-cur { width: 13px; height: 2px; background: var(--color-primary); display: inline-block; }
.sw-base { width: 13px; border-top: 1.5px dashed var(--color-muted-foreground); display: inline-block; }
.sp-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0.7rem; }
.ctr-card { padding: 0.6rem 0.85rem; }
.ctr-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(108px, 1fr)); gap: 0.5rem 0.75rem; }
.ctr-v { font-size: 0.875rem; font-weight: 600; font-variant-numeric: tabular-nums; }
.tbl-card { padding: 0; overflow: hidden; }
.tbl-wrap { overflow-x: auto; }
.tbl { width: 100%; border-collapse: collapse; font-size: 0.8125rem; }
.tbl th { text-align: left; font-size: 0.6875rem; text-transform: uppercase; letter-spacing: 0.04em; color: var(--color-muted-foreground); padding: 0.48rem 0.7rem; border-bottom: 1px solid var(--color-border); white-space: nowrap; }
.tbl td { padding: 0.45rem 0.7rem; border-bottom: 1px solid color-mix(in srgb, var(--color-border) 55%, transparent); vertical-align: middle; }
.tbl tbody tr:last-child td { border-bottom: none; }
.num { text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }
.dim { opacity: 0.55; }
.m-col { min-width: 195px; }
.m-top { display: flex; align-items: center; gap: 0.35rem; flex-wrap: wrap; }
.m-name { font-weight: 500; }
.m-key, .m-scope, .sub { font-size: 0.6875rem; color: var(--color-muted-foreground); }
.low-n { font-size: 0.625rem; padding: 0 0.32rem; border-radius: 9999px; border: 1px dashed color-mix(in srgb, var(--color-warning) 48%, var(--color-border)); color: var(--color-warning); }
.val-line { display: inline-flex; align-items: center; justify-content: flex-end; gap: 0.3rem; }
.fpct { font-size: 0.6875rem; opacity: 0.85; }
.warn { color: var(--color-warning); }
.danger { color: var(--color-destructive); }
.delta { font-size: 0.625rem; font-weight: 600; padding: 0 0.28rem; border-radius: var(--radius-sm); border: 1px solid transparent; }
.d-down { color: var(--color-success); background: color-mix(in srgb, var(--color-success) 12%, transparent); border-color: color-mix(in srgb, var(--color-success) 25%, transparent); }
.d-up { color: var(--color-warning); background: color-mix(in srgb, var(--color-warning) 14%, transparent); border-color: color-mix(in srgb, var(--color-warning) 28%, transparent); }
.d-flat { color: var(--color-muted-foreground); background: var(--color-muted); border-color: var(--color-border); }
.d-low { opacity: 0.6; border-style: dashed; font-style: italic; }
@media (max-width: 1080px) { .sp-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 820px) { .inst-grid { grid-template-columns: 1fr; } }
@media (max-width: 600px) { .sp-grid, .meta-grid { grid-template-columns: 1fr; } .tb-left { flex-basis: 100%; } .ctrl-grow { width: 100%; flex: 1 1 100%; } .hide-xs { display: none; } }
</style>
