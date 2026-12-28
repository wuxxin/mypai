<script lang="ts">
  import {
    MIND_SCALE_VALUES,
    WELLTRACK_LEVEL_SCALE,
    filterBioHistory,
    findPeakActiveRegion,
    formatHistoryChips,
    formatMindValue,
    isMindDimensionStale,
    painLevelBadgeClass,
    resolveBodyPartLabel,
    resolvePainLevelLabel,
    shouldShowPainScaleLegend,
    type BioHistoryFilter,
  } from '../lib/biofeedback';
  import { clockStore } from '../lib/clock.svelte';
  import { fmtClockTime, fmtRelativeTime, fmtShortDateTime } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type { BioFeedbackUiSnapshotResponse } from '../lib/types';

  interface Props {
    data?: BioFeedbackUiSnapshotResponse | null;
    loading?: boolean;
    error?: string | null;
    focused?: boolean;
    initialHistoryFilter?: BioHistoryFilter;
    checkinBusy?: boolean;
    onRefresh?: () => void;
    onStartCheckin?: () => void;
  }

  let {
    data = null,
    loading = false,
    error = null,
    focused = false,
    initialHistoryFilter = 'all',
    checkinBusy = false,
    onRefresh,
    onStartCheckin,
  }: Props = $props();

  let historyFilter = $state<BioHistoryFilter>('all');
  let bodyAreaHovered = $state<boolean>(false);

  $effect(() => {
    historyFilter = initialHistoryFilter;
  });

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

  const mindRows = $derived(
    mindDimensions.map((dim) => ({
      dim,
      dimStale: isMindDimensionStale(dim, nowMs),
      val: dim.value,
    })),
  );

  const regionRows = $derived(
    painActiveRegions.map((region, idx) => ({
      region,
      idx,
      levelText: resolvePainLevelLabel(region.level, region.level_label),
    })),
  );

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
      chips: formatHistoryChips(entry),
    })),
  );

  const historyFilterOptions: Array<{ key: BioHistoryFilter; label: string }> = [
    { key: 'all', label: 'All' },
    { key: 'mind', label: 'Mind' },
    { key: 'body', label: 'Body' },
    { key: 'pain_free', label: 'Pain-Free' },
  ];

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

  function handleWindowKeydown(ev: KeyboardEvent): void {
    if (ev.altKey && !ev.shiftKey && !ev.ctrlKey && !ev.metaKey) {
      const idx = ['1', '2', '3', '4'].indexOf(ev.key);
      if (idx >= 0) {
        ev.preventDefault();
        historyFilter = historyFilterOptions[idx].key;
      }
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
  data-testid="bio-feedback-pane"
  data-bio-focused={focused ? 'true' : 'false'}
  class="flex h-full min-h-0 flex-col overflow-hidden rounded-xl border bg-white dark:bg-slate-900/85 {focused
    ? 'border-sky-500/60 ring-1 ring-sky-500/35'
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
    <!-- UPPER HALF: Passive 14-Day Chronological History (Zero Horizontal Scroll) -->
    <div class="flex min-h-0 flex-1 flex-col overflow-hidden">
      <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-3 py-2 dark:border-slate-800">
        <div class="flex items-center gap-2">
          <h2 class="text-[11px] font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
            Bio-Feedback · 14-Day History{#if allHistory.length > 0} ({allHistory.length}){/if}
          </h2>
        </div>

        <div
          role="group"
          aria-label="Filter bio-feedback history"
          class="inline-flex rounded-md border border-slate-200 bg-slate-100 p-0.5 text-[11px] dark:border-slate-800 dark:bg-slate-950"
        >
          {#each historyFilterOptions as opt (opt.key)}
            <button
              type="button"
              onclick={() => (historyFilter = opt.key)}
              aria-pressed={historyFilter === opt.key}
              class="rounded px-2 py-0.5 font-medium transition {historyFilter === opt.key
                ? 'bg-sky-600 text-white'
                : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
            >
              {opt.label}
            </button>
          {/each}
        </div>
      </div>

      {#if errorEntries.length > 0}
        <div class="mx-3 mt-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-800 dark:text-amber-200">
          {#each errorEntries as [source, msg] (source)}
            <div><strong>{source}:</strong> {msg}</div>
          {/each}
        </div>
      {/if}

      <div class="thin-scroll min-h-0 flex-1 overflow-y-auto px-3 py-2">
        {#if filteredHistory.length === 0}
          <p class="rounded-lg border border-dashed border-slate-200 py-6 text-center text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
            No history entries match the selected filter.
          </p>
        {:else}
          <div class="divide-y divide-slate-200/75 dark:divide-slate-800/70">
            {#each historyRows as { entry, idx, chips } (`${entry.ts}-${entry.kind}-${idx}`)}
              <div class="space-y-1 py-2">
                <div class="flex flex-wrap items-center gap-1.5 text-[11px]">
                  <span class="font-mono text-[10px] text-slate-500 dark:text-slate-400">
                    {fmtShortDateTime(entry.ts)}
                  </span>
                  <span
                    class="rounded border px-1.5 py-0.2 text-[10px] font-semibold {historyTypeBadgeClass(entry.kind)}"
                  >
                    {historyTypeLabel(entry.kind)}
                  </span>
                  {#each chips as chip, cIdx (`${idx}-${cIdx}`)}
                    <span
                      class="rounded border px-1.5 py-0.2 font-mono text-[10px] font-semibold {historyChipClass(chip.tone)}"
                    >
                      {chip.text}
                    </span>
                  {/each}
                </div>
                {#if entry.note}
                  <p class="text-xs leading-snug text-slate-700 dark:text-slate-300">
                    {entry.note}
                  </p>
                {/if}
              </div>
            {/each}
          </div>
        {/if}
      </div>
    </div>

    <!-- LOWER HALF: Current Mind & Body State + Interactive Check-In Bar -->
    <div class="flex shrink-0 flex-col border-t border-slate-200 bg-slate-50/50 dark:border-slate-800 dark:bg-slate-950/35">
      <div class="space-y-2.5 p-3">
        <!-- Mind & Mood (-3..+3, excluding zero) -->
        <div>
          <div class="mb-1.5 flex items-center justify-between gap-2">
            <h3 class="text-[11px] font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
              Current Mind &amp; Mood (-3..+3)
            </h3>
            <div class="flex items-center gap-2 text-[10px]">
              {#if data.last_mind_at}
                <span class="text-slate-500 dark:text-slate-400">
                  Updated {fmtRelativeTime(data.last_mind_at, nowMs)}
                </span>
              {/if}
              {#if staleCount > 0}
                <span class="inline-flex items-center gap-1 rounded-full border border-amber-500/50 bg-amber-500/15 px-2 py-0.2 font-semibold text-amber-800 dark:text-amber-300">
                  <span class="h-1.5 w-1.5 rounded-full bg-amber-500"></span>
                  <span>{staleCount} stale (&gt;24h)</span>
                </span>
              {/if}
            </div>
          </div>

          {#if mindDimensions.length === 0}
            <p class="rounded-md border border-dashed border-slate-300 py-3 text-center text-[11px] text-slate-500 dark:border-slate-800">
              No Mind &amp; Mood ratings logged yet.
            </p>
          {:else}
            <div class="space-y-1">
              {#each mindRows as { dim, dimStale, val } (dim.key)}
                <div class="flex items-center justify-between gap-2 rounded-md border border-slate-200 bg-white px-2.5 py-1 dark:border-slate-800 dark:bg-slate-900/75">
                  <div class="flex min-w-[96px] items-baseline gap-1.5">
                    <span class="truncate text-xs font-medium text-slate-900 dark:text-slate-100">
                      {dim.label}
                    </span>
                    <span class="font-mono text-[10px] text-slate-500 uppercase">
                      {dim.code}
                    </span>
                  </div>

                  <div
                    class="flex items-center gap-0.5"
                    role="group"
                    aria-label={`${dim.label} rating scale`}
                  >
                    {#each MIND_SCALE_VALUES as step (step)}
                      {#if step === 1}
                        <span class="mx-0.5 h-3.5 w-px bg-slate-300 dark:bg-slate-700" aria-hidden="true"></span>
                      {/if}
                      <span
                        class="inline-flex h-5 min-w-[24px] items-center justify-center rounded border font-mono text-[10px] font-semibold {val === step
                          ? step > 0
                            ? 'border-emerald-500 bg-emerald-500/20 text-emerald-800 dark:border-emerald-400 dark:text-emerald-200'
                            : 'border-rose-500 bg-rose-500/20 text-rose-800 dark:border-rose-400 dark:text-rose-200'
                          : 'border-slate-200 bg-slate-50 text-slate-400 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-500'}"
                        aria-current={val === step ? 'true' : undefined}
                      >
                        {step > 0 ? `+${step}` : String(step)}
                      </span>
                    {/each}
                  </div>

                  <div class="flex min-w-[60px] items-center justify-end gap-1.5 font-mono text-[10px]">
                    <span
                      class="font-semibold tabular-nums {val !== null && val > 0
                        ? 'text-emerald-700 dark:text-emerald-300'
                        : val !== null && val < 0
                          ? 'text-rose-700 dark:text-rose-300'
                          : 'text-slate-400'}"
                    >
                      {formatMindValue(val)}
                    </span>
                    {#if dimStale}
                      <span class="rounded bg-amber-500/15 px-1 text-amber-800 dark:text-amber-300">
                        {dim.updated_at ? fmtRelativeTime(dim.updated_at, nowMs) : 'stale'}
                      </span>
                    {:else if dim.updated_at}
                      <span class="text-slate-500">{fmtClockTime(dim.updated_at)}</span>
                    {/if}
                  </div>
                </div>
              {/each}
            </div>
          {/if}
        </div>

        <!-- Body & Pain (0-5) with conditional legend per §2.4 -->
        <div
          role="region"
          aria-label="Body and Pain status"
          onmouseenter={() => (bodyAreaHovered = true)}
          onmouseleave={() => (bodyAreaHovered = false)}
          onfocusin={() => (bodyAreaHovered = true)}
          onfocusout={() => (bodyAreaHovered = false)}
          class="space-y-2"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <h3 class="text-[11px] font-semibold tracking-wider text-slate-600 uppercase dark:text-slate-400">
              Body &amp; Pain (0–5)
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

          <div class="grid grid-cols-2 gap-2">
            {#if painActiveCount > 0}
              <div class="rounded-lg border border-amber-500/50 bg-amber-500/10 px-3 py-2 dark:bg-amber-950/30">
                <div class="text-[10px] font-semibold text-amber-800 uppercase dark:text-amber-300">
                  Today
                </div>
                <div class="mt-0.5 text-sm font-semibold text-slate-900 dark:text-slate-50">
                  {painActiveCount} Active {painActiveCount === 1 ? 'Region' : 'Regions'}
                </div>
                {#if peakRegion}
                  <div class="truncate text-[10px] text-amber-900/80 dark:text-amber-200/85">
                    Peak {peakRegion.level} · {resolvePainLevelLabel(peakRegion.level, peakRegion.level_label)} ({resolveBodyPartLabel(peakRegion)})
                  </div>
                {/if}
              </div>
            {:else if data.body_pain_free_today === true}
              <div class="rounded-lg border border-emerald-500/50 bg-emerald-500/10 px-3 py-2 dark:bg-emerald-950/30">
                <div class="text-[10px] font-semibold text-emerald-800 uppercase dark:text-emerald-300">
                  Today
                </div>
                <div class="mt-0.5 text-sm font-semibold text-slate-900 dark:text-slate-50">
                  0 · Pain-Free
                </div>
                <div class="text-[10px] text-emerald-800/85 dark:text-emerald-200/85">
                  Baseline logged{data.last_body_at ? ` ${fmtClockTime(data.last_body_at)}` : ''}
                </div>
              </div>
            {:else}
              <div class="rounded-lg border border-slate-200 bg-white px-3 py-2 dark:border-slate-800 dark:bg-slate-900/70">
                <div class="text-[10px] font-semibold text-slate-500 uppercase">Today</div>
                <div class="mt-0.5 text-sm font-semibold text-slate-800 dark:text-slate-100">
                  No Entry Yet
                </div>
                <div class="text-[10px] text-slate-500">Log via Check-In</div>
              </div>
            {/if}

            <div class="rounded-lg border border-emerald-500/35 bg-emerald-500/5 px-3 py-2 dark:bg-emerald-950/20">
              <div class="text-[10px] font-semibold text-emerald-800 uppercase dark:text-emerald-300">
                14-Day Positive State
              </div>
              <div class="mt-0.5 text-sm font-semibold text-slate-900 dark:text-slate-50">
                {painFreeDays} / 14 Pain-Free
              </div>
              <div class="text-[10px] text-slate-600 dark:text-slate-400">
                {loggedDays - painFreeDays > 0 ? `${loggedDays - painFreeDays} active · ` : ''}{unloggedDays} unlogged
              </div>
            </div>
          </div>

          {#if regionRows.length > 0}
            <div class="flex flex-wrap gap-1.5">
              {#each regionRows as { region, idx, levelText } (`${region.body_part}-${idx}`)}
                <span
                  class="inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 text-[11px] font-medium {painLevelBadgeClass(region.level)}"
                >
                  <span>{resolveBodyPartLabel(region)}</span>
                  <span class="font-mono text-[10px] font-semibold">
                    {region.level} · {levelText}
                  </span>
                </span>
              {/each}
            </div>
          {/if}
        </div>
      </div>

      <!-- Bottom Interactive Action Bar (Anchored directly above Global Bottom Dock) -->
      <div class="flex shrink-0 items-center justify-between gap-2 border-t border-slate-200 bg-white px-3 py-2 dark:border-slate-800 dark:bg-slate-900/90">
        <span class="text-[11px] text-slate-500 dark:text-slate-400">
          Day boundary {data.day_start || '05:00'}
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
    </div>
  {/if}
</div>
