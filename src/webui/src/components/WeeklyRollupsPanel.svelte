<script lang="ts">
  import { untrack } from 'svelte';
  import { ApiError } from '../lib/api';
  import { fmtCompactNumber } from '../lib/format';
  import {
    WEEKLY_HORIZONS,
    buildGatewayChartInputs,
    buildGatewayDiffRows,
    buildRouterChartInputs,
    buildRouterDiffRows,
    computeDeltaPct,
    computeDeltaPp,
    computeStackedBarLayout,
    fetchWeeklyRollups,
    findYoYWeekKey,
    formatIsoWeekRange,
    formatIsoWeekShort,
    resolveDefaultComparePair,
    type GatewayChartMetric,
    type GatewayGroupBy,
    type RouterChartMetric,
    type RouterGroupBy,
    type WeeklyHorizon,
    type WeeklyRollupsResponse,
  } from '../lib/weekly';

  interface Props {
    fullscreen?: boolean;
    initialData?: WeeklyRollupsResponse | null;
    initialHorizon?: WeeklyHorizon;
    initialSource?: 'gateway' | 'router';
    onToggleFullscreen?: () => void;
  }

  let {
    fullscreen = false,
    initialData = null,
    initialHorizon = 12,
    initialSource = 'gateway',
    onToggleFullscreen,
  }: Props = $props();

  let horizon = $state<WeeklyHorizon>(untrack(() => initialHorizon));
  let activeSource = $state<'gateway' | 'router'>(untrack(() => initialSource));
  let data = $state<WeeklyRollupsResponse | null>(untrack(() => initialData));
  let loading = $state<boolean>(false);
  let error = $state<string | null>(null);
  let lastFetchedHorizon = $state<number>(untrack(() => (initialData ? initialHorizon : 0)));

  let weekAKey = $state<string | null>(null);
  let weekBKey = $state<string | null>(null);

  let gatewayMetric = $state<GatewayChartMetric>('tokens');
  let gatewayGroupBy = $state<GatewayGroupBy>('model');
  let routerMetric = $state<RouterChartMetric>('calls');
  let routerGroupBy = $state<RouterGroupBy>('service');

  async function loadHorizon(weeks: WeeklyHorizon): Promise<void> {
    loading = true;
    error = null;
    try {
      const res = await fetchWeeklyRollups(weeks);
      data = res;
      lastFetchedHorizon = weeks;
    } catch (err) {
      error =
        err instanceof ApiError
          ? err.message
          : err instanceof Error
            ? err.message
            : 'Failed to load weekly rollups';
    } finally {
      loading = false;
    }
  }

  $effect(() => {
    if (initialData && horizon === initialHorizon && !data) {
      data = initialData;
      return;
    }
    if (horizon !== lastFetchedHorizon && !initialData) {
      void loadHorizon(horizon);
    }
  });

  const gatewayWeeks = $derived(data?.gateway ?? []);
  const routerWeeks = $derived(data?.router?.weeks ?? []);
  const anomalies = $derived(data?.anomalies ?? []);
  const routerAvailable = $derived(Boolean(data?.router?.available));
  const routerError = $derived(data?.router?.error ?? null);

  const primaryWeekList = $derived(gatewayWeeks.length > 0 ? gatewayWeeks : routerWeeks);

  const defaultPair = $derived(resolveDefaultComparePair(primaryWeekList));
  const effectiveWeekA = $derived(
    weekAKey && primaryWeekList.some((w) => w.iso_week === weekAKey)
      ? weekAKey
      : defaultPair.weekA,
  );
  const effectiveWeekB = $derived(
    weekBKey && primaryWeekList.some((w) => w.iso_week === weekBKey)
      ? weekBKey
      : defaultPair.weekB,
  );

  const yoyCandidate = $derived(findYoYWeekKey(primaryWeekList, effectiveWeekA));

  const gwA = $derived(gatewayWeeks.find((w) => w.iso_week === effectiveWeekA) ?? null);
  const gwB = $derived(gatewayWeeks.find((w) => w.iso_week === effectiveWeekB) ?? null);
  const rtA = $derived(routerWeeks.find((w) => w.iso_week === effectiveWeekA) ?? null);
  const rtB = $derived(routerWeeks.find((w) => w.iso_week === effectiveWeekB) ?? null);

  const gwChart = $derived(
    computeStackedBarLayout(buildGatewayChartInputs(gatewayWeeks, gatewayMetric), {
      weekA: effectiveWeekA,
      weekB: effectiveWeekB,
    }),
  );

  const rtChart = $derived(
    computeStackedBarLayout(buildRouterChartInputs(routerWeeks, routerMetric), {
      weekA: effectiveWeekA,
      weekB: effectiveWeekB,
    }),
  );

  const gwDiffRows = $derived(buildGatewayDiffRows(gwA, gwB, gatewayGroupBy));
  const rtDiffRows = $derived(buildRouterDiffRows(rtA, rtB, routerGroupBy));

  const gwTokensDelta = $derived(
    computeDeltaPct(gwA?.totals.total_tokens ?? 0, gwB?.totals.total_tokens ?? 0),
  );
  const gwTurnsDelta = $derived(
    computeDeltaPct(gwA?.totals.turns ?? 0, gwB?.totals.turns ?? 0),
  );
  const gwBoardShippedA = $derived(gwA?.activity?.board_cards_shipped ?? 0);
  const gwAsksA = $derived(
    (gwA?.activity?.asks_resolved ?? 0) + (gwA?.activity?.approvals_resolved ?? 0),
  );
  const gwActivityDelta = $derived(
    computeDeltaPct(
      gwBoardShippedA + gwAsksA,
      (gwB?.activity?.board_cards_shipped ?? 0) +
        (gwB?.activity?.asks_resolved ?? 0) +
        (gwB?.activity?.approvals_resolved ?? 0),
    ),
  );

  const rtCallsDelta = $derived(computeDeltaPct(rtA?.totals.calls ?? 0, rtB?.totals.calls ?? 0));
  const rtCacheDelta = $derived(
    computeDeltaPp(rtA?.totals.cache_hit_pct ?? 0, rtB?.totals.cache_hit_pct ?? 0),
  );
  const rtSpeedDelta = $derived(
    computeDeltaPct(rtA?.totals.median_tok_s ?? 0, rtB?.totals.median_tok_s ?? 0),
  );
  const rtErrDelta = $derived(
    computeDeltaPct(
      (rtA?.totals.status_5xx ?? 0) + (rtA?.totals.status_499 ?? 0),
      (rtB?.totals.status_5xx ?? 0) + (rtB?.totals.status_499 ?? 0),
    ),
  );

  function selectHorizon(next: WeeklyHorizon): void {
    horizon = next;
    if (!initialData) {
      void loadHorizon(next);
    }
  }

  function handleBarClick(isoWeek: string, shiftKey: boolean): void {
    if (shiftKey) {
      weekBKey = isoWeek;
    } else {
      weekAKey = isoWeek;
    }
  }

  function applyYoY(): void {
    if (yoyCandidate) {
      weekBKey = yoyCandidate;
      return;
    }
    if (horizon < 104) {
      horizon = 104;
      if (!initialData) {
        void loadHorizon(104).then(() => {
          const yoy = findYoYWeekKey(data?.gateway ?? data?.router?.weeks ?? [], effectiveWeekA);
          if (yoy) weekBKey = yoy;
        });
      }
    }
  }

  function formatUsd(val: number): string {
    if (!Number.isFinite(val) || val <= 0) return '$0.00';
    if (val < 0.01) return `$${val.toFixed(4)}`;
    return `$${val.toFixed(2)}`;
  }

  function formatDeltaClass(direction: 'up' | 'down' | 'flat', invertGood = false): string {
    if (direction === 'flat') return 'text-slate-500 dark:text-slate-400';
    const good = invertGood ? direction === 'down' : direction === 'up';
    return good ? 'text-emerald-700 dark:text-emerald-300' : 'text-amber-700 dark:text-amber-300';
  }

  function formatRouterSpeed(row: {
    medianTokS: number | null;
    p95TokS: number | null;
    medianDurationS: number | null;
    p95DurationS: number | null;
  }): string {
    if (row.medianTokS !== null && row.medianTokS > 0) {
      const p95 = row.p95TokS !== null ? Math.round(row.p95TokS) : '—';
      return `${Math.round(row.medianTokS)}/${p95} t/s`;
    }
    if (row.medianDurationS !== null) {
      if (row.medianDurationS < 1) {
        const p95Ms = row.p95DurationS !== null ? Math.round(row.p95DurationS * 1000) : '—';
        return `${Math.round(row.medianDurationS * 1000)}/${p95Ms} ms`;
      }
      const p95S = row.p95DurationS !== null ? row.p95DurationS.toFixed(1) : '—';
      return `${row.medianDurationS.toFixed(1)}/${p95S} s`;
    }
    return '—';
  }

  const showGateway = $derived(fullscreen || activeSource === 'gateway');
  const showRouter = $derived(fullscreen || activeSource === 'router');
