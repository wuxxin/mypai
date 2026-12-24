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
    type BioHistoryFilter,
  } from '../lib/biofeedback';
  import { clockStore } from '../lib/clock.svelte';
  import { fmtClockTime, fmtRelativeTime, fmtShortDateTime } from '../lib/format';
  import type { BioFeedbackUiSnapshotResponse } from '../lib/types';

  interface Props {
    data?: BioFeedbackUiSnapshotResponse | null;
    loading?: boolean;
    error?: string | null;
    initialHistoryFilter?: BioHistoryFilter;
  }

  let {
    data = null,
    loading = false,
    error = null,
    initialHistoryFilter = 'all',
  }: Props = $props();

  let historyFilter = $state<BioHistoryFilter>('all');

  $effect(() => {
    historyFilter = initialHistoryFilter;
  });

  const nowMs = $derived(clockStore.nowMs);
  const mindDimensions = $derived(data?.mind_dimensions ?? []);
  const activeRegions = $derived(data?.body_active_regions ?? []);
  const errorEntries = $derived(Object.entries(data?.errors ?? {}));
  const peakRegion = $derived(findPeakActiveRegion(activeRegions));
  const painActiveCount = $derived(activeRegions.filter((r) => r.level > 0).length);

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
    activeRegions.map((region, idx) => ({
      region,
      idx,
      levelText: resolvePainLevelLabel(region.level, region.level_label),
    })),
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

  const historyFilterOptions: Array<{ key: BioHistoryFilter; label: string }> = $derived([
    { key: 'all', label: `All (${allHistory.length})` },
    { key: 'mind', label: 'Mind' },
    { key: 'body', label: 'Body' },
    { key: 'pain_free', label: 'Pain-Free' },
  ]);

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
</script>

