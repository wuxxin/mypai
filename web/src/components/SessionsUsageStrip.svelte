<script lang="ts">
  import { untrack } from 'svelte';
  import { fmtCompactNumber, fmtCostUsd, fmtDuration } from '../lib/format';
  import {
    TELEMETRY_SUMMARY_RANGES,
    flattenTelemetryBuckets,
    formatCacheHitRate,
    formatSuccessRatePct,
  } from '../lib/telemetry';
  import type {
    TelemetrySummaryRange,
    TelemetrySummaryResponse,
    TelemetryUsageBucket,
  } from '../lib/types';

  export type UsageBreakdownMode = 'closed' | 'top' | 'all';

  interface Props {
    summary?: TelemetrySummaryResponse | null;
    range?: TelemetrySummaryRange;
    loading?: boolean;
    error?: string | null;
    initialBreakdownMode?: UsageBreakdownMode;
    initialBreakdownOpen?: boolean;
    initialCollapsedKeys?: string[];
    onRangeChange?: (range: TelemetrySummaryRange) => void;
  }

  let {
    summary = null,
    range = '7d',
    loading = false,
    error = null,
    initialBreakdownMode,
    initialBreakdownOpen,
    initialCollapsedKeys = [],
    onRangeChange,
  }: Props = $props();

  function resolveInitialMode(): UsageBreakdownMode {
    if (initialBreakdownMode) return initialBreakdownMode;
    if (initialBreakdownOpen === true) return 'all';
    return 'closed';
  }

  function collectParentKeys(buckets: readonly TelemetryUsageBucket[]): string[] {
    const keys: string[] = [];
    for (const h of buckets) {
      keys.push(h.key);
      for (const m of h.children ?? []) {
        keys.push(`${h.key}::${m.key}`);
      }
    }
    return keys;
  }

  let breakdownMode = $state<UsageBreakdownMode>(untrack(() => resolveInitialMode()));
  let collapsedKeys = $state<Set<string>>(
    untrack(() => {
      const initMode = resolveInitialMode();
      if (initialCollapsedKeys.length > 0) return new Set(initialCollapsedKeys);
      if (initMode === 'top') return new Set(collectParentKeys(summary?.buckets ?? []));
      return new Set();
    }),
  );

  const breakdownOpen = $derived(breakdownMode !== 'closed');

  const activeRange = $derived(summary?.range ?? range);
  const retentionDays = $derived(summary?.retention_days ?? 30);
  const totalTokens = $derived(summary?.total_tokens ?? summary?.totals?.total_tokens ?? 0);
  const inputTokens = $derived(summary?.input_tokens ?? summary?.totals?.input_tokens ?? 0);
  const cachedTokens = $derived(summary?.cached_input_tokens ?? summary?.totals?.cached_input_tokens ?? 0);
  const outputTokens = $derived(summary?.output_tokens ?? summary?.totals?.output_tokens ?? 0);
  const turns = $derived(summary?.turns ?? summary?.totals?.turns ?? 0);
  const successTurns = $derived(summary?.success_turns ?? 0);
  const costUsd = $derived(summary?.cost_usd ?? summary?.totals?.cost_usd ?? 0);
  const apiEquivUsd = $derived(summary?.api_equiv_usd ?? summary?.totals?.api_equiv_usd ?? null);
  const pricingMeta = $derived(summary?.pricing_meta ?? null);
  const unmappedModels = $derived(pricingMeta?.unmapped_models ?? []);
  const showPricingWarning = $derived(
    Boolean(pricingMeta && (pricingMeta.stale || unmappedModels.length > 0)),
  );
  const avgDurationMs = $derived(summary?.avg_duration_ms ?? null);

  const cloudApiEquiv = $derived.by(() => {
    const laneList = summary?.by_lane;
    if (Array.isArray(laneList) && laneList.length > 0) {
      const cloud = laneList.find((b) => String(b.lane ?? b.key).toLowerCase() === 'cloud');
      if (typeof cloud?.api_equiv_usd === 'number') return cloud.api_equiv_usd;
    }
    let sum = 0;
    let found = false;
    for (const b of summary?.buckets ?? []) {
      if (b.lane === 'cloud' && typeof b.api_equiv_usd === 'number') {
        sum += b.api_equiv_usd;
        found = true;
      }
    }
    return found ? sum : null;
  });

  const localApiEquiv = $derived.by(() => {
    const laneList = summary?.by_lane;
    if (Array.isArray(laneList) && laneList.length > 0) {
      const local = laneList.find((b) => String(b.lane ?? b.key).toLowerCase() === 'local');
      if (typeof local?.api_equiv_usd === 'number') return local.api_equiv_usd;
    }
    let sum = 0;
    let found = false;
    for (const b of summary?.buckets ?? []) {
      if (b.lane === 'local' && typeof b.api_equiv_usd === 'number') {
        sum += b.api_equiv_usd;
        found = true;
      }
    }
    return found ? sum : null;
  });

  const cacheHitRate = $derived(formatCacheHitRate(inputTokens, cachedTokens));
  const successRate = $derived(formatSuccessRatePct(turns, successTurns));

  const flatRows = $derived(
    flattenTelemetryBuckets(summary?.buckets ?? [], collapsedKeys).map((row) => ({
      ...row,
      isLocal: row.bucket.lane === 'local',
      isUnreported: isUnreportedLabel(row.bucket.label),
      isHook: isHookLabel(row.bucket.label),
      actualKind: resolveActualCostKind(row.bucket),
      actualCostFormatted: formatActualCost(row.bucket),
      costClass: bucketCostClass(row.bucket),
      estApiLabel: formatEstApiUsd(row.bucket.api_equiv_usd),
    })),
  );

  const breakdownButtonLabel = $derived.by(() => {
    if (breakdownMode === 'closed') return 'Breakdown: Closed ▸';
    if (breakdownMode === 'top') return 'Breakdown: Harnesses Only ▾';
    return 'Breakdown: All Expanded ▾';
  });

  function cycleBreakdownMode(): void {
    if (breakdownMode === 'closed') {
      breakdownMode = 'top';
      collapsedKeys = new Set(collectParentKeys(summary?.buckets ?? []));
    } else if (breakdownMode === 'top') {
      breakdownMode = 'all';
      collapsedKeys = new Set();
    } else {
      breakdownMode = 'closed';
    }
  }

  function toggleRow(rowKey: string): void {
    const next = new Set(collapsedKeys);
    if (next.has(rowKey)) {
      next.delete(rowKey);
    } else {
      next.add(rowKey);
    }
    collapsedKeys = next;
  }

  function isUnreportedLabel(label: string): boolean {
    const norm = String(label ?? '').trim().toLowerCase();
    return norm === '(unreported)' || norm === 'unreported';
  }

  function isHookLabel(label: string): boolean {
    return String(label ?? '').trim().toLowerCase().startsWith('hook:');
  }

  function formatUsdFixed(val: number): string {
    if (!Number.isFinite(val) || val <= 0) return '$0.00';
    if (val < 0.01) return `$${val.toFixed(4)}`;
    return `$${val.toFixed(2)}`;
  }

  function formatEstApiUsd(val: number | null | undefined): string {
    if (val === null || val === undefined || !Number.isFinite(val)) return '—';
    if (val <= 0) return '$0.00';
    if (val < 0.01) return `$${val.toFixed(4)}`;
    return `$${val.toFixed(2)}`;
  }

  function resolveActualCostKind(bucket: TelemetryUsageBucket): 'local' | 'metered' | 'plan' | 'none' {
    if (bucket.lane === 'local') return 'local';
    if (bucket.cost_usd > 0) return 'metered';
    if (bucket.lane === 'cloud' || bucket.lane === 'mixed') return 'plan';
    return 'none';
  }

  function formatActualCost(bucket: TelemetryUsageBucket): string {
    if (bucket.cost_usd > 0) return fmtCostUsd(bucket.cost_usd);
    if (bucket.lane === 'local') return '$0.00';
    if (bucket.lane === 'cloud' || bucket.lane === 'mixed') return '$0';
    return '—';
  }

  function bucketCostClass(bucket: TelemetryUsageBucket): string {
    if (bucket.lane === 'local') return 'text-emerald-700 dark:text-emerald-400';
    if (bucket.cost_usd > 0) return 'text-amber-700 dark:text-amber-300';
    if (bucket.lane === 'cloud' || bucket.lane === 'mixed') {
      return 'text-sky-700 dark:text-sky-300';
    }
    return 'text-slate-500 dark:text-slate-400';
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

  const warningPillLabel = $derived.by(() => {
    if (!pricingMeta) return '';
    const parts: string[] = [];
    if (pricingMeta.stale) {
      parts.push(`pricing stale (>${pricingMeta.stale_after_days}d)`);
    }
    if (unmappedModels.length > 0) {
      const shown = unmappedModels.slice(0, 2).join(', ');
      const more = unmappedModels.length > 2 ? ` +${unmappedModels.length - 2}` : '';
      parts.push(
        `${unmappedModels.length} unmapped model${unmappedModels.length === 1 ? '' : 's'}: ${shown}${more}`,
      );
    }
    return parts.join(' · ');
  });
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
      {#if pricingMeta}
        <span class="rounded-md border border-slate-200 bg-slate-100 px-2 py-0.5 font-mono text-[10px] text-slate-600 dark:border-slate-700/80 dark:bg-slate-800/80 dark:text-slate-400">
          SSOT pricing.yml{pricingMeta.updated_at ? ` · ${pricingMeta.updated_at}` : ''}
        </span>
      {/if}
      {#if showPricingWarning}
        <span
          role="status"
          title={unmappedModels.length > 0 ? `Unmapped models: ${unmappedModels.join(', ')}` : 'Pricing table is past its staleness threshold'}
          class="inline-flex items-center gap-1 rounded-full border border-amber-500/50 bg-amber-500/15 px-2.5 py-0.5 text-[10px] font-semibold text-amber-800 dark:border-amber-400/50 dark:bg-amber-500/15 dark:text-amber-200"
        >
          <span aria-hidden="true">⚠</span>
          <span>{warningPillLabel}</span>
        </span>
      {/if}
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
          Estimated API Price
        </div>
        <div class="mt-1 font-mono text-xl font-semibold tabular-nums text-amber-800 dark:text-amber-300">
          {apiEquivUsd !== null ? formatUsdFixed(apiEquivUsd) : formatUsdFixed(costUsd)}
        </div>
        <div class="mt-0.5 text-[11px] text-amber-900/85 dark:text-amber-200/85">
          {formatUsdFixed(costUsd)} actual spend{#if cloudApiEquiv !== null || localApiEquiv !== null}{' '}· {formatUsdFixed(cloudApiEquiv ?? 0)} cloud + {formatUsdFixed(localApiEquiv ?? 0)} local ref{/if}
        </div>
      </div>
    </div>

    <!-- Tri-State Breakdown Bar (directly adjacent to the breakdown table) -->
    <div class="flex flex-wrap items-center justify-between gap-2 border-t border-slate-200 bg-slate-50/70 px-4 py-2 dark:border-slate-800 dark:bg-slate-950/50">
      <button
        type="button"
        onclick={cycleBreakdownMode}
        aria-expanded={breakdownOpen}
        title="Click to cycle: Closed → Harnesses Only → All Expanded"
        class="inline-flex items-center gap-2 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-[11px] font-semibold text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
      >
        <span>{breakdownButtonLabel}</span>
      </button>
      <span class="text-[11px] text-slate-500 dark:text-slate-400">
        {(summary?.buckets ?? []).length} harnesses · click to cycle (closed → top level → all)
      </span>
    </div>

    <!-- Collapsible Hierarchical Harness -> Model -> Agent Table -->
    {#if breakdownOpen}
      <div class="thin-scroll max-h-[380px] overflow-auto border-t border-slate-200 dark:border-slate-800">
        <div class="sticky top-0 z-10 grid min-w-[880px] grid-cols-[minmax(250px,1.9fr)_68px_78px_78px_78px_78px_72px_96px_88px] items-center gap-x-2 border-b border-slate-200 bg-slate-50 px-4 py-2 text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:border-slate-800 dark:bg-slate-950/95 dark:text-slate-400">
          <div>Harness / Model / Agent</div>
          <div class="text-right">Turns</div>
          <div class="text-right">In</div>
          <div class="text-right">Cached</div>
          <div class="text-right">Out</div>
          <div class="text-right">Total</div>
          <div class="text-right">Avg Dur</div>
          <div class="text-right">Actual</div>
          <div class="text-right">Est. API</div>
        </div>

        {#if flatRows.length === 0}
          <p class="py-6 text-center text-xs text-slate-500 dark:text-slate-400">
            No usage telemetry recorded in the selected {activeRange} window.
          </p>
        {:else}
          <div class="divide-y divide-slate-200/70 dark:divide-slate-800/60">
            {#each flatRows as row (row.rowKey)}
              <div
                class="grid min-w-[880px] grid-cols-[minmax(250px,1.9fr)_68px_78px_78px_78px_78px_72px_96px_88px] items-center gap-x-2 px-4 py-2 text-xs transition {row.depth === 0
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
                        class="inline-flex min-w-0 items-center gap-1 text-left font-mono font-medium {row.isUnreported
                          ? 'text-slate-500 dark:text-slate-400'
                          : 'text-slate-800 hover:text-sky-700 dark:text-slate-200 dark:hover:text-sky-300'}"
                      >
                        {#if row.isUnreported}
                          <span class="rounded border border-slate-300/80 bg-slate-200/70 px-1.5 py-0.2 text-[10px] italic text-slate-500 dark:border-slate-700 dark:bg-slate-800/80 dark:text-slate-400">
                            (unreported)
                          </span>
                        {:else}
                          <span class="truncate">{row.bucket.label}</span>
                        {/if}
                        <span class="text-[10px] text-slate-400">{row.isExpanded ? '▾' : '▸'}</span>
                      </button>
                    {:else if row.isUnreported}
                      <span
                        title="Historical turn recorded without a reported model ID"
                        class="rounded border border-slate-300/80 bg-slate-200/70 px-1.5 py-0.2 font-mono text-[10px] italic text-slate-500 dark:border-slate-700 dark:bg-slate-800/80 dark:text-slate-400"
                      >
                        (unreported)
                      </span>
                    {:else}
                      <span class="truncate font-mono font-medium text-slate-800 dark:text-slate-200">
                        {row.bucket.label}
                      </span>
                    {/if}
                  {:else}
                    <span class="pl-6 font-mono text-slate-400" aria-hidden="true">
                      {row.isLastChild ? '└─' : '├─'}
                    </span>
                    {#if row.isUnreported}
                      <span
                        class="rounded border border-slate-300/80 bg-slate-200/70 px-1.5 py-0.2 font-mono text-[10px] italic text-slate-500 dark:border-slate-700 dark:bg-slate-800/80 dark:text-slate-400"
                      >
                        (unreported)
                      </span>
                    {:else}
                      <span
                        class="truncate font-mono {row.isHook
                          ? 'text-emerald-700 dark:text-emerald-300'
                          : 'text-slate-700 dark:text-slate-300'}"
                        title={row.bucket.label}
                      >
                        {row.bucket.label}
                      </span>
                    {/if}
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
                  class="text-right font-mono tabular-nums {row.costClass}"
                  title={row.actualKind === 'plan'
                    ? 'Cloud subscription / quota (no metered API bill)'
                    : row.actualKind === 'local'
                      ? 'Local inference ($0.00 actual spend)'
                      : undefined}
                >
                  {#if row.actualKind === 'plan'}
                    <span>plan</span>
                    <span class="ml-0.5 text-[10px] opacity-75">({row.actualCostFormatted})</span>
                  {:else if row.actualKind === 'local'}
                    <span>local</span>
                    <span class="ml-0.5 text-[10px] opacity-75">({row.actualCostFormatted})</span>
                  {:else}
                    {row.actualCostFormatted}
                  {/if}
                </div>
                <div
                  class="text-right font-mono tabular-nums {row.bucket.api_equiv_usd !== undefined && row.bucket.api_equiv_usd > 0
                    ? 'text-amber-700 dark:text-amber-300'
                    : 'text-slate-500 dark:text-slate-400'}"
                >
                  {row.estApiLabel}
                </div>
              </div>
            {/each}
          </div>
        {/if}
      </div>
    {/if}
  {/if}
</div>
