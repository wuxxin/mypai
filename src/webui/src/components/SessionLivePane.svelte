<script lang="ts">
  import { tick, untrack } from 'svelte';
  import { ApiError, fetchSessionLiveDagu, fetchSessionLiveGateway, fetchSessionLiveRpc } from '../lib/api';
  import { clockStore } from '../lib/clock.svelte';
  import { fmtCompactNumber, fmtRelativeTime, fmtShortDateTime } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import { resolveLivePayloadSteerability } from '../lib/telemetry';
  import type {
    GatewayLiveRosterResponse,
    LiveCallSnapshot,
    SessionLiveDaguResponse,
    SessionLiveRpcResponse,
    SessionLiveTarget,
    SessionSteerMode,
  } from '../lib/types';
  import { abortLiveSession } from '../lib/weekly';

  interface Props {
    target: SessionLiveTarget | null;
    fullscreen?: boolean;
    initialDagu?: SessionLiveDaguResponse | null;
    initialRpc?: SessionLiveRpcResponse | null;
    initialGateway?: GatewayLiveRosterResponse | null;
    onToggleFullscreen?: () => void;
    onSessionChanged?: () => void;
  }

  let {
    target,
    fullscreen = false,
    initialDagu = null,
    initialRpc = null,
    initialGateway = null,
    onToggleFullscreen,
    onSessionChanged,
  }: Props = $props();

  let daguData = $state<SessionLiveDaguResponse | null>(null);
  let rpcData = $state<SessionLiveRpcResponse | null>(null);
  let gatewayData = $state<GatewayLiveRosterResponse | null>(null);
  let abortingCallId = $state<string | null>(null);
  let loading = $state<boolean>(false);
  let error = $state<string | null>(null);
  let autoScroll = $state<boolean>(true);
  let lastTargetKey = $state<string>('');
  let lastDaguOverviewTs = $state<string>('');
  let thinkingEl = $state<HTMLPreElement | null>(null);

  // Optional Inline Steer + Abort Bar state (rendered strictly when server steerable === true)
  let steerMode = $state<SessionSteerMode>('steer');
  let steerMessage = $state<string>('');
  let steerBusy = $state<boolean>(false);
  let abortBusy = $state<boolean>(false);
  let actionFeedback = $state<{ tone: 'ok' | 'bad'; text: string } | null>(null);

  const effectiveDagu = $derived(target?.kind === 'dagu' ? (daguData ?? initialDagu) : null);
  const effectiveGateway = $derived<GatewayLiveRosterResponse | null>(
    target?.kind === 'gateway' ? (gatewayData ?? appStore.gatewayLive ?? initialGateway) : null,
  );
  const effectiveRpc = $derived.by(() => {
    if (target?.kind !== 'rpc') return null;
    return rpcData ?? initialRpc ?? appStore.sessionLiveMap[target.sessionName] ?? null;
  });

  // Live SSE overlay for RPC tools/thinking while preserving server steerability fields
  const mergedRpc = $derived.by(() => {
    if (target?.kind !== 'rpc') return null;
    const base = effectiveRpc;
    const live = appStore.sessionLiveMap[target.sessionName];
    if (!base && !live) return null;
    if (!live) return base;
    if (!base) return live;
    return {
      ...base,
      ...live,
      // Preserve server-computed steerability fields if SSE delta omitted them
      steerable:
        (live as unknown as Record<string, unknown>).steerable ??
        (base as unknown as Record<string, unknown>).steerable,
      steer_target:
        (live as unknown as Record<string, unknown>).steer_target ??
        (base as unknown as Record<string, unknown>).steer_target,
      lifecycle_state:
        (live as unknown as Record<string, unknown>).lifecycle_state ??
        (base as unknown as Record<string, unknown>).lifecycle_state,
      stall_reason:
        (live as unknown as Record<string, unknown>).stall_reason ??
        (base as unknown as Record<string, unknown>).stall_reason,
    } as SessionLiveRpcResponse & Record<string, unknown>;
  });

  const targetTitle = $derived.by(() => {
    if (!target) return 'No target selected';
    if (target.kind === 'gateway') return target.title || 'mypai-gateway';
    if (target.kind === 'dagu') return target.title || `dagu:${target.dagName}/${target.runId}`;
    return target.title || `session:${target.sessionName}`;
  });

  const activePayloadRecord = $derived<Record<string, unknown> | null>(
    target?.kind === 'dagu'
      ? ((effectiveDagu as unknown as Record<string, unknown>) ?? null)
      : target?.kind === 'gateway'
        ? ((effectiveGateway as unknown as Record<string, unknown>) ?? null)
        : ((mergedRpc as unknown as Record<string, unknown>) ?? null),
  );

  const steerability = $derived(
    target
      ? resolveLivePayloadSteerability(target.kind, activePayloadRecord)
      : { steerable: false, steerTarget: null },
  );

  const liveStatus = $derived(
    String(
      activePayloadRecord?.lifecycle_state ??
        (target?.kind === 'dagu'
          ? effectiveDagu?.status
          : target?.kind === 'gateway'
            ? effectiveGateway?.state
            : mergedRpc?.status) ??
        '',
    ).trim(),
  );

  const stallReason = $derived(
    typeof activePayloadRecord?.stall_reason === 'string' && activePayloadRecord.stall_reason.trim()
      ? activePayloadRecord.stall_reason.trim()
      : null,
  );

  async function loadTarget(t: SessionLiveTarget): Promise<void> {
    loading = true;
    error = null;
    try {
      if (t.kind === 'gateway') {
        const snap = await fetchSessionLiveGateway();
        gatewayData = snap;
        appStore.gatewayLive = snap;
      } else if (t.kind === 'dagu') {
        daguData = await fetchSessionLiveDagu(t.dagName, t.runId);
      } else {
        const snap = await fetchSessionLiveRpc(t.sessionName);
        rpcData = snap;
        appStore.setSessionLiveSnapshot(t.sessionName, snap);
      }
    } catch (err) {
      error =
        err instanceof ApiError
          ? err.message
          : err instanceof Error
            ? err.message
            : 'Failed to load live session';
    } finally {
      loading = false;
    }
  }

  async function handleAbortGatewayCall(callId: string): Promise<void> {
    if (abortingCallId) return;
    abortingCallId = callId;
    try {
      const ok = await appStore.abortGatewayLiveCall(callId);
      if (ok && target?.kind === 'gateway') {
        await loadTarget(target);
        onSessionChanged?.();
      }
    } finally {
      abortingCallId = null;
    }
  }

  $effect(() => {
    if (!target) {
      lastTargetKey = '';
      daguData = null;
      rpcData = null;
      gatewayData = null;
      error = null;
      actionFeedback = null;
      return;
    }
    const key =
      target.kind === 'gateway'
        ? `gateway:${Boolean(initialGateway)}`
        : target.kind === 'dagu'
          ? `dagu:${target.dagName}:${target.runId}:${Boolean(initialDagu)}`
          : `rpc:${target.sessionName}:${Boolean(initialRpc)}`;
    if (key === lastTargetKey) return;
    lastTargetKey = key;
    actionFeedback = null;
    if (target.kind === 'gateway' && initialGateway) {
      gatewayData = initialGateway;
      return;
    }
    if (target.kind === 'dagu' && initialDagu) {
      daguData = initialDagu;
      return;
    }
    if (target.kind === 'rpc' && initialRpc) {
      rpcData = initialRpc;
      appStore.setSessionLiveSnapshot(target.sessionName, initialRpc);
      return;
    }
    void loadTarget(target);
  });

  // Zero-polling live Dagu step-log refresh when SSE overview ticks while a Dagu run is active
  $effect(() => {
    const ovTs = appStore.overview?.generated_at ?? '';
    if (!target || target.kind !== 'dagu' || initialDagu || !ovTs) return;
    const prevTs = untrack(() => lastDaguOverviewTs);
    if (ovTs === prevTs) return;
    const curDagu = untrack(() => daguData);
    const curLoading = untrack(() => loading);
    const st = String(curDagu?.status ?? '').toLowerCase();
    const isActive = !st || st === 'running' || st === 'queued' || st === 'waiting';
    if (!isActive || curLoading) return;
    lastDaguOverviewTs = ovTs;
    void loadTarget(target);
  });

  $effect(() => {
    const previewLen = mergedRpc?.thinking_preview?.length ?? 0;
    if (autoScroll && previewLen > 0 && thinkingEl) {
      void tick().then(() => {
        if (thinkingEl && autoScroll) {
          thinkingEl.scrollTop = thinkingEl.scrollHeight;
        }
      });
    }
  });

  function handleThinkingScroll(): void {
    if (!thinkingEl) return;
    const dist = thinkingEl.scrollHeight - thinkingEl.scrollTop - thinkingEl.clientHeight;
    autoScroll = dist <= 32;
  }

  async function submitSteer(ev?: Event): Promise<void> {
    if (ev) ev.preventDefault();
    if (!steerability.steerable || !steerability.steerTarget || !steerMessage.trim() || steerBusy) {
      return;
    }
    steerBusy = true;
    actionFeedback = null;
    try {
      const res = await appStore.steerLiveSession(
        steerability.steerTarget,
        steerMessage.trim(),
        steerMode,
      );
      if (res.ok) {
        actionFeedback = {
          tone: 'ok',
          text: res.detail || `Sent ${steerMode} to ${steerability.steerTarget}`,
        };
        steerMessage = '';
        onSessionChanged?.();
      } else {
        actionFeedback = {
          tone: 'bad',
          text: res.error || `Failed to steer ${steerability.steerTarget}`,
        };
      }
    } finally {
      steerBusy = false;
    }
  }

  async function triggerAbort(): Promise<void> {
    if (!steerability.steerable || !steerability.steerTarget || abortBusy) return;
    abortBusy = true;
    actionFeedback = null;
    try {
      const res = await abortLiveSession(steerability.steerTarget);
      if (res.ok) {
        const msg = `Aborted ${res.target}`;
        actionFeedback = { tone: 'ok', text: msg };
        appStore.pushToast(msg, 'ok');
        onSessionChanged?.();
        if (target) void loadTarget(target);
      } else {
        const msg = res.error || `Failed to abort ${steerability.steerTarget}`;
        actionFeedback = { tone: 'bad', text: msg };
        appStore.pushToast(msg, 'bad');
      }
    } catch (err) {
      const msg =
        err instanceof ApiError
          ? err.message
          : err instanceof Error
            ? err.message
            : 'Failed to abort session';
      actionFeedback = { tone: 'bad', text: msg };
      appStore.pushToast(msg, 'bad');
    } finally {
      abortBusy = false;
    }
  }

  function statusBadgeClasses(status: string | null | undefined): string {
    const st = String(status ?? '').toLowerCase();
    if (st === 'running' || st === 'active' || st === 'busy') {
      return 'border-emerald-500/50 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
    }
    if (st === 'stalled' || st === 'error' || st === 'failed' || st === 'aborted') {
      return 'border-rose-500/50 bg-rose-500/15 text-rose-700 dark:text-rose-200';
    }
    if (st === 'waiting') {
      return 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:text-amber-200';
    }
    if (st === 'done' || st === 'completed' || st === 'success' || st === 'succeeded') {
      return 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-200';
    }
    return 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300';
  }

  function formatMs(ms: number | null | undefined): string {
    if (ms === null || ms === undefined || !Number.isFinite(ms)) return '';
    if (ms < 1000) return `${Math.round(ms)}ms`;
    return `${(ms / 1000).toFixed(1)}s`;
  }
