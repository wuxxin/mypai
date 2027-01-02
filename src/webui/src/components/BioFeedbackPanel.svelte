<script lang="ts">
  import { untrack } from 'svelte';
  import {
    MIND_SCALE_VALUES,
    QUICK_BODY_REGIONS,
    WELLTRACK_LEVEL_SCALE,
    computeBioTrendSummary,
    deriveTrendPoints,
    filterBioHistory,
    findPeakActiveRegion,
    formatHistoryChips,
    formatMindValue,
    isMindDimensionStale,
    painLevelBadgeClass,
    parseOptionalMetric,
    resolveBodyPartLabel,
    resolvePainLevelLabel,
    shouldShowPainScaleLegend,
    type BioHistoryFilter,
    type BioTrendFilter,
  } from '../lib/biofeedback';
  import { clockStore } from '../lib/clock.svelte';
  import { fmtClockTime, fmtRelativeTime, fmtShortDateTime } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type {
    BioFeedbackLogRequest,
    BioFeedbackUiSnapshotResponse,
  } from '../lib/types';

  interface Props {
    data?: BioFeedbackUiSnapshotResponse | null;
    loading?: boolean;
    error?: string | null;
    focused?: boolean;
    initialHistoryFilter?: BioHistoryFilter;
    initialTrendFilter?: BioTrendFilter;
    checkinBusy?: boolean;
    logBusy?: boolean;
    onFocusRequest?: () => void;
    onRefresh?: () => void;
    onStartCheckin?: () => void;
    onLogBio?: (payload: BioFeedbackLogRequest) => void | Promise<void>;
  }

  let {
    data = null,
    loading = false,
    error = null,
    focused = false,
    initialHistoryFilter = 'all',
    initialTrendFilter = 'all',
    checkinBusy = false,
    logBusy = false,
    onFocusRequest,
    onRefresh,
    onStartCheckin,
    onLogBio,
  }: Props = $props();

  let historyFilter = $state<BioHistoryFilter>(untrack(() => initialHistoryFilter));
  let trendFilter = $state<BioTrendFilter>(untrack(() => initialTrendFilter));
  let bodyAreaHovered = $state<boolean>(false);

  // 0-LLM Quick-Log local state
  let selectedMind = $state<-3 | -2 | -1 | 1 | 2 | 3 | null>(null);
  let selectedBodyLevel = $state<number | null>(null);
  let selectedRegions = $state<string[]>([]);
  let quickNote = $state<string>('');
  let weightInput = $state<string>('');
  let fatInput = $state<string>('');
  let muscleInput = $state<string>('');
  let lastSavedBanner = $state<string | null>(null);
  let mindFocusIndex = $state<number>(4); // +2 default Focus Halo position

  $effect(() => {
    historyFilter = initialHistoryFilter;
  });

  const isLogBusy = $derived(logBusy || appStore.bioLogBusy);
  const nowMs = $derived(clockStore.nowMs);
  const mindDimensions = $derived(data?.mind_dimensions ?? []);
  const activeRegions = $derived(data?.body_active_regions ?? []);
  const painActiveRegions = $derived(activeRegions.filter((r) => r.level > 0));
  const errorEntries = $derived(Object.entries(data?.errors ?? {}));
  const peakRegion = $derived(findPeakActiveRegion(activeRegions));
  const painActiveCount = $derived(painActiveRegions.length);

  const staleCount = $derived(
    data?.stale_dimensions_count ??
      mindDimensions.filter((d) => isMindDimensionStale(d, nowMs)).length,
  );

  const loggedDays = $derived(data?.body_logged_days_14d ?? 0);
  const painFreeDays = $derived(data?.body_pain_free_days_14d ?? 0);
  const unloggedDays = $derived(Math.max(0, 14 - loggedDays));

  const allHistory = $derived(data?.history_14d ?? []);
  const filteredHistory = $derived(filterBioHistory(allHistory, historyFilter));

  const trendPoints = $derived(deriveTrendPoints(data?.trend_14d, allHistory));
  const trendSummary = $derived(computeBioTrendSummary(trendPoints));

  const svgWeightBounds = $derived.by(() => {
    const vals = trendPoints
      .map((p) => p.weight_kg)
      .filter((v): v is number => typeof v === 'number' && Number.isFinite(v));
    if (vals.length === 0) return { min: 0, max: 1 };
    const min = Math.min(...vals);
    const max = Math.max(...vals);
    return { min: min - 0.5, max: max + 0.5 };
  });

  const trendSvgItems = $derived.by(() => {
    const count = Math.max(1, trendPoints.length);
    const slotW = 420 / count;
    return trendPoints.map((pt, i) => {
      const mindVal = pt.mind_avg ?? pt.mind_latest ?? null;
      const bodyVal = pt.body_max ?? pt.body_level ?? null;
      const hasMind = typeof mindVal === 'number' && mindVal !== 0;
      const barH = hasMind ? Math.max(4, (Math.abs(mindVal) / 3) * 26) : 0;
      const barY = hasMind ? (mindVal > 0 ? 40 - barH : 40) : 40;
      return {
        day: pt.day,
        dayShort: pt.day.slice(-2),
        cx: i * slotW + slotW / 2,
        barX: i * slotW + slotW * 0.2,
        barW: Math.max(4, slotW * 0.6),
        mindVal,
        hasMind,
        barH,
        barY,
        bodyVal,
        hasBody: typeof bodyVal === 'number',
      };
    });
  });

  const weightPolyline = $derived.by(() => {
    if (trendPoints.length === 0) return '';
    const { min, max } = svgWeightBounds;
    const span = Math.max(0.1, max - min);
    const step = 420 / Math.max(1, trendPoints.length);
    const coords: string[] = [];
    trendPoints.forEach((p, i) => {
      if (typeof p.weight_kg !== 'number' || !Number.isFinite(p.weight_kg)) return;
      const x = Math.round((i * step + step / 2) * 10) / 10;
      const norm = (p.weight_kg - min) / span;
      const y = Math.round((64 - norm * 48) * 10) / 10;
      coords.push(`${x},${y}`);
    });
    return coords.join(' ');
  });

  const showLegend = $derived(
    shouldShowPainScaleLegend({
      activeRegions,
      painFreeToday: data?.body_pain_free_today,
      hoveredOrFocused: bodyAreaHovered,
    }),
  );

  const scaleLegendRows = $derived(
    WELLTRACK_LEVEL_SCALE.map((opt) => ({
      opt,
      isPresent:
        activeRegions.some((r) => r.level === opt.level) ||
        (opt.level === 0 && data?.body_pain_free_today === true),
    })),
  );

  const historyRows = $derived(
    filteredHistory.map((entry, idx) => ({
      entry,
      idx,
      chips: formatHistoryChips(entry, data?.body_part_labels),
    })),
  );

  const trendFilterOptions: Array<{ key: BioTrendFilter; label: string }> = [
    { key: 'all', label: 'All' },
    { key: 'mind', label: 'Mind' },
    { key: 'body', label: 'Body' },
    { key: 'scale', label: 'Scale' },
  ];

  const historyFilterOptions: Array<{ key: BioHistoryFilter; label: string }> = [
    { key: 'all', label: 'All' },
    { key: 'mind', label: 'Mind' },
    { key: 'body', label: 'Body' },
    { key: 'pain_free', label: 'Pain-Free' },
  ];

  const mindRampLabels: Readonly<Record<number, string>> = {
    [-3]: 'Rough',
    [-2]: 'Drained',
    [-1]: 'Low',
    1: 'Steady',
    2: 'Good',
    3: 'Peak',
  };

  function historyTypeLabel(kind: 'mind' | 'pain_free' | 'pain'): string {
    if (kind === 'mind') return 'Mind';
    if (kind === 'pain_free') return 'Pain-Free';
    return 'Body';
  }

  function historyTypeBadgeClass(kind: 'mind' | 'pain_free' | 'pain'): string {
    if (kind === 'mind') {
      return 'border-sky-500/45 bg-sky-500/15 text-sky-700 dark:border-sky-400/50 dark:bg-sky-500/20 dark:text-sky-200';
    }
    if (kind === 'pain_free') {
      return 'border-emerald-500/45 bg-emerald-500/15 text-emerald-700 dark:border-emerald-500/50 dark:bg-emerald-500/20 dark:text-emerald-300';
    }
    return 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:border-amber-400/50 dark:bg-amber-500/20 dark:text-amber-300';
  }

  function historyChipClass(tone: 'emerald' | 'amber' | 'rose' | 'sky'): string {
    if (tone === 'emerald') {
      return 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-300';
    }
    if (tone === 'amber') {
      return 'border-amber-500/45 bg-amber-500/15 text-amber-800 dark:text-amber-300';
    }
    if (tone === 'rose') {
      return 'border-rose-500/45 bg-rose-500/15 text-rose-700 dark:text-rose-300';
    }
    return 'border-sky-500/40 bg-sky-500/15 text-sky-700 dark:text-sky-300';
  }

  async function dispatchLog(payload: BioFeedbackLogRequest, label: string): Promise<void> {
    if (onLogBio) {
      await onLogBio(payload);
      lastSavedBanner = `Saved ${label} (0 LLM)`;
      return;
    }
    const ok = await appStore.submitBioFeedbackLog(payload);
    if (ok) {
      lastSavedBanner = `Saved ${label} (0 LLM)`;
    }
  }

  async function handleQuickMind(val: -3 | -2 | -1 | 1 | 2 | 3, idx: number): Promise<void> {
    selectedMind = val;
    mindFocusIndex = idx;
    await dispatchLog(
      {
        mind: val,
        note: quickNote.trim() || undefined,
        source: 'webui',
      },
      `Mind ${val > 0 ? `+${val}` : val}`,
    );
  }

  async function handleQuickBody(level: number): Promise<void> {
    selectedBodyLevel = level;
    const regions = level === 0 ? [] : selectedRegions.filter((r) => r !== 'pain_free');
    if (level === 0) selectedRegions = ['pain_free'];
    else selectedRegions = regions;
    await dispatchLog(
      {
        body: level,
        regions,
        note: quickNote.trim() || undefined,
        source: 'webui',
      },
      `Body ${level} (${resolvePainLevelLabel(level)})`,
    );
  }

  function toggleRegion(key: string): void {
    if (key === 'pain_free') {
      selectedRegions = ['pain_free'];
      selectedBodyLevel = 0;
      return;
    }
    const cleaned = selectedRegions.filter((r) => r !== 'pain_free');
    if (cleaned.includes(key)) {
      selectedRegions = cleaned.filter((r) => r !== key);
    } else {
      selectedRegions = [...cleaned, key];
    }
  }

  async function submitScaleAndBio(ev?: Event): Promise<void> {
    ev?.preventDefault();
    const weight_kg = parseOptionalMetric(weightInput);
    const body_fat_pct = parseOptionalMetric(fatInput);
    const muscle_mass_kg = parseOptionalMetric(muscleInput);

    const payload: BioFeedbackLogRequest = { source: 'webui' };
    if (selectedMind !== null) payload.mind = selectedMind;
    if (selectedBodyLevel !== null) payload.body = selectedBodyLevel;
    const activeRegs = selectedRegions.filter((r) => r !== 'pain_free');
    if (activeRegs.length > 0) payload.regions = activeRegs;
    if (quickNote.trim()) payload.note = quickNote.trim();
    if (weight_kg !== null) payload.weight_kg = weight_kg;
    if (body_fat_pct !== null) payload.body_fat_pct = body_fat_pct;
    if (muscle_mass_kg !== null) payload.muscle_mass_kg = muscle_mass_kg;

    if (
      payload.mind === undefined &&
      payload.body === undefined &&
      payload.weight_kg === undefined &&
      payload.body_fat_pct === undefined &&
      payload.muscle_mass_kg === undefined &&
      !payload.note
    ) {
      return;
    }

    const parts: string[] = [];
    if (payload.mind !== undefined && payload.mind !== null) {
      parts.push(`Mind ${payload.mind > 0 ? `+${payload.mind}` : payload.mind}`);
    }
    if (payload.body !== undefined && payload.body !== null) parts.push(`Body ${payload.body}`);
    if (payload.weight_kg !== undefined) parts.push(`${payload.weight_kg} kg`);
    if (payload.body_fat_pct !== undefined) parts.push(`${payload.body_fat_pct}% fat`);
    if (payload.muscle_mass_kg !== undefined) parts.push(`${payload.muscle_mass_kg} kg muscle`);

    await dispatchLog(payload, parts.join(' · ') || 'entry');
  }

  function handleWindowKeydown(ev: KeyboardEvent): void {
    const target = ev.target as HTMLElement | null;
    if (
      target &&
      (target.tagName === 'INPUT' ||
        target.tagName === 'TEXTAREA' ||
        target.tagName === 'SELECT' ||
        target.isContentEditable)
    ) {
      return;
    }
    if (ev.altKey || ev.ctrlKey || ev.metaKey || !focused) return;
    if (typeof window !== 'undefined' && appStore.activeView !== 'pim' && data === undefined) {
      return;
    }

    // 1..6 instant Mind ±3 ramp logging (zero excluded!)
    const keyIdx = ['1', '2', '3', '4', '5', '6'].indexOf(ev.key);
    if (keyIdx >= 0 && !ev.shiftKey) {
      ev.preventDefault();
      void handleQuickMind(MIND_SCALE_VALUES[keyIdx], keyIdx);
      return;
    }

    const key = ev.key.toLowerCase();
    if (!ev.shiftKey && (ev.key === 'ArrowDown' || key === 's' || key === 'j')) {
      ev.preventDefault();
      mindFocusIndex =
        mindFocusIndex === null ? 0 : Math.min(MIND_SCALE_VALUES.length - 1, mindFocusIndex + 1);
      return;
    }
    if (!ev.shiftKey && (ev.key === 'ArrowUp' || key === 'w' || key === 'k')) {
      ev.preventDefault();
      mindFocusIndex =
        mindFocusIndex === null ? MIND_SCALE_VALUES.length - 1 : Math.max(0, mindFocusIndex - 1);
      return;
    }
    if (ev.key === 'Enter' && mindFocusIndex !== null) {
      if (target && target.tagName === 'BUTTON') return;
      ev.preventDefault();
      const val = MIND_SCALE_VALUES[mindFocusIndex];
      if (val !== undefined) {
        void handleQuickMind(val, mindFocusIndex);
      }
      return;
    }
    if (!ev.shiftKey && key === 'r') {
      ev.preventDefault();
      triggerRefresh();
      return;
    }
    if (!ev.shiftKey && key === 'c') {
      ev.preventDefault();
      triggerCheckin();
    }
  }

  function triggerRefresh(): void {
    if (onRefresh) onRefresh();
    else void appStore.refreshBioFeedback();
  }

  function triggerCheckin(): void {
    if (onStartCheckin) onStartCheckin();
    else void appStore.startBioFeedbackCheckin();
  }
