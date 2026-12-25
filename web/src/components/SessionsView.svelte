<script lang="ts">
  import { untrack } from 'svelte';
  import { ApiError, fetchTurnRouterRequests } from '../lib/api';
  import { clockStore } from '../lib/clock.svelte';
  import {
    fmtBytes,
    fmtCompactNumber,
    fmtCostUsd,
    fmtDuration,
    fmtRelativeTime,
  } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import {
    buildCallTree,
    classifySessionStatus,
    getUnifiedTurns,
    matchesSessionFilter,
    resolveLiveTarget,
    turnElapsedSeconds,
  } from '../lib/telemetry';
  import type {
    AgentSession,
    NormalizedTurn,
    RouterSubRequest,
    SessionLiveTarget,
    SessionSteerMode,
    TelemetrySummaryResponse,
  } from '../lib/types';
  import CallTreeBranch from './CallTreeBranch.svelte';
  import SessionLiveModal from './SessionLiveModal.svelte';
  import SessionsUsageStrip from './SessionsUsageStrip.svelte';

  interface Props {
    initialAgents?: AgentSession[];
    initialSummary?: TelemetrySummaryResponse | null;
    initialTurns?: NormalizedTurn[];
    initialTelemetryView?: 'flat' | 'tree';
    initialSteerTarget?: string | null;
  }

  let {
    initialAgents,
    initialSummary,
    initialTurns,
    initialTelemetryView,
    initialSteerTarget = null,
  }: Props = $props();

  let selectedSessionFilter = $state<string | null>(null);
  let kindFilter = $state<'all' | 'sessions' | 'hooks' | 'oneoffs'>('all');
  let expandedCallId = $state<string | null>(null);
  let requestsByCallId = $state<Record<string, RouterSubRequest[]>>({});
  let loadingCallId = $state<string | null>(null);
  let requestErrorByCallId = $state<Record<string, string>>({});

  let liveModalOpen = $state<boolean>(false);
  let liveModalTarget = $state<SessionLiveTarget | null>(null);

  // Explicit row-level Steer popover state (never inside read-only SessionLiveModal)
  let steerTarget = $state<string | null>(untrack(() => initialSteerTarget));
  let steerMode = $state<SessionSteerMode>('steer');
  let steerMessage = $state<string>('');
  let steerBusy = $state<boolean>(false);
  let steerFeedback = $state<{ tone: 'ok' | 'bad'; text: string } | null>(null);

  const agents = $derived(initialAgents ?? appStore.overview?.agents ?? []);
  const finishedAgents = $derived((appStore.overview?.finished_agents ?? []).slice(0, 5));
  const runningCount = $derived(appStore.activeRuns.total_running);
  const activeTelemetryView = $derived(initialTelemetryView ?? appStore.sessionsTelemetryView);

  const allUnifiedTurns = $derived(initialTurns ?? getUnifiedTurns(appStore.overview));

  function isHookTurn(row: NormalizedTurn): boolean {
    const src = String(row.source ?? '').toLowerCase();
    const ct = String(row.caller_type ?? '').toLowerCase();
    const hc = String(row.harness_call ?? '').toLowerCase();
    return src.startsWith('hook:') || ct === 'hook' || hc.startsWith('hook:');
  }

  function isUnreportedModel(model: string | null | undefined): boolean {
    const norm = String(model ?? '').trim().toLowerCase();
    return norm === '(unreported)' || norm === 'unreported';
  }

  function formatApiEquivMini(val: number | null | undefined): string | null {
    if (typeof val !== 'number' || !Number.isFinite(val) || val <= 0) return null;
    if (val < 0.0001) return 'eq <$0.0001';
    if (val < 0.01) return `eq $${val.toFixed(4)}`;
    if (val < 1) return `eq $${val.toFixed(3)}`;
    return `eq $${val.toFixed(2)}`;
  }

  /**
   * Resolve explicit steer target (`session:<name>` or `pid:<N>` for live `omp` peers).
   * Non-steerable targets (`agy:*`, `workflow`/`dagu:*`, `pulse`, offline/stopped) return null.
   */
  function resolveSteerTarget(ag: AgentSession): string | null {
    const status = String(ag.status ?? '').toLowerCase();
    if (['stopped', 'offline', 'dead', 'disabled'].includes(status)) return null;

    const id = String(ag.id ?? '').trim();
    const source = String(ag.source ?? '').trim();
    const type = String(ag.type ?? '').trim().toLowerCase();
    const title = String(ag.title ?? '').trim().toLowerCase();
    const combined = `${id} ${source} ${type} ${title}`.toLowerCase();

    if (
      id.startsWith('agy:') ||
      id.startsWith('dagu:') ||
      type === 'workflow' ||
      source.startsWith('dagu:') ||
      source.toLowerCase() === 'pulse' ||
      id.toLowerCase() === 'pulse' ||
      type === 'cloud' ||
      combined.includes('non-steerable')
    ) {
      return null;
    }

    if (id.startsWith('session:')) {
      return id;
    }
    if (type === 'rpc') {
      const name = source.startsWith('session:')
        ? source.slice('session:'.length).trim()
        : id.replace(/^session:/, '').trim();
      return name ? `session:${name}` : null;
    }
    if (id.startsWith('pid:') && !combined.includes('agy')) {
      return id;
    }
    if (
      typeof ag.pid === 'number' &&
      ag.pid > 0 &&
      (type === 'interactive-terminal' || source.toLowerCase().includes('omp') || title.includes('omp'))
    ) {
      return `pid:${ag.pid}`;
    }
    return null;
  }

  const filteredTurns = $derived.by(() => {
    return allUnifiedTurns
      .filter((row) => {
        if (kindFilter === 'sessions') return row.kind === 'rpc' || row.caller_type === 'session';
        if (kindFilter === 'hooks') return isHookTurn(row);
        if (kindFilter === 'oneoffs') {
          return row.kind === 'oneoff' && row.caller_type !== 'session' && !isHookTurn(row);
        }
        return true;
      })
      .filter((row) => matchesSessionFilter(row, selectedSessionFilter))
      .sort((a, b) => String(b.started_at ?? '').localeCompare(String(a.started_at ?? '')));
  });

  const callTreeRoots = $derived(buildCallTree(filteredTurns));
  const agentViewRows = $derived(
    agents.map((ag) => ({
      ag,
      tone: classifySessionStatus(ag),
      liveTarget: resolveLiveTarget(ag),
      steerId: resolveSteerTarget(ag),
      filterKey: ag.session_id || ag.id,
    })),
  );
  const flatTurnRows = $derived(
    filteredTurns.map((r) => ({
      r,
      rowModel: r.resolved_model || r.model,
      rowHook: isHookTurn(r),
      rowEq: formatApiEquivMini(r.api_equiv_usd),
      isExpanded: expandedCallId === r.call_id,
      subRequests: requestsByCallId[r.call_id] ?? [],
      reqError: requestErrorByCallId[r.call_id] ?? null,
    })),
  );
  const finishedAgentRows = $derived(
    finishedAgents.map((fa) => ({
      fa,
      modelName: fa.resolved_model || fa.model || '',
      eqMini: formatApiEquivMini(fa.api_equiv_usd),
    })),
  );

  $effect(() => {
    const callParam = appStore.routeParams.get('call');
    if (callParam) {
      appStore.highlightCallId = callParam;
      appStore.sessionsTelemetryView = 'tree';
    }
  });

  function openLiveModal(target: SessionLiveTarget): void {
    liveModalTarget = target;
    liveModalOpen = true;
  }

  function openSteerPopover(target: string): void {
    if (steerTarget === target) {
      closeSteerPopover();
      return;
    }
    steerTarget = target;
    steerMode = 'steer';
    steerMessage = '';
    steerFeedback = null;
  }

  function closeSteerPopover(): void {
    steerTarget = null;
    steerMessage = '';
    steerFeedback = null;
  }

  async function submitSteer(ev?: Event): Promise<void> {
    if (ev) ev.preventDefault();
    if (!steerTarget || !steerMessage.trim() || steerBusy) return;
    steerBusy = true;
    steerFeedback = null;
    try {
      const res = await appStore.steerLiveSession(steerTarget, steerMessage.trim(), steerMode);
      if (res.ok) {
        steerFeedback = { tone: 'ok', text: res.detail || `Delivered ${steerMode} to ${steerTarget}` };
        steerMessage = '';
      } else {
        steerFeedback = { tone: 'bad', text: res.error || `Failed to steer ${steerTarget}` };
      }
    } finally {
      steerBusy = false;
    }
  }

  async function toggleExpandTurn(callId: string): Promise<void> {
    if (!callId) return;
    if (expandedCallId === callId) {
      expandedCallId = null;
      return;
    }
    expandedCallId = callId;
    if (callId in requestsByCallId) return;

    loadingCallId = callId;
    try {
      const res = await fetchTurnRouterRequests(callId, 50);
      requestsByCallId = { ...requestsByCallId, [callId]: res.requests ?? [] };
      if (res.error) {
        requestErrorByCallId = { ...requestErrorByCallId, [callId]: res.error };
      } else {
        const nextErrs = { ...requestErrorByCallId };
        delete nextErrs[callId];
        requestErrorByCallId = nextErrs;
      }
    } catch (err) {
      requestErrorByCallId = {
        ...requestErrorByCallId,
        [callId]:
          err instanceof ApiError
            ? err.message
            : err instanceof Error
              ? err.message
              : 'Failed to load linked local-router requests',
      };
    } finally {
      if (loadingCallId === callId) loadingCallId = null;
    }
  }

  function statusClass(status: string): string {
    if (status === 'running') {
      return 'text-sky-600 dark:text-sky-300 font-semibold';
    }
    if (status === 'done' || status === 'completed' || status === 'success') {
      return 'text-emerald-700 dark:text-emerald-300';
    }
    if (status === 'error' || status === 'failed') {
      return 'text-rose-700 dark:text-rose-300 font-semibold';
    }
    if (status === 'cancelled' || status === 'aborted') {
      return 'text-amber-700 dark:text-amber-300';
    }
    return 'text-slate-600 dark:text-slate-400';
  }