</script>

<div data-testid="weekly-rollups-panel" class="flex h-full min-h-0 flex-col overflow-hidden">
  <!-- Controls Toolbar -->
  <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-3 py-2 text-xs dark:border-slate-800">
    <div class="flex flex-wrap items-center gap-1.5">
      {#if !fullscreen}
        <div
          role="group"
          aria-label="Weekly rollup source"
          class="inline-flex rounded-md border border-slate-200 bg-slate-100 p-0.5 text-[11px] dark:border-slate-800 dark:bg-slate-950"
        >
          <button
            type="button"
            onclick={() => (activeSource = 'gateway')}
            aria-pressed={activeSource === 'gateway'}
            class="rounded px-2 py-0.5 font-medium transition {activeSource === 'gateway'
              ? 'bg-sky-600 text-white'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            Gateway
          </button>
          <button
            type="button"
            onclick={() => (activeSource = 'router')}
            aria-pressed={activeSource === 'router'}
            class="rounded px-2 py-0.5 font-medium transition {activeSource === 'router'
              ? 'bg-sky-600 text-white'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            Local Router
          </button>
        </div>
      {/if}

      <!-- Horizon Pills (12W | 26W | 52W | 104W) -->
      <div
        role="group"
        aria-label="Weekly rollup horizon"
        class="inline-flex rounded-md border border-slate-200 bg-slate-100 p-0.5 text-[11px] dark:border-slate-800 dark:bg-slate-950"
      >
        {#each WEEKLY_HORIZONS as w (w)}
          <button
            type="button"
            onclick={() => selectHorizon(w)}
            aria-pressed={horizon === w}
            class="rounded px-1.5 py-0.5 font-mono font-medium transition {horizon === w
              ? 'bg-sky-600 text-white'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            {w === 104 ? '104W (2y)' : `${w}W`}
          </button>
        {/each}
      </div>
    </div>

    <!-- Week A vs Week B Compare + YoY -->
    <div class="flex flex-wrap items-center gap-1.5 text-[11px]">
      {#if primaryWeekList.length > 0}
        <select
          aria-label="Compare Week A"
          value={effectiveWeekA ?? ''}
          onchange={(e) => (weekAKey = (e.currentTarget as HTMLSelectElement).value)}
          class="rounded border border-sky-500/50 bg-sky-500/10 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-sky-800 dark:text-sky-200"
        >
          {#each [...primaryWeekList].reverse() as w (w.iso_week)}
            <option value={w.iso_week}>
              A: {w.iso_week} ({formatIsoWeekRange(w.week_start, w.week_end)})
            </option>
          {/each}
        </select>
        <span class="text-[10px] text-slate-400">vs</span>
        <select
          aria-label="Compare Week B"
          value={effectiveWeekB ?? ''}
          onchange={(e) => (weekBKey = (e.currentTarget as HTMLSelectElement).value)}
          class="rounded border border-amber-500/50 bg-amber-500/10 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-amber-800 dark:text-amber-200"
        >
          {#each [...primaryWeekList].reverse() as w (w.iso_week)}
            <option value={w.iso_week}>
              B: {w.iso_week} ({formatIsoWeekRange(w.week_start, w.week_end)})
            </option>
          {/each}
        </select>

        <button
          type="button"
          onclick={applyYoY}
          title="Compare against same ISO week last year (W-52)"
          class="rounded border border-slate-300 bg-white px-2 py-0.5 font-mono text-[10px] font-semibold text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
        >
          YoY (W-52)
        </button>
      {/if}

      {#if onToggleFullscreen}
        <button
          type="button"
          onclick={onToggleFullscreen}
          aria-pressed={fullscreen}
          class="rounded border border-slate-300 bg-white px-2 py-0.5 text-[10px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
        >
          {fullscreen ? '↙ 50/50' : '⤢ Side-by-Side'}
        </button>
      {/if}
    </div>
  </div>

  {#if anomalies.length > 0}
    <div
      data-testid="weekly-anomalies-strip"
      class="flex shrink-0 flex-wrap items-center gap-1.5 border-b border-amber-500/30 bg-amber-500/5 px-3 py-1.5 text-[10px]"
    >
      <span class="font-semibold tracking-wider text-amber-800 uppercase dark:text-amber-300">
        Anomalies
      </span>
      {#each anomalies as alert (`${alert.iso_week}-${alert.metric}`)}
        <span
          data-anomaly-severity={alert.severity}
          title={`${alert.iso_week} · baseline ${alert.baseline_mean} · current ${alert.current_value}`}
          class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 font-medium {alert.severity === 'alert'
            ? 'border-rose-500/50 bg-rose-500/15 text-rose-700 dark:text-rose-200'
            : 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:text-amber-200'}"
        >
          <span class="font-mono font-semibold">{alert.iso_week}</span>
          <span>{alert.message}</span>
        </span>
      {/each}
    </div>
  {/if}

  {#if error}
    <div role="alert" class="m-3 rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-200">
      {error}
    </div>
  {:else if loading && !data}
    <div class="flex flex-1 items-center justify-center p-6 text-xs text-slate-500 dark:text-slate-400">
      Loading weekly ISO-week rollups…
    </div>
  {:else}
    <div
      class="thin-scroll min-h-0 flex-1 overflow-y-auto p-3 {fullscreen
        ? 'grid grid-cols-1 gap-3 lg:grid-cols-2'
        : 'space-y-3'}"
    >
      <!-- MYPAI-GATEWAY WEEKLY PANEL -->
      {#if showGateway}
        <div
          data-testid="weekly-gateway-section"
          class="flex flex-col gap-3 rounded-xl border border-slate-200 bg-slate-50/50 p-3 dark:border-slate-800 dark:bg-slate-950/45"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="text-[11px] font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
              mypai-gateway · Weekly (Mo–So)
            </span>
            <div class="inline-flex rounded border border-slate-200 bg-white p-0.5 text-[10px] dark:border-slate-800 dark:bg-slate-900">
              {#each [
                { key: 'tokens', label: 'Tokens & Lane' },
                { key: 'cost', label: 'API-Eq $' },
                { key: 'turns', label: 'Turns/Err' },
                { key: 'activity', label: 'Board/Sig' },
              ] as const as m (m.key)}
                <button
                  type="button"
                  onclick={() => (gatewayMetric = m.key)}
                  aria-pressed={gatewayMetric === m.key}
                  class="rounded px-1.5 py-0.5 font-medium {gatewayMetric === m.key
                    ? 'bg-sky-600 text-white'
                    : 'text-slate-600 hover:text-slate-900 dark:text-slate-400'}"
                >
                  {m.label}
                </button>
              {/each}
            </div>
          </div>

          {#if gatewayWeeks.length === 0}
            <p class="rounded-lg border border-dashed border-slate-300 py-8 text-center text-xs text-slate-500 dark:border-slate-800">
              No Gateway weekly rollups recorded yet.
            </p>
          {:else}
            <!-- Native Inline SVG Stacked Bar Chart -->
            <div class="rounded-lg border border-slate-200 bg-white p-2 dark:border-slate-800 dark:bg-slate-900/75">
              <div class="mb-1 flex items-center justify-between text-[10px] text-slate-500 dark:text-slate-400">
                <div class="flex items-center gap-3">
                  <span class="inline-flex items-center gap-1">
                    <span class="h-2 w-2 rounded-full bg-emerald-500"></span>
                    {gatewayMetric === 'tokens'
                      ? 'Local'
                      : gatewayMetric === 'cost'
                        ? 'Actual'
                        : gatewayMetric === 'turns'
                          ? 'OK'
                          : 'Board/Asks'}
                  </span>
                  <span class="inline-flex items-center gap-1">
                    <span class="h-2 w-2 rounded-full bg-sky-400"></span>
                    {gatewayMetric === 'tokens'
                      ? 'Cloud'
                      : gatewayMetric === 'cost'
                        ? 'Est. API Eq'
                        : gatewayMetric === 'turns'
                          ? 'Err/Timeout'
                          : 'Signal'}
                  </span>
                </div>
                <span>Click = Week A · Shift+Click = Week B</span>
              </div>

              <svg
                viewBox={`0 0 ${gwChart.width} ${gwChart.height}`}
                class="h-32 w-full select-none"
                role="img"
                aria-label="Gateway ISO-week bar chart"
              >
                {#each gwChart.bars as bar (bar.isoWeek)}
                  <!-- svelte-ignore a11y_click_events_have_key_events -->
                  <g
                    role="button"
                    tabindex="0"
                    aria-label={bar.tooltip}
                    onclick={(e) => handleBarClick(bar.isoWeek, e.shiftKey)}
                    class="cursor-pointer"
                  >
                    <title>{bar.tooltip}</title>
                    {#if bar.primaryHeight > 0}
                      <rect
                        x={bar.x}
                        y={bar.primaryY}
                        width={bar.width}
                        height={bar.primaryHeight}
                        rx="2"
                        class="fill-emerald-500/85 hover:fill-emerald-400"
                      />
                    {/if}
                    {#if bar.secondaryHeight > 0}
                      <rect
                        x={bar.x}
                        y={bar.secondaryY}
                        width={bar.width}
                        height={bar.secondaryHeight}
                        rx="2"
                        class={gatewayMetric === 'turns'
                          ? 'fill-rose-500/85 hover:fill-rose-400'
                          : 'fill-sky-400/90 hover:fill-sky-300'}
                      />
                    {/if}
                    {#if bar.isWeekA || bar.isWeekB}
                      <rect
                        x={bar.x - 1.5}
                        y={Math.max(2, bar.totalY - 1.5)}
                        width={bar.width + 3}
                        height={Math.max(4, bar.totalHeight + 3)}
                        rx="3"
                        fill="none"
                        stroke-width="1.75"
                        class={bar.isWeekA ? 'stroke-sky-400' : 'stroke-amber-400'}
                      />
                    {/if}
                    {#if bar.showLabel}
                      <text
                        x={bar.x + bar.width / 2}
                        y={gwChart.height - 3}
                        text-anchor="middle"
                        class="fill-slate-500 font-mono text-[8px] dark:fill-slate-400 {bar.isWeekA
                          ? 'fill-sky-500 font-bold dark:fill-sky-300'
                          : bar.isWeekB
                            ? 'fill-amber-600 font-bold dark:fill-amber-300'
                            : ''}"
                      >
                        {bar.shortLabel}
                      </text>
                    {/if}
                  </g>
                {/each}
              </svg>
            </div>

            <!-- 4 Dedicated Gateway KPI Cards (Board & Asks isolated here, not mixed in token table) -->
            <div class="grid grid-cols-2 gap-2 sm:grid-cols-4">
              <div class="rounded-lg border border-slate-200 bg-white p-2 dark:border-slate-800 dark:bg-slate-900">
                <div class="text-[9px] font-semibold text-slate-500 uppercase">
                  Tokens ({gwA ? formatIsoWeekShort(gwA.iso_week) : '—'})
                </div>
                <div class="mt-0.5 font-mono text-sm font-semibold text-slate-900 dark:text-slate-100">
                  {fmtCompactNumber(gwA?.totals.total_tokens ?? 0)}
                </div>
                <div class="font-mono text-[10px] {formatDeltaClass(gwTokensDelta.direction)}">
                  {gwTokensDelta.label} WoW
                </div>
              </div>

              <div class="rounded-lg border border-slate-200 bg-white p-2 dark:border-slate-800 dark:bg-slate-900">
                <div class="text-[9px] font-semibold text-slate-500 uppercase">Turns / OK</div>
                <div class="mt-0.5 font-mono text-sm font-semibold text-slate-900 dark:text-slate-100">
                  {(gwA?.totals.turns ?? 0).toLocaleString()}
                </div>
                <div class="font-mono text-[10px] {formatDeltaClass(gwTurnsDelta.direction)}">
                  {gwTurnsDelta.label} WoW
                </div>
              </div>

              <div class="rounded-lg border border-slate-200 bg-white p-2 dark:border-slate-800 dark:bg-slate-900">
                <div class="text-[9px] font-semibold text-slate-500 uppercase">Est. API Eq</div>
                <div class="mt-0.5 font-mono text-sm font-semibold text-amber-700 dark:text-amber-300">
                  {formatUsd(gwA?.totals.api_equiv_usd ?? 0)}
                </div>
                <div class="font-mono text-[10px] text-slate-500">
                  {formatUsd(gwA?.totals.cost_usd ?? 0)} actual
                </div>
              </div>

              <div class="rounded-lg border border-slate-200 bg-white p-2 dark:border-slate-800 dark:bg-slate-900">
                <div class="text-[9px] font-semibold text-slate-500 uppercase">Board / Asks</div>
                <div class="mt-0.5 font-mono text-sm font-semibold text-slate-900 dark:text-slate-100">
                  {gwBoardShippedA} ship · {gwAsksA}
                </div>
                <div class="font-mono text-[10px] {formatDeltaClass(gwActivityDelta.direction)}">
                  {gwActivityDelta.label} WoW
                </div>
              </div>
            </div>

            <!-- Strictly Real Gateway Diff Table: Harness/Model | Turns | Tokens | Cache % | Est. API $ | WoW Δ -->
            <div class="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
              <div class="flex items-center justify-between border-b border-slate-200 px-2.5 py-1.5 text-[10px] dark:border-slate-800">
                <span class="font-semibold text-slate-600 uppercase dark:text-slate-400">
                  Gateway Diff ({gwA ? formatIsoWeekShort(gwA.iso_week) : '—'} vs {gwB ? formatIsoWeekShort(gwB.iso_week) : '—'})
                </span>
                <div class="inline-flex gap-1">
                  {#each [
                    { key: 'model', label: 'Model' },
                    { key: 'harness', label: 'Harness' },
                    { key: 'agent', label: 'Agent' },
                  ] as const as g (g.key)}
                    <button
                      type="button"
                      onclick={() => (gatewayGroupBy = g.key)}
                      class="rounded px-1.5 py-0.2 font-medium {gatewayGroupBy === g.key
                        ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                        : 'text-slate-500 hover:text-slate-800 dark:hover:text-slate-200'}"
                    >
                      {g.label}
                    </button>
                  {/each}
                </div>
              </div>

              <table class="w-full text-left text-[11px]">
                <thead class="border-b border-slate-200 bg-slate-50 text-[9px] font-semibold text-slate-500 uppercase dark:border-slate-800 dark:bg-slate-950/60">
                  <tr>
                    <th class="px-2.5 py-1.5">Harness / Model</th>
                    <th class="px-2 py-1.5 text-right">Turns</th>
                    <th class="px-2 py-1.5 text-right">Tokens</th>
                    <th class="px-2 py-1.5 text-right">Cache %</th>
                    <th class="px-2 py-1.5 text-right">Est. API $</th>
                    <th class="px-2.5 py-1.5 text-right">WoW Δ</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-slate-200/70 font-mono dark:divide-slate-800/70">
                  {#if gwDiffRows.length === 0}
                    <tr>
                      <td colspan="6" class="px-3 py-4 text-center font-sans text-xs text-slate-500">
                        No telemetry breakdown for selected week.
                      </td>
                    </tr>
                  {:else}
                    {#each gwDiffRows as row (row.key)}
                      <tr class="hover:bg-slate-50 dark:hover:bg-slate-800/40">
                        <td class="max-w-[180px] truncate px-2.5 py-1.5 text-slate-900 dark:text-slate-100" title={row.label}>
                          {row.label}
                        </td>
                        <td class="px-2 py-1.5 text-right tabular-nums text-slate-700 dark:text-slate-300">
                          {row.turns.toLocaleString()}
                        </td>
                        <td class="px-2 py-1.5 text-right tabular-nums text-sky-700 dark:text-sky-300">
                          {fmtCompactNumber(row.totalTokens)}
                        </td>
                        <td class="px-2 py-1.5 text-right tabular-nums text-emerald-700 dark:text-emerald-300">
                          {row.cacheHitPct.toFixed(1)}%
                        </td>
                        <td class="px-2 py-1.5 text-right tabular-nums text-amber-700 dark:text-amber-300">
                          {row.apiEquivUsd > 0 ? formatUsd(row.apiEquivUsd) : 'local $0'}
                        </td>
                        <td class="px-2.5 py-1.5 text-right tabular-nums {formatDeltaClass(row.delta.direction)}">
                          {row.delta.label}
                        </td>
                      </tr>
                    {/each}
                  {/if}
                </tbody>
              </table>
            </div>
          {/if}
        </div>
      {/if}

      <!-- LOCAL-ROUTER WEEKLY PANEL -->
      {#if showRouter}
        <div
          data-testid="weekly-router-section"
          class="flex flex-col gap-3 rounded-xl border border-slate-200 bg-slate-50/50 p-3 dark:border-slate-800 dark:bg-slate-950/45"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="text-[11px] font-semibold tracking-wider text-emerald-700 uppercase dark:text-emerald-300">
              local-router · Weekly (Mo–So)
            </span>
            <div class="inline-flex rounded border border-slate-200 bg-white p-0.5 text-[10px] dark:border-slate-800 dark:bg-slate-900">
              {#each [
                { key: 'calls', label: 'Calls & Err' },
                { key: 'tokens', label: 'Tokens/Cache' },
                { key: 'speed', label: 'Speed tok/s' },
              ] as const as m (m.key)}
                <button
                  type="button"
                  onclick={() => (routerMetric = m.key)}
                  aria-pressed={routerMetric === m.key}
                  class="rounded px-1.5 py-0.5 font-medium {routerMetric === m.key
                    ? 'bg-emerald-600 text-white'
                    : 'text-slate-600 hover:text-slate-900 dark:text-slate-400'}"
                >
                  {m.label}
                </button>
              {/each}
            </div>
          </div>

          {#if !routerAvailable && routerWeeks.length === 0}
            <div class="rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-800 dark:text-amber-200">
              {routerError || 'local-router weekly telemetry unavailable.'}
            </div>
          {:else if routerWeeks.length === 0}
            <p class="rounded-lg border border-dashed border-slate-300 py-8 text-center text-xs text-slate-500 dark:border-slate-800">
              No local-router weekly rollups recorded yet.
            </p>
          {:else}
            <!-- Native Inline SVG Stacked Bar Chart -->
            <div class="rounded-lg border border-slate-200 bg-white p-2 dark:border-slate-800 dark:bg-slate-900/75">
              <div class="mb-1 flex items-center justify-between text-[10px] text-slate-500 dark:text-slate-400">
                <div class="flex items-center gap-3">
                  <span class="inline-flex items-center gap-1">
                    <span class="h-2 w-2 rounded-full bg-indigo-400"></span>
                    {routerMetric === 'calls'
                      ? 'HTTP 2xx'
                      : routerMetric === 'tokens'
                        ? 'Cached'
                        : 'Median tok/s'}
                  </span>
                  <span class="inline-flex items-center gap-1">
                    <span class="h-2 w-2 rounded-full {routerMetric === 'calls' ? 'bg-rose-400' : 'bg-sky-400'}"></span>
                    {routerMetric === 'calls'
                      ? '5xx / 499'
                      : routerMetric === 'tokens'
                        ? 'Uncached'
                        : 'p95 tok/s'}
                  </span>
                </div>
                <span>Click = Week A · Shift+Click = Week B</span>
              </div>

              <svg
                viewBox={`0 0 ${rtChart.width} ${rtChart.height}`}
                class="h-32 w-full select-none"
                role="img"
                aria-label="Local router ISO-week bar chart"
              >
                {#each rtChart.bars as bar (bar.isoWeek)}
                  <!-- svelte-ignore a11y_click_events_have_key_events -->
                  <g
                    role="button"
                    tabindex="0"
                    aria-label={bar.tooltip}
                    onclick={(e) => handleBarClick(bar.isoWeek, e.shiftKey)}
                    class="cursor-pointer"
                  >
                    <title>{bar.tooltip}</title>
                    {#if bar.primaryHeight > 0}
                      <rect
                        x={bar.x}
                        y={bar.primaryY}
                        width={bar.width}
                        height={bar.primaryHeight}
                        rx="2"
                        class="fill-indigo-400/90 hover:fill-indigo-300"
                      />
                    {/if}
                    {#if bar.secondaryHeight > 0}
                      <rect
                        x={bar.x}
                        y={bar.secondaryY}
                        width={bar.width}
                        height={bar.secondaryHeight}
                        rx="2"
                        class={routerMetric === 'calls'
                          ? 'fill-rose-400/90 hover:fill-rose-300'
                          : 'fill-sky-400/85 hover:fill-sky-300'}
                      />
                    {/if}
                    {#if bar.isWeekA || bar.isWeekB}
                      <rect
                        x={bar.x - 1.5}
                        y={Math.max(2, bar.totalY - 1.5)}
                        width={bar.width + 3}
                        height={Math.max(4, bar.totalHeight + 3)}
                        rx="3"
                        fill="none"
                        stroke-width="1.75"
                        class={bar.isWeekA ? 'stroke-sky-400' : 'stroke-amber-400'}
                      />
                    {/if}
                    {#if bar.showLabel}
                      <text
                        x={bar.x + bar.width / 2}
                        y={rtChart.height - 3}
                        text-anchor="middle"
                        class="fill-slate-500 font-mono text-[8px] dark:fill-slate-400 {bar.isWeekA
                          ? 'fill-sky-500 font-bold dark:fill-sky-300'
                          : bar.isWeekB
                            ? 'fill-amber-600 font-bold dark:fill-amber-300'
                            : ''}"
                      >
                        {bar.shortLabel}
                      </text>
                    {/if}
                  </g>
                {/each}
              </svg>
            </div>

            <!-- 4 Router KPI Cards -->
            <div class="grid grid-cols-2 gap-2 sm:grid-cols-4">
              <div class="rounded-lg border border-slate-200 bg-white p-2 dark:border-slate-800 dark:bg-slate-900">
                <div class="text-[9px] font-semibold text-slate-500 uppercase">
                  Calls ({rtA ? formatIsoWeekShort(rtA.iso_week) : '—'})
                </div>
                <div class="mt-0.5 font-mono text-sm font-semibold text-slate-900 dark:text-slate-100">
                  {(rtA?.totals.calls ?? 0).toLocaleString()}
                </div>
                <div class="font-mono text-[10px] {formatDeltaClass(rtCallsDelta.direction)}">
                  {rtCallsDelta.label} WoW
                </div>
              </div>

              <div class="rounded-lg border border-slate-200 bg-white p-2 dark:border-slate-800 dark:bg-slate-900">
                <div class="text-[9px] font-semibold text-slate-500 uppercase">Cache Hit</div>
                <div class="mt-0.5 font-mono text-sm font-semibold text-emerald-700 dark:text-emerald-300">
                  {(rtA?.totals.cache_hit_pct ?? 0).toFixed(1)}%
                </div>
                <div class="font-mono text-[10px] {formatDeltaClass(rtCacheDelta.direction)}">
                  {rtCacheDelta.label} WoW
                </div>
              </div>

              <div class="rounded-lg border border-slate-200 bg-white p-2 dark:border-slate-800 dark:bg-slate-900">
                <div class="text-[9px] font-semibold text-slate-500 uppercase">Med / p95</div>
                <div class="mt-0.5 font-mono text-sm font-semibold text-slate-900 dark:text-slate-100">
                  {rtA?.totals.median_tok_s !== null && rtA?.totals.median_tok_s !== undefined
                    ? `${Math.round(rtA.totals.median_tok_s)} / ${rtA.totals.p95_tok_s !== null ? Math.round(rtA.totals.p95_tok_s) : '—'} t/s`
                    : '—'}
                </div>
                <div class="font-mono text-[10px] {formatDeltaClass(rtSpeedDelta.direction)}">
                  {rtSpeedDelta.label} WoW
                </div>
              </div>

              <div class="rounded-lg border border-slate-200 bg-white p-2 dark:border-slate-800 dark:bg-slate-900">
                <div class="text-[9px] font-semibold text-slate-500 uppercase">5xx / 499</div>
                <div class="mt-0.5 font-mono text-sm font-semibold text-slate-900 dark:text-slate-100">
                  {rtA?.totals.status_5xx ?? 0} / {rtA?.totals.status_499 ?? 0}
                </div>
                <div class="font-mono text-[10px] {formatDeltaClass(rtErrDelta.direction, true)}">
                  {rtErrDelta.label} WoW
                </div>
              </div>
            </div>

            <!-- Strictly Real Router Diff Table: Service / Model | Calls | Tokens | Cache % | Med/p95 | 5xx / 499 | WoW Δ -->
            <div class="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
              <div class="flex items-center justify-between border-b border-slate-200 px-2.5 py-1.5 text-[10px] dark:border-slate-800">
                <span class="font-semibold text-slate-600 uppercase dark:text-slate-400">
                  Router Diff ({rtA ? formatIsoWeekShort(rtA.iso_week) : '—'} vs {rtB ? formatIsoWeekShort(rtB.iso_week) : '—'})
                </span>
                <div class="inline-flex gap-1">
                  {#each [
                    { key: 'service', label: 'Service' },
                    { key: 'model', label: 'Model' },
                    { key: 'backend', label: 'Backend' },
                  ] as const as g (g.key)}
                    <button
                      type="button"
                      onclick={() => (routerGroupBy = g.key)}
                      class="rounded px-1.5 py-0.2 font-medium {routerGroupBy === g.key
                        ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                        : 'text-slate-500 hover:text-slate-800 dark:hover:text-slate-200'}"
                    >
                      {g.label}
                    </button>
                  {/each}
                </div>
              </div>

              <table class="w-full text-left text-[11px]">
                <thead class="border-b border-slate-200 bg-slate-50 text-[9px] font-semibold text-slate-500 uppercase dark:border-slate-800 dark:bg-slate-950/60">
                  <tr>
                    <th class="px-2.5 py-1.5">Service / Model</th>
                    <th class="px-1.5 py-1.5 text-right">Calls</th>
                    <th class="px-1.5 py-1.5 text-right">Tokens</th>
                    <th class="px-1.5 py-1.5 text-right">Cache %</th>
                    <th class="px-1.5 py-1.5 text-right">Med/p95</th>
                    <th class="px-1.5 py-1.5 text-right">5xx / 499</th>
                    <th class="px-2.5 py-1.5 text-right">WoW Δ</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-slate-200/70 font-mono dark:divide-slate-800/70">
                  {#if rtDiffRows.length === 0}
                    <tr>
                      <td colspan="7" class="px-3 py-4 text-center font-sans text-xs text-slate-500">
                        No local-router breakdown for selected week.
                      </td>
                    </tr>
                  {:else}
                    {#each rtDiffRows as row (row.key)}
                      <tr class="hover:bg-slate-50 dark:hover:bg-slate-800/40">
                        <td class="max-w-[150px] truncate px-2.5 py-1.5 text-slate-900 dark:text-slate-100" title={row.label}>
                          {row.label}
                        </td>
                        <td class="px-1.5 py-1.5 text-right tabular-nums text-slate-700 dark:text-slate-300">
                          {row.calls.toLocaleString()}
                        </td>
                        <td class="px-1.5 py-1.5 text-right tabular-nums text-sky-700 dark:text-sky-300">
                          {row.totalTokens > 0 ? fmtCompactNumber(row.totalTokens) : '—'}
                        </td>
                        <td class="px-1.5 py-1.5 text-right tabular-nums text-emerald-700 dark:text-emerald-300">
                          {row.totalTokens > 0 ? `${row.cacheHitPct.toFixed(0)}%` : '—'}
                        </td>
                        <td class="px-1.5 py-1.5 text-right tabular-nums text-slate-600 dark:text-slate-300">
                          {formatRouterSpeed(row)}
                        </td>
                        <td
                          class="px-1.5 py-1.5 text-right tabular-nums {row.status5xx > 0
                            ? 'text-rose-700 dark:text-rose-300'
                            : 'text-slate-500'}"
                        >
                          {row.status5xx} / {row.status499}
                        </td>
                        <td class="px-2.5 py-1.5 text-right tabular-nums {formatDeltaClass(row.delta.direction)}">
                          {row.delta.label}
                        </td>
                      </tr>
                    {/each}
                  {/if}
                </tbody>
              </table>
            </div>
          {/if}
        </div>
      {/if}
    </div>
  {/if}
</div>
