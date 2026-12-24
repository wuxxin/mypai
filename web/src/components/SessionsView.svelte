<script lang="ts">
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
    turnElapsedSeconds,
  } from '../lib/telemetry';
  import type { AgentSession, RouterSubRequest } from '../lib/types';
  import CallTreeBranch from './CallTreeBranch.svelte';
  import SessionLiveModal, { type SessionLiveTarget } from './SessionLiveModal.svelte';

  let selectedSessionFilter = $state<string | null>(null);
  let kindFilter = $state<'all' | 'sessions' | 'oneoffs'>('all');
  let expandedCallId = $state<string | null>(null);
  let requestsByCallId = $state<Record<string, RouterSubRequest[]>>({});
  let loadingCallId = $state<string | null>(null);
  let requestErrorByCallId = $state<Record<string, string>>({});

  let liveModalOpen = $state<boolean>(false);
  let liveModalTarget = $state<SessionLiveTarget | null>(null);

  const agents = $derived(appStore.overview?.agents ?? []);
  const finishedAgents = $derived((appStore.overview?.finished_agents ?? []).slice(0, 5));
  const runningCount = $derived(appStore.activeRuns.total_running);

  const allUnifiedTurns = $derived(getUnifiedTurns(appStore.overview));

  const filteredTurns = $derived.by(() => {
    return allUnifiedTurns
      .filter((row) => {
        if (kindFilter === 'sessions') return row.kind === 'rpc' || row.caller_type === 'session';
        if (kindFilter === 'oneoffs') return row.kind === 'oneoff' && row.caller_type !== 'session';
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
      filterKey: ag.session_id || ag.id,
    })),
  );
  const flatTurnRows = $derived(
    filteredTurns.map((r) => ({
      r,
      isExpanded: expandedCallId === r.call_id,
      subRequests: requestsByCallId[r.call_id] ?? [],
      reqError: requestErrorByCallId[r.call_id] ?? null,
    })),
  );

  $effect(() => {
    const callParam = appStore.routeParams.get('call');
    if (callParam) {
      appStore.highlightCallId = callParam;
      appStore.sessionsTelemetryView = 'tree';
    }
  });

  function resolveLiveTarget(ag: AgentSession): SessionLiveTarget | null {
    const st = classifySessionStatus(ag);
    if (ag.type === 'rpc' || ag.source?.startsWith('session:') || ag.id.startsWith('session:')) {
      const name = String(ag.session_id || ag.id).replace(/^session:/, '');
      if (name === 'lifeos-ops' || name === 'principal-chat') {
        return { kind: 'rpc', sessionName: name, title: `session:${name}` };
      }
      if (st === 'running' && name) {
        return { kind: 'rpc', sessionName: name, title: `session:${name}` };
      }
    }
    if (ag.type === 'workflow' || ag.source?.startsWith('dagu:') || ag.id.startsWith('dagu:')) {
      const raw = String(ag.id || ag.session_id || '').replace(/^dagu:/, '');
      const parts = raw.split('/');
      if (parts.length >= 2 && parts[0] && parts[1]) {
        return {
          kind: 'dagu',
          dagName: parts[0],
          runId: parts.slice(1).join('/'),
          title: `dagu:${parts[0]}/${parts[1]}`,
        };
      }
    }
    return null;
  }

  function openLiveModal(target: SessionLiveTarget): void {
    liveModalTarget = target;
    liveModalOpen = true;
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
          {#each agentViewRows as { ag, tone, liveTarget, filterKey } (ag.id)}
            <div
              class="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2.5 transition {selectedSessionFilter ===
              filterKey
                ? 'border-sky-500 bg-sky-500/10 dark:bg-sky-500/15'
                : tone === 'running'
                  ? 'border-emerald-500/45 bg-emerald-500/5 dark:bg-emerald-500/10'
                  : 'border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/60'}"
            >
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

              <div class="flex shrink-0 items-center gap-2">
                {#if liveTarget}
                  <button
                    type="button"
                    onclick={() => openLiveModal(liveTarget)}
                    class="inline-flex items-center gap-1 rounded-full border border-sky-500/45 bg-sky-500/10 px-2.5 py-1 text-[11px] font-semibold text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200"
                  >
                    <span>Watch Live</span>
                  </button>
                {:else}
                  <span class="rounded-full border border-slate-300 bg-white px-2 py-0.5 text-[10px] font-medium text-slate-600 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400">
                    {ag.status || 'idle'}
                  </span>
                {/if}
              </div>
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
          {#each finishedAgents as fa (fa.call_id ?? fa.agent_id)}
            <button
              type="button"
              onclick={() => {
                if (fa.call_id) void toggleExpandTurn(fa.call_id);
              }}
              class="grid w-full grid-cols-[minmax(96px,auto)_minmax(120px,1.5fr)_64px_64px_56px_58px_56px_64px] items-center gap-x-2 rounded-lg border border-slate-200 bg-slate-50/70 px-2.5 py-2 text-left text-[11px] transition hover:border-sky-500/40 hover:bg-sky-500/5 dark:border-slate-800 dark:bg-slate-950/60 dark:hover:bg-slate-800/60"
            >
              <span class="truncate rounded bg-sky-500/10 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-sky-700 dark:bg-sky-500/15 dark:text-sky-300">
                {fa.harness_call || fa.source}
              </span>
              <span class="truncate font-medium text-slate-900 dark:text-slate-100" title={fa.title || fa.agent_id}>
                {fa.title || fa.source || fa.agent_id}
              </span>
              <span class="truncate font-mono text-[10px] text-sky-700 dark:text-sky-300">
                {fa.resolved_model || fa.model || '—'}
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
              <span
                class="text-right font-mono tabular-nums {fa.cost_usd && fa.cost_usd > 0
                  ? 'text-amber-700 dark:text-amber-300'
                  : 'text-emerald-700 dark:text-emerald-400'}"
              >
                {fmtCostUsd(fa.cost_usd, fa.resolved_model || fa.model)}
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
            class="rounded-md px-2.5 py-0.5 font-medium transition {appStore.sessionsTelemetryView ===
            'flat'
              ? 'bg-sky-600 text-white'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            Flat
          </button>
          <button
            type="button"
            onclick={() => (appStore.sessionsTelemetryView = 'tree')}
            class="rounded-md px-2.5 py-0.5 font-medium transition {appStore.sessionsTelemetryView ===
            'tree'
              ? 'bg-sky-600 text-white'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            Call Tree
          </button>
        </div>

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
        class="grid min-w-[920px] grid-cols-[minmax(190px,1.4fr)_minmax(180px,1.5fr)_minmax(110px,0.9fr)_72px_74px_60px_68px_68px_68px_72px] items-center gap-x-2 border-b border-slate-200 bg-slate-50 px-3 py-2 text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:border-slate-800 dark:bg-slate-950/70 dark:text-slate-400"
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
        <div class="text-right">Cost</div>
      </div>

      {#if filteredTurns.length === 0}
        <p class="py-10 text-center text-xs text-slate-500 dark:text-slate-400">
          No telemetry turns match current filters.
        </p>
      {:else if appStore.sessionsTelemetryView === 'tree'}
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
        {#each flatTurnRows as { r, isExpanded, subRequests, reqError } (r.call_id)}
          <div
            class="grid min-w-[920px] grid-cols-[minmax(190px,1.4fr)_minmax(180px,1.5fr)_minmax(110px,0.9fr)_72px_74px_60px_68px_68px_68px_72px] items-center gap-x-2 border-b border-slate-200/80 px-3 py-2 text-xs transition dark:border-slate-800/70 {r.status ===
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
                class="truncate text-left font-mono text-[11px] font-semibold text-sky-700 hover:underline dark:text-sky-300"
              >
                {r.source || r.session_name || r.runner}
              </button>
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

            <div class="truncate font-mono text-[11px] text-sky-700 dark:text-sky-300" title={r.resolved_model || r.model}>
              {r.resolved_model || r.model}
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
            <div
              class="text-right font-mono text-[11px] tabular-nums {r.cost_usd && r.cost_usd > 0
                ? 'text-amber-700 dark:text-amber-300'
                : 'text-emerald-700 dark:text-emerald-400'}"
            >
              {fmtCostUsd(r.cost_usd, r.resolved_model || r.model)}
            </div>
          </div>

          {#if isExpanded}
            <div class="min-w-[920px] border-b border-sky-500/30 bg-sky-500/5 px-6 py-2.5 text-[11px] dark:bg-sky-950/30">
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
