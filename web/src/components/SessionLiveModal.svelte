<script lang="ts">
  import { tick } from 'svelte';
  import { ApiError, fetchSessionLiveDagu, fetchSessionLiveRpc } from '../lib/api';
  import { clockStore } from '../lib/clock.svelte';
  import { fmtRelativeTime, fmtShortDateTime } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type {
    SessionLiveDaguResponse,
    SessionLiveRpcResponse,
    SessionLiveTarget,
  } from '../lib/types';
  import Modal, { type ModalBanner } from './Modal.svelte';

  export type { SessionLiveTarget };

  interface Props {
    open: boolean;
    target: SessionLiveTarget | null;
    initialDagu?: SessionLiveDaguResponse | null;
    initialRpc?: SessionLiveRpcResponse | null;
    onClose: () => void;
  }

  let {
    open,
    target,
    initialDagu = null,
    initialRpc = null,
    onClose,
  }: Props = $props();

  let daguData = $state<SessionLiveDaguResponse | null>(null);
  let rpcData = $state<SessionLiveRpcResponse | null>(null);
  let loading = $state<boolean>(false);
  let error = $state<string | null>(null);
  let bannerDismissed = $state<boolean>(false);
  let autoScroll = $state<boolean>(true);
  let lastTargetKey = $state<string>('');
  let thinkingEl = $state<HTMLPreElement | null>(null);

  const effectiveDagu = $derived(target?.kind === 'dagu' ? (daguData ?? initialDagu) : null);
  const effectiveRpc = $derived.by(() => {
    if (target?.kind !== 'rpc') return null;
    return appStore.sessionLiveMap[target.sessionName] ?? rpcData ?? initialRpc;
  });

  const modalTitle = $derived.by(() => {
    if (!target) return 'Live View';
    if (target.kind === 'dagu') return target.title || `dagu:${target.dagName}/${target.runId}`;
    return target.title || `session:${target.sessionName}`;
  });

  const modalStatus = $derived(
    target?.kind === 'dagu' ? effectiveDagu?.status ?? null : effectiveRpc?.status ?? null,
  );

  const statusBanner = $derived.by<ModalBanner | null>(() => {
    if (bannerDismissed) return null;
    if (error) {
      return { tone: 'error', message: error, dismissible: true };
    }
    const routeDesc =
      target?.kind === 'rpc'
        ? `/ui/sessions/live/rpc/${target.sessionName}`
        : target?.kind === 'dagu'
          ? `/ui/sessions/live/dagu/${target.dagName}/${target.runId}`
          : '';
    return {
      tone: 'info',
      message: 'READ-ONLY LIVE VIEW',
      detail: `Cookie-only (${routeDesc}) · Redacted previews · Zero submit/abort controls`,
      dismissible: false,
    };
  });

  async function loadTarget(t: SessionLiveTarget): Promise<void> {
    loading = true;
    error = null;
    try {
      if (t.kind === 'dagu') {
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
            : 'Failed to load live session data';
    } finally {
      loading = false;
    }
  }

  $effect(() => {
    if (!open || !target) {
      lastTargetKey = '';
      if (!open) {
        daguData = null;
        rpcData = null;
        error = null;
        bannerDismissed = false;
      }
      return;
    }
    const key =
      target.kind === 'dagu'
        ? `dagu:${target.dagName}:${target.runId}:${Boolean(initialDagu)}`
        : `rpc:${target.sessionName}:${Boolean(initialRpc)}`;
    if (key === lastTargetKey) return;
    lastTargetKey = key;
    bannerDismissed = false;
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

  $effect(() => {
    const previewLen = effectiveRpc?.thinking_preview?.length ?? 0;
    if (open && autoScroll && previewLen > 0 && thinkingEl) {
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

  function statusBadgeClasses(status: string | null | undefined): string {
    const st = String(status ?? '').toLowerCase();
    if (st === 'running' || st === 'active' || st === 'busy') {
      return 'border-emerald-500/50 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
    }
    if (st === 'done' || st === 'completed' || st === 'success' || st === 'succeeded') {
      return 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-200';
    }
    if (st === 'error' || st === 'failed' || st === 'aborted') {
      return 'border-rose-500/45 bg-rose-500/15 text-rose-700 dark:text-rose-200';
    }
    return 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300';
  }

  function formatMs(ms: number | null | undefined): string {
    if (ms === null || ms === undefined || !Number.isFinite(ms)) return '';
    if (ms < 1000) return `${Math.round(ms)}ms`;
    return `${(ms / 1000).toFixed(1)}s`;
  }
</script>

<Modal
  {open}
  {onClose}
  ariaLabelledBy="session-live-modal-title"
  maxWidthClass="max-w-3xl"
  banner={statusBanner}
  onDismissBanner={() => (bannerDismissed = true)}
>
  {#snippet header()}
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex min-w-0 flex-wrap items-center gap-2">
        <span
          class="h-2 w-2 rounded-full {String(modalStatus ?? '').toLowerCase() === 'running'
            ? 'animate-pulse bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.7)]'
            : 'bg-slate-400 dark:bg-slate-500'}"
        ></span>
        <h2
          id="session-live-modal-title"
          class="truncate text-sm font-semibold text-slate-900 dark:text-slate-100"
        >
          Live: {modalTitle}
        </h2>
        <span class="rounded border border-slate-300 bg-slate-100 px-1.5 py-0.5 text-[10px] font-semibold tracking-wide text-slate-600 uppercase dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300">
          Read-only
        </span>
        {#if modalStatus}
          <span class="rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase {statusBadgeClasses(modalStatus)}">
            {modalStatus}
          </span>
        {/if}
      </div>

      <div class="flex items-center gap-2">
        {#if target}
          <button
            type="button"
            disabled={loading}
            onclick={() => void loadTarget(target)}
            class="rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
          >
            {loading ? 'Refreshing…' : 'Refresh'}
          </button>
        {/if}
        <button
          type="button"
          onclick={onClose}
          class="rounded-lg border border-slate-300 px-2.5 py-1 text-xs text-slate-700 hover:bg-slate-100 hover:text-slate-950 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800 dark:hover:text-white"
        >
          Close
        </button>
      </div>
    </div>
  {/snippet}

  {#if loading && !effectiveDagu && !effectiveRpc}
    <p class="py-6 text-center text-xs text-slate-500 dark:text-slate-400">
      Loading live read-only stream…
    </p>
  {:else if target?.kind === 'dagu' && effectiveDagu}
    <div class="space-y-4">
      <div class="grid grid-cols-2 gap-2 rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs sm:grid-cols-4 dark:border-slate-800 dark:bg-slate-950/60">
        <div>
          <div class="text-[10px] font-semibold tracking-wide text-slate-500 uppercase">DAG</div>
          <div class="mt-0.5 truncate font-mono text-slate-900 dark:text-slate-100">{effectiveDagu.dag_name}</div>
        </div>
        <div>
          <div class="text-[10px] font-semibold tracking-wide text-slate-500 uppercase">Run ID</div>
          <div class="mt-0.5 truncate font-mono text-slate-900 dark:text-slate-100">{effectiveDagu.run_id}</div>
        </div>
        <div>
          <div class="text-[10px] font-semibold tracking-wide text-slate-500 uppercase">Started</div>
          <div class="mt-0.5 text-slate-700 dark:text-slate-300" title={fmtShortDateTime(effectiveDagu.started_at)}>
            {fmtRelativeTime(effectiveDagu.started_at, clockStore.nowMs)}
          </div>
        </div>
        <div>
          <div class="text-[10px] font-semibold tracking-wide text-slate-500 uppercase">Finished</div>
          <div class="mt-0.5 text-slate-700 dark:text-slate-300" title={fmtShortDateTime(effectiveDagu.finished_at)}>
            {effectiveDagu.finished_at ? fmtRelativeTime(effectiveDagu.finished_at, clockStore.nowMs) : 'In progress'}
          </div>
        </div>
      </div>

      {#if effectiveDagu.error}
        <div class="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-200">
          {effectiveDagu.error}
        </div>
      {/if}

      <div class="space-y-3">
        <div class="text-xs font-semibold text-slate-800 dark:text-slate-200">
          Steps ({effectiveDagu.steps.length})
        </div>
        {#if effectiveDagu.steps.length === 0}
          <p class="text-xs text-slate-500 dark:text-slate-400">No step output captured yet.</p>
        {:else}
          {#each effectiveDagu.steps as step (step.name)}
            <div class="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-950/80">
              <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 bg-slate-50 px-3 py-2 text-xs dark:border-slate-800 dark:bg-slate-900/70">
                <div class="flex items-center gap-2">
                  <code class="font-semibold text-slate-900 dark:text-slate-100">{step.name}</code>
                  <span class="rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase {statusBadgeClasses(step.status)}">
                    {step.status}
                  </span>
                </div>
                <div class="text-[10px] text-slate-500 dark:text-slate-400">
                  {#if step.started_at}
                    started {fmtRelativeTime(step.started_at, clockStore.nowMs)}
                  {/if}
                  {#if step.finished_at}
                    · ended {fmtRelativeTime(step.finished_at, clockStore.nowMs)}
                  {/if}
                </div>
              </div>
              <div class="p-3">
                {#if step.log_tail}
                  <pre class="thin-scroll max-h-60 overflow-auto rounded-md border border-slate-200 bg-slate-50 p-2.5 font-mono text-[11px] leading-relaxed whitespace-pre-wrap text-slate-800 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200">{step.log_tail}</pre>
                {:else}
                  <p class="text-[11px] text-slate-500 dark:text-slate-400">No log output yet.</p>
                {/if}
              </div>
            </div>
          {/each}
        {/if}
      </div>
    </div>
  {:else if target?.kind === 'rpc' && effectiveRpc}
    <div class="space-y-4">
      {#if effectiveRpc.error}
        <div class="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-200">
          {effectiveRpc.error}
        </div>
      {/if}

      <!-- Tools (Live) -->
      <div class="space-y-2">
        <div class="text-[11px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
          Tools (Live · {effectiveRpc.tools.length})
        </div>
        {#if effectiveRpc.tools.length === 0}
          <p class="rounded-lg border border-dashed border-slate-300 px-3 py-2 text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
            No active or recent tool calls in the ring buffer.
          </p>
        {:else}
          <div class="space-y-1.5">
            {#each effectiveRpc.tools as tool (tool.id)}
              <div
                class="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs {String(
                  tool.status,
                ).toLowerCase() === 'running'
                  ? 'border-sky-500/45 bg-sky-500/10 text-sky-900 dark:text-sky-100'
                  : String(tool.status).toLowerCase() === 'error'
                    ? 'border-rose-500/40 bg-rose-500/10 text-rose-800 dark:text-rose-200'
                    : 'border-emerald-500/40 bg-emerald-500/10 text-emerald-800 dark:text-emerald-200'}"
              >
                <div class="flex min-w-0 items-center gap-2">
                  <code class="font-mono font-semibold">{tool.name}</code>
                  {#if tool.preview}
                    <span class="truncate font-mono text-[11px] opacity-80">{tool.preview}</span>
                  {/if}
                </div>
                <div class="flex shrink-0 items-center gap-2 text-[11px]">
                  {#if tool.duration_ms !== null && tool.duration_ms !== undefined}
                    <span class="font-mono opacity-85">{formatMs(tool.duration_ms)}</span>
                  {/if}
                  <span class="font-semibold uppercase">{tool.status}</span>
                </div>
              </div>
            {/each}
          </div>
        {/if}
      </div>

      <!-- Thinking Stream (Redacted Ring Buffer) -->
      <div class="space-y-2">
        <div class="text-[11px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
          Thinking Stream (Redacted Ring Buffer)
        </div>
        <pre
          bind:this={thinkingEl}
          onscroll={handleThinkingScroll}
          class="thin-scroll max-h-56 overflow-y-auto rounded-lg border border-slate-200 bg-slate-50 p-3 font-mono text-[11px] leading-relaxed whitespace-pre-wrap text-slate-800 dark:border-slate-800 dark:bg-slate-950/90 dark:text-slate-200"
        >{effectiveRpc.thinking_preview || 'No thinking preview buffered yet.'}</pre>
      </div>
    </div>
  {:else}
    <p class="py-6 text-center text-xs text-slate-500 dark:text-slate-400">
      No live session data available.
    </p>
  {/if}

  {#snippet footer()}
    <div class="flex items-center justify-between gap-2 text-xs">
      <button
        type="button"
        onclick={() => (autoScroll = !autoScroll)}
        aria-pressed={autoScroll}
        class="rounded-full border px-2.5 py-1 text-[11px] font-medium transition {autoScroll
          ? 'border-emerald-500/45 bg-emerald-500/10 text-emerald-700 dark:text-emerald-200'
          : 'border-slate-300 bg-white text-slate-600 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300'}"
      >
        Auto-scroll: {autoScroll ? 'ON' : 'OFF'}
      </button>
      <button
        type="button"
        onclick={onClose}
        class="rounded-lg border border-slate-300 bg-white px-3 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
      >
        Close
      </button>
    </div>
  {/snippet}
</Modal>
