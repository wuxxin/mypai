<script lang="ts">
  import {
    CALIBRATION_OUTCOMES,
    OUTCOME_LABELS,
    PHASE14_FLIP_MIN_PRECISION,
    PHASE14_FLIP_MIN_SAMPLES,
    summarizeCalibration,
  } from '../lib/calibration';
  import { fmtRelativeTime } from '../lib/format';
  import { appStore } from '../lib/store.svelte';

  const data = $derived(appStore.calibration);
  const summary = $derived(summarizeCalibration(data));

  function cellHeatClass(count: number, maxCell: number, isAligned: boolean): string {
    if (count === 0) return 'text-slate-400 dark:text-slate-600';
    const ratio = maxCell > 0 ? count / maxCell : 0;
    if (isAligned) {
      return ratio > 0.5
        ? 'bg-emerald-500/20 font-semibold text-emerald-900 dark:bg-emerald-500/25 dark:text-emerald-100'
        : 'bg-emerald-500/10 font-medium text-emerald-800 dark:bg-emerald-500/15 dark:text-emerald-200';
    }
    return ratio > 0.5
      ? 'bg-amber-500/20 font-semibold text-amber-900 dark:bg-amber-500/25 dark:text-amber-100'
      : 'bg-amber-500/10 font-medium text-amber-800 dark:text-amber-200';
  }

  function verdictTone(verdict: string): string {
    if (verdict === 'approve') {
      return 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
    }
    if (verdict === 'revise') {
      return 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200';
    }
    return 'border-amber-500/40 bg-amber-500/15 text-amber-800 dark:text-amber-200';
  }
</script>

