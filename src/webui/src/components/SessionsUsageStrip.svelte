<script lang="ts">
  import { untrack } from 'svelte';
  import { fmtCompactNumber, fmtCostUsd, fmtDuration } from '../lib/format';
  import {
    TELEMETRY_SUMMARY_RANGES,
    flattenTelemetryBuckets,
    formatCacheHitRate,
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
  const totalTokens = $derived(summary?.total_tokens ?? summary?.totals?.total_tokens ?? 0);
  const inputTokens = $derived(summary?.input_tokens ?? summary?.totals?.input_tokens ?? 0);
  const cachedTokens = $derived(summary?.cached_input_tokens ?? summary?.totals?.cached_input_tokens ?? 0);
  const turns = $derived(summary?.turns ?? summary?.totals?.turns ?? 0);
  const costUsd = $derived(summary?.cost_usd ?? summary?.totals?.cost_usd ?? 0);
  const apiEquivUsd = $derived(summary?.api_equiv_usd ?? summary?.totals?.api_equiv_usd ?? null);
  const pricingMeta = $derived(summary?.pricing_meta ?? null);
  const unmappedModels = $derived(pricingMeta?.unmapped_models ?? []);
  const showPricingWarning = $derived(
    Boolean(pricingMeta && (pricingMeta.stale || unmappedModels.length > 0)),
  );

  const cacheHitRate = $derived(formatCacheHitRate(inputTokens, cachedTokens));

  const flatRows = $derived(
    flattenTelemetryBuckets(summary?.buckets ?? [], collapsedKeys).map((row) => ({
      ...row,
      isUnreported: isUnreportedLabel(row.bucket.label),
      isHook: isHookLabel(row.bucket.label),
      actualKind: resolveActualCostKind(row.bucket),
      actualCostFormatted: formatActualCost(row.bucket),
      costClass: bucketCostClass(row.bucket),
      estApiLabel: formatEstApiUsd(row.bucket.api_equiv_usd),
    })),
  );

  const breakdownButtonLabel = $derived.by(() => {
    if (breakdownMode === 'closed') return 'Breakdown ▸';
    if (breakdownMode === 'top') return 'Harnesses ▾';
    return 'All ▾';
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
    if (next.has(rowKey)) next.delete(rowKey);
    else next.add(rowKey);
    collapsedKeys = next;
  }

  function isUnreportedLabel(label: string): boolean {
    const norm = String(label ?? '').trim().toLowerCase();
    return norm === '(unreported)' || norm === 'unreported';
  }

  function isHookLabel(label: string): boolean {
    return String(label ?? '').trim().toLowerCase().startsWith('hook:');
  }

  function formatUsdCompact(val: number): string {
    if (!Number.isFinite(val) || val <= 0) return '$0';
    if (val < 0.01) return `$${val.toFixed(4)}`;
    return `$${val.toFixed(2)}`;
  }

  function formatEstApiUsd(val: number | null | undefined): string {
    if (val === null || val === undefined || !Number.isFinite(val)) return '—';
    if (val <= 0) return '$0';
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
    if (bucket.lane === 'local') return '$0';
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

<div
  data-testid="sessions-usage-bar"
  class="shrink-0 overflow-hidden border-b border-slate-200 bg-slate-50/75 dark:border-slate-800 dark:bg-slate-950/60"
>
  <!-- Ultra-Compact 1-Line Usage KPI Bar (Zero Endpoint/Filename Noise) -->
  <div class="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs">
    <div class="flex flex-wrap items-center gap-2.5">
      <div
        role="group"
        aria-label="Usage summary time range"
        class="inline-flex rounded-md border border-slate-200 bg-white p-0.5 text-[11px] dark:border-slate-800 dark:bg-slate-900"
      >
        {#each TELEMETRY_SUMMARY_RANGES as opt (opt)}
          <button
            type="button"
            onclick={() => onRangeChange?.(opt)}
            aria-pressed={activeRange === opt}
            class="rounded px-2 py-0.5 font-medium transition {activeRange === opt
              ? 'bg-sky-600 text-white'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            {opt}
          </button>
        {/each}
      </div>

      {#if error}
        <span role="alert" class="text-[11px] text-rose-700 dark:text-rose-300">{error}</span>
      {:else}
        <span class="font-mono text-[11px] font-semibold tabular-nums text-slate-900 dark:text-slate-100">
          {fmtCompactNumber(totalTokens)} tok
        </span>
        <span class="font-mono text-[11px] tabular-nums text-emerald-700 dark:text-emerald-300">
          {cacheHitRate} cache
        </span>
        <span class="font-mono text-[11px] tabular-nums text-sky-700 dark:text-sky-300">
          {turns.toLocaleString()} turns
        </span>
        <span
          class="font-mono text-[11px] font-semibold tabular-nums text-amber-700 dark:text-amber-300"
          title="Estimated API equivalent (actual spend in parentheses)"
        >
          {apiEquivUsd !== null ? formatUsdCompact(apiEquivUsd) : formatUsdCompact(costUsd)} eq ({formatUsdCompact(costUsd)})
        </span>
      {/if}

      {#if loading}
        <span class="text-[10px] text-slate-500">Updating…</span>
      {/if}
    </div>

    <div class="flex items-center gap-1.5">
      {#if showPricingWarning}
        <span
          role="status"
          title={unmappedModels.length > 0 ? `Unmapped models: ${unmappedModels.join(', ')}` : 'Pricing table stale'}
          class="inline-flex items-center gap-1 rounded-full border border-amber-500/50 bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-800 dark:text-amber-200"
        >
          <span aria-hidden="true">⚠</span>
          <span>{warningPillLabel}</span>
        </span>
      {/if}

      <button
        type="button"
        onclick={cycleBreakdownMode}
        aria-expanded={breakdownOpen}
        title="Cycle breakdown: Closed → Harnesses → All"
        class="rounded-md border border-slate-300 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
      >
        {breakdownButtonLabel}
      </button>
    </div>
  </div>

  <!-- Collapsible Responsive Harness -> Model -> Agent Drawer -->
  {#if breakdownOpen}
    <div class="thin-scroll max-h-60 overflow-y-auto border-t border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/90">
      <div class="sticky top-0 z-10 grid grid-cols-[minmax(140px,1.8fr)_46px_64px_54px_62px_58px] items-center gap-x-2 border-b border-slate-200 bg-slate-50 px-3 py-1.5 text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:border-slate-800 dark:bg-slate-950/95 dark:text-slate-400">
        <div>Harness / Model / Agent</div>
        <div class="text-right">Turns</div>
        <div class="text-right">Tokens</div>
        <div class="text-right">Avg</div>
        <div class="text-right">Actual</div>
        <div class="text-right">Est. API</div>
      </div>

      {#if flatRows.length === 0}
        <p class="py-4 text-center text-xs text-slate-500 dark:text-slate-400">
          No usage recorded in the {activeRange} window.
        </p>
      {:else}
        <div class="divide-y divide-slate-200/70 dark:divide-slate-800/60">
          {#each flatRows as row (row.rowKey)}
            <div
              class="grid grid-cols-[minmax(140px,1.8fr)_46px_64px_54px_62px_58px] items-center gap-x-2 px-3 py-1.5 text-[11px] {row.depth === 0
                ? 'bg-slate-50/80 font-semibold dark:bg-slate-900'
                : row.depth === 1
                  ? 'bg-white dark:bg-slate-950/40'
                  : 'bg-white/70 text-[10px] dark:bg-slate-950/20'}"
            >
              <div class="flex min-w-0 items-center gap-1">
                {#if row.depth === 0}
                  {#if row.hasChildren}
                    <button
                      type="button"
                      onclick={() => toggleRow(row.rowKey)}
                      aria-expanded={row.isExpanded}
                      class="inline-flex min-w-0 items-center gap-1 text-left text-sky-700 hover:underline dark:text-sky-300"
                    >
                      <span class="w-3 shrink-0 text-[10px]">{row.isExpanded ? '▾' : '▸'}</span>
                      <span class="truncate font-mono">{row.bucket.label}</span>
                    </button>
                  {:else}
                    <span class="truncate font-mono text-sky-700 dark:text-sky-300">{row.bucket.label}</span>
                  {/if}
                  {#if row.bucket.lane}
                    <span class="shrink-0 rounded border px-1 py-0 text-[9px] font-semibold uppercase {laneBadgeClass(row.bucket.lane)}">
                      {row.bucket.lane}
                    </span>
                  {/if}
                {:else if row.depth === 1}
                  <span class="pl-2 font-mono text-slate-400" aria-hidden="true">
                    {row.isLastChild ? '└' : '├'}
                  </span>
                  {#if row.hasChildren}
                    <button
                      type="button"
                      onclick={() => toggleRow(row.rowKey)}
                      aria-expanded={row.isExpanded}
                      class="inline-flex min-w-0 items-center gap-1 text-left font-mono"
                    >
                      <span class="truncate {row.isUnreported ? 'italic text-slate-500' : 'text-slate-800 dark:text-slate-200'}">
                        {row.bucket.label}
                      </span>
                      <span class="text-[10px] text-slate-400">{row.isExpanded ? '▾' : '▸'}</span>
                    </button>
                  {:else}
                    <span class="truncate font-mono {row.isUnreported ? 'italic text-slate-500' : 'text-slate-800 dark:text-slate-200'}">
                      {row.bucket.label}
                    </span>
                  {/if}
                {:else}
                  <span class="pl-4 font-mono text-slate-400" aria-hidden="true">
                    {row.isLastChild ? '└' : '├'}
                  </span>
                  <span
                    class="truncate font-mono {row.isUnreported
                      ? 'italic text-slate-500'
                      : row.isHook
                        ? 'text-emerald-700 dark:text-emerald-300'
                        : 'text-slate-700 dark:text-slate-300'}"
                    title={row.bucket.label}
                  >
                    {row.bucket.label}
                  </span>
                {/if}
              </div>

              <div class="text-right font-mono tabular-nums text-slate-700 dark:text-slate-300">
                {row.bucket.turns}
              </div>
              <div class="text-right font-mono tabular-nums font-medium text-slate-900 dark:text-slate-100">
                {fmtCompactNumber(row.bucket.total_tokens)}
              </div>
              <div class="text-right font-mono tabular-nums text-slate-500 dark:text-slate-400">
                {row.bucket.avg_duration_ms !== null ? fmtDuration(row.bucket.avg_duration_ms / 1000) : '—'}
              </div>
              <div class="text-right font-mono tabular-nums {row.costClass}">
                {#if row.actualKind === 'plan'}
                  <span>plan</span>
                {:else if row.actualKind === 'local'}
                  <span>local</span>
                {:else}
                  {row.actualCostFormatted}
                {/if}
              </div>
              <div class="text-right font-mono tabular-nums text-amber-700 dark:text-amber-300">
                {row.estApiLabel}
              </div>
            </div>
          {/each}
        </div>
      {/if}
    </div>
  {/if}
</div>
