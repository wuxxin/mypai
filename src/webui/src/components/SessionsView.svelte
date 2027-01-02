<script lang="ts">
  import { untrack } from 'svelte';
  import { ApiError, fetchCallTree, fetchTurnRouterRequests } from '../lib/api';
  import { clockStore } from '../lib/clock.svelte';
  import {
    fmtCompactNumber,
    fmtCostUsd,
    fmtDuration,
    fmtRelativeTime,
  } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import {
    ROOT_SESSION_CLASS_FILTERS,
    buildCallTree,
    extractSessionContextMeta,
    getUnifiedTurns,
    matchesRootSessionClass,
    matchesSessionFilter,
    normalizeApiCallTree,
    resolveFinishedLiveTarget,
    resolveFormalLifecycleState,
    resolveLiveTarget,
    resolveSessionAbortTarget,
    resolveSessionSteerability,
    roiGradeMeta,
    turnElapsedSeconds,
    type CallTreeNode,
    type FormalLifecycleState,
    type NormalizedApiCallTree,
    type RootSessionClassFilter,
  } from '../lib/telemetry';
  import type {
    AgentSession,
    CallTreeApiResponse,
    GatewayLiveRosterResponse,
    NormalizedTurn,
    RouterSubRequest,
    SessionLiveDaguResponse,
    SessionLiveRpcResponse,
    SessionLiveTarget,
    TelemetryRoiResponse,
    TelemetrySummaryResponse,
  } from '../lib/types';
  import { abortLiveSession, type WeeklyRollupsResponse } from '../lib/weekly';
  import CallTreeBranch from './CallTreeBranch.svelte';
  import SessionLivePane from './SessionLivePane.svelte';
  import SessionsUsageStrip from './SessionsUsageStrip.svelte';
  import WeeklyRollupsPanel from './WeeklyRollupsPanel.svelte';

  export type SessionsRightTab = 'telemetry' | 'weekly' | 'live';

  interface Props {
    wide?: boolean;
    halfPane?: 'left' | 'right';
    onHalfPaneChange?: (pane: 'left' | 'right') => void;
    inspectorFullscreen?: boolean;
    onInspectorFullscreenChange?: (open: boolean) => void;
    onDiscussItem?: (ctx: { kind: string; id: string; title: string; summary?: string }) => void;
    initialAgents?: AgentSession[];
    initialSummary?: TelemetrySummaryResponse | null;
    initialTurns?: NormalizedTurn[];
    initialTelemetryView?: 'flat' | 'tree';
    initialRightTab?: SessionsRightTab;
    initialLiveTarget?: SessionLiveTarget | null;
    initialLiveRpc?: SessionLiveRpcResponse | null;
    initialLiveDagu?: SessionLiveDaguResponse | null;
    initialGatewayLive?: GatewayLiveRosterResponse | null;
    initialWeekly?: WeeklyRollupsResponse | null;
    initialRoi?: TelemetryRoiResponse | null;
    initialCallTree?: CallTreeApiResponse | null;
  }

  let {
    wide = true,
    halfPane: halfPaneProp,
    onHalfPaneChange,
    inspectorFullscreen: fullscreenProp,
    onInspectorFullscreenChange,
    onDiscussItem,
    initialAgents,
    initialSummary,
    initialTurns,
    initialTelemetryView,
    initialRightTab = 'telemetry',
    initialLiveTarget = null,
    initialLiveRpc = null,
    initialLiveDagu = null,
    initialGatewayLive = null,
    initialWeekly = null,
    initialRoi = null,
    initialCallTree = null,
  }: Props = $props();

  let rightTab = $state<SessionsRightTab>(untrack(() => initialRightTab));
  let internalHalfPane = $state<'left' | 'right'>('left');
  let internalFullscreen = $state<boolean>(false);

  let selectedSessionFilter = $state<string | null>(null);
  let focusedAgentId = $state<string | null>(null);
  let focusedTurnId = $state<string | null>(null);
  let focusedPane = $state<'left' | 'right'>('left');
  let kindFilter = $state<'all' | 'sessions' | 'hooks' | 'oneoffs'>('all');
  let rootClassFilter = $state<RootSessionClassFilter>('all');
  let expandedCallId = $state<string | null>(null);
  let collapsedTreeIds = $state<Set<string>>(new Set());
  let requestsByCallId = $state<Record<string, RouterSubRequest[]>>({});
  let loadingCallId = $state<string | null>(null);
  let requestErrorByCallId = $state<Record<string, string>>({});
  let apiCallTree = $state<NormalizedApiCallTree | null>(
    untrack(() => (initialCallTree ? normalizeApiCallTree(initialCallTree) : null)),
  );
  let callTreeLoading = $state<boolean>(false);
  let callTreeError = $state<string | null>(null);

  let liveTarget = $state<SessionLiveTarget | null>(untrack(() => initialLiveTarget));
  let abortingId = $state<string | null>(null);

  const activeHalfPane = $derived<'left' | 'right'>(halfPaneProp ?? internalHalfPane);
  const isFullscreen = $derived<boolean>(fullscreenProp ?? internalFullscreen);
  const agents = $derived(initialAgents ?? appStore.overview?.agents ?? []);
  const gatewayRoster = $derived<GatewayLiveRosterResponse | null>(
    initialGatewayLive ?? appStore.gatewayLive,
  );
  const gatewayInFlightCount = $derived(gatewayRoster?.in_flight_count ?? 0);
  const gatewayIsRunning = $derived(
    Boolean(gatewayRoster?.busy || gatewayInFlightCount > 0 || gatewayRoster?.state === 'running'),
  );
  const finishedAgents = $derived((appStore.overview?.finished_agents ?? []).slice(0, 5));
  const activeTelemetryView = $derived(initialTelemetryView ?? appStore.sessionsTelemetryView);
  const allUnifiedTurns = $derived(initialTurns ?? getUnifiedTurns(appStore.overview));

  const agentViewRows = $derived(
    agents.map((ag) => {
      const rec = ag as unknown as Record<string, unknown>;
      const lc = resolveFormalLifecycleState(rec);
      const steer = resolveSessionSteerability(rec);
      const live = resolveLiveTarget(ag);
      const abortTarget = resolveSessionAbortTarget(rec);
      const ctxMeta = extractSessionContextMeta(rec);
      const stallReason =
        typeof rec.stall_reason === 'string' && rec.stall_reason.trim()
          ? rec.stall_reason.trim()
          : null;
      const filterKey = ag.session_id || ag.id;
      return {
        ag,
        lc,
        steer,
        liveTarget: live,
        abortTarget,
        ctxMeta,
        stallReason,
        filterKey,
        isStalled: lc === 'stalled',
        isSelectedFilter: selectedSessionFilter === filterKey,
        standbyLabel: formatStandbyMin(ag.idle_remaining_s),
      };
    }),
  );

  const runningRosterCount = $derived(
    agentViewRows.filter((r) => r.lc === 'running').length,
  );
  const stalledRosterCount = $derived(
    agentViewRows.filter((r) => r.lc === 'stalled').length,
  );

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

  const activeRoi = $derived<TelemetryRoiResponse | null>(initialRoi ?? appStore.telemetryRoi);
  const roiHookRows = $derived(
    (activeRoi?.hooks ?? []).slice(0, 6).map((hk) => ({
      hk,
      gm: roiGradeMeta(hk.roi_grade),
    })),
  );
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
      .filter((row) => matchesRootSessionClass(row, rootClassFilter))
      .filter((row) => matchesSessionFilter(row, selectedSessionFilter))
      .sort((a, b) => String(b.started_at ?? '').localeCompare(String(a.started_at ?? '')));
  });

  const callTreeRoots = $derived(buildCallTree(filteredTurns));

  interface FlattenedTreeRow {
    node: CallTreeNode;
    isLastChild: boolean;
    hasChildren: boolean;
    isCollapsed: boolean;
  }

  const flattenedTreeRows = $derived.by<FlattenedTreeRow[]>(() => {
    const out: FlattenedTreeRow[] = [];
    function walk(nodes: readonly CallTreeNode[]): void {
      nodes.forEach((node, idx) => {
        const hasChildren = node.children.length > 0;
        const isCollapsed = collapsedTreeIds.has(node.turn.call_id);
        out.push({
          node,
          isLastChild: idx === nodes.length - 1,
          hasChildren,
          isCollapsed,
        });
        if (hasChildren && !isCollapsed) {
          walk(node.children);
        }
      });
    }
    walk(callTreeRoots);
    return out;
  });

  const treeDisplayRows = $derived(
    flattenedTreeRows.map((entry) => {
      const r = entry.node.turn;
      return {
        ...entry,
        r,
        rowModel: r.resolved_model || r.model,
        rowHook: isHookTurn(r),
        rowEq: formatApiEquivMini(r.api_equiv_usd),
        isExpanded: expandedCallId === r.call_id,
        subRequests: requestsByCallId[r.call_id] ?? [],
        reqError: requestErrorByCallId[r.call_id] ?? null,
        totalTok: (r.input_tokens ?? 0) + (r.output_tokens ?? 0),
      };
    }),
  );

  const flatDisplayRows = $derived(
    filteredTurns.map((r) => ({
      r,
      rowModel: r.resolved_model || r.model,
      rowHook: isHookTurn(r),
      rowEq: formatApiEquivMini(r.api_equiv_usd),
      isExpanded: expandedCallId === r.call_id,
      subRequests: requestsByCallId[r.call_id] ?? [],
      reqError: requestErrorByCallId[r.call_id] ?? null,
      totalTok: (r.input_tokens ?? 0) + (r.output_tokens ?? 0),
    })),
  );

  const finishedAgentRows = $derived(
    finishedAgents.map((fa) => ({
      fa,
      modelName: fa.resolved_model || fa.model || '',
      eqMini: formatApiEquivMini(fa.api_equiv_usd),
      liveTarget: resolveFinishedLiveTarget(fa),
    })),
  );

  $effect(() => {
    const callParam = appStore.routeParams.get('call');
    if (callParam) {
      appStore.highlightCallId = callParam;
      appStore.sessionsTelemetryView = 'tree';
      rightTab = 'telemetry';
    }
  });

  function setHalfPane(next: 'left' | 'right'): void {
    internalHalfPane = next;
    onHalfPaneChange?.(next);
  }

  function setFullscreen(next: boolean): void {
    internalFullscreen = next;
    onInspectorFullscreenChange?.(next);
  }

  function openLiveTarget(target: SessionLiveTarget): void {
    liveTarget = target;
    rightTab = 'live';
    if (!wide) {
      setHalfPane('right');
    }
  }

  async function handleQuickAbort(targetId: string): Promise<void> {
    if (abortingId) return;
    abortingId = targetId;
    try {
      const res = await abortLiveSession(targetId);
      if (res.ok) {
        appStore.pushToast(`Aborted ${res.target}`, 'ok');
        void appStore.refreshOverview(false);
      } else {
        appStore.pushToast(res.error || `Failed to abort ${targetId}`, 'bad');
      }
    } catch (err) {
      appStore.pushToast(
        err instanceof ApiError
          ? err.message
          : err instanceof Error
            ? err.message
            : `Failed to abort ${targetId}`,
        'bad',
      );
    } finally {
      abortingId = null;
    }
  }

  function toggleTreeCollapse(callId: string): void {
    const next = new Set(collapsedTreeIds);
    if (next.has(callId)) next.delete(callId);
    else next.add(callId);
    collapsedTreeIds = next;
  }

  function formatTurnTimeRange(
    startedAt: string | null | undefined,
    finishedAt: string | null | undefined,
  ): string | null {
    const fmt = (iso: string | null | undefined): string | null => {
      if (!iso) return null;
      const d = new Date(iso);
      return Number.isNaN(d.getTime()) ? null : d.toLocaleTimeString([], { hour12: false });
    };
    const start = fmt(startedAt);
    if (!start) return null;
    const end = fmt(finishedAt);
    return end && end !== start ? `${start} → ${end}` : start;
  }

  async function toggleExpandTurn(callId: string): Promise<void> {
    if (!callId) return;
    if (expandedCallId === callId) {
      expandedCallId = null;
      return;
    }
    expandedCallId = callId;
    if (callId in requestsByCallId) return;

    const matchedTurn = allUnifiedTurns.find((t) => t.call_id === callId);
    if ((matchedTurn?.lane ?? '').toLowerCase() === 'cloud') {
      requestsByCallId = { ...requestsByCallId, [callId]: [] };
      return;
    }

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
              : 'Failed to load sub-requests',
      };
    } finally {
      if (loadingCallId === callId) loadingCallId = null;
    }
  }

  function lifecycleBadgeClass(lc: FormalLifecycleState): string {
    if (lc === 'running') {
      return 'border-emerald-500/50 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
    }
    if (lc === 'stalled') {
      return 'border-rose-500/60 bg-rose-500/20 text-rose-700 dark:text-rose-200';
    }
    if (lc === 'waiting') {
      return 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:text-amber-200';
    }
    if (lc === 'aborted') {
      return 'border-rose-500/40 bg-rose-500/10 text-rose-700 dark:text-rose-300';
    }
    if (lc === 'idle') {
      return 'border-sky-500/40 bg-sky-500/10 text-sky-700 dark:text-sky-200';
    }
    return 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-400';
  }

  function lifecycleDotClass(lc: FormalLifecycleState): string {
    if (lc === 'running') return 'animate-pulse bg-emerald-400';
    if (lc === 'stalled') return 'animate-pulse bg-rose-500';
    if (lc === 'waiting') return 'bg-amber-400';
    if (lc === 'idle') return 'bg-sky-400';
    return 'bg-slate-400 dark:bg-slate-600';
  }

  function turnStatusClass(status: string): string {
    if (status === 'running') return 'text-sky-600 dark:text-sky-300 font-semibold';
    if (status === 'done' || status === 'completed' || status === 'success') {
      return 'text-emerald-700 dark:text-emerald-300';
    }
    if (status === 'error' || status === 'failed') return 'text-rose-700 dark:text-rose-300 font-semibold';
    if (status === 'cancelled' || status === 'aborted') return 'text-amber-700 dark:text-amber-300';
    return 'text-slate-500 dark:text-slate-400';
  }

  async function loadCallTreeForId(callId: string): Promise<void> {
    if (!callId) return;
    callTreeLoading = true;
    callTreeError = null;
    try {
      const payload = await fetchCallTree(callId);
      const normalized = normalizeApiCallTree(payload);
      apiCallTree = normalized;
      requestsByCallId = { ...requestsByCallId, ...normalized.requestsByCallId };
      appStore.sessionsTelemetryView = 'tree';
      appStore.highlightCallId = callId;
    } catch (err) {
      callTreeError =
        err instanceof ApiError
          ? err.message
          : err instanceof Error
            ? err.message
            : 'Failed to load recursive call tree';
    } finally {
      callTreeLoading = false;
    }
  }

  function handleWindowKeydown(ev: KeyboardEvent): void {
    if (appStore.hotkeysModalOpen) return;
    if (typeof window !== 'undefined' && appStore.activeView !== 'sessions' && !initialAgents) {
      return;
    }
    if (ev.key === 'Escape') {
      if (apiCallTree && !initialCallTree) {
        apiCallTree = null;
        return;
      }
      if (isFullscreen) {
        setFullscreen(false);
        return;
      }
      if (expandedCallId) {
        expandedCallId = null;
        return;
      }
      if (selectedSessionFilter) {
        selectedSessionFilter = null;
        focusedAgentId = null;
        return;
      }
      if (!wide && activeHalfPane === 'right') {
        setHalfPane('left');
      }
      return;
    }
    const target = ev.target as HTMLElement | null;
    const editable =
      target &&
      (target.tagName === 'INPUT' ||
        target.tagName === 'TEXTAREA' ||
        target.tagName === 'SELECT' ||
        target.isContentEditable);
    if (editable || ev.altKey || ev.shiftKey || ev.ctrlKey || ev.metaKey) {
      return;
    }

    const key = ev.key.toLowerCase();
    const onLeftPane = !wide ? activeHalfPane === 'left' : focusedPane === 'left';

    if (ev.key === '1') {
      ev.preventDefault();
      rightTab = 'telemetry';
      focusedPane = 'right';
      if (!wide) setHalfPane('right');
      return;
    }
    if (ev.key === '2') {
      ev.preventDefault();
      rightTab = 'weekly';
      focusedPane = 'right';
      if (!wide) setHalfPane('right');
      return;
    }
    if (ev.key === '3') {
      ev.preventDefault();
      rightTab = 'live';
      focusedPane = 'right';
      if (!wide) setHalfPane('right');
      return;
    }
    if (key === 'r') {
      ev.preventDefault();
      void appStore.refreshOverview(true);
      return;
    }
    if (key === 't' && rightTab === 'telemetry') {
      ev.preventDefault();
      appStore.sessionsTelemetryView = activeTelemetryView === 'tree' ? 'flat' : 'tree';
      return;
    }
    if (ev.key === 'ArrowLeft' || key === 'a') {
      ev.preventDefault();
      focusedPane = 'left';
      if (!wide) setHalfPane('left');
      return;
    }
    if (ev.key === 'ArrowRight' || key === 'd') {
      ev.preventDefault();
      focusedPane = 'right';
      if (!wide) setHalfPane('right');
      return;
    }

    // Focus Halo vertical movement: ↑/↓ + w/s + j/k
    const moveUp = ev.key === 'ArrowUp' || key === 'w' || key === 'k';
    const moveDown = ev.key === 'ArrowDown' || key === 's' || key === 'j';
    if (moveUp || moveDown) {
      if (onLeftPane) {
        if (agentViewRows.length === 0) return;
        ev.preventDefault();
        const curIdx = agentViewRows.findIndex(
          (row) => row.ag.id === focusedAgentId || (focusedAgentId === null && row.isSelectedFilter),
        );
        const nextIdx = moveDown
          ? curIdx < 0
            ? 0
            : Math.min(agentViewRows.length - 1, curIdx + 1)
          : curIdx <= 0
            ? 0
            : curIdx - 1;
        const nextRow = agentViewRows[nextIdx];
        if (nextRow) {
          focusedAgentId = nextRow.ag.id;
          selectedSessionFilter = nextRow.filterKey;
          if (typeof document !== 'undefined') {
            if (document.activeElement instanceof HTMLElement && document.activeElement.tagName === 'BUTTON') {
              document.activeElement.blur();
            }
            const esc =
              typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
                ? CSS.escape(nextRow.ag.id)
                : nextRow.ag.id.replace(/["\\]/g, '\\$&');
            document
              .querySelector(`[data-session-row-id="${esc}"]`)
              ?.scrollIntoView({ block: 'nearest' });
          }
        }
      } else if (rightTab === 'telemetry') {
        const turnIds =
          activeTelemetryView === 'tree'
            ? treeDisplayRows.map((entry) => entry.r.call_id)
            : flatDisplayRows.map((entry) => entry.r.call_id);
        if (turnIds.length === 0) return;
        ev.preventDefault();
        const curIdx = focusedTurnId ? turnIds.indexOf(focusedTurnId) : -1;
        const nextIdx = moveDown
          ? curIdx < 0
            ? 0
            : Math.min(turnIds.length - 1, curIdx + 1)
          : curIdx <= 0
            ? 0
            : curIdx - 1;
        const nextId = turnIds[nextIdx];
        if (nextId) {
          focusedTurnId = nextId;
          if (typeof document !== 'undefined') {
            const esc =
              typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
                ? CSS.escape(nextId)
                : nextId.replace(/["\\]/g, '\\$&');
            document
              .querySelector(`[data-turn-row-id="${esc}"]`)
              ?.scrollIntoView({ block: 'nearest' });
          }
        }
      }
      return;
    }

    if (ev.key === 'Enter') {
      if (target && target.tagName === 'BUTTON' && !target.hasAttribute('data-session-select-btn')) {
        return;
      }
      if (onLeftPane) {
        const activeRow =
          agentViewRows.find((row) => row.ag.id === focusedAgentId) ??
          agentViewRows.find((row) => row.isSelectedFilter) ??
          agentViewRows[0];
        if (!activeRow) return;
        ev.preventDefault();
        focusedAgentId = activeRow.ag.id;
        if (activeRow.liveTarget) {
          openLiveTarget(activeRow.liveTarget);
          focusedPane = 'right';
        } else {
          selectedSessionFilter = activeRow.filterKey;
          rightTab = 'telemetry';
          focusedPane = 'right';
          if (!wide) setHalfPane('right');
        }
      } else if (rightTab === 'telemetry' && focusedTurnId) {
        ev.preventDefault();
        void toggleExpandTurn(focusedTurnId);
      }
    }
  }

  const liveTabLabel = $derived.by(() => {
    if (!liveTarget) return 'Live';
    if (liveTarget.kind === 'gateway') return 'Live: mypai-gateway';
    if (liveTarget.kind === 'rpc') return `Live: ${liveTarget.sessionName}`;
    return `Live: ${liveTarget.dagName}`;
  });

  const showLeftPane = $derived(!isFullscreen && (wide || activeHalfPane === 'left'));
  const showRightPane = $derived(isFullscreen || wide || activeHalfPane === 'right');

  function formatStandbyMin(sec: number | null | undefined): string | null {
    if (typeof sec !== 'number' || !Number.isFinite(sec) || sec <= 0) return null;
    const mins = Math.ceil(sec / 60);
    return `standby in ${mins}m`;
  }
</script>

<svelte:window onkeydown={handleWindowKeydown} />

{#snippet turnDetailsPanel(
  r: NormalizedTurn,
  subRequests: RouterSubRequest[],
  reqError: string | null,
)}
  <div class="space-y-1.5 border-b border-sky-500/25 bg-sky-500/5 px-4 py-2 text-[11px] dark:bg-sky-950/25">
    {#if r.title}
      <div class="break-words font-medium text-slate-800 dark:text-slate-100">{r.title}</div>
    {/if}

    <div class="flex flex-wrap items-center gap-x-2.5 gap-y-1 font-mono text-[10px] text-slate-600 dark:text-slate-300">
      <span>{r.runner}{r.lane ? ` · ${r.lane}` : ''}</span>
      {#if r.harness_call}
        <span class="text-slate-500 dark:text-slate-400">{r.harness_call}</span>
      {/if}
      {#if r.resolved_model && r.model && r.resolved_model !== r.model}
        <span class="text-sky-700 dark:text-sky-300">{r.model} → {r.resolved_model}</span>
      {/if}
      {#if r.input_tokens !== null}
        <span>in {fmtCompactNumber(r.input_tokens)}</span>
      {/if}
      {#if r.cached_input_tokens !== null && r.cached_input_tokens > 0}
        <span class="text-emerald-700 dark:text-emerald-300">cached {fmtCompactNumber(r.cached_input_tokens)}</span>
      {/if}
      {#if r.output_tokens !== null}
        <span>out {fmtCompactNumber(r.output_tokens)}</span>
      {/if}
      {#if typeof r.tool_calls === 'number' && r.tool_calls > 0}
        <span>{r.tool_calls} {r.tool_calls === 1 ? 'tool' : 'tools'}</span>
      {/if}
      {#if formatTurnTimeRange(r.started_at, r.finished_at)}
        <span class="text-slate-500 dark:text-slate-400">
          {formatTurnTimeRange(r.started_at, r.finished_at)}
        </span>
      {/if}
      <span class="ml-auto text-slate-400 dark:text-slate-500" title={r.call_id}>{r.short_id}</span>
    </div>

    {#if r.error_summary}
      <div class="rounded border border-rose-500/35 bg-rose-500/10 px-2 py-1 text-[10px] text-rose-700 dark:text-rose-200">
        {r.error_summary}
      </div>
    {/if}

    {#if loadingCallId === r.call_id}
      <p class="text-[10px] text-slate-500">Loading local-router calls…</p>
    {:else if reqError}
      <p class="text-[10px] text-rose-700 dark:text-rose-300">{reqError}</p>
    {:else if subRequests.length > 0}
      <div class="space-y-1 pt-0.5 font-mono text-[10px]">
        <div class="text-[9px] font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
          Local-router calls ({subRequests.length})
        </div>
        {#each subRequests as req, idx (req.id ?? idx)}
          <div class="flex flex-wrap items-center justify-between gap-2 rounded bg-white/80 px-2 py-1 dark:bg-slate-900/75">
            <span class="truncate text-sky-700 dark:text-sky-300">
              {req.model || '—'}{req.resolved_model && req.resolved_model !== req.model ? ` → ${req.resolved_model}` : ''}
            </span>
            <div class="flex items-center gap-2">
              <span class={req.status_code && req.status_code >= 400 ? 'text-rose-600' : 'text-emerald-600'}>
                {req.status_code ?? '—'}
              </span>
              <span>
                {typeof req.tok_per_sec === 'number' ? `${req.tok_per_sec.toFixed(1)} t/s` : '—'}
              </span>
              <span class="text-slate-500">
                {typeof req.duration_ms === 'number' ? fmtDuration(req.duration_ms / 1000) : '—'}
              </span>
            </div>
          </div>
        {/each}
      </div>
    {/if}
  </div>
{/snippet}

<section
  data-testid="sessions-5050-view"
  class="flex h-full min-h-0 flex-col gap-2 overflow-hidden"
>
  {#if !wide}
    <!-- Half-Screen (<1180px) Segmented Switcher -->
    <div class="flex shrink-0 items-center justify-between gap-2">
      <div
        role="tablist"
        aria-label="Sessions view panes"
        class="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs dark:border-slate-800 dark:bg-slate-900"
      >
        <button
          type="button"
          role="tab"
          aria-selected={activeHalfPane === 'left'}
          onclick={() => setHalfPane('left')}
          class="rounded-md px-2.5 py-1 font-medium transition {activeHalfPane === 'left'
            ? 'bg-sky-600 text-white'
            : 'text-slate-600 dark:text-slate-400'}"
        >
          Sessions
        </button>
        {#each [
          { key: 'telemetry', label: 'Telemetry' },
          { key: 'weekly', label: 'Weekly' },
          { key: 'live', label: 'Live' },
        ] as const as tab (tab.key)}
          <button
            type="button"
            role="tab"
            aria-selected={activeHalfPane === 'right' && rightTab === tab.key}
            onclick={() => {
              rightTab = tab.key;
              setHalfPane('right');
            }}
            class="rounded-md px-2.5 py-1 font-medium transition {activeHalfPane === 'right' &&
            rightTab === tab.key
              ? 'bg-sky-600 text-white'
              : 'text-slate-600 dark:text-slate-400'}"
          >
            {tab.label}
          </button>
        {/each}
      </div>
    </div>
  {/if}

  <div
    class="grid min-h-0 flex-1 gap-2.5 overflow-hidden {wide && !isFullscreen
      ? 'grid-cols-2'
      : 'grid-cols-1'}"
  >
    <!-- LEFT 50%: Compact KPI Usage Bar + Formal Lifecycle Roster + Recent Finished (5) -->
    {#if showLeftPane}
      <div
        data-testid="sessions-left-roster"
        class="ui-panel flex min-h-0 flex-col overflow-hidden"
      >
        <SessionsUsageStrip
          summary={initialSummary ?? appStore.telemetrySummary}
          range={appStore.telemetrySummaryRange}
          loading={appStore.telemetrySummaryLoading}
          error={appStore.telemetrySummaryError}
          onRangeChange={(nextRange) => void appStore.refreshTelemetrySummary(nextRange)}
        />

        <!-- Active & Named Sessions Roster -->
        <div class="flex min-h-0 flex-1 flex-col overflow-hidden">
          <div class="flex shrink-0 items-center justify-between gap-2 border-b border-[var(--border-hairline)] px-3 py-2">
            <div class="flex flex-wrap items-center gap-1.5">
              <h2 class="text-[11px] font-semibold tracking-wider text-[var(--accent)] uppercase">
                Active &amp; Named Sessions ({agents.length + 1})
              </h2>
              {#if runningRosterCount > 0}
                <span class="rounded-full border border-emerald-500/45 bg-emerald-500/15 px-2 py-0.2 text-[10px] font-semibold text-emerald-700 dark:text-emerald-200">
                  {runningRosterCount} running
                </span>
              {/if}
              {#if stalledRosterCount > 0}
                <span class="rounded-full border border-rose-500/55 bg-rose-500/15 px-2 py-0.2 text-[10px] font-semibold text-rose-700 dark:text-rose-200">
                  {stalledRosterCount} stalled
                </span>
              {/if}
            </div>
            <button
              type="button"
              onclick={() => {
                void appStore.refreshOverview(true);
                void appStore.refreshGatewayLive();
              }}
              class="rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-0.5 text-[10px] font-medium text-[var(--text-primary)] hover:border-[var(--border-strong)]"
            >
              ↻ Refresh
            </button>
          </div>

          <div class="thin-scroll min-h-0 flex-1 space-y-1.5 overflow-y-auto p-2.5">
            <!-- First-Class Control-Plane Runner: mypai-gateway -->
            <div
              data-testid="roster-mypai-gateway"
              data-lifecycle-state={gatewayIsRunning ? 'running' : 'idle'}
              data-session-row-id="mypai-gateway"
              class="rounded-lg border px-3 py-2 transition {selectedSessionFilter === 'mypai-gateway'
                ? 'mypai-focus-halo ui-card-selected'
                : gatewayIsRunning
                  ? 'border-[var(--ok-border)] bg-[var(--ok-surface)]'
                  : 'border-[var(--border-hairline)] bg-[var(--surface-elevated)] hover:border-[var(--border-subtle)]'}"
            >
              <div class="flex items-start justify-between gap-2">
                <button
                  type="button"
                  data-session-select-btn="true"
                  onclick={() => {
                    focusedPane = 'left';
                    focusedAgentId = 'mypai-gateway';
                    selectedSessionFilter =
                      selectedSessionFilter === 'mypai-gateway' ? null : 'mypai-gateway';
                    rootClassFilter = selectedSessionFilter === 'mypai-gateway' ? 'gateway' : 'all';
                    rightTab = 'telemetry';
                  }}
                  class="min-w-0 flex-1 text-left focus:outline-none"
                >
                  <div class="flex flex-wrap items-center gap-1.5">
                    <span
                      class="h-1.5 w-1.5 shrink-0 rounded-full {gatewayIsRunning
                        ? 'animate-pulse bg-emerald-500 dark:bg-emerald-400'
                        : 'bg-sky-500 dark:bg-sky-400'}"
                    ></span>
                    <span class="truncate font-mono text-xs font-semibold text-[var(--text-heading)]">
                      mypai-gateway
                    </span>
                    <span
                      class="rounded border px-1.5 py-0.2 text-[9px] font-semibold uppercase {gatewayIsRunning
                        ? 'border-[var(--ok-border)] bg-[var(--ok-surface)] text-[var(--tone-ok)]'
                        : 'border-[var(--accent-border)] bg-[var(--accent-surface)] text-[var(--accent)]'}"
                    >
                      {gatewayIsRunning ? 'running' : 'idle'}
                    </span>
                    {#if gatewayRoster?.active_model}
                      <span class="font-mono text-[10px] text-[var(--text-muted)]">
                        {gatewayRoster.active_model}
                      </span>
                    {/if}
                  </div>
                  <div class="mt-0.5 flex flex-wrap items-center gap-1.5 pl-3 font-mono text-[10px] tabular-nums text-[var(--text-muted)]">
                    <span>control-plane</span>
                    <span>· {gatewayInFlightCount} in-flight</span>
                    {#if (gatewayRoster?.active_tokens?.total ?? 0) > 0}
                      <span>· {fmtCompactNumber(gatewayRoster?.active_tokens?.total ?? 0)} tok</span>
                    {/if}
                    {#if (gatewayRoster?.recent_calls?.length ?? 0) > 0}
                      <span>· {gatewayRoster?.recent_calls?.length ?? 0} recent</span>
                    {/if}
                  </div>
                </button>

                <div class="flex shrink-0 items-center gap-1">
                  <button
                    type="button"
                    aria-label="Live view mypai-gateway"
                    onclick={() => openLiveTarget({ kind: 'gateway', title: 'mypai-gateway' })}
                    class="rounded border border-[var(--accent-border)] bg-[var(--accent-surface)] px-2 py-0.5 text-[10px] font-semibold text-[var(--accent)] hover:opacity-90"
                  >
                    Live
                  </button>
                </div>
              </div>
            </div>

            {#if agents.length === 0}
              <p class="rounded-lg border border-dashed border-[var(--border-hairline)] py-6 text-center text-xs text-[var(--text-muted)]">
                No active agent sessions or workflow runs.
              </p>
            {:else}
              {#each agentViewRows as { ag, lc, steer, liveTarget: rowLive, abortTarget, ctxMeta, stallReason, filterKey, isStalled, isSelectedFilter, standbyLabel } (ag.id)}
                <div
                  data-lifecycle-state={lc}
                  data-session-row-id={ag.id}
                  class="rounded-lg border px-3 py-2 transition {isStalled
                    ? 'border-rose-500/65 bg-rose-500/10 dark:bg-rose-950/35'
                    : (focusedPane === 'left' && focusedAgentId === ag.id) || isSelectedFilter
                      ? 'mypai-focus-halo bg-sky-500/10 dark:bg-sky-500/15'
                      : lc === 'running'
                        ? 'border-emerald-500/45 bg-emerald-500/[0.04] dark:bg-emerald-950/15'
                        : 'border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/60'}"
                >
                  <div class="flex items-start justify-between gap-2">
                    <button
                      type="button"
                      data-session-select-btn="true"
                      onclick={() => {
                        focusedPane = 'left';
                        focusedAgentId = ag.id;
                        selectedSessionFilter = isSelectedFilter ? null : filterKey;
                        rightTab = 'telemetry';
                      }}
                      class="min-w-0 flex-1 text-left focus:outline-none"
                    >
                      <div class="flex flex-wrap items-center gap-1.5">
                        <span class="h-1.5 w-1.5 shrink-0 rounded-full {lifecycleDotClass(lc)}"></span>
                        <span class="truncate font-mono text-xs font-semibold text-slate-900 dark:text-slate-100">
                          {ag.session_title || ag.title || ag.id}
                        </span>
                        <span class="rounded border px-1.5 py-0.2 text-[9px] font-semibold uppercase {lifecycleBadgeClass(lc)}">
                          {lc}
                        </span>
                        {#if ag.llm}
                          <span class="font-mono text-[10px] text-slate-500">{ag.llm}</span>
                        {/if}
                      </div>

                      <div class="mt-0.5 flex flex-wrap items-center gap-1.5 pl-3 font-mono text-[10px] text-slate-500 dark:text-slate-400">
                        <span>{ag.type}</span>
                        {#if ag.peers_role}
                          <span>· {ag.peers_role}</span>
                        {/if}
                        {#if ctxMeta.contextTokens !== null}
                          <span>
                            · ctx {fmtCompactNumber(ctxMeta.contextTokens)}{ctxMeta.maxContextTokens ? `/${fmtCompactNumber(ctxMeta.maxContextTokens)}` : ''}
                          </span>
                        {/if}
                        {#if ag.turn_count !== null && ag.turn_count > 0}
                          <span>· {ag.turn_count} turns</span>
                        {/if}
                        {#if standbyLabel}
                          <span>· {standbyLabel}</span>
                        {/if}
                        {#if steer.steerable}
                          <span class="text-sky-700 dark:text-sky-300">· steerable</span>
                        {/if}
                      </div>

                      {#if isStalled && stallReason}
                        <div class="mt-1 pl-3 font-mono text-[10px] font-semibold text-rose-700 dark:text-rose-300">
                          ⚠ {stallReason}
                        </div>
                      {/if}
                    </button>

                    <div class="flex shrink-0 items-center gap-1">
                      {#if rowLive}
                        <button
                          type="button"
                          onclick={() => openLiveTarget(rowLive)}
                          aria-label={`Live view ${ag.id}`}
                          class="rounded border border-sky-500/50 bg-sky-500/15 px-2 py-0.5 text-[10px] font-semibold text-sky-700 hover:bg-sky-500/25 dark:text-sky-200"
                        >
                          Live
                        </button>
                      {/if}
                      {#if abortTarget}
                        <button
                          type="button"
                          disabled={abortingId === abortTarget}
                          onclick={() => void handleQuickAbort(abortTarget)}
                          aria-label={`Abort ${abortTarget}`}
                          class="rounded border border-rose-500/50 bg-rose-500/15 px-2 py-0.5 text-[10px] font-semibold text-rose-700 hover:bg-rose-500/25 disabled:opacity-45 dark:text-rose-200"
                        >
                          {abortingId === abortTarget ? '…' : 'Abort'}
                        </button>
                      {/if}
                      {#if ag.id === 'session:principal-chat'}
                        <button
                          type="button"
                          onclick={() => {
                            if (onDiscussItem) {
                              onDiscussItem({ kind: 'session', id: ag.id, title: ag.title || ag.id });
                            } else {
                              appStore.navigate('chat');
                            }
                          }}
                          class="rounded border border-slate-300 bg-white px-2 py-0.5 text-[10px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
                        >
                          Chat ↗
                        </button>
                      {/if}
                    </div>
                  </div>
                </div>
              {/each}
            {/if}
          </div>
        </div>

        <!-- Recent Finished (5) -->
        <div class="shrink-0 border-t border-slate-200 bg-slate-50/50 p-2.5 dark:border-slate-800 dark:bg-slate-950/40">
          <div class="mb-1.5 flex items-center justify-between text-[10px]">
            <span class="font-semibold tracking-wider text-slate-600 uppercase dark:text-slate-400">
              Recent Finished ({finishedAgents.length})
            </span>
          </div>

          {#if finishedAgents.length === 0}
            <p class="py-2 text-center text-[11px] text-slate-500">No recent completed runs.</p>
          {:else}
            <div class="space-y-1">
              {#each finishedAgentRows as { fa, modelName, eqMini, liveTarget: finLive } (fa.call_id ?? fa.agent_id)}
                <div class="flex items-center gap-1 rounded border border-slate-200 bg-white px-2 py-1 font-mono text-[10px] hover:border-sky-500/45 dark:border-slate-800 dark:bg-slate-900/75">
                  <button
                    type="button"
                    onclick={() => {
                      selectedSessionFilter = fa.session_id || fa.source || fa.agent_id;
                      rightTab = 'telemetry';
                      if (fa.call_id) void toggleExpandTurn(fa.call_id);
                      if (!wide) setHalfPane('right');
                    }}
                    class="grid min-w-0 flex-1 grid-cols-[minmax(90px,1.4fr)_minmax(60px,0.9fr)_44px_48px_56px_44px] items-center gap-x-1.5 text-left focus:outline-none"
                  >
                    <span class="truncate font-semibold text-sky-700 dark:text-sky-300" title={fa.harness_call || fa.source}>
                      {fa.title || fa.source || fa.harness_call}
                    </span>
                    <span class="truncate text-slate-500 dark:text-slate-400">
                      {isUnreportedModel(modelName) ? '(unreported)' : modelName || '—'}
                    </span>
                    <span class="text-right tabular-nums text-slate-600 dark:text-slate-300">
                      {fa.duration_ms !== null ? fmtDuration(fa.duration_ms / 1000) : '—'}
                    </span>
                    <span class="text-right tabular-nums text-slate-700 dark:text-slate-200">
                      {fa.total_tokens !== null ? fmtCompactNumber(fa.total_tokens) : '—'}
                    </span>
                    <span class="text-right tabular-nums text-amber-700 dark:text-amber-300">
                      {eqMini ?? fmtCostUsd(fa.cost_usd, modelName)}
                    </span>
                    <span class="text-right text-slate-500">
                      {fmtRelativeTime(fa.finished_at, clockStore.nowMs)}
                    </span>
                  </button>
                  {#if finLive}
                    <button
                      type="button"
                      onclick={() => openLiveTarget(finLive)}
                      aria-label={`Live view ${fa.title || fa.source || fa.agent_id}`}
                      class="shrink-0 rounded border border-sky-500/50 bg-sky-500/15 px-1.5 py-0.5 text-[9px] font-semibold text-sky-700 hover:bg-sky-500/25 dark:text-sky-200"
                    >
                      Live
                    </button>
                  {/if}
                </div>
              {/each}
            </div>
          {/if}
        </div>
      </div>
    {/if}

    <!-- RIGHT 50%: Tabbed Contextual Slot (1 Telemetry | 2 Weekly (2y) | 3 Live: <target>) -->
    {#if showRightPane}
      <div
        data-testid="sessions-right-slot"
        class="ui-panel flex min-h-0 flex-col overflow-hidden"
      >
        <!-- Top Right-Pane Tab Bar -->
        <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-3 py-2 dark:border-slate-800">
          <div role="tablist" aria-label="Sessions detail tabs" class="flex flex-wrap items-center gap-1">
            <button
              type="button"
              role="tab"
              aria-selected={rightTab === 'telemetry'}
              onclick={() => (rightTab = 'telemetry')}
              class="rounded-md border px-2 py-0.5 text-[11px] font-medium transition {rightTab === 'telemetry'
                ? 'border-sky-500/60 bg-sky-500/15 text-sky-800 dark:text-sky-100'
                : 'border-transparent text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'}"
            >
              <span class="mr-1 font-mono text-[10px] opacity-70">1</span>Telemetry
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={rightTab === 'weekly'}
              onclick={() => (rightTab = 'weekly')}
              class="rounded-md border px-2 py-0.5 text-[11px] font-medium transition {rightTab === 'weekly'
                ? 'border-sky-500/60 bg-sky-500/15 text-sky-800 dark:text-sky-100'
                : 'border-transparent text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'}"
            >
              <span class="mr-1 font-mono text-[10px] opacity-70">2</span>Weekly (2y)
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={rightTab === 'live'}
              onclick={() => (rightTab = 'live')}
              class="rounded-md border px-2 py-0.5 text-[11px] font-medium transition {rightTab === 'live'
                ? 'border-emerald-500/60 bg-emerald-500/15 text-emerald-800 dark:text-emerald-100'
                : 'border-transparent text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'}"
            >
              <span class="mr-1 font-mono text-[10px] opacity-70">3</span>{liveTabLabel}
            </button>
          </div>

          {#if rightTab === 'telemetry'}
            <div class="flex items-center gap-1.5 text-[11px]">
              <div class="inline-flex rounded border border-slate-200 bg-slate-100 p-0.5 dark:border-slate-800 dark:bg-slate-950">
                <button
                  type="button"
                  onclick={() => (appStore.sessionsTelemetryView = 'flat')}
                  class="rounded px-2 py-0.2 font-medium {activeTelemetryView === 'flat'
                    ? 'bg-sky-600 text-white'
                    : 'text-slate-600 dark:text-slate-400'}"
                >
                  Flat
                </button>
                <button
                  type="button"
                  onclick={() => (appStore.sessionsTelemetryView = 'tree')}
                  class="rounded px-2 py-0.2 font-medium {activeTelemetryView === 'tree'
                    ? 'bg-sky-600 text-white'
                    : 'text-slate-600 dark:text-slate-400'}"
                >
                  Call Tree
                </button>
              </div>
            </div>
          {/if}
        </div>

        <!-- Tab 1: Responsive Turn Telemetry (Flat | Call Tree + ROI + root_session_class) -->
        {#if rightTab === 'telemetry'}
          {#if activeRoi}
            <div
              data-testid="sessions-roi-strip"
              class="shrink-0 space-y-1.5 border-b border-slate-200/80 bg-slate-50/75 px-3 py-2 text-[10px] dark:border-slate-800 dark:bg-slate-950/60"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
                    Hook &amp; Guard ROI ({activeRoi.range})
                  </span>
                  <span class="font-mono text-slate-600 dark:text-slate-300">
                    {activeRoi.hook_turns} hooks · {activeRoi.total_catches} catches
                  </span>
                  <span class="rounded border border-slate-300 bg-white px-1.5 py-0.2 font-mono text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300">
                    {activeRoi.hook_overhead_pct.toFixed(1)}% time
                  </span>
                  <span class="rounded border border-slate-300 bg-white px-1.5 py-0.2 font-mono text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300">
                    {activeRoi.hook_token_share_pct.toFixed(1)}% tok
                  </span>
                </div>
                {#if activeRoi.context_breakdown?.avg_occupancy_pct !== null && activeRoi.context_breakdown?.avg_occupancy_pct !== undefined}
                  <span class="font-mono text-slate-500 dark:text-slate-400">
                    ctx avg {activeRoi.context_breakdown.avg_occupancy_pct.toFixed(0)}% ({activeRoi.context_breakdown.samples} samples)
                  </span>
                {/if}
              </div>

              {#if roiHookRows.length > 0}
                <div class="flex flex-wrap items-center gap-1.5">
                  {#each roiHookRows as { hk, gm } (hk.key)}
                    <span
                      data-roi-hook={hk.key}
                      title={`${hk.invocations} runs · ${hk.catches} catches · ${hk.total_tokens} tok`}
                      class="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-mono text-[10px] {gm.badgeClass}"
                    >
                      <span class="font-semibold">{hk.label}</span>
                      <span>{hk.catches}/{hk.invocations}</span>
                      <span class="opacity-80">{gm.label}</span>
                    </span>
                  {/each}
                </div>
              {/if}
            </div>
          {/if}

          <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-slate-200/80 bg-slate-50/60 px-3 py-1.5 text-[11px] dark:border-slate-800 dark:bg-slate-950/50">
            <div class="flex flex-wrap items-center gap-1.5">
              <div class="inline-flex rounded border border-slate-200 bg-white p-0.5 dark:border-slate-800 dark:bg-slate-900">
                {#each [
                  { key: 'all', label: 'All' },
                  { key: 'sessions', label: 'Sessions' },
                  { key: 'hooks', label: 'Hooks' },
                  { key: 'oneoffs', label: 'One-Offs' },
                ] as const as f (f.key)}
                  <button
                    type="button"
                    onclick={() => (kindFilter = f.key)}
                    class="rounded px-2 py-0.2 font-medium {kindFilter === f.key
                      ? 'bg-sky-600 text-white'
                      : 'text-slate-600 dark:text-slate-400'}"
                  >
                    {f.label}
                  </button>
                {/each}
              </div>

              <!-- root_session_class Filter Chips (All | Terminal | Workflow | Chat | Audio) -->
              <div
                role="group"
                aria-label="Filter by root session class"
                data-testid="sessions-class-filters"
                class="inline-flex rounded border border-slate-200 bg-white p-0.5 dark:border-slate-800 dark:bg-slate-900"
              >
                {#each ROOT_SESSION_CLASS_FILTERS as cls (cls.key)}
                  <button
                    type="button"
                    data-class-filter={cls.key}
                    aria-pressed={rootClassFilter === cls.key}
                    onclick={() => (rootClassFilter = cls.key)}
                    class="rounded px-1.5 py-0.2 font-medium {rootClassFilter === cls.key
                      ? 'bg-emerald-600 text-white'
                      : 'text-slate-600 dark:text-slate-400'}"
                  >
                    {cls.label}
                  </button>
                {/each}
              </div>

              {#if selectedSessionFilter}
                <button
                  type="button"
                  onclick={() => (selectedSessionFilter = null)}
                  class="rounded-full border border-sky-500/40 bg-sky-500/10 px-2 py-0.2 text-[10px] font-medium text-sky-700 dark:text-sky-200"
                >
                  {selectedSessionFilter} ✕
                </button>
              {/if}
              {#if appStore.highlightCallId}
                <button
                  type="button"
                  onclick={() => {
                    appStore.highlightCallId = null;
                    apiCallTree = null;
                  }}
                  class="rounded-full border border-sky-500/40 bg-sky-500/10 px-2 py-0.2 font-mono text-[10px] text-sky-700 dark:text-sky-200"
                >
                  {appStore.highlightCallId} ✕
                </button>
              {/if}
            </div>
            <span class="font-mono text-[10px] text-slate-500">{filteredTurns.length} turns</span>
          </div>

          {#if callTreeLoading}
            <div class="shrink-0 border-b border-sky-500/30 bg-sky-500/5 px-3 py-1.5 text-[11px] text-sky-700 dark:text-sky-200">
              Loading recursive Call-Tree…
            </div>
          {:else if callTreeError}
            <div class="shrink-0 border-b border-rose-500/30 bg-rose-500/10 px-3 py-1.5 text-[11px] text-rose-700 dark:text-rose-200">
              {callTreeError}
            </div>
          {:else if apiCallTree}
            <div
              data-testid="sessions-api-call-tree"
              class="shrink-0 border-b border-sky-500/35 bg-sky-500/[0.04] dark:bg-sky-950/20"
            >
              <div class="flex items-center justify-between gap-2 px-3 py-1.5 text-[10px]">
                <div class="flex items-center gap-2">
                  <span class="font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
                    Recursive Call-Tree
                  </span>
                  <code class="font-mono text-slate-600 dark:text-slate-300">
                    {apiCallTree.root.turn.call_id}
                  </code>
                  <span class="font-mono text-slate-500">
                    {apiCallTree.nodeCount} nodes · depth {apiCallTree.maxDepth} · {apiCallTree.routerRequestsTotal} router reqs
                  </span>
                </div>
                <button
                  type="button"
                  onclick={() => (apiCallTree = null)}
                  class="rounded border border-slate-300 bg-white px-1.5 py-0.2 text-[10px] text-slate-600 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300"
                >
                  Close Tree
                </button>
              </div>
              <div class="thin-scroll max-h-60 overflow-auto">
                <CallTreeBranch
                  node={apiCallTree.root}
                  highlightCallId={appStore.highlightCallId}
                  {expandedCallId}
                  {requestsByCallId}
                  {loadingCallId}
                  {requestErrorByCallId}
                  onToggleExpand={(cid) => void toggleExpandTurn(cid)}
                />
              </div>
            </div>
          {/if}

          <div class="thin-scroll min-h-0 flex-1 overflow-y-auto">
            <!-- Responsive Header (Zero min-w-[960px] horizontal overflow!) -->
            <div class="sticky top-0 z-10 grid grid-cols-[minmax(140px,1.6fr)_minmax(90px,1fr)_54px_48px_72px_68px] items-center gap-x-2 border-b border-slate-200 bg-slate-50 px-3 py-1.5 text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:border-slate-800 dark:bg-slate-950/90 dark:text-slate-400">
              <div>Source / Title</div>
              <div>Model</div>
              <div>Status</div>
              <div class="text-right">Dur</div>
              <div class="text-right">Tokens</div>
              <div class="text-right">Cost / Eq</div>
            </div>

            {#if filteredTurns.length === 0}
              <p class="py-10 text-center text-xs text-slate-500 dark:text-slate-400">
                No telemetry turns match current filters.
              </p>
            {:else if activeTelemetryView === 'tree'}
              {#each treeDisplayRows as { node, isLastChild, hasChildren, isCollapsed, r, rowModel, rowHook, rowEq, isExpanded, subRequests, reqError, totalTok } (node.turn.call_id)}
                <div
                  data-hook-child={rowHook && node.depth > 0 ? 'true' : 'false'}
                  data-turn-row-id={r.call_id}
                  class="grid grid-cols-[minmax(140px,1.6fr)_minmax(90px,1fr)_54px_48px_72px_68px] items-center gap-x-2 border-b border-slate-200/75 px-3 py-1.5 text-[11px] hover:bg-slate-50 dark:border-slate-800/70 dark:hover:bg-slate-800/40 {focusedPane === 'right' && focusedTurnId === r.call_id
                    ? 'mypai-focus-halo bg-sky-500/10 dark:bg-sky-500/15'
                    : ''}"
                >
                  <div class="flex min-w-0 items-center gap-1" style={`padding-left: ${node.depth * 14}px`}>
                    {#if hasChildren}
                      <button
                        type="button"
                        onclick={() => toggleTreeCollapse(r.call_id)}
                        class="w-3.5 shrink-0 text-[10px] text-slate-400 hover:text-slate-900 dark:hover:text-white"
                      >
                        {isCollapsed ? '▸' : '▾'}
                      </button>
                    {:else if node.depth > 0}
                      <span class="shrink-0 font-mono text-[10px] text-slate-400">{isLastChild ? '└' : '├'}</span>
                    {/if}
                    <button
                      type="button"
                      onclick={() => void toggleExpandTurn(r.call_id)}
                      class="min-w-0 flex-1 truncate text-left font-mono font-semibold hover:underline {rowHook
                        ? 'text-emerald-700 dark:text-emerald-300'
                        : 'text-sky-700 dark:text-sky-300'}"
                      title={r.title || r.call_id}
                    >
                      {r.source || r.session_name || r.runner}
                    </button>
                    <button
                      type="button"
                      data-load-tree={r.call_id}
                      onclick={() => void loadCallTreeForId(r.call_id)}
                      title="Load full recursive Call-Tree from Gateway"
                      class="shrink-0 rounded border border-sky-500/35 bg-sky-500/10 px-1 py-0 text-[9px] font-medium text-sky-700 hover:bg-sky-500/20 dark:text-sky-300"
                    >
                      Tree
                    </button>
                  </div>

                  <div class="truncate font-mono text-[10px] text-slate-700 dark:text-slate-300" title={rowModel}>
                    {isUnreportedModel(rowModel) ? '(unreported)' : rowModel}
                  </div>
                  <div class="truncate text-[10px] {turnStatusClass(r.status)}">{r.status}</div>
                  <div class="text-right font-mono text-[10px] tabular-nums text-slate-500">
                    {fmtDuration(turnElapsedSeconds(r, clockStore.nowMs))}
                  </div>
                  <div class="text-right font-mono text-[10px] tabular-nums text-slate-700 dark:text-slate-200">
                    {totalTok > 0 ? fmtCompactNumber(totalTok) : '—'}
                  </div>
                  <div class="text-right font-mono text-[10px] tabular-nums leading-tight">
                    <div>{fmtCostUsd(r.cost_usd, rowModel, r.lane)}</div>
                    {#if rowEq}
                      <div class="text-[9px] text-amber-700 dark:text-amber-300">{rowEq}</div>
                    {/if}
                  </div>
                </div>

                {#if isExpanded}
                  {@render turnDetailsPanel(r, subRequests, reqError)}
                {/if}
              {/each}
            {:else}
              {#each flatDisplayRows as { r, rowModel, rowHook, rowEq, isExpanded, subRequests, reqError, totalTok } (r.call_id)}
                <div
                  data-turn-row-id={r.call_id}
                  class="grid grid-cols-[minmax(140px,1.6fr)_minmax(90px,1fr)_54px_48px_72px_68px] items-center gap-x-2 border-b border-slate-200/75 px-3 py-1.5 text-[11px] hover:bg-slate-50 dark:border-slate-800/70 dark:hover:bg-slate-800/40 {focusedPane === 'right' && focusedTurnId === r.call_id
                    ? 'mypai-focus-halo bg-sky-500/10 dark:bg-sky-500/15'
                    : ''}"
                >
                  <button
                    type="button"
                    onclick={() => void toggleExpandTurn(r.call_id)}
                    class="flex min-w-0 items-center gap-1 text-left"
                    title={r.title || r.call_id}
                  >
                    <span class="w-3 shrink-0 text-[9px] text-slate-400">{isExpanded ? '▾' : '▸'}</span>
                    <span
                      class="truncate font-mono font-semibold {rowHook
                        ? 'text-emerald-700 dark:text-emerald-300'
                        : 'text-sky-700 dark:text-sky-300'}"
                    >
                      {r.source || r.session_name || r.runner}
                    </span>
                  </button>

                  <div class="truncate font-mono text-[10px] text-slate-700 dark:text-slate-300" title={rowModel}>
                    {isUnreportedModel(rowModel) ? '(unreported)' : rowModel}
                  </div>
                  <div class="truncate text-[10px] {turnStatusClass(r.status)}">{r.status}</div>
                  <div class="text-right font-mono text-[10px] tabular-nums text-slate-500">
                    {fmtDuration(turnElapsedSeconds(r, clockStore.nowMs))}
                  </div>
                  <div class="text-right font-mono text-[10px] tabular-nums text-slate-700 dark:text-slate-200">
                    {totalTok > 0 ? fmtCompactNumber(totalTok) : '—'}
                  </div>
                  <div class="text-right font-mono text-[10px] tabular-nums leading-tight">
                    <div>{fmtCostUsd(r.cost_usd, rowModel, r.lane)}</div>
                    {#if rowEq}
                      <div class="text-[9px] text-amber-700 dark:text-amber-300">{rowEq}</div>
                    {/if}
                  </div>
                </div>

                {#if isExpanded}
                  {@render turnDetailsPanel(r, subRequests, reqError)}
                {/if}
              {/each}
            {/if}
          </div>

        <!-- Tab 2: 2-Year ISO-Week Weekly Rollups -->
        {:else if rightTab === 'weekly'}
          <WeeklyRollupsPanel
            fullscreen={isFullscreen}
            initialData={initialWeekly}
            onToggleFullscreen={() => setFullscreen(!isFullscreen)}
          />

        <!-- Tab 3: Live View + Optional Inline Steer -->
        {:else}
          <SessionLivePane
            target={liveTarget}
            fullscreen={isFullscreen}
            initialRpc={initialLiveRpc}
            initialDagu={initialLiveDagu}
            initialGateway={initialGatewayLive}
            onToggleFullscreen={() => setFullscreen(!isFullscreen)}
            onSessionChanged={() => {
              void appStore.refreshOverview(false);
              void appStore.refreshGatewayLive();
            }}
          />
        {/if}
      </div>
    {/if}
  </div>
</section>