<div class="space-y-5">
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div>
      <h2 class="text-base font-semibold text-slate-900 dark:text-slate-100">
        Validity Gate Calibration
      </h2>
      <p class="text-xs text-slate-600 dark:text-slate-400">
        Shadow-mode agreement tracking between Local LifeOS Validity Gate verdicts and Principal outcomes.
      </p>
    </div>

    <div class="flex items-center gap-2">
      <span
        class="rounded-full border px-2.5 py-1 text-[11px] font-semibold {data?.auto_approve_low_risk
          ? 'border-emerald-500/50 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
          : 'border-amber-500/40 bg-amber-500/15 text-amber-800 dark:text-amber-200'}"
      >
        {data?.auto_approve_low_risk ? 'Auto-Approve Low-Risk: ON' : 'Shadow Mode (Auto-Approve OFF)'}
      </span>
      <button
        type="button"
        onclick={() => void appStore.refreshCalibration()}
        class="rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
      >
        {appStore.calibrationLoading ? 'Loading…' : 'Refresh'}
      </button>
    </div>
  </div>

  <!-- Top KPI strip -->
  <div class="grid grid-cols-2 gap-3 sm:grid-cols-4">
    <div class="rounded-xl border border-slate-200 bg-white p-3.5 dark:border-slate-800 dark:bg-slate-900/80">
      <div class="text-[11px] font-medium text-slate-600 dark:text-slate-400">Evaluated Packs</div>
      <div class="mt-1 text-xl font-semibold text-slate-900 dark:text-slate-100">
        {data?.totals.evaluated ?? 0}
      </div>
      <div class="mt-0.5 text-[11px] text-slate-500">
        {data?.totals.decided ?? 0} decided · {data?.totals.undecided ?? 0} pending
      </div>
    </div>

    <div class="rounded-xl border border-slate-200 bg-white p-3.5 dark:border-slate-800 dark:bg-slate-900/80">
      <div class="text-[11px] font-medium text-slate-600 dark:text-slate-400">
        Low-Risk Approve Precision
      </div>
      <div class="mt-1 text-xl font-semibold text-emerald-700 dark:text-emerald-300">
        {summary.lowRiskPrecisionPct !== null ? `${summary.lowRiskPrecisionPct}%` : '—'}
      </div>
      <div class="mt-0.5 text-[11px] text-slate-500">
        {data?.low_risk_approve.shipped ?? 0} shipped / {data?.low_risk_approve.overridden ?? 0} overridden
      </div>
    </div>

    <div class="rounded-xl border border-slate-200 bg-white p-3.5 dark:border-slate-800 dark:bg-slate-900/80">
      <div class="text-[11px] font-medium text-slate-600 dark:text-slate-400">Auto-Approved</div>
      <div class="mt-1 text-xl font-semibold text-sky-700 dark:text-sky-300">
        {data?.totals.auto_approved ?? 0}
      </div>
      <div class="mt-0.5 text-[11px] text-slate-500">
        {data?.low_risk_approve.total ?? 0} total low-risk approve verdicts
      </div>
    </div>

    <div class="rounded-xl border border-slate-200 bg-white p-3.5 dark:border-slate-800 dark:bg-slate-900/80">
      <div class="text-[11px] font-medium text-slate-600 dark:text-slate-400">Phase 14 Flip Gate</div>
      <div
        class="mt-1 text-sm font-semibold {summary.flipReady
          ? 'text-emerald-700 dark:text-emerald-300'
          : 'text-amber-700 dark:text-amber-300'}"
      >
        {summary.flipReady ? 'Ready to Enable' : 'Collecting Shadow Data'}
      </div>
      <div class="mt-0.5 text-[11px] text-slate-500">
        Target: ≥{PHASE14_FLIP_MIN_SAMPLES} decided & ≥{Math.round(PHASE14_FLIP_MIN_PRECISION * 100)}%
      </div>
    </div>
  </div>

  <!-- Precision Progress Bar -->
  <div class="rounded-xl border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900/70">
    <div class="flex items-center justify-between text-xs">
      <span class="font-medium text-slate-800 dark:text-slate-200">
        Low-Risk
        <code
          class="mx-0.5 rounded border border-slate-200 bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-sky-700 dark:border-slate-700 dark:bg-slate-800 dark:text-sky-300"
        >
          approve
        </code>
        Precision Progress
      </span>
      <span class="font-mono text-slate-700 dark:text-slate-300">
        {summary.lowRiskPrecisionPct !== null ? `${summary.lowRiskPrecisionPct}%` : 'No decided samples'}
      </span>
    </div>
    <div class="mt-2 h-2 w-full overflow-hidden rounded-full bg-slate-200 dark:bg-slate-800">
      <div
        class="h-full rounded-full transition-all {summary.flipReady ? 'bg-emerald-500 dark:bg-emerald-400' : 'bg-sky-500 dark:bg-sky-400'}"
        style={`width: ${summary.lowRiskPrecisionPct ?? 0}%`}
      ></div>
    </div>
  </div>

  <!-- Verdict x Principal Outcome Confusion Matrix -->
  <div class="overflow-hidden rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/80">
    <div class="border-b border-slate-200 px-4 py-2.5 text-xs font-semibold text-slate-800 dark:border-slate-800 dark:text-slate-200">
      Verdict × Principal Outcome Matrix
    </div>
    <div class="overflow-x-auto">
      <table class="w-full text-left text-xs">
        <thead class="border-b border-slate-200 bg-slate-50 text-[11px] text-slate-600 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-400">
          <tr>
            <th class="px-3.5 py-2 font-medium">Validity Verdict</th>
            {#each CALIBRATION_OUTCOMES as outcome (outcome)}
              <th class="px-3 py-2 text-right font-medium">{OUTCOME_LABELS[outcome]}</th>
            {/each}
            <th class="px-3.5 py-2 text-right font-semibold text-slate-700 dark:text-slate-300">Total</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-slate-200 dark:divide-slate-800/70">
          {#each summary.rows as row (row.verdict)}
            <tr>
              <td class="px-3.5 py-2.5">
                <span class="rounded-full border px-2 py-0.5 text-[11px] font-medium {verdictTone(row.verdict)}">
                  {row.label}
                </span>
              </td>
              {#each CALIBRATION_OUTCOMES as outcome (outcome)}
                <td
                  class="px-3 py-2.5 text-right font-mono {cellHeatClass(
                    row.counts[outcome],
                    summary.maxCell,
                    (row.verdict === 'approve' && outcome === 'shipped') ||
                      (row.verdict === 'revise' && outcome !== 'shipped'),
                  )}"
                >
                  {row.counts[outcome]}
                </td>
              {/each}
              <td class="px-3.5 py-2.5 text-right font-mono font-semibold text-slate-800 dark:text-slate-200">
                {row.total}
              </td>
            </tr>
          {/each}
        </tbody>
        <tfoot class="border-t border-slate-300 bg-slate-50 text-xs font-semibold text-slate-700 dark:border-slate-700 dark:bg-slate-950/50 dark:text-slate-300">
          <tr>
            <td class="px-3.5 py-2">Total</td>
            {#each CALIBRATION_OUTCOMES as outcome (outcome)}
              <td class="px-3 py-2 text-right font-mono">{summary.colTotals[outcome]}</td>
            {/each}
            <td class="px-3.5 py-2 text-right font-mono">{summary.grandTotal}</td>
          </tr>
        </tfoot>
      </table>
    </div>
  </div>

  <!-- Recent Shadow Verdicts -->
  <div class="overflow-hidden rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/80">
    <div class="border-b border-slate-200 px-4 py-2.5 text-xs font-semibold text-slate-800 dark:border-slate-800 dark:text-slate-200">
      Recent Shadow Verdicts ({data?.recent.length ?? 0})
    </div>
    {#if !data || data.recent.length === 0}
      <div class="px-4 py-8 text-center text-xs text-slate-500 dark:text-slate-400">
        No evaluated evidence packs recorded yet.
      </div>
    {:else}
      <div class="overflow-x-auto">
        <table class="w-full text-left text-xs">
          <thead class="border-b border-slate-200 bg-slate-50 text-[11px] text-slate-600 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-400">
            <tr>
              <th class="px-3 py-2 font-medium">Card</th>
              <th class="px-3 py-2 font-medium">Pack</th>
              <th class="px-3 py-2 font-medium">Risk</th>
              <th class="px-3 py-2 font-medium">Verdict</th>
              <th class="px-3 py-2 font-medium">Confidence</th>
              <th class="px-3 py-2 font-medium">Principal Outcome</th>
              <th class="px-3 py-2 font-medium">Evaluated</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-200 dark:divide-slate-800/70">
            {#each data.recent as entry (entry.pack_id)}
              <tr class="hover:bg-slate-50 dark:hover:bg-slate-800/40">
                <td class="px-3 py-2">
                  <button
                    type="button"
                    onclick={() => void appStore.openBoardCard(entry.card_id)}
                    class="text-left hover:text-sky-700 dark:hover:text-sky-300"
                  >
                    <code class="text-[11px] text-sky-700 dark:text-sky-300">{entry.card_short_id}</code>
                    <span class="ml-1.5 text-slate-800 dark:text-slate-200">{entry.title}</span>
                  </button>
                </td>
                <td class="px-3 py-2 font-mono text-[11px] text-slate-600 dark:text-slate-400">
                  {entry.pack_short_id}
                </td>
                <td class="px-3 py-2">
                  <span
                    class="rounded-full border px-1.5 py-0.5 text-[10px] font-medium {entry.risk_level ===
                    'high'
                      ? 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200'
                      : 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
                  >
                    {entry.risk_level}
                  </span>
                </td>
                <td class="px-3 py-2">
                  <span class="rounded-full border px-2 py-0.5 text-[10px] font-medium {verdictTone(entry.verdict)}">
                    {entry.verdict}{entry.shadow_mode ? ' (shadow)' : ''}
                  </span>
                </td>
                <td class="px-3 py-2 text-slate-700 dark:text-slate-300">{entry.confidence}</td>
                <td class="px-3 py-2">
                  {#if entry.principal_outcome}
                    <span
                      class="rounded-full border px-2 py-0.5 text-[10px] font-medium {entry.principal_outcome ===
                      'shipped'
                        ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
                        : 'border-amber-500/40 bg-amber-500/15 text-amber-800 dark:text-amber-200'}"
                    >
                      {entry.principal_outcome}
                    </span>
                  {:else}
                    <span class="text-slate-500">pending</span>
                  {/if}
                </td>
                <td class="px-3 py-2 text-slate-600 dark:text-slate-400">{fmtRelativeTime(entry.created_at)}</td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    {/if}
  </div>
</div>