{#if error}
  <div
    role="alert"
    class="rounded-xl border border-rose-500/40 bg-rose-500/10 p-4 text-xs text-rose-700 dark:text-rose-200"
  >
    {error}
  </div>
{:else if loading && !data}
  <div class="rounded-xl border border-slate-200 bg-white/80 p-10 text-center text-xs text-slate-600 dark:border-slate-800 dark:bg-slate-900/60 dark:text-slate-400">
    Loading Bio-Feedback snapshot…
  </div>
{:else if data && !data.configured}
  <div class="rounded-xl border border-dashed border-slate-300 bg-white/70 p-10 text-center dark:border-slate-800 dark:bg-slate-900/40">
    <div class="text-sm font-medium text-slate-800 dark:text-slate-200">
      Bio-Feedback snapshot not configured
    </div>
    <p class="mt-1 text-xs text-slate-600 dark:text-slate-400">
      Waiting for local state files in <code>$LIFEOS_CWD/USER/STATE/</code> (<code>current.json</code>, <code>log.jsonl</code>, <code>body-current.json</code>, <code>body.jsonl</code>).
    </p>
  </div>
{:else if data}
  <div class="space-y-5">
    {#if errorEntries.length > 0}
      <div class="rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-800 dark:text-amber-200">
        {#each errorEntries as [source, msg] (source)}
          <div><strong>{source}:</strong> {msg}</div>
        {/each}
      </div>
    {/if}

    <!-- Top Two-Column Grid: Mind & Mood State | Body & Pain (WellTrack Model) -->
    <div class="grid grid-cols-1 gap-5 lg:grid-cols-2">
      <!-- Left: Mind & Mood State (-3..+3, no zero) -->
      <div class="rounded-xl border border-slate-200 bg-white p-4 shadow-xs dark:border-slate-800 dark:bg-slate-900/80">
        <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-2">
            <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
              Mind &amp; Mood State
            </h2>
            <span class="rounded-md border border-slate-200 bg-slate-100 px-2 py-0.5 font-mono text-[10px] font-medium text-slate-600 dark:border-slate-700/80 dark:bg-slate-800/80 dark:text-slate-300">
              State.ts · -3..+3 (no zero)
            </span>
          </div>

          {#if staleCount > 0}
            <span class="inline-flex items-center gap-1.5 rounded-full border border-amber-500/55 bg-amber-500/15 px-2.5 py-0.5 text-[11px] font-semibold text-amber-800 dark:border-amber-400/50 dark:bg-amber-500/20 dark:text-amber-300">
              <span class="h-1.5 w-1.5 rounded-full bg-amber-500 dark:bg-amber-400"></span>
              <span>{staleCount} stale (&gt;24h)</span>
            </span>
          {:else if data.last_mind_at}
            <span class="text-[11px] text-slate-500 dark:text-slate-400">
              Updated {fmtRelativeTime(data.last_mind_at, nowMs)}
            </span>
          {/if}
        </div>

        {#if mindDimensions.length === 0}
          <p class="rounded-lg border border-dashed border-slate-300 py-8 text-center text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
            No Mind &amp; Mood ratings logged yet. Start a check-in to record your baseline.
          </p>
        {:else}
          <div class="space-y-2">
            {#each mindRows as { dim, dimStale, val } (dim.key)}
              <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200/90 bg-slate-50/75 px-3 py-2 dark:border-slate-800 dark:bg-slate-950/60">
                <div class="flex min-w-[128px] items-baseline gap-1.5">
                  <span class="text-xs font-semibold text-slate-900 dark:text-slate-100">
                    {dim.label}
                  </span>
                  <span class="font-mono text-[10px] font-medium text-slate-500 uppercase dark:text-slate-400">
                    {dim.code}
                  </span>
                </div>

                <!-- -3..+3 ramp (explicitly excluding zero) -->
                <div
                  class="flex items-center gap-1"
                  role="group"
                  aria-label={`${dim.label} rating scale`}
                >
                  {#each MIND_SCALE_VALUES as step (step)}
                    {#if step === 1}
                      <span
                        class="mx-0.5 h-4 w-px bg-slate-300 dark:bg-slate-700"
                        aria-hidden="true"
                      ></span>
                    {/if}
                    <span
                      class="inline-flex h-6 min-w-[28px] items-center justify-center rounded-md border font-mono text-[10px] font-semibold transition {val === step
                        ? step > 0
                          ? 'border-emerald-500 bg-emerald-500/20 text-emerald-800 ring-1 ring-emerald-500/40 dark:border-emerald-400 dark:bg-emerald-500/25 dark:text-emerald-200'
                          : 'border-rose-500 bg-rose-500/20 text-rose-800 ring-1 ring-rose-500/40 dark:border-rose-400 dark:bg-rose-500/25 dark:text-rose-200'
                        : 'border-slate-200 bg-white text-slate-400 dark:border-slate-800 dark:bg-slate-900/70 dark:text-slate-500'}"
                      aria-current={val === step ? 'true' : undefined}
                    >
                      {step > 0 ? `+${step}` : String(step)}
                    </span>
                  {/each}
                </div>

                <div class="flex min-w-[82px] items-center justify-end gap-2">
                  <span
                    class="font-mono text-xs font-semibold tabular-nums {val !== null && val > 0
                      ? 'text-emerald-700 dark:text-emerald-300'
                      : val !== null && val < 0
                        ? 'text-rose-700 dark:text-rose-300'
                        : 'text-slate-400'}"
                  >
                    {formatMindValue(val)}
                  </span>
                  {#if dimStale}
                    <span class="rounded-full border border-amber-500/50 bg-amber-500/15 px-1.5 py-0.2 font-mono text-[10px] font-semibold text-amber-800 dark:border-amber-400/50 dark:bg-amber-500/20 dark:text-amber-300">
                      {dim.updated_at ? fmtRelativeTime(dim.updated_at, nowMs) : 'stale'}
                    </span>
                  {:else}
                    <span class="font-mono text-[10px] text-slate-500 dark:text-slate-400">
                      {dim.updated_at ? fmtRelativeTime(dim.updated_at, nowMs) : '—'}
                    </span>
                  {/if}
                </div>
              </div>
            {/each}
          </div>
        {/if}

        {#if data.latest_mind_note}
          <div class="mt-3 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-700 dark:border-slate-800 dark:bg-slate-950/50 dark:text-slate-300">
            <span class="font-medium text-slate-900 dark:text-slate-100">
              Latest note{#if data.last_mind_at} ({fmtClockTime(data.last_mind_at)}){/if}:
            </span>
            {data.latest_mind_note}
          </div>
        {/if}
      </div>

      <!-- Right: Body & Pain (WellTrack Model) -->
      <div class="rounded-xl border border-slate-200 bg-white p-4 shadow-xs dark:border-slate-800 dark:bg-slate-900/80">
        <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-2">
            <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
              Body &amp; Pain (WellTrack Model)
            </h2>
            <span class="rounded-md border border-slate-200 bg-slate-100 px-2 py-0.5 font-mono text-[10px] font-medium text-slate-600 dark:border-slate-700/80 dark:bg-slate-800/80 dark:text-slate-300">
              0–5 Scale · 43 Regions
            </span>
          </div>
          <span class="font-mono text-[10px] text-slate-500 dark:text-slate-400">
            body-current.json
          </span>
        </div>

        <!-- Two Summary KPI Cards -->
        <div class="mb-4 grid grid-cols-1 gap-3 sm:grid-cols-2">
          {#if painActiveCount > 0}
            <div class="rounded-xl border border-amber-500/55 bg-amber-500/10 p-3.5 dark:border-amber-400/50 dark:bg-amber-950/35">
              <div class="text-[10px] font-semibold tracking-wider text-amber-800 uppercase dark:text-amber-300">
                Today (Since {data.day_start || '05:00'})
              </div>
              <div class="mt-1 text-base font-semibold text-slate-900 dark:text-slate-50">
                {painActiveCount} Active {painActiveCount === 1 ? 'Region' : 'Regions'}
              </div>
              {#if peakRegion}
                <div class="mt-0.5 text-[11px] text-amber-900/80 dark:text-amber-200/85">
                  Peak level {peakRegion.level} · {resolvePainLevelLabel(peakRegion.level, peakRegion.level_label)} ({resolveBodyPartLabel(peakRegion)})
                </div>
              {/if}
            </div>
          {:else if data.body_pain_free_today === true}
            <div class="rounded-xl border border-emerald-500/50 bg-emerald-500/10 p-3.5 dark:border-emerald-400/50 dark:bg-emerald-950/30">
              <div class="text-[10px] font-semibold tracking-wider text-emerald-800 uppercase dark:text-emerald-300">
                Today (Since {data.day_start || '05:00'})
              </div>
              <div class="mt-1 text-base font-semibold text-slate-900 dark:text-slate-50">
                0 · Pain-Free
              </div>
              <div class="mt-0.5 text-[11px] text-emerald-800/85 dark:text-emerald-200/85">
                Explicit pain-free baseline logged today
              </div>
            </div>
          {:else}
            <div class="rounded-xl border border-slate-300 bg-slate-50 p-3.5 dark:border-slate-700/80 dark:bg-slate-950/50">
              <div class="text-[10px] font-semibold tracking-wider text-slate-600 uppercase dark:text-slate-400">
                Today (Since {data.day_start || '05:00'})
              </div>
              <div class="mt-1 text-base font-semibold text-slate-900 dark:text-slate-100">
                No Entry Yet
              </div>
              <div class="mt-0.5 text-[11px] text-slate-600 dark:text-slate-400">
                Start a check-in to log pain-free or active regions
              </div>
            </div>
          {/if}

          <div class="rounded-xl border border-emerald-500/50 bg-emerald-500/10 p-3.5 dark:border-emerald-400/50 dark:bg-emerald-950/30">
            <div class="text-[10px] font-semibold tracking-wider text-emerald-800 uppercase dark:text-emerald-300">
              14-Day Positive State
            </div>
            <div class="mt-1 text-base font-semibold text-slate-900 dark:text-slate-50">
              {painFreeDays} / 14 Pain-Free
            </div>
            <div class="mt-0.5 text-[11px] text-emerald-800/85 dark:text-emerald-200/85">
              Explicit level 0 entries · {unloggedDays} unlogged {unloggedDays === 1 ? 'day' : 'days'}
            </div>
          </div>
        </div>

        <!-- Active / Recent Regions -->
        <div class="space-y-2">
          <div class="text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
            Active / Recent Regions
          </div>

          {#if activeRegions.length === 0}
            <p class="rounded-lg border border-dashed border-slate-300 py-5 text-center text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
              No active body regions recorded for today.
            </p>
          {:else}
            {#each regionRows as { region, idx, levelText } (`${region.body_part}-${idx}`)}
              <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-slate-50/75 px-3 py-2.5 dark:border-slate-800 dark:bg-slate-950/60">
                <div class="min-w-0">
                  <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">
                    {region.level === 0 && !region.body_part
                      ? 'Baseline Check-In'
                      : resolveBodyPartLabel(region)}
                  </div>
                  <div class="font-mono text-[10px] text-slate-500 dark:text-slate-400">
                    {region.body_part || 'kind: pain_free (level 0)'}
                  </div>
                </div>
                <div class="flex shrink-0 items-center gap-2.5">
                  <span class="rounded-full border px-2.5 py-0.5 font-mono text-[11px] font-semibold {painLevelBadgeClass(region.level)}">
                    {region.level} · {levelText}
                  </span>
                  <span class="font-mono text-[10px] text-slate-500 dark:text-slate-400">
                    {region.updated_at ? fmtClockTime(region.updated_at) : '—'}
                  </span>
                </div>
              </div>
            {/each}
          {/if}
        </div>

        <!-- Mandatory English 0-5 Pain Scale Legend -->
        <div class="mt-4 flex flex-wrap items-center gap-1.5" aria-label="WellTrack pain scale legend">
          {#each scaleLegendRows as { opt, isPresent } (opt.level)}
            <span
              class="rounded-md border px-2 py-0.5 font-mono text-[10px] font-semibold {isPresent
                ? painLevelBadgeClass(opt.level)
                : 'border-slate-200 bg-slate-100 text-slate-500 dark:border-slate-800 dark:bg-slate-950/70 dark:text-slate-400'}"
            >
              {opt.pillText}
            </span>
          {/each}
        </div>
      </div>
    </div>

    <!-- Bottom Full-Width 14-Day Chronological History Table -->
    <div class="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-xs dark:border-slate-800 dark:bg-slate-900/80">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-4 py-3 dark:border-slate-800">
        <div class="flex flex-wrap items-center gap-2">
          <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
            14-Day Chronological History
          </h2>
          <span class="text-[11px] text-slate-500 dark:text-slate-400">
            {allHistory.length} {allHistory.length === 1 ? 'entry' : 'entries'} · Mind (log.jsonl) + Body (body.jsonl)
          </span>
        </div>

        <div class="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs dark:border-slate-800 dark:bg-slate-950">
          {#each historyFilterOptions as opt (opt.key)}
            <button
              type="button"
              onclick={() => (historyFilter = opt.key)}
              aria-pressed={historyFilter === opt.key}
              class="rounded-md px-2.5 py-0.5 font-medium transition {historyFilter === opt.key
                ? 'bg-sky-600 text-white'
                : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
            >
              {opt.label}
            </button>
          {/each}
        </div>
      </div>

      <div class="thin-scroll overflow-x-auto">
        <div class="grid min-w-[780px] grid-cols-[120px_88px_minmax(190px,1.1fr)_minmax(240px,1.8fr)_120px] items-center gap-x-3 border-b border-slate-200 bg-slate-50 px-4 py-2 text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:border-slate-800 dark:bg-slate-950/70 dark:text-slate-400">
          <div>Day / Time</div>
          <div>Type</div>
          <div>Ratings / Regions</div>
          <div>Note</div>
          <div class="text-right">Source</div>
        </div>

        {#if filteredHistory.length === 0}
          <p class="py-8 text-center text-xs text-slate-500 dark:text-slate-400">
            No history entries match the selected filter.
          </p>
        {:else}
          <div class="divide-y divide-slate-200/80 dark:divide-slate-800/70">
            {#each historyRows as { entry, idx, chips } (`${entry.ts}-${entry.kind}-${idx}`)}
              <div class="grid min-w-[780px] grid-cols-[120px_88px_minmax(190px,1.1fr)_minmax(240px,1.8fr)_120px] items-center gap-x-3 px-4 py-2.5 text-xs hover:bg-slate-50/90 dark:hover:bg-slate-800/35">
                <div class="font-mono text-[11px] text-slate-600 dark:text-slate-300">
                  {fmtShortDateTime(entry.ts)}
                </div>

                <div>
                  <span class="inline-flex rounded-full border px-2 py-0.5 text-[10px] font-semibold {historyTypeBadgeClass(entry.kind)}">
                    {historyTypeLabel(entry.kind)}
                  </span>
                </div>

                <div class="flex flex-wrap items-center gap-1">
                  {#if chips.length === 0}
                    <span class="text-[11px] text-slate-400">—</span>
                  {:else}
                    {#each chips as chip, cIdx (`${idx}-${cIdx}`)}
                      <span class="rounded-md border px-1.5 py-0.5 font-mono text-[10px] font-semibold {historyChipClass(chip.tone)}">
                        {chip.text}
                      </span>
                    {/each}
                  {/if}
                </div>

                <div class="truncate text-[11px] text-slate-700 dark:text-slate-200" title={entry.note}>
                  {entry.note || '—'}
                </div>

                <div class="text-right">
                  {#if entry.source}
                    <span class="inline-block max-w-full truncate rounded-md border border-slate-200 bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600 dark:border-slate-700/80 dark:bg-slate-800/80 dark:text-slate-300">
                      {entry.source}
                    </span>
                  {:else}
                    <span class="text-[11px] text-slate-400">—</span>
                  {/if}
                </div>
              </div>
            {/each}
          </div>
        {/if}
      </div>
    </div>
  </div>
{/if}