</script>

<svelte:window onkeydown={handleWindowKeydown} />

<div
  role="region"
  aria-label="Bio-Feedback"
  data-testid="bio-feedback-pane"
  data-bio-focused={focused ? 'true' : 'false'}
  onpointerdown={() => onFocusRequest?.()}
  class="ui-panel flex h-full min-h-0 flex-col overflow-hidden {focused
    ? 'mypai-focus-halo border-sky-500/60'
    : 'border-slate-200 dark:border-slate-800'}"
>
  {#if error}
    <div
      role="alert"
      class="m-3 rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-200"
    >
      {error}
    </div>
  {:else if loading && !data}
    <div class="flex flex-1 items-center justify-center p-6 text-xs text-slate-500 dark:text-slate-400">
      Loading Bio-Feedback…
    </div>
  {:else if data && !data.configured}
    <div class="flex flex-1 flex-col items-center justify-center p-6 text-center">
      <div class="text-xs font-semibold text-slate-800 dark:text-slate-200">
        Bio-Feedback not configured
      </div>
      <p class="mt-1 text-[11px] text-slate-500 dark:text-slate-400">
        Start a check-in to record your first Mind and Body baseline.
      </p>
    </div>
  {:else if data}
    <!-- Scrollable Body: 14-Day SVG Trend -> 1-Keystroke Mind Ramp -> Body & Regions -> Scale Quick-Log -> History -->
    <div class="thin-scroll min-h-0 flex-1 space-y-2.5 overflow-y-auto p-3">
      <!-- 1. 14-Day Mind / Body / Weight Trend Strip (Native Inline SVG) -->
      <div
        data-testid="bio-trend-strip"
        class="rounded-lg border border-slate-200 bg-slate-50/75 p-2.5 dark:border-slate-800 dark:bg-slate-950/60"
      >
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-1.5">
            <h2 class="text-[11px] font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
              14-Day Mind / Body / Weight Trend
            </h2>
            <span class="rounded-full border border-emerald-500/40 bg-emerald-500/10 px-1.5 py-0.2 font-mono text-[9px] font-semibold text-emerald-700 dark:text-emerald-300">
              0-LLM Direct Write
            </span>
          </div>

          <div
            role="group"
            aria-label="Filter 14-day trend"
            class="inline-flex rounded-md border border-slate-200 bg-white p-0.5 text-[10px] dark:border-slate-800 dark:bg-slate-900"
          >
            {#each trendFilterOptions as opt (opt.key)}
              <button
                type="button"
                data-trend-filter={opt.key}
                onclick={() => (trendFilter = opt.key)}
                aria-pressed={trendFilter === opt.key}
                class="rounded px-1.5 py-0.5 font-medium transition {trendFilter === opt.key
                  ? 'bg-sky-600 text-white'
                  : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
              >
                {opt.label}
              </button>
            {/each}
          </div>
        </div>

        <!-- Summary Pills -->
        <div class="mt-1.5 flex flex-wrap items-center gap-1.5 font-mono text-[10px]">
          {#if trendSummary.mindAvg !== null}
            <span class="rounded-full border border-emerald-500/35 bg-emerald-500/10 px-2 py-0.2 text-emerald-800 dark:text-emerald-200">
              14d Mind Avg: {trendSummary.mindAvg > 0 ? `+${trendSummary.mindAvg}` : trendSummary.mindAvg}
            </span>
          {/if}
          {#if trendSummary.bodyAvg !== null}
            <span class="rounded-full border border-sky-500/35 bg-sky-500/10 px-2 py-0.2 text-sky-800 dark:text-sky-200">
              14d Body Avg: {trendSummary.bodyAvg}
            </span>
          {/if}
          {#if trendSummary.latestWeightKg !== null}
            <span class="rounded-full border border-violet-500/35 bg-violet-500/10 px-2 py-0.2 text-violet-800 dark:text-violet-200">
              Scale: {trendSummary.latestWeightKg.toFixed(1)} kg{trendSummary.weightDelta14d !== null
                ? ` (${trendSummary.weightDelta14d > 0 ? '+' : ''}${trendSummary.weightDelta14d.toFixed(1)} kg)`
                : ''}
            </span>
          {/if}
          {#if trendSummary.latestFatPct !== null}
            <span class="text-slate-500 dark:text-slate-400">{trendSummary.latestFatPct.toFixed(1)}% fat</span>
          {/if}
          {#if trendSummary.latestMuscleKg !== null}
            <span class="text-slate-500 dark:text-slate-400">{trendSummary.latestMuscleKg.toFixed(1)} kg muscle</span>
          {/if}
        </div>

        <!-- Native Inline SVG Trend Chart -->
        {#if trendPoints.length === 0}
          <p class="mt-2 rounded border border-dashed border-slate-300 py-3 text-center text-[11px] text-slate-500 dark:border-slate-800">
            No trend points logged in the past 14 days yet.
          </p>
        {:else}
          <div class="mt-2 overflow-hidden">
            <svg
              data-testid="bio-trend-svg"
              viewBox="0 0 420 88"
              preserveAspectRatio="none"
              class="h-[88px] w-full"
              role="img"
              aria-label="14-day Mind, Body, and Weight trend chart"
            >
              <!-- Center zero line for Mind ±3 -->
              <line
                x1="0"
                y1="40"
                x2="420"
                y2="40"
                stroke="currentColor"
                stroke-opacity="0.16"
                stroke-dasharray="3 3"
              />
              {#each trendSvgItems as item (item.day)}
                <g>
                  {#if (trendFilter === 'all' || trendFilter === 'mind') && item.hasMind}
                    <rect
                      x={item.barX}
                      y={item.barY}
                      width={item.barW}
                      height={item.barH}
                      rx="2"
                      fill={(item.mindVal ?? 0) > 0 ? '#10b981' : '#f43f5e'}
                      fill-opacity="0.82"
                    >
                      <title>{item.day}: Mind {(item.mindVal ?? 0) > 0 ? `+${item.mindVal}` : item.mindVal}</title>
                    </rect>
                  {/if}
                  {#if (trendFilter === 'all' || trendFilter === 'body') && item.hasBody}
                    <circle
                      cx={item.cx}
                      cy="74"
                      r="3.2"
                      fill={(item.bodyVal ?? 0) <= 0 ? '#10b981' : (item.bodyVal ?? 0) <= 2 ? '#f59e0b' : '#f43f5e'}
                    >
                      <title>{item.day}: Body {item.bodyVal}</title>
                    </circle>
                  {/if}
                  <text
                    x={item.cx}
                    y="86"
                    text-anchor="middle"
                    font-size="7"
                    fill="currentColor"
                    fill-opacity="0.55"
                  >
                    {item.dayShort}
                  </text>
                </g>
              {/each}
              {#if (trendFilter === 'all' || trendFilter === 'scale') && weightPolyline}
                <polyline
                  points={weightPolyline}
                  fill="none"
                  stroke="#38bdf8"
                  stroke-width="2"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                />
              {/if}
            </svg>
          </div>
        {/if}
      </div>

      <!-- 2. Mind State — 1-Keystroke ±3 Visual Ramp (Zero Excluded!) -->
      <div
        data-testid="bio-mind-ramp"
        class="rounded-lg border border-slate-200 bg-slate-50/75 p-2.5 dark:border-slate-800 dark:bg-slate-950/60"
      >
        <div class="mb-1.5 flex flex-wrap items-center justify-between gap-2">
          <h3 class="text-[11px] font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
            1 · Mind State — ±3 Visual Ramp (Zero Excluded)
          </h3>
          <div class="flex items-center gap-1.5 text-[10px] text-slate-500 dark:text-slate-400">
            <span>Keys [1..6]</span>
            {#if staleCount > 0}
              <span class="inline-flex items-center gap-1 rounded-full border border-amber-500/50 bg-amber-500/15 px-1.5 py-0.2 font-semibold text-amber-800 dark:text-amber-300">
                {staleCount} stale (&gt;24h)
              </span>
            {/if}
          </div>
        </div>

        <div class="grid grid-cols-6 gap-1.5" role="group" aria-label="Mind rating ramp">
          {#each MIND_SCALE_VALUES as step, idx (step)}
            <button
              type="button"
              data-mind-value={step}
              disabled={isLogBusy}
              onclick={() => void handleQuickMind(step, idx)}
              aria-pressed={selectedMind === step}
              class="flex flex-col items-start justify-between rounded-lg border px-2 py-1.5 text-left transition disabled:opacity-50 {selectedMind === step || mindFocusIndex === idx
                ? 'mypai-focus-halo '
                : ''}{selectedMind === step
                ? step > 0
                  ? 'border-emerald-500 bg-emerald-500/20 text-emerald-900 dark:text-emerald-100'
                  : 'border-rose-500 bg-rose-500/20 text-rose-900 dark:text-rose-100'
                : 'border-slate-200 bg-white text-slate-700 hover:border-sky-500/50 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200'}"
            >
              <div class="flex w-full items-center justify-between font-mono text-xs font-bold">
                <span>{step > 0 ? `+${step}` : String(step)}</span>
                <span class="text-[9px] font-normal opacity-60">[{idx + 1}]</span>
              </div>
              <span class="text-[10px] opacity-80">{mindRampLabels[step]}</span>
            </button>
          {/each}
        </div>

        {#if mindDimensions.length > 0}
          <div class="mt-2 flex flex-wrap gap-1.5">
            {#each mindDimensions as dim (dim.key)}
              <span class="inline-flex items-center gap-1 rounded border border-slate-200 bg-white px-1.5 py-0.5 font-mono text-[10px] dark:border-slate-800 dark:bg-slate-900">
                <span class="text-slate-500">{dim.code}</span>
                <span
                  class="font-semibold {dim.value !== null && dim.value > 0
                    ? 'text-emerald-700 dark:text-emerald-300'
                    : dim.value !== null && dim.value < 0
                      ? 'text-rose-700 dark:text-rose-300'
                      : 'text-slate-400'}"
                >
                  {formatMindValue(dim.value)}
                </span>
              </span>
            {/each}
          </div>
        {/if}
      </div>

      <!-- 3. Body / Pain Quick Selector (0–5) & Region Chips -->
      <div
        role="region"
        aria-label="Body and Pain status"
        data-testid="bio-body-selector"
        onmouseenter={() => (bodyAreaHovered = true)}
        onmouseleave={() => (bodyAreaHovered = false)}
        onfocusin={() => (bodyAreaHovered = true)}
        onfocusout={() => (bodyAreaHovered = false)}
        class="space-y-2 rounded-lg border border-slate-200 bg-slate-50/75 p-2.5 dark:border-slate-800 dark:bg-slate-950/60"
      >
        <div class="flex flex-wrap items-center justify-between gap-2">
          <h3 class="text-[11px] font-semibold tracking-wider text-slate-600 uppercase dark:text-slate-400">
            2 · Body &amp; Pain Quick Selector (0–5)
          </h3>

          {#if showLegend}
            <div
              data-testid="welltrack-pain-legend"
              aria-label="WellTrack pain scale legend"
              class="flex flex-wrap items-center gap-1"
            >
              {#each scaleLegendRows as { opt, isPresent } (opt.level)}
                <span
                  class="rounded border px-1.5 py-0.2 font-mono text-[9px] font-semibold {isPresent
                    ? painLevelBadgeClass(opt.level)
                    : 'border-slate-200 bg-slate-100 text-slate-500 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-400'}"
                >
                  {opt.pillText}
                </span>
              {/each}
            </div>
          {/if}
        </div>

        <div class="grid grid-cols-3 gap-1.5 sm:grid-cols-6" role="group" aria-label="Body pain level">
          {#each WELLTRACK_LEVEL_SCALE as opt (opt.level)}
            <button
              type="button"
              data-body-level={opt.level}
              disabled={isLogBusy}
              onclick={() => void handleQuickBody(opt.level)}
              aria-pressed={selectedBodyLevel === opt.level}
              class="flex flex-col items-center rounded-md border px-1.5 py-1.5 text-center transition disabled:opacity-50 {selectedBodyLevel === opt.level
                ? 'border-sky-500 bg-sky-500/15 font-semibold text-sky-900 ring-1 ring-sky-500/40 dark:text-sky-100'
                : 'border-slate-200 bg-white text-slate-700 hover:border-sky-500/40 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200'}"
            >
              <span class="font-mono text-xs font-bold">{opt.level}</span>
              <span class="truncate text-[9px] opacity-80">{opt.label}</span>
            </button>
          {/each}
        </div>

        <!-- Region Chips -->
        <div class="flex flex-wrap items-center gap-1.5 text-[10px]">
          <span class="text-slate-500 dark:text-slate-400">Regions:</span>
          {#each QUICK_BODY_REGIONS as reg (reg.key)}
            <button
              type="button"
              data-region-chip={reg.key}
              onclick={() => toggleRegion(reg.key)}
              aria-pressed={selectedRegions.includes(reg.key)}
              class="rounded-full border px-2 py-0.5 font-medium transition {selectedRegions.includes(reg.key)
                ? reg.painFree
                  ? 'border-emerald-500 bg-emerald-500/20 text-emerald-800 dark:text-emerald-200'
                  : 'border-sky-500 bg-sky-500/20 text-sky-800 dark:text-sky-100'
                : reg.painFree
                  ? 'border-emerald-500/40 bg-emerald-500/5 text-emerald-700 hover:bg-emerald-500/15 dark:text-emerald-300'
                  : 'border-slate-300 bg-white text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300'}"
            >
              {selectedRegions.includes(reg.key) ? '✓ ' : ''}{reg.label}
            </button>
          {/each}
        </div>

        <!-- Today & 14-Day Status Summary -->
        <div class="grid grid-cols-2 gap-2 pt-0.5">
          {#if painActiveCount > 0}
            <div class="rounded-md border border-amber-500/45 bg-amber-500/10 px-2.5 py-1.5 dark:bg-amber-950/30">
              <div class="text-[9px] font-semibold text-amber-800 uppercase dark:text-amber-300">Today</div>
              <div class="text-xs font-semibold text-slate-900 dark:text-slate-50">
                {painActiveCount} Active {painActiveCount === 1 ? 'Region' : 'Regions'}
              </div>
              {#if peakRegion}
                <div class="truncate text-[10px] text-amber-900/80 dark:text-amber-200/85">
                  Peak {peakRegion.level} · {resolvePainLevelLabel(peakRegion.level, peakRegion.level_label)} ({resolveBodyPartLabel(peakRegion, data?.body_part_labels)})
                </div>
              {/if}
            </div>
          {:else if data.body_pain_free_today === true}
            <div class="rounded-md border border-emerald-500/45 bg-emerald-500/10 px-2.5 py-1.5 dark:bg-emerald-950/30">
              <div class="text-[9px] font-semibold text-emerald-800 uppercase dark:text-emerald-300">Today</div>
              <div class="text-xs font-semibold text-slate-900 dark:text-slate-50">0 · Pain-Free</div>
              <div class="text-[10px] text-emerald-800/85 dark:text-emerald-200/85">
                Baseline logged{data.last_body_at ? ` ${fmtClockTime(data.last_body_at)}` : ''}
              </div>
            </div>
          {:else}
            <div class="rounded-md border border-slate-200 bg-white px-2.5 py-1.5 dark:border-slate-800 dark:bg-slate-900/70">
              <div class="text-[9px] font-semibold text-slate-500 uppercase">Today</div>
              <div class="text-xs font-semibold text-slate-800 dark:text-slate-100">No Entry Yet</div>
            </div>
          {/if}

          <div class="rounded-md border border-emerald-500/35 bg-emerald-500/5 px-2.5 py-1.5 dark:bg-emerald-950/20">
            <div class="text-[9px] font-semibold text-emerald-800 uppercase dark:text-emerald-300">
              14-Day Positive State
            </div>
            <div class="text-xs font-semibold text-slate-900 dark:text-slate-50">
              {painFreeDays} / 14 Pain-Free
            </div>
            <div class="text-[10px] text-slate-600 dark:text-slate-400">
              {loggedDays - painFreeDays > 0 ? `${loggedDays - painFreeDays} active · ` : ''}{unloggedDays} unlogged
            </div>
          </div>
        </div>

        {#if painActiveRegions.length > 0}
          <div class="flex flex-wrap gap-1.5">
            {#each painActiveRegions as region, idx (`${region.body_part}-${idx}`)}
              <span
                class="inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-[10px] font-medium {painLevelBadgeClass(region.level)}"
              >
                <span>{resolveBodyPartLabel(region, data?.body_part_labels)}</span>
                <span class="font-mono font-semibold">
                  {region.level} · {resolvePainLevelLabel(region.level, region.level_label)}
                </span>
              </span>
            {/each}
          </div>
        {/if}
      </div>

      <!-- 4. Bodyscale Quick-Log -->
      <form
        data-testid="bio-scale-form"
        onsubmit={submitScaleAndBio}
        class="space-y-2 rounded-lg border border-slate-200 bg-slate-50/75 p-2.5 dark:border-slate-800 dark:bg-slate-950/60"
      >
        <div class="flex items-center justify-between gap-2">
          <h3 class="text-[11px] font-semibold tracking-wider text-slate-600 uppercase dark:text-slate-400">
            3 · Bodyscale Quick-Log
          </h3>
          <span class="font-mono text-[9px] text-emerald-700 dark:text-emerald-300">
            POST /ui/biofeedback/log (0 LLM)
          </span>
        </div>

        <div class="grid grid-cols-3 gap-2 sm:grid-cols-[1fr_1fr_1fr_auto]">
          <label class="block space-y-0.5">
            <span class="text-[10px] text-slate-500">Weight (kg)</span>
            <input
              type="text"
              inputmode="decimal"
              aria-label="Weight in kg"
              bind:value={weightInput}
              placeholder="78.4"
              class="w-full rounded-md border border-slate-300 bg-white px-2 py-1 font-mono text-xs text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
            />
          </label>
          <label class="block space-y-0.5">
            <span class="text-[10px] text-slate-500">Body Fat (%)</span>
            <input
              type="text"
              inputmode="decimal"
              aria-label="Body fat percent"
              bind:value={fatInput}
              placeholder="14.2"
              class="w-full rounded-md border border-slate-300 bg-white px-2 py-1 font-mono text-xs text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
            />
          </label>
          <label class="block space-y-0.5">
            <span class="text-[10px] text-slate-500">Muscle (kg)</span>
            <input
              type="text"
              inputmode="decimal"
              aria-label="Muscle mass in kg"
              bind:value={muscleInput}
              placeholder="61.5"
              class="w-full rounded-md border border-slate-300 bg-white px-2 py-1 font-mono text-xs text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
            />
          </label>
          <button
            type="submit"
            disabled={isLogBusy}
            class="col-span-3 self-end rounded-md bg-sky-600 px-3 py-1.5 text-[11px] font-semibold text-white transition hover:bg-sky-500 disabled:opacity-50 sm:col-span-1"
          >
            {isLogBusy ? 'Saving…' : 'Log Scale + Bio'}
          </button>
        </div>

        <input
          type="text"
          aria-label="Optional bio-feedback note"
          bind:value={quickNote}
          placeholder="Optional note (e.g. slept well, slight morning stiffness)…"
          class="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1 text-[11px] text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
        />

        {#if lastSavedBanner}
          <div
            data-testid="bio-saved-banner"
            role="status"
            class="rounded-md border border-emerald-500/40 bg-emerald-500/10 px-2.5 py-1 font-mono text-[10px] text-emerald-800 dark:text-emerald-200"
          >
            ✓ {lastSavedBanner}
          </div>
        {/if}
      </form>

      {#if errorEntries.length > 0}
        <div class="rounded-lg border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-800 dark:text-amber-200">
          {#each errorEntries as [source, msg] (source)}
            <div><strong>{source}:</strong> {msg}</div>
          {/each}
        </div>
      {/if}

      <!-- 5. Recent 14-Day History -->
      <div class="rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/60">
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-2.5 py-1.5 dark:border-slate-800">
          <span class="text-[10px] font-semibold tracking-wider text-slate-600 uppercase dark:text-slate-400">
            14-Day History{#if allHistory.length > 0} ({allHistory.length}){/if}
          </span>
          <div
            role="group"
            aria-label="Filter bio-feedback history"
            class="inline-flex rounded-md border border-slate-200 bg-slate-100 p-0.5 text-[10px] dark:border-slate-800 dark:bg-slate-950"
          >
            {#each historyFilterOptions as opt (opt.key)}
              <button
                type="button"
                onclick={() => (historyFilter = opt.key)}
                aria-pressed={historyFilter === opt.key}
                class="rounded px-1.5 py-0.5 font-medium transition {historyFilter === opt.key
                  ? 'bg-sky-600 text-white'
                  : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
              >
                {opt.label}
              </button>
            {/each}
          </div>
        </div>

        <div class="divide-y divide-slate-200/75 px-2.5 dark:divide-slate-800/70">
          {#if filteredHistory.length === 0}
            <p class="py-4 text-center text-[11px] text-slate-500 dark:text-slate-400">
              No history entries match the selected filter.
            </p>
          {:else}
            {#each historyRows as { entry, idx, chips } (`${entry.ts}-${entry.kind}-${idx}`)}
              <div class="space-y-0.5 py-1.5">
                <div class="flex flex-wrap items-center gap-1.5 text-[10px]">
                  <span class="font-mono text-slate-500 dark:text-slate-400">
                    {fmtShortDateTime(entry.ts)}
                  </span>
                  <span class="rounded border px-1.5 py-0.2 font-semibold {historyTypeBadgeClass(entry.kind)}">
                    {historyTypeLabel(entry.kind)}
                  </span>
                  {#each chips as chip, cIdx (`${idx}-${cIdx}`)}
                    <span class="rounded border px-1.5 py-0.2 font-mono font-semibold {historyChipClass(chip.tone)}">
                      {chip.text}
                    </span>
                  {/each}
                </div>
                {#if entry.note}
                  <p class="text-[11px] leading-snug text-slate-700 dark:text-slate-300">
                    {entry.note}
                  </p>
                {/if}
              </div>
            {/each}
          {/if}
        </div>
      </div>
    </div>

    <!-- Bottom Action Bar -->
    <div class="flex shrink-0 items-center justify-between gap-2 border-t border-slate-200 bg-white px-3 py-2 dark:border-slate-800 dark:bg-slate-900/90">
      <span class="text-[10px] text-slate-500 dark:text-slate-400">
        Day boundary {data.day_start || '05:00'}{data.last_mind_at ? ` · Updated ${fmtRelativeTime(data.last_mind_at, nowMs)}` : ''}
      </span>

      <div class="flex items-center gap-1.5">
        <button
          type="button"
          onclick={triggerRefresh}
          class="rounded-md border border-slate-300 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
        >
          {loading ? 'Refreshing…' : '↻ Refresh'}
        </button>
        <button
          type="button"
          disabled={checkinBusy}
          onclick={triggerCheckin}
          class="rounded-md bg-sky-600 px-3 py-1 text-[11px] font-semibold text-white transition hover:bg-sky-500 disabled:opacity-50"
        >
          {checkinBusy ? 'Starting…' : '+ Start Check-In (/bio)'}
        </button>
      </div>
    </div>
  {/if}
</div>
