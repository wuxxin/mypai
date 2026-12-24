<script lang="ts">
  import { fmtCompactNumber, fmtCostUsd, fmtDuration } from '../lib/format';
  import {
    TELEMETRY_SUMMARY_RANGES,
    flattenTelemetryBuckets,
    formatCacheHitRate,
    formatLocalRatioPct,
    formatSuccessRatePct,
  } from '../lib/telemetry';
  import type {
    TelemetrySummaryRange,
    TelemetrySummaryResponse,
    TelemetryUsageBucket,
  } from '../lib/types';

  interface Props {
    summary?: TelemetrySummaryResponse | null;
    range?: TelemetrySummaryRange;
    loading?: boolean;
    error?: string | null;
    initialBreakdownOpen?: boolean;
    initialCollapsedKeys?: string[];
    onRangeChange?: (range: TelemetrySummaryRange) => void;
  }

  let {
    summary = null,
    range = '7d',
    loading = false,
    error = null,
    initialBreakdownOpen = true,
    initialCollapsedKeys = [],
    onRangeChange,
  }: Props = $props();

  let breakdownOpen = $state<boolean>(true);
  let collapsedKeys = $state<Set<string>>(new Set());

  $effect(() => {
    breakdownOpen = initialBreakdownOpen;
  });

  $effect(() => {
    collapsedKeys = new Set(initialCollapsedKeys);
  });

  const activeRange = $derived(summary?.range ?? range);
  const retentionDays = $derived(summary?.retention_days ?? 30);
  const totalTokens = $derived(summary?.total_tokens ?? 0);
  const inputTokens = $derived(summary?.input_tokens ?? 0);
  const cachedTokens = $derived(summary?.cached_input_tokens ?? 0);
  const outputTokens = $derived(summary?.output_tokens ?? 0);
  const turns = $derived(summary?.turns ?? 0);
  const successTurns = $derived(summary?.success_turns ?? 0);
  const costUsd = $derived(summary?.cost_usd ?? 0);
  const avgDurationMs = $derived(summary?.avg_duration_ms ?? null);
  const localRatio = $derived(summary?.local_turn_ratio ?? 0);

  const cacheHitRate = $derived(formatCacheHitRate(inputTokens, cachedTokens));
  const successRate = $derived(formatSuccessRatePct(turns, successTurns));
  const localPct = $derived(formatLocalRatioPct(localRatio));

  const flatRows = $derived(
    flattenTelemetryBuckets(summary?.buckets ?? [], collapsedKeys).map((row) => ({
      ...row,
      isLocal: isLocalBucket(row.bucket),
    })),
  );

  function toggleRow(rowKey: string): void {
    const next = new Set(collapsedKeys);
    if (next.has(rowKey)) {
      next.delete(rowKey);
    } else {
      next.add(rowKey);
    }
    collapsedKeys = next;
  }

  function isLocalBucket(bucket: TelemetryUsageBucket): boolean {
    return bucket.lane === 'local' || bucket.cost_usd <= 0;
  }

  function laneBadgeClass(lane: TelemetryUsageBucket['lane']): string {
    if (lane === 'local') {
      return 'border-emerald-500/45 bg-emerald-500/15 text-emerald-700 dark:text-emerald-300';
    }
    if (lane === 'cloud') {
      return 'border-sky-500/45 bg-sky-500/15 text-sky-700 dark:text-sky-300';
    }
    return 'border-violet-500/45 bg-violet-500/15 text-violet-700 dark:text-violet-300';
  }
</script>