</script>

{#snippet liveCallCard(call: LiveCallSnapshot, showAbort: boolean)}
  <div
    data-live-call-id={call.call_id}
    class="space-y-1.5 rounded-lg border border-[var(--border-hairline)] bg-[var(--surface-elevated)] p-2.5 text-xs"
  >
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex min-w-0 flex-wrap items-center gap-1.5">
        <span
          class="h-1.5 w-1.5 shrink-0 rounded-full {call.status === 'running'
            ? 'animate-pulse bg-emerald-500 dark:bg-emerald-400'
            : call.status === 'error'
              ? 'bg-rose-500'
              : 'bg-slate-400'}"
        ></span>
        <code class="font-mono text-[11px] font-semibold text-[var(--accent)]">{call.call_id}</code>
        <span class="rounded border px-1.5 py-0.2 text-[9px] font-semibold uppercase {statusBadgeClasses(call.status)}">
          {call.status}
        </span>
        {#if call.resolved_model || call.model}
          <span class="truncate font-mono text-[10px] text-[var(--text-muted)]">
            {call.resolved_model || call.model}
          </span>
        {/if}
      </div>

      <div class="flex shrink-0 items-center gap-1.5 font-mono text-[10px] tabular-nums text-[var(--text-muted)]">
        {#if call.tokens && call.tokens.total > 0}
          <span>{fmtCompactNumber(call.tokens.total)} tok</span>
        {/if}
        {#if call.duration_ms !== null && call.duration_ms !== undefined}
          <span>{formatMs(call.duration_ms)}</span>
        {/if}
        {#if showAbort && call.status === 'running'}
          <button
            type="button"
            disabled={abortingCallId === call.call_id}
            onclick={() => void handleAbortGatewayCall(call.call_id)}
            aria-label={`Abort call ${call.call_id}`}
            class="rounded border border-[var(--bad-border)] bg-[var(--bad-surface)] px-2 py-0.5 text-[10px] font-semibold text-[var(--tone-bad)] disabled:opacity-45"
          >
            {abortingCallId === call.call_id ? '…' : '■ Abort'}
          </button>
        {/if}
      </div>
    </div>

    {#if call.title || call.actor}
      <div class="truncate text-[11px] text-[var(--text-primary)]">
        {call.title || call.actor}
      </div>
    {/if}

    {#if call.tools && call.tools.length > 0}
      <div class="flex flex-wrap gap-1">
        {#each call.tools as tool (tool.id)}
          <span class="inline-flex items-center gap-1 rounded border border-[var(--border-hairline)] bg-[var(--surface-canvas)] px-1.5 py-0.5 font-mono text-[10px]">
            <span
              class="h-1.5 w-1.5 rounded-full {tool.status === 'running'
                ? 'animate-pulse bg-sky-400'
                : tool.status === 'error'
                  ? 'bg-rose-500'
                  : 'bg-emerald-500'}"
            ></span>
            <span>{tool.name}</span>
          </span>
        {/each}
      </div>
    {/if}

    {#if call.thinking}
      <pre class="thin-scroll max-h-24 overflow-auto rounded border border-[var(--border-hairline)] bg-[var(--surface-canvas)] p-2 font-mono text-[10px] leading-snug whitespace-pre-wrap text-[var(--text-muted)]">{call.thinking}</pre>
    {/if}

    {#if call.text_preview}
      <div class="rounded border border-[var(--border-hairline)] bg-[var(--surface-canvas)] px-2 py-1 text-[11px] text-[var(--text-primary)]">
        {call.text_preview}
      </div>
    {/if}

    {#if call.error_summary}
      <div class="rounded border border-[var(--bad-border)] bg-[var(--bad-surface)] px-2 py-1 text-[10px] text-[var(--tone-bad)]">
        {call.error_summary}
      </div>
    {/if}
  </div>
{/snippet}

<div data-testid="session-live-pane" class="flex h-full min-h-0 flex-col overflow-hidden">
  {#if !target}
    <div class="flex flex-1 flex-col items-center justify-center p-6 text-center">
      <div class="text-xs font-semibold text-slate-700 dark:text-slate-300">
        Select a live session or workflow run
      </div>
      <p class="mt-1 text-[11px] text-slate-500 dark:text-slate-400">
        Click [Live] on any active session or workflow in the roster to stream tools and output here.
      </p>
    </div>
  {:else}
    <!-- Live Header Strip -->
    <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-3 py-2 dark:border-slate-800">
      <div class="flex min-w-0 flex-wrap items-center gap-1.5">
        <span
          class="h-2 w-2 shrink-0 rounded-full {liveStatus.toLowerCase() === 'running'
            ? 'animate-pulse bg-emerald-400'
            : liveStatus.toLowerCase() === 'stalled'
              ? 'animate-pulse bg-rose-500'
              : 'bg-slate-400'}"
        ></span>
        <code class="truncate font-mono text-xs font-semibold text-slate-900 dark:text-slate-100">
          {targetTitle}
        </code>
        {#if liveStatus}
          <span class="rounded border px-1.5 py-0.2 text-[10px] font-semibold uppercase {statusBadgeClasses(liveStatus)}">
            {liveStatus}
          </span>
        {/if}
        {#if !steerability.steerable}
          <span
            data-testid="live-readonly-badge"
            class="rounded border border-slate-300 bg-slate-100 px-1.5 py-0.2 text-[10px] font-semibold tracking-wide text-slate-600 uppercase dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300"
          >
            READ-ONLY
          </span>
        {/if}
      </div>

      <div class="flex shrink-0 items-center gap-1.5">
        <button
          type="button"
          onclick={() => (autoScroll = !autoScroll)}
          aria-pressed={autoScroll}
          class="rounded border px-2 py-0.5 text-[10px] font-medium transition {autoScroll
            ? 'border-emerald-500/45 bg-emerald-500/10 text-emerald-700 dark:text-emerald-200'
            : 'border-slate-300 bg-white text-slate-600 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300'}"
        >
          Auto ↓
        </button>
        <button
          type="button"
          disabled={loading}
          onclick={() => void loadTarget(target)}
          class="rounded border border-slate-300 bg-white px-2 py-0.5 text-[10px] font-medium text-slate-700 hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
        >
          {loading ? '…' : '↻'}
        </button>
        {#if onToggleFullscreen}
          <button
            type="button"
            onclick={onToggleFullscreen}
            aria-pressed={fullscreen}
            class="rounded border px-2 py-0.5 text-[10px] font-medium transition {fullscreen
              ? 'border-sky-500 bg-sky-600 text-white'
              : 'border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200'}"
          >
            {fullscreen ? '↙ 50/50' : '⤢ Fullscreen'}
          </button>
        {/if}
      </div>
    </div>

    {#if stallReason}
      <div class="shrink-0 border-b border-rose-500/35 bg-rose-500/10 px-3 py-1.5 text-[11px] font-medium text-rose-800 dark:text-rose-200">
        Watchdog stall detected: <code class="font-mono">{stallReason}</code>
      </div>
    {/if}

    {#if error}
      <div role="alert" class="m-3 rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-200">
        {error}
      </div>
    {:else if loading && !effectiveDagu && !mergedRpc && !effectiveGateway}
      <div class="flex flex-1 items-center justify-center p-6 text-xs text-[var(--text-muted)]">
        Loading live stream…
      </div>
    {:else if target.kind === 'gateway' && effectiveGateway}
      <!-- MYPAI-GATEWAY CONTROL-PLANE LIVE VIEW -->
      <div
        data-testid="gateway-live-pane"
        class="thin-scroll min-h-0 flex-1 space-y-3 overflow-y-auto p-3"
      >
        <div class="grid grid-cols-2 gap-2 rounded-lg border border-[var(--border-hairline)] bg-[var(--surface-canvas)] p-2.5 text-[11px] sm:grid-cols-4">
          <div>
            <div class="text-[9px] font-semibold text-[var(--text-muted)] uppercase">State</div>
            <div class="font-mono font-semibold text-[var(--text-heading)]">{effectiveGateway.state}</div>
          </div>
          <div>
            <div class="text-[9px] font-semibold text-[var(--text-muted)] uppercase">In-Flight</div>
            <div class="font-mono font-semibold tabular-nums text-[var(--text-heading)]">{effectiveGateway.in_flight_count}</div>
          </div>
          <div>
            <div class="text-[9px] font-semibold text-[var(--text-muted)] uppercase">Active Model</div>
            <div class="truncate font-mono text-[var(--text-primary)]">{effectiveGateway.active_model || '—'}</div>
          </div>
          <div>
            <div class="text-[9px] font-semibold text-[var(--text-muted)] uppercase">Active Tokens</div>
            <div class="font-mono tabular-nums text-[var(--text-primary)]">
              {effectiveGateway.active_tokens?.total ? fmtCompactNumber(effectiveGateway.active_tokens.total) : '0'}
            </div>
          </div>
        </div>

        <div class="space-y-2">
          <div class="text-[10px] font-semibold tracking-wider text-[var(--text-muted)] uppercase">
            Active Calls ({effectiveGateway.active_calls.length})
          </div>
          {#if effectiveGateway.active_calls.length === 0}
            <p class="rounded-lg border border-dashed border-[var(--border-hairline)] px-3 py-3 text-center text-xs text-[var(--text-muted)]">
              mypai-gateway is idle — no internal LLM calls in flight.
            </p>
          {:else}
            {#each effectiveGateway.active_calls as call (call.call_id)}
              {@render liveCallCard(call, true)}
            {/each}
          {/if}
        </div>

        <div class="space-y-2">
          <div class="text-[10px] font-semibold tracking-wider text-[var(--text-muted)] uppercase">
            Recent Calls ({effectiveGateway.recent_calls.length})
          </div>
          {#if effectiveGateway.recent_calls.length === 0}
            <p class="text-xs text-[var(--text-muted)]">No recent Gateway LLM calls buffered in RAM.</p>
          {:else}
            {#each effectiveGateway.recent_calls as call (call.call_id)}
              {@render liveCallCard(call, false)}
            {/each}
          {/if}
        </div>
      </div>

    {:else if target.kind === 'dagu' && effectiveDagu}
      <!-- DAGU WORKFLOW LIVE VIEW (Always Read-Only; Fullscreen splits Steps Left / Log Tail Right) -->
      <div
        class="min-h-0 flex-1 overflow-hidden p-3 {fullscreen
          ? 'grid grid-cols-1 gap-3 lg:grid-cols-2'
          : 'thin-scroll space-y-3 overflow-y-auto'}"
      >
        <div class="flex min-h-0 flex-col gap-2 {fullscreen ? 'overflow-y-auto thin-scroll' : ''}">
          <div class="grid grid-cols-2 gap-2 rounded-lg border border-slate-200 bg-slate-50 p-2 text-[11px] sm:grid-cols-4 dark:border-slate-800 dark:bg-slate-950/60">
            <div>
              <div class="text-[9px] font-semibold text-slate-500 uppercase">DAG</div>
              <div class="truncate font-mono text-slate-900 dark:text-slate-100">{effectiveDagu.dag_name}</div>
            </div>
            <div>
              <div class="text-[9px] font-semibold text-slate-500 uppercase">Run</div>
              <div class="truncate font-mono text-slate-900 dark:text-slate-100">{effectiveDagu.run_id}</div>
            </div>
            <div>
              <div class="text-[9px] font-semibold text-slate-500 uppercase">Started</div>
              <div class="text-slate-700 dark:text-slate-300" title={fmtShortDateTime(effectiveDagu.started_at)}>
                {fmtRelativeTime(effectiveDagu.started_at, clockStore.nowMs)}
              </div>
            </div>
            <div>
              <div class="text-[9px] font-semibold text-slate-500 uppercase">Finished</div>
              <div class="text-slate-700 dark:text-slate-300">
                {effectiveDagu.finished_at ? fmtRelativeTime(effectiveDagu.finished_at, clockStore.nowMs) : 'Running'}
              </div>
            </div>
          </div>

          {#if effectiveDagu.error}
            <div class="rounded-lg border border-[var(--bad-border)] bg-[var(--bad-surface)] p-2.5 text-xs text-[var(--tone-bad)]">
              {effectiveDagu.error}
            </div>
          {/if}

          {#if (effectiveDagu.active_calls?.length ?? 0) > 0}
            <div class="space-y-2" data-testid="dagu-active-calls">
              <div class="text-[10px] font-semibold tracking-wider text-[var(--accent)] uppercase">
                Active Harness &amp; LLM Calls ({effectiveDagu.active_calls?.length ?? 0})
              </div>
              {#each effectiveDagu.active_calls ?? [] as call (call.call_id)}
                {@render liveCallCard(call, false)}
              {/each}
            </div>
          {/if}

          {#if (effectiveDagu.call_trees?.length ?? 0) > 0}
            <div class="space-y-1.5" data-testid="dagu-call-trees">
              <div class="text-[10px] font-semibold tracking-wider text-[var(--text-muted)] uppercase">
                Linked Call-Trees ({effectiveDagu.call_trees?.length ?? 0})
              </div>
              <div class="space-y-1">
                {#each effectiveDagu.call_trees ?? [] as tree (tree.root_call_id)}
                  <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--border-hairline)] bg-[var(--surface-canvas)] px-2.5 py-1.5 text-[11px]">
                    <div class="flex items-center gap-2">
                      <code class="font-mono font-semibold text-[var(--accent)]">{tree.root_call_id}</code>
                      <span class="font-mono text-[10px] tabular-nums text-[var(--text-muted)]">
                        {tree.node_count} nodes · depth {tree.max_depth}
                      </span>
                    </div>
                    <span class="font-mono text-[10px] tabular-nums text-[var(--text-muted)]">
                      {tree.router?.requests_total ?? 0} router reqs
                    </span>
                  </div>
                {/each}
              </div>
            </div>
          {/if}

          {#if (effectiveDagu.router_requests?.length ?? 0) > 0}
            <div class="space-y-1.5" data-testid="dagu-router-requests">
              <div class="text-[10px] font-semibold tracking-wider text-[var(--text-muted)] uppercase">
                local-router Requests ({effectiveDagu.router_requests?.length ?? 0})
              </div>
              <div class="space-y-1 font-mono text-[10px]">
                {#each effectiveDagu.router_requests ?? [] as req, idx (req.id ?? idx)}
                  <div class="flex flex-wrap items-center justify-between gap-2 rounded border border-[var(--border-hairline)] bg-[var(--surface-canvas)] px-2 py-1 tabular-nums">
                    <span class="truncate text-[var(--accent)]">{req.resolved_model || req.model || '—'}</span>
                    <div class="flex items-center gap-2">
                      <span class={req.status_code && req.status_code >= 400 ? 'text-[var(--tone-bad)]' : 'text-[var(--tone-ok)]'}>
                        {req.status_code ?? '—'}
                      </span>
                      <span class="text-[var(--text-muted)]">
                        {typeof req.tok_per_sec === 'number' ? `${req.tok_per_sec.toFixed(1)} t/s` : '—'}
                      </span>
                      <span class="text-[var(--text-muted)]">
                        {typeof req.duration_ms === 'number' ? formatMs(req.duration_ms) : '—'}
                      </span>
                    </div>
                  </div>
                {/each}
              </div>
            </div>
          {/if}

          <div class="text-[10px] font-semibold tracking-wider text-[var(--text-muted)] uppercase">
            Steps ({effectiveDagu.steps.length})
          </div>
          {#if effectiveDagu.steps.length === 0}
            <p class="text-xs text-slate-500">No step output captured yet.</p>
          {:else}
            <div class="space-y-2">
              {#each effectiveDagu.steps as step (step.name)}
                <div class="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-950/75">
                  <div class="flex items-center justify-between gap-2 border-b border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs dark:border-slate-800 dark:bg-slate-900/70">
                    <div class="flex items-center gap-2">
                      <code class="font-semibold text-slate-900 dark:text-slate-100">{step.name}</code>
                      <span class="rounded border px-1.5 py-0.2 text-[9px] font-semibold uppercase {statusBadgeClasses(step.status)}">
                        {step.status}
                      </span>
                    </div>
                    {#if step.started_at}
                      <span class="text-[10px] text-slate-500">
                        {fmtRelativeTime(step.started_at, clockStore.nowMs)}
                      </span>
                    {/if}
                  </div>
                  {#if !fullscreen}
                    <div class="p-2.5">
                      {#if step.log_tail}
                        <pre class="thin-scroll max-h-52 overflow-auto rounded bg-slate-50 p-2 font-mono text-[11px] leading-relaxed whitespace-pre-wrap text-slate-800 dark:bg-slate-900 dark:text-slate-200">{step.log_tail}</pre>
                      {:else}
                        <p class="text-[11px] text-slate-500">No log output yet.</p>
                      {/if}
                    </div>
                  {/if}
                </div>
              {/each}
            </div>
          {/if}
        </div>

        {#if fullscreen}
          <div class="thin-scroll flex min-h-0 flex-col gap-2 overflow-y-auto rounded-lg border border-slate-200 bg-slate-50 p-3 dark:border-slate-800 dark:bg-slate-950/75">
            <div class="text-[10px] font-semibold tracking-wider text-slate-500 uppercase">
              Combined Step Log Tail
            </div>
            {#each effectiveDagu.steps as step (step.name)}
              {#if step.log_tail}
                <div>
                  <div class="mb-1 font-mono text-[10px] font-semibold text-sky-700 dark:text-sky-300">
                    {step.name}
                  </div>
                  <pre class="rounded border border-slate-200 bg-white p-2 font-mono text-[11px] leading-relaxed whitespace-pre-wrap text-slate-800 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200">{step.log_tail}</pre>
                </div>
              {/if}
            {/each}
          </div>
        {/if}
      </div>

    {:else if target.kind === 'rpc' && mergedRpc}
      <!-- RPC LIVE VIEW (50/50 stacked; Fullscreen splits Tools Left 50% + Thinking Right 50%) -->
      <div
        class="min-h-0 flex-1 overflow-hidden p-3 {fullscreen
          ? 'grid grid-cols-1 gap-3 lg:grid-cols-2'
          : 'flex flex-col gap-3'}"
      >
        <!-- Tools / Steps -->
        <div
          class="flex min-h-0 flex-col gap-1.5 {fullscreen ? 'overflow-hidden' : 'max-h-[42%] shrink-0 overflow-hidden'}"
        >
          <div class="flex items-center justify-between text-[10px] font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
            <span>Live Tools ({mergedRpc.tools.length})</span>
          </div>
          <div class="thin-scroll min-h-0 flex-1 space-y-1.5 overflow-y-auto">
            {#if mergedRpc.tools.length === 0}
              <p class="rounded-lg border border-dashed border-slate-200 px-3 py-2 text-xs text-slate-500 dark:border-slate-800">
                No active or recent tool calls.
              </p>
            {:else}
              {#each mergedRpc.tools as tool (tool.id)}
                <div
                  class="flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 text-xs {String(
                    tool.status,
                  ).toLowerCase() === 'running'
                    ? 'border-sky-500/45 bg-sky-500/10 text-sky-900 dark:text-sky-100'
                    : String(tool.status).toLowerCase() === 'error'
                      ? 'border-rose-500/40 bg-rose-500/10 text-rose-800 dark:text-rose-200'
                      : 'border-emerald-500/40 bg-emerald-500/10 text-emerald-800 dark:text-emerald-200'}"
                >
                  <div class="flex min-w-0 items-center gap-1.5">
                    <span
                      class="h-1.5 w-1.5 shrink-0 rounded-full {String(tool.status).toLowerCase() === 'running'
                        ? 'animate-pulse bg-sky-400'
                        : String(tool.status).toLowerCase() === 'error'
                          ? 'bg-rose-400'
                          : 'bg-emerald-400'}"
                    ></span>
                    <code class="font-mono text-[11px] font-semibold">{tool.name}</code>
                    {#if tool.preview}
                      <span class="truncate font-mono text-[10px] opacity-80">{tool.preview}</span>
                    {/if}
                  </div>
                  <div class="flex shrink-0 items-center gap-1.5 font-mono text-[10px]">
                    {#if tool.duration_ms !== null && tool.duration_ms !== undefined}
                      <span class="opacity-80">{formatMs(tool.duration_ms)}</span>
                    {/if}
                    <span class="font-semibold uppercase">{tool.status}</span>
                  </div>
                </div>
              {/each}
            {/if}
          </div>
        </div>

        <!-- Thinking / Stream Preview -->
        <div class="flex min-h-0 flex-1 flex-col gap-1.5 overflow-hidden">
          <div class="text-[10px] font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
            Live Thinking / Stream Preview
          </div>
          <pre
            bind:this={thinkingEl}
            onscroll={handleThinkingScroll}
            class="thin-scroll min-h-0 flex-1 overflow-y-auto rounded-lg border border-slate-200 bg-slate-50 p-3 font-mono text-[11px] leading-relaxed whitespace-pre-wrap text-slate-800 dark:border-slate-800 dark:bg-slate-950/90 dark:text-slate-200"
          >{mergedRpc.thinking_preview || 'No thinking preview buffered yet.'}</pre>
        </div>
      </div>

      <!-- Optional Inline Steer + Abort Bar (STRICTLY gated on server-computed steerable && steerTarget) -->
      {#if steerability.steerable && steerability.steerTarget}
        <form
          data-testid="live-inline-steer-bar"
          onsubmit={submitSteer}
          aria-label={`Steer ${steerability.steerTarget}`}
          class="shrink-0 space-y-1.5 border-t border-slate-200 bg-slate-50/90 px-3 py-2 dark:border-slate-800 dark:bg-slate-950/90"
        >
          {#if actionFeedback}
            <div
              role="status"
              class="rounded border px-2 py-1 text-[11px] {actionFeedback.tone === 'ok'
                ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-800 dark:text-emerald-200'
                : 'border-rose-500/40 bg-rose-500/10 text-rose-800 dark:text-rose-200'}"
            >
              {actionFeedback.text}
            </div>
          {/if}

          <div class="flex items-center gap-1.5">
            <div
              role="group"
              aria-label="Steer delivery mode"
              class="inline-flex shrink-0 rounded-md border border-slate-200 bg-white p-0.5 text-[11px] dark:border-slate-700 dark:bg-slate-900"
            >
              <button
                type="button"
                onclick={() => (steerMode = 'steer')}
                aria-pressed={steerMode === 'steer'}
                class="rounded px-2 py-0.5 font-medium transition {steerMode === 'steer'
                  ? 'bg-sky-600 text-white'
                  : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
              >
                Steer
              </button>
              <button
                type="button"
                onclick={() => (steerMode = 'follow_up')}
                aria-pressed={steerMode === 'follow_up'}
                class="rounded px-2 py-0.5 font-medium transition {steerMode === 'follow_up'
                  ? 'bg-sky-600 text-white'
                  : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
              >
                Follow-up
              </button>
            </div>

            <input
              type="text"
              maxlength="4000"
              aria-label={`Steer message for ${steerability.steerTarget}`}
              bind:value={steerMessage}
              placeholder={`Steer ${steerability.steerTarget}…`}
              class="min-w-0 flex-1 rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100 dark:placeholder-slate-500"
            />

            <button
              type="button"
              disabled={abortBusy}
              onclick={() => void triggerAbort()}
              aria-label={`Abort ${steerability.steerTarget}`}
              class="shrink-0 rounded-md border border-rose-500/50 bg-rose-500/15 px-2.5 py-1 text-xs font-semibold text-rose-700 hover:bg-rose-500/25 disabled:opacity-45 dark:text-rose-200"
            >
              {abortBusy ? '…' : '■ Abort'}
            </button>

            <button
              type="submit"
              disabled={steerBusy || !steerMessage.trim()}
              class="shrink-0 rounded-md bg-sky-600 px-3 py-1 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-45"
            >
              {steerBusy ? '…' : 'Send ↵'}
            </button>
          </div>
        </form>
      {/if}
    {:else}
      <div class="flex flex-1 items-center justify-center p-6 text-xs text-slate-500 dark:text-slate-400">
        No live session data available.
      </div>
    {/if}
  {/if}
</div>