</script>

<section class="mx-auto max-w-[1600px] space-y-5">
  <!-- Compact Top Total MyPAI Usage Strip (24h | 7d | 30d + Estimated API Price + Harness -> Model -> Agent) -->
  <SessionsUsageStrip
    summary={initialSummary ?? appStore.telemetrySummary}
    range={appStore.telemetrySummaryRange}
    loading={appStore.telemetrySummaryLoading}
    error={appStore.telemetrySummaryError}
    onRangeChange={(nextRange) => void appStore.refreshTelemetrySummary(nextRange)}
  />

  <!-- Top Strip: Active Agents & Runs | Last 5 Finished Agents -->
  <div class="grid grid-cols-1 gap-4 xl:grid-cols-2">
    <!-- Active Agents & Runs -->
    <div class="rounded-xl border border-slate-200 bg-white p-4 shadow-xs dark:border-slate-800 dark:bg-slate-900/80">
      <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2">
          <h1 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
            Active Agents &amp; Runs ({agents.length})
          </h1>
          {#if runningCount > 0}
            <span class="rounded-full border border-emerald-500/50 bg-emerald-500/15 px-2 py-0.5 text-[11px] font-semibold text-emerald-700 dark:text-emerald-200">
              {runningCount} running
            </span>
          {/if}
        </div>
        <button
          type="button"
          onclick={() => void appStore.refreshOverview(true)}
          class="rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300 dark:hover:bg-slate-800"
        >
          Refresh
        </button>
      </div>

      {#if agents.length === 0}
        <p class="rounded-lg border border-dashed border-slate-300 px-4 py-6 text-center text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
          No active agents or workflow runs right now.
        </p>
      {:else}
        <div class="space-y-2">
          {#each agentViewRows as { ag, tone, liveTarget, steerId, filterKey } (ag.id)}
            <div
              class="rounded-lg border px-3 py-2.5 transition {selectedSessionFilter === filterKey
                ? 'border-sky-500 bg-sky-500/10 dark:bg-sky-500/15'
                : tone === 'running'
                  ? 'border-emerald-500/45 bg-emerald-500/5 dark:bg-emerald-500/10'
                  : 'border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/60'}"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <button
                  type="button"
                  onclick={() =>
                    (selectedSessionFilter = selectedSessionFilter === filterKey ? null : filterKey)}
                  class="min-w-0 flex-1 text-left"
                >
                  <div class="flex flex-wrap items-center gap-2">
                    <span
                      class="h-2 w-2 shrink-0 rounded-full {tone === 'running'
                        ? 'animate-pulse bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.75)]'
                        : tone === 'active'
                          ? 'bg-sky-400'
                          : 'bg-slate-400 dark:bg-slate-500'}"
                    ></span>
                    <span class="truncate font-mono text-xs font-semibold text-slate-900 dark:text-slate-100">
                      {ag.session_title || ag.title || ag.id}
                    </span>
                    <span class="rounded bg-slate-200/80 px-1.5 py-0.2 text-[10px] font-medium text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                      {ag.type}
                    </span>
                    {#if ag.llm}
                      <span class="font-mono text-[10px] text-slate-500 dark:text-slate-400">{ag.llm}</span>
                    {/if}
                  </div>
                  <div class="mt-0.5 truncate pl-4 text-[11px] text-slate-600 dark:text-slate-400">
                    {ag.cwd || ag.source || ag.status}
                    {#if ag.pid}
                      · pid:{ag.pid}
                    {/if}
                    {#if ag.turn_count !== null}
                      · {ag.turn_count} turns
                    {/if}
                  </div>
                </button>

                <div class="flex shrink-0 items-center gap-1.5">
                  {#if steerId}
                    <button
                      type="button"
                      onclick={() => openSteerPopover(steerId)}
                      aria-expanded={steerTarget === steerId}
                      aria-label={`Steer ${steerId}`}
                      class="inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-[11px] font-semibold transition {steerTarget ===
                      steerId
                        ? 'border-sky-500 bg-sky-600 text-white'
                        : 'border-sky-500/50 bg-sky-500/15 text-sky-700 hover:bg-sky-500/25 dark:bg-sky-500/20 dark:text-sky-200'}"
                    >
                      <span>Steer…</span>
                    </button>
                  {/if}
                  {#if liveTarget}
                    <button
                      type="button"
                      onclick={() => openLiveModal(liveTarget)}
                      class="inline-flex items-center gap-1 rounded-full border border-slate-300 bg-white px-2.5 py-1 text-[11px] font-semibold text-slate-700 hover:border-sky-500/50 hover:text-slate-950 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:text-white"
                    >
                      <span>Watch Live</span>
                    </button>
                  {:else if !steerId}
                    <span class="rounded-full border border-slate-300 bg-white px-2 py-0.5 text-[10px] font-medium text-slate-600 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400">
                      {ag.status || 'idle'}
                    </span>
                  {/if}
                </div>
              </div>

              <!-- Inline Explicit Steer Popover (CSRF-gated POST /ui/sessions/steer) -->
              {#if steerId && steerTarget === steerId}
                <form
                  onsubmit={submitSteer}
                  aria-label={`Steer popover for ${steerId}`}
                  class="mt-2.5 space-y-2 rounded-lg border border-sky-500/45 bg-white p-3 shadow-sm dark:border-sky-400/40 dark:bg-slate-900"
                >
                  <div class="flex flex-wrap items-center justify-between gap-2">
                    <div class="flex flex-wrap items-center gap-1.5">
                      <span class="font-mono text-xs font-semibold text-slate-900 dark:text-slate-100">
                        Steer {steerId}
                      </span>
                      <code class="rounded border border-sky-500/35 bg-sky-500/10 px-1.5 py-0.5 text-[10px] text-sky-700 dark:text-sky-300">
                        POST /ui/sessions/steer · CSRF
                      </code>
                    </div>
                    <button
                      type="button"
                      onclick={closeSteerPopover}
                      aria-label="Close steer popover"
                      class="text-xs text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-white"
                    >
                      ✕
                    </button>
                  </div>

                  <div
                    role="group"
                    aria-label="Steer delivery mode"
                    class="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-[11px] dark:border-slate-800 dark:bg-slate-950"
                  >
                    <button
                      type="button"
                      onclick={() => (steerMode = 'steer')}
                      aria-pressed={steerMode === 'steer'}
                      class="rounded-md px-2.5 py-0.5 font-medium transition {steerMode === 'steer'
                        ? 'bg-sky-600 text-white'
                        : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
                    >
                      Steer (interrupt turn)
                    </button>
                    <button
                      type="button"
                      onclick={() => (steerMode = 'follow_up')}
                      aria-pressed={steerMode === 'follow_up'}
                      class="rounded-md px-2.5 py-0.5 font-medium transition {steerMode === 'follow_up'
                        ? 'bg-sky-600 text-white'
                        : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
                    >
                      Follow-up (queue next)
                    </button>
                  </div>

                  <textarea
                    rows="2"
                    maxlength="4000"
                    bind:value={steerMessage}
                    placeholder="Prioritize checking warnings or provide guidance for the active turn…"
                    class="w-full resize-none rounded-lg border border-slate-300 bg-slate-50 px-2.5 py-1.5 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:placeholder-slate-500"
                  ></textarea>

                  {#if steerFeedback}
                    <div
                      role="status"
                      class="rounded-md border px-2.5 py-1 text-[11px] {steerFeedback.tone === 'ok'
                        ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-800 dark:text-emerald-200'
                        : 'border-rose-500/40 bg-rose-500/10 text-rose-800 dark:text-rose-200'}"
                    >
                      {steerFeedback.text}
                    </div>
                  {/if}

                  <div class="flex flex-wrap items-center justify-between gap-2">
                    <span class="text-[10px] text-slate-500 dark:text-slate-400">
                      Audit-logged to <code>principal_events</code> · cookie + X-CSRF-Token required
                    </span>
                    <div class="flex items-center gap-1.5">
                      <button
                        type="button"
                        onclick={closeSteerPopover}
                        class="rounded-md border border-slate-300 bg-white px-2.5 py-1 text-[11px] text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
                      >
                        Cancel
                      </button>
                      <button
                        type="submit"
                        disabled={steerBusy || !steerMessage.trim()}
                        class="rounded-md bg-sky-600 px-3 py-1 text-[11px] font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
                      >
                        {steerBusy ? 'Sending…' : steerMode === 'steer' ? 'Send Steer' : 'Send Follow-up'}
                      </button>
                    </div>
                  </div>
                </form>
              {/if}
            </div>
          {/each}
        </div>
      {/if}
    </div>

    <!-- Last 5 Finished Agents -->
    <div class="rounded-xl border border-slate-200 bg-white p-4 shadow-xs dark:border-slate-800 dark:bg-slate-900/80">
      <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
          Last 5 Finished Agents
        </h2>
        <span class="text-[11px] text-slate-500 dark:text-slate-400">
          Durable PG <code>principal_turn_telemetry</code>
        </span>
      </div>

      {#if finishedAgents.length === 0}
        <p class="rounded-lg border border-dashed border-slate-300 px-4 py-6 text-center text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
          No completed agent runs recorded yet.
        </p>
      {:else}
        <div class="space-y-1.5">
          {#each finishedAgentRows as { fa, modelName, eqMini } (fa.call_id ?? fa.agent_id)}
            <button
              type="button"
              onclick={() => {
                if (fa.call_id) void toggleExpandTurn(fa.call_id);
              }}
              class="grid w-full grid-cols-[minmax(96px,auto)_minmax(120px,1.5fr)_72px_58px_52px_56px_74px_62px] items-center gap-x-2 rounded-lg border border-slate-200 bg-slate-50/70 px-2.5 py-2 text-left text-[11px] transition hover:border-sky-500/40 hover:bg-sky-500/5 dark:border-slate-800 dark:bg-slate-950/60 dark:hover:bg-slate-800/60"
            >
              <span class="truncate rounded px-1.5 py-0.5 font-mono text-[10px] font-semibold {String(fa.harness_call || fa.source).toLowerCase().startsWith('hook:')
                ? 'bg-emerald-500/10 text-emerald-700 dark:bg-emerald-500/15 dark:text-emerald-300'
                : 'bg-sky-500/10 text-sky-700 dark:bg-sky-500/15 dark:text-sky-300'}">
                {fa.harness_call || fa.source}
              </span>
              <span class="truncate font-medium text-slate-900 dark:text-slate-100" title={fa.title || fa.agent_id}>
                {fa.title || fa.source || fa.agent_id}
              </span>
              <span class="truncate font-mono text-[10px]">
                {#if isUnreportedModel(modelName)}
                  <span class="rounded border border-slate-300/80 bg-slate-200/70 px-1 py-0 italic text-slate-500 dark:border-slate-700 dark:bg-slate-800/80 dark:text-slate-400">
                    (unreported)
                  </span>
                {:else}
                  <span class="text-sky-700 dark:text-sky-300">{modelName || '—'}</span>
                {/if}
              </span>
              <span class="text-right font-mono tabular-nums text-slate-500 dark:text-slate-400">
                {fmtBytes(fa.session_size_bytes)}
              </span>
              <span class="text-right font-mono tabular-nums text-slate-600 dark:text-slate-300">
                {fa.duration_ms !== null ? fmtDuration(fa.duration_ms / 1000) : '—'}
              </span>
              <span class="text-right font-mono tabular-nums text-slate-700 dark:text-slate-200">
                {fa.total_tokens !== null ? fmtCompactNumber(fa.total_tokens) : '—'}
              </span>
              <span class="text-right font-mono tabular-nums leading-tight">
                {#if eqMini}
                  <span class="text-amber-700 dark:text-amber-300">{eqMini}</span>
                {:else}
                  <span
                    class={fa.cost_usd && fa.cost_usd > 0
                      ? 'text-amber-700 dark:text-amber-300'
                      : fmtCostUsd(fa.cost_usd, modelName) === 'plan'
                        ? 'text-sky-700 dark:text-sky-300'
                        : 'text-emerald-700 dark:text-emerald-400'}
                  >
                    {fmtCostUsd(fa.cost_usd, modelName)}
                  </span>
                {/if}
              </span>
              <span class="text-right text-[10px] text-slate-500 dark:text-slate-400">
                {fmtRelativeTime(fa.finished_at, clockStore.nowMs)}
              </span>
            </button>
          {/each}
        </div>
      {/if}
    </div>
  </div>

  <!-- Unified Turn Telemetry Table (Strictly aligned CSS Grid across Flat & Call-Tree) -->
  <div class="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-xs dark:border-slate-800 dark:bg-slate-900/80">
    <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-4 py-3 dark:border-slate-800">
      <div class="flex flex-wrap items-center gap-2">
        <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
          Unified Turn Telemetry ({filteredTurns.length})
        </h2>

        <div class="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs dark:border-slate-800 dark:bg-slate-950">
          <button
            type="button"
            onclick={() => (appStore.sessionsTelemetryView = 'flat')}
            class="rounded-md px-2.5 py-0.5 font-medium transition {activeTelemetryView === 'flat'
              ? 'bg-sky-600 text-white'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            Flat
          </button>
          <button
            type="button"
            onclick={() => (appStore.sessionsTelemetryView = 'tree')}
            class="rounded-md px-2.5 py-0.5 font-medium transition {activeTelemetryView === 'tree'
              ? 'bg-sky-600 text-white'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            Call Tree
          </button>
        </div>

        {#if activeTelemetryView === 'tree'}
          <span class="rounded-full border border-emerald-500/40 bg-emerald-500/10 px-2 py-0.5 text-[10px] font-semibold text-emerald-700 dark:text-emerald-300">
            Hook Parentage Linked (MYPAI_PARENT_CALL_ID)
          </span>
        {/if}

        {#if selectedSessionFilter}
          <button
            type="button"
            onclick={() => (selectedSessionFilter = null)}
            class="rounded-full border border-sky-500/40 bg-sky-500/10 px-2 py-0.5 text-[11px] font-medium text-sky-700 dark:text-sky-200"
          >
            Filter: {selectedSessionFilter} ✕
          </button>
        {/if}

        {#if appStore.highlightCallId}
          <button
            type="button"
            onclick={() => (appStore.highlightCallId = null)}
            class="rounded-full border border-sky-500/40 bg-sky-500/10 px-2 py-0.5 font-mono text-[10px] text-sky-700 dark:text-sky-200"
          >
            Focus: {appStore.highlightCallId} ✕
          </button>
        {/if}
      </div>

      <div class="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs dark:border-slate-800 dark:bg-slate-950">
        {#each [
          { key: 'all', label: 'All' },
          { key: 'sessions', label: 'Sessions' },
          { key: 'hooks', label: 'Hooks' },
          { key: 'oneoffs', label: 'One-Offs' },
        ] as const as f (f.key)}
          <button
            type="button"
            onclick={() => (kindFilter = f.key)}
            class="rounded-md px-2.5 py-0.5 font-medium transition {kindFilter === f.key
              ? 'bg-sky-600 text-white'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            {f.label}
          </button>
        {/each}
      </div>
    </div>

    <div class="thin-scroll overflow-x-auto">
      <!-- Strictly Aligned Shared Column Header -->
      <div
        class="grid min-w-[960px] grid-cols-[minmax(210px,1.5fr)_minmax(170px,1.4fr)_minmax(115px,0.9fr)_68px_72px_58px_64px_64px_64px_92px] items-center gap-x-2 border-b border-slate-200 bg-slate-50 px-3 py-2 text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:border-slate-800 dark:bg-slate-950/70 dark:text-slate-400"
      >
        <div class="pl-5">Agent / Source</div>
        <div>Title / Harness</div>
        <div>Model</div>
        <div>Status</div>
        <div>When</div>
        <div class="text-right">Dur</div>
        <div class="text-right">In</div>
        <div class="text-right">Cached</div>
        <div class="text-right">Out</div>
        <div class="text-right">Cost / Eq</div>
      </div>

      {#if filteredTurns.length === 0}
        <p class="py-10 text-center text-xs text-slate-500 dark:text-slate-400">
          No telemetry turns match current filters.
        </p>
      {:else if activeTelemetryView === 'tree'}
        {#each callTreeRoots as root (root.turn.call_id)}
          <CallTreeBranch
            node={root}
            highlightCallId={appStore.highlightCallId}
            nowMs={clockStore.nowMs}
            {expandedCallId}
            {requestsByCallId}
            {loadingCallId}
            {requestErrorByCallId}
            onToggleExpand={(id) => void toggleExpandTurn(id)}
          />
        {/each}
      {:else}
        {#each flatTurnRows as { r, rowModel, rowHook, rowEq, isExpanded, subRequests, reqError } (r.call_id)}
          <div
            class="grid min-w-[960px] grid-cols-[minmax(210px,1.5fr)_minmax(170px,1.4fr)_minmax(115px,0.9fr)_68px_72px_58px_64px_64px_64px_92px] items-center gap-x-2 border-b border-slate-200/80 px-3 py-2 text-xs transition dark:border-slate-800/70 {r.status ===
            'running'
              ? 'bg-emerald-500/5 dark:bg-emerald-500/10'
              : isExpanded
                ? 'bg-sky-500/10 dark:bg-sky-500/15'
                : 'hover:bg-slate-100/80 dark:hover:bg-slate-800/40'}"
          >
            <div class="flex min-w-0 items-center gap-1.5">
              <span class="w-4 shrink-0 text-center text-[10px] text-slate-400">
                {isExpanded ? '▾' : '▸'}
              </span>
              <button
                type="button"
                onclick={() => void toggleExpandTurn(r.call_id)}
                title={r.call_id}
                class="truncate text-left font-mono text-[11px] font-semibold hover:underline {rowHook
                  ? 'text-emerald-700 dark:text-emerald-300'
                  : 'text-sky-700 dark:text-sky-300'}"
              >
                {r.source || r.session_name || r.runner}
              </button>
              {#if rowHook}
                <span class="shrink-0 rounded border border-emerald-500/40 bg-emerald-500/10 px-1 py-0 text-[9px] font-semibold tracking-wide text-emerald-700 uppercase dark:text-emerald-300">
                  hook
                </span>
              {/if}
            </div>

            <button
              type="button"
              onclick={() => void toggleExpandTurn(r.call_id)}
              class="truncate text-left text-[11px] text-slate-800 hover:text-slate-950 dark:text-slate-200 dark:hover:text-white"
              title={r.title || r.harness_call || r.runner}
            >
              {#if r.title}
                <span>{r.title}</span>
                {#if r.harness_call}
                  <span class="ml-1 text-slate-500 dark:text-slate-400">· {r.harness_call}</span>
                {/if}
              {:else}
                <span>{r.harness_call || r.runner}</span>
                {#if r.lane}
                  <span class="ml-1 text-slate-500 dark:text-slate-400">· {r.lane}</span>
                {/if}
              {/if}
            </button>

            <div class="truncate font-mono text-[11px]" title={rowModel}>
              {#if isUnreportedModel(rowModel)}
                <span class="rounded border border-slate-300/80 bg-slate-200/70 px-1.5 py-0.2 text-[10px] italic text-slate-500 dark:border-slate-700 dark:bg-slate-800/80 dark:text-slate-400">
                  (unreported)
                </span>
              {:else}
                <span class={rowHook ? 'text-emerald-700 dark:text-emerald-300' : 'text-sky-700 dark:text-sky-300'}>
                  {rowModel}
                </span>
              {/if}
            </div>

            <div class="truncate text-[11px] {statusClass(r.status)}">
              {r.status}
            </div>

            <div class="truncate text-[11px] text-slate-500 dark:text-slate-400" title={r.started_at ?? ''}>
              {r.status === 'running' ? 'now' : fmtRelativeTime(r.started_at, clockStore.nowMs)}
            </div>

            <div class="text-right font-mono text-[11px] tabular-nums text-slate-600 dark:text-slate-300">
              {fmtDuration(turnElapsedSeconds(r, clockStore.nowMs))}
            </div>

            <div class="text-right font-mono text-[11px] tabular-nums text-slate-700 dark:text-slate-200">
              {r.input_tokens !== null ? fmtCompactNumber(r.input_tokens) : '—'}
            </div>
            <div class="text-right font-mono text-[11px] tabular-nums text-emerald-700 dark:text-emerald-300">
              {r.cached_input_tokens !== null ? fmtCompactNumber(r.cached_input_tokens) : '—'}
            </div>
            <div class="text-right font-mono text-[11px] tabular-nums text-slate-700 dark:text-slate-200">
              {r.output_tokens !== null ? fmtCompactNumber(r.output_tokens) : '—'}
            </div>
            <div class="text-right font-mono text-[11px] tabular-nums leading-tight">
              <div
                class={r.cost_usd && r.cost_usd > 0
                  ? 'text-amber-700 dark:text-amber-300'
                  : r.lane === 'cloud'
                    ? 'text-sky-700 dark:text-sky-300'
                    : 'text-emerald-700 dark:text-emerald-400'}
              >
                {fmtCostUsd(r.cost_usd, rowModel, r.lane)}
              </div>
              {#if rowEq}
                <div class="text-[9px] text-amber-700/85 dark:text-amber-300/85">{rowEq}</div>
              {/if}
            </div>
          </div>

          {#if isExpanded}
            <div class="min-w-[960px] border-b border-sky-500/30 bg-sky-500/5 px-6 py-2.5 text-[11px] dark:bg-sky-950/30">
              <div class="mb-1.5 flex items-center justify-between gap-2 text-sky-800 dark:text-sky-200">
                <span class="font-medium">
                  ↳ Linked local-router HTTP sub-requests (<code>GET /ui/telemetry/turns/{r.call_id}/requests</code>)
                </span>
                <code class="text-[10px] opacity-75">{r.short_id}</code>
              </div>
              {#if loadingCallId === r.call_id}
                <p class="text-slate-500 dark:text-slate-400">Loading sub-requests…</p>
              {:else if reqError}
                <p class="text-rose-700 dark:text-rose-300">{reqError}</p>
              {:else if subRequests.length === 0}
                <p class="text-slate-500 dark:text-slate-400">
                  No linked local-router requests recorded for this call ID.
                </p>
              {:else}
                <div class="space-y-1 font-mono text-[11px]">
                  {#each subRequests as req, idx (req.id ?? idx)}
                    <div class="grid grid-cols-[72px_180px_minmax(180px,1fr)_80px_84px_64px] items-center gap-2 rounded bg-white/70 px-2.5 py-1 dark:bg-slate-900/70">
                      <span class="text-slate-500 dark:text-slate-400">
                        {req.ts ? new Date(req.ts).toLocaleTimeString([], { hour12: false }) : '—'}
                      </span>
                      <span class="truncate text-slate-800 dark:text-slate-200">{req.endpoint || 'POST /v1/chat/completions'}</span>
                      <span class="truncate text-sky-700 dark:text-sky-300">
                        {req.model || '—'}{req.resolved_model && req.resolved_model !== req.model ? ` → ${req.resolved_model}` : ''}
                      </span>
                      <span class="{req.status_code && req.status_code >= 400 ? 'text-rose-700 dark:text-rose-300' : 'text-emerald-700 dark:text-emerald-300'}">
                        {req.status_code ?? '—'} {req.status_code && req.status_code < 400 ? 'OK' : ''}
                      </span>
                      <span class="text-right tabular-nums text-sky-700 dark:text-sky-300">
                        {typeof req.tok_per_sec === 'number' ? `${req.tok_per_sec.toFixed(1)} tok/s` : '—'}
                      </span>
                      <span class="text-right tabular-nums text-slate-600 dark:text-slate-400">
                        {typeof req.duration_ms === 'number' ? fmtDuration(req.duration_ms / 1000) : '—'}
                      </span>
                    </div>
                  {/each}
                </div>
              {/if}
              {#if r.error_summary}
                <div class="mt-2 rounded border border-rose-500/35 bg-rose-500/10 px-2.5 py-1 text-rose-700 dark:text-rose-200">
                  {r.error_summary}
                </div>
              {/if}
            </div>
          {/if}
        {/each}
      {/if}
    </div>
  </div>
</section>

<SessionLiveModal
  open={liveModalOpen}
  target={liveModalTarget}
  onClose={() => {
    liveModalOpen = false;
  }}
/>