<div class="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-xs dark:border-slate-800 dark:bg-slate-900/80">
  <!-- Header Row -->
  <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200/90 px-4 py-3 dark:border-slate-800">
    <div class="flex flex-wrap items-center gap-2">
      <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
        Total MyPAI Usage
      </h2>
      <span class="rounded-md border border-slate-200 bg-slate-100 px-2 py-0.5 font-mono text-[10px] text-slate-600 dark:border-slate-700/80 dark:bg-slate-800/80 dark:text-slate-400">
        GET /ui/telemetry/summary · {retentionDays}d PG retention
      </span>
      {#if loading}
        <span class="text-[11px] text-slate-500 dark:text-slate-400">Updating…</span>
      {/if}
    </div>

    <div class="flex flex-wrap items-center gap-2">
      <!-- 24h | 7d | 30d Segmented Switch -->
      <div
        role="group"
        aria-label="Usage summary time range"
        class="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs dark:border-slate-800 dark:bg-slate-950"
      >
        {#each TELEMETRY_SUMMARY_RANGES as opt (opt)}
          <button
            type="button"
            onclick={() => onRangeChange?.(opt)}
            aria-pressed={activeRange === opt}
            class="rounded-md px-2.5 py-0.5 font-medium transition {activeRange === opt
              ? 'bg-sky-600 text-white'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            {opt}
          </button>
        {/each}
      </div>

      <button
        type="button"
        onclick={() => (breakdownOpen = !breakdownOpen)}
        aria-expanded={breakdownOpen}
        class="rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300 dark:hover:bg-slate-800"
      >
        {breakdownOpen ? 'Hide Breakdown ▲' : 'Show Breakdown ▾'}
      </button>
    </div>
  </div>

  {#if error}
    <div class="p-4 text-xs text-rose-700 dark:text-rose-200" role="alert">
      {error}
    </div>
  {:else}
    <!-- 4 KPI Cards -->
    <div class="grid grid-cols-1 gap-3 p-4 sm:grid-cols-2 lg:grid-cols-4">
      <div class="rounded-xl border border-slate-200 bg-slate-50/80 p-3.5 dark:border-slate-800 dark:bg-slate-950/60">
        <div class="text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
          Total Tokens ({activeRange.toUpperCase()})
        </div>
        <div class="mt-1 font-mono text-xl font-semibold tabular-nums text-slate-900 dark:text-slate-50">
          {fmtCompactNumber(totalTokens)}
        </div>
        <div class="mt-0.5 font-mono text-[11px] text-slate-600 dark:text-slate-400">
          {fmtCompactNumber(inputTokens)} in · {fmtCompactNumber(outputTokens)} out
        </div>
      </div>

      <div class="rounded-xl border border-emerald-500/45 bg-emerald-500/10 p-3.5 dark:border-emerald-500/45 dark:bg-emerald-950/30">
        <div class="text-[10px] font-semibold tracking-wider text-emerald-800 uppercase dark:text-emerald-300">
          Cache Read
        </div>
        <div class="mt-1 font-mono text-xl font-semibold tabular-nums text-emerald-700 dark:text-emerald-300">
          {fmtCompactNumber(cachedTokens)}
        </div>
        <div class="mt-0.5 text-[11px] text-emerald-800/85 dark:text-emerald-200/85">
          {cacheHitRate} cache hit rate
        </div>
      </div>

      <div class="rounded-xl border border-sky-500/40 bg-sky-500/5 p-3.5 dark:border-sky-500/35 dark:bg-sky-950/25">
        <div class="text-[10px] font-semibold tracking-wider text-sky-800 uppercase dark:text-sky-300">
          Total Turns
        </div>
        <div class="mt-1 font-mono text-xl font-semibold tabular-nums text-sky-700 dark:text-sky-300">
          {turns.toLocaleString()}
        </div>
        <div class="mt-0.5 text-[11px] text-slate-600 dark:text-slate-400">
          avg {avgDurationMs !== null ? fmtDuration(avgDurationMs / 1000) : '—'} · {successRate} success
        </div>
      </div>

      <div class="rounded-xl border border-amber-500/50 bg-amber-500/10 p-3.5 dark:border-amber-400/45 dark:bg-amber-950/30">
        <div class="text-[10px] font-semibold tracking-wider text-amber-800 uppercase dark:text-amber-300">
          Est. Cloud Cost
        </div>
        <div class="mt-1 font-mono text-xl font-semibold tabular-nums text-amber-800 dark:text-amber-300">
          {costUsd > 0 ? fmtCostUsd(costUsd) : '$0.00'}
        </div>
        <div class="mt-0.5 text-[11px] text-amber-900/80 dark:text-amber-200/85">
          {localPct} local turns ($0.00)
        </div>
      </div>
    </div>

    <!-- Collapsible Hierarchical Harness -> Model -> Agent Table -->
    {#if breakdownOpen}
      <div class="thin-scroll overflow-x-auto border-t border-slate-200 dark:border-slate-800">
        <div class="grid min-w-[780px] grid-cols-[minmax(250px,1.9fr)_72px_84px_84px_84px_84px_76px_88px] items-center gap-x-2 border-b border-slate-200 bg-slate-50 px-4 py-2 text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:border-slate-800 dark:bg-slate-950/70 dark:text-slate-400">
          <div>Harness / Model / Agent</div>
          <div class="text-right">Turns</div>
          <div class="text-right">In</div>
          <div class="text-right">Cached</div>
          <div class="text-right">Out</div>
          <div class="text-right">Total</div>
          <div class="text-right">Avg Dur</div>
          <div class="text-right">Est. Cost</div>
        </div>

        {#if flatRows.length === 0}
          <p class="py-6 text-center text-xs text-slate-500 dark:text-slate-400">
            No usage telemetry recorded in the selected {activeRange} window.
          </p>
        {:else}
          <div class="divide-y divide-slate-200/70 dark:divide-slate-800/60">
            {#each flatRows as row (row.rowKey)}
              <div
                class="grid min-w-[780px] grid-cols-[minmax(250px,1.9fr)_72px_84px_84px_84px_84px_76px_88px] items-center gap-x-2 px-4 py-2 text-xs transition {row.depth === 0
                  ? 'bg-slate-100/70 font-semibold dark:bg-slate-900/90'
                  : row.depth === 1
                    ? 'bg-white dark:bg-slate-950/40'
                    : 'bg-white/70 text-[11px] dark:bg-slate-950/20'} hover:bg-sky-500/5"
              >
                <div class="flex min-w-0 items-center gap-1.5">
                  {#if row.depth === 0}
                    {#if row.hasChildren}
                      <button
                        type="button"
                        onclick={() => toggleRow(row.rowKey)}
                        aria-expanded={row.isExpanded}
                        class="inline-flex min-w-0 items-center gap-1.5 text-left text-sky-700 hover:underline dark:text-sky-300"
                      >
                        <span class="w-3 shrink-0 text-[10px]">{row.isExpanded ? '▾' : '▸'}</span>
                        <span class="truncate font-mono">{row.bucket.label}</span>
                      </button>
                    {:else}
                      <span class="w-3 shrink-0"></span>
                      <span class="truncate font-mono text-sky-700 dark:text-sky-300">{row.bucket.label}</span>
                    {/if}
                    {#if row.bucket.lane}
                      <span class="shrink-0 rounded-full border px-1.5 py-0.2 text-[9px] font-semibold uppercase {laneBadgeClass(row.bucket.lane)}">
                        {row.bucket.lane}
                      </span>
                    {/if}
                  {:else if row.depth === 1}
                    <span class="pl-2 font-mono text-slate-400" aria-hidden="true">
                      {row.isLastChild ? '└─' : '├─'}
                    </span>
                    {#if row.hasChildren}
                      <button
                        type="button"
                        onclick={() => toggleRow(row.rowKey)}
                        aria-expanded={row.isExpanded}
                        class="inline-flex min-w-0 items-center gap-1 text-left font-mono font-medium text-slate-800 hover:text-sky-700 dark:text-slate-200 dark:hover:text-sky-300"
                      >
                        <span class="truncate">{row.bucket.label}</span>
                        <span class="text-[10px] text-slate-400">{row.isExpanded ? '▾' : '▸'}</span>
                      </button>
                    {:else}
                      <span class="truncate font-mono font-medium text-slate-800 dark:text-slate-200">
                        {row.bucket.label}
                      </span>
                    {/if}
                  {:else}
                    <span class="pl-6 font-mono text-slate-400" aria-hidden="true">
                      {row.isLastChild ? '└─' : '├─'}
                    </span>
                    <span class="truncate font-mono text-slate-700 dark:text-slate-300" title={row.bucket.label}>
                      {row.bucket.label}
                    </span>
                  {/if}
                </div>

                <div class="text-right font-mono tabular-nums text-slate-800 dark:text-slate-200">
                  {row.bucket.turns.toLocaleString()}
                </div>
                <div class="text-right font-mono tabular-nums text-slate-700 dark:text-slate-300">
                  {fmtCompactNumber(row.bucket.input_tokens)}
                </div>
                <div class="text-right font-mono tabular-nums text-emerald-700 dark:text-emerald-300">
                  {fmtCompactNumber(row.bucket.cached_input_tokens)}
                </div>
                <div class="text-right font-mono tabular-nums text-slate-700 dark:text-slate-300">
                  {fmtCompactNumber(row.bucket.output_tokens)}
                </div>
                <div class="text-right font-mono font-semibold tabular-nums text-slate-900 dark:text-slate-100">
                  {fmtCompactNumber(row.bucket.total_tokens)}
                </div>
                <div class="text-right font-mono tabular-nums text-slate-600 dark:text-slate-400">
                  {row.bucket.avg_duration_ms !== null ? fmtDuration(row.bucket.avg_duration_ms / 1000) : '—'}
                </div>
                <div
                  class="text-right font-mono tabular-nums {row.isLocal
                    ? 'text-emerald-700 dark:text-emerald-400'
                    : 'text-amber-700 dark:text-amber-300'}"
                >
                  {row.isLocal ? 'local' : fmtCostUsd(row.bucket.cost_usd)}
                </div>
              </div>
            {/each}
          </div>
        {/if}
      </div>
    {/if}
  {/if}
</div>
