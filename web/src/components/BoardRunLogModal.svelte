<script lang="ts">
  import { ApiError, fetchBoardCardRun } from '../lib/api';
  import { isSafeExternalUrl } from '../lib/board';
  import { fmtRelativeTime, fmtShortDateTime } from '../lib/format';
  import type { BoardRunResponse } from '../lib/types';

  interface Props {
    open: boolean;
    cardId: string | null;
    cardShortId?: string | null;
    cardTitle?: string | null;
    initialRun?: BoardRunResponse | null;
    onClose: () => void;
  }

  let {
    open,
    cardId,
    cardShortId = null,
    cardTitle = null,
    initialRun = null,
    onClose,
  }: Props = $props();

  let runData = $state<BoardRunResponse | null>(null);
  let loading = $state<boolean>(false);
  let error = $state<string | null>(null);
  let lastLoadedKey = $state<string>('');

  const effectiveRun = $derived(runData ?? initialRun);
  const safeDaguUrl = $derived(
    effectiveRun?.dagu_url && isSafeExternalUrl(effectiveRun.dagu_url)
      ? effectiveRun.dagu_url
      : null,
  );

  async function loadRun(targetCardId: string): Promise<void> {
    loading = true;
    error = null;
    try {
      runData = await fetchBoardCardRun(targetCardId);
    } catch (err) {
      if (err instanceof ApiError) {
        error = err.message;
      } else {
        error = err instanceof Error ? err.message : 'Failed to load run status';
      }
    } finally {
      loading = false;
    }
  }

  $effect(() => {
    if (!open || !cardId) {
      lastLoadedKey = '';
      if (!open) {
        runData = null;
        error = null;
      }
      return;
    }
    const key = `${cardId}:${Boolean(initialRun)}`;
    if (key === lastLoadedKey) return;
    lastLoadedKey = key;
    if (initialRun) {
      runData = initialRun;
      error = null;
      return;
    }
    void loadRun(cardId);
  });

  function statusBadgeClasses(status: string | null | undefined): string {
    const st = String(status ?? '').toLowerCase();
    if (st === 'success' || st === 'succeeded' || st === 'done' || st === '4') {
      return 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
    }
    if (st === 'running' || st === 'active' || st === '1') {
      return 'border-sky-500/50 bg-sky-500/15 text-sky-700 dark:text-sky-200';
    }
    if (st === 'waiting' || st === 'queued' || st === '5' || st === '7') {
      return 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:text-amber-200';
    }
    if (
      st === 'failed' ||
      st === 'error' ||
      st === 'rejected' ||
      st === 'aborted' ||
      st === '2' ||
      st === '3' ||
      st === '8'
    ) {
      return 'border-rose-500/50 bg-rose-500/15 text-rose-700 dark:text-rose-200';
    }
    return 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300';
  }

  function handleKeydown(ev: KeyboardEvent): void {
    if (ev.key === 'Escape' && open) {
      onClose();
    }
  }

  function handleBackdropClick(ev: MouseEvent): void {
    if (ev.target === ev.currentTarget) {
      onClose();
    }
  }
</script>

<svelte:window onkeydown={handleKeydown} />

{#if open}
  <div
    role="dialog"
    aria-modal="true"
    aria-labelledby="board-run-modal-title"
    tabindex="-1"
    onclick={handleBackdropClick}
    onkeydown={handleKeydown}
    class="fixed inset-0 z-[60] flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm dark:bg-slate-950/80"
  >
    <div
      class="flex max-h-[88vh] w-full max-w-4xl flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xl dark:border-slate-700/90 dark:bg-slate-900"
    >
      <!-- Header (read-only) -->
      <div class="flex flex-wrap items-start justify-between gap-3 border-b border-slate-200 px-5 py-3.5 dark:border-slate-800">
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2">
            <h2
              id="board-run-modal-title"
              class="text-sm font-semibold text-slate-900 dark:text-slate-100"
            >
              Live Run Status
            </h2>
            <span class="rounded border border-slate-300 bg-slate-100 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300">
              Read-only
            </span>
            {#if cardShortId}
              <code class="rounded bg-sky-500/15 px-1.5 py-0.5 text-[11px] font-semibold text-sky-700 dark:bg-sky-500/20 dark:text-sky-200">
                {cardShortId}
              </code>
            {/if}
            {#if effectiveRun?.status}
              <span class="rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase {statusBadgeClasses(effectiveRun.status)}">
                {effectiveRun.status}
              </span>
            {/if}
          </div>
          {#if cardTitle}
            <p class="mt-0.5 truncate text-xs text-slate-600 dark:text-slate-400">
              {cardTitle}
            </p>
          {/if}
        </div>

        <div class="flex items-center gap-2">
          {#if safeDaguUrl}
            <a
              href={safeDaguUrl}
              target="_blank"
              rel="noopener noreferrer"
              class="rounded-lg border border-sky-500/40 bg-sky-500/10 px-2.5 py-1 text-xs font-medium text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200"
            >
              Open in Dagu ↗
            </a>
          {/if}
          {#if cardId}
            <button
              type="button"
              disabled={loading}
              onclick={() => void loadRun(cardId)}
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

      <!-- Body -->
      <div class="thin-scroll flex-1 space-y-4 overflow-y-auto p-5">
        {#if loading && !effectiveRun}
          <p class="text-sm text-slate-600 dark:text-slate-400">Loading run status…</p>
        {:else if error}
          <div class="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-200">
            {error}
          </div>
        {:else if !effectiveRun || (!effectiveRun.run_id && !effectiveRun.dag_name && effectiveRun.steps.length === 0)}
          <div class="rounded-lg border border-dashed border-slate-300 p-4 text-center text-xs text-slate-600 dark:border-slate-700 dark:text-slate-400">
            No live Dagu run attached to this card.
          </div>
        {:else}
          <!-- Run metadata -->
          <div class="grid grid-cols-1 gap-2 rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs sm:grid-cols-2 lg:grid-cols-4 dark:border-slate-800 dark:bg-slate-950/60">
            <div>
              <div class="text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">DAG</div>
              <div class="mt-0.5 truncate font-mono text-slate-900 dark:text-slate-100">
                {effectiveRun.dag_name ?? '—'}
              </div>
            </div>
            <div>
              <div class="text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">Run ID</div>
              <div class="mt-0.5 truncate font-mono text-slate-900 dark:text-slate-100">
                {effectiveRun.run_id ?? '—'}
              </div>
            </div>
            <div>
              <div class="text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">Started</div>
              <div class="mt-0.5 text-slate-700 dark:text-slate-300" title={fmtShortDateTime(effectiveRun.started_at)}>
                {fmtRelativeTime(effectiveRun.started_at)}
              </div>
            </div>
            <div>
              <div class="text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">Finished</div>
              <div class="mt-0.5 text-slate-700 dark:text-slate-300" title={fmtShortDateTime(effectiveRun.finished_at)}>
                {effectiveRun.finished_at ? fmtRelativeTime(effectiveRun.finished_at) : 'In progress'}
              </div>
            </div>
          </div>

          {#if effectiveRun.error}
            <div class="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-200">
              {effectiveRun.error}
            </div>
          {/if}

          <!-- Steps list -->
          <div class="space-y-3">
            <div class="text-xs font-semibold text-slate-800 dark:text-slate-200">
              Steps ({effectiveRun.steps.length})
            </div>

            {#if effectiveRun.steps.length === 0}
              <p class="text-xs text-slate-500 dark:text-slate-400">No step details reported yet.</p>
            {:else}
              {#each effectiveRun.steps as step (step.name)}
                <div class="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-950/80">
                  <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200/80 bg-slate-50 px-3 py-2 text-xs dark:border-slate-800 dark:bg-slate-900/70">
                    <div class="flex flex-wrap items-center gap-2">
                      <code class="font-semibold text-slate-900 dark:text-slate-100">{step.name}</code>
                      <span class="rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase {statusBadgeClasses(step.status)}">
                        {step.status}
                      </span>
                      {#if step.exit_code !== null && step.exit_code !== undefined}
                        <span class="font-mono text-[10px] text-slate-500 dark:text-slate-400">
                          exit {step.exit_code}
                        </span>
                      {/if}
                    </div>
                    <div class="flex items-center gap-2 text-[10px] text-slate-500 dark:text-slate-400">
                      {#if step.started_at}
                        <span title={fmtShortDateTime(step.started_at)}>
                          started {fmtRelativeTime(step.started_at)}
                        </span>
                      {/if}
                      {#if step.finished_at}
                        <span title={fmtShortDateTime(step.finished_at)}>
                          · ended {fmtRelativeTime(step.finished_at)}
                        </span>
                      {/if}
                    </div>
                  </div>

                  <div class="space-y-2 p-3">
                    {#if step.stdout_tail}
                      <div>
                        <div class="mb-1 text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                          stdout tail
                        </div>
                        <pre class="thin-scroll max-h-56 overflow-auto rounded-md border border-slate-200 bg-slate-50 p-2.5 font-mono text-[11px] leading-relaxed text-slate-800 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200">{step.stdout_tail}</pre>
                      </div>
                    {/if}

                    {#if step.stderr_tail}
                      <div>
                        <div class="mb-1 text-[10px] font-semibold uppercase tracking-wide text-rose-600 dark:text-rose-300">
                          stderr tail
                        </div>
                        <pre class="thin-scroll max-h-56 overflow-auto rounded-md border border-rose-500/30 bg-rose-500/5 p-2.5 font-mono text-[11px] leading-relaxed text-rose-800 dark:bg-rose-950/30 dark:text-rose-200">{step.stderr_tail}</pre>
                      </div>
                    {/if}

                    {#if !step.stdout_tail && !step.stderr_tail}
                      <p class="text-[11px] text-slate-500 dark:text-slate-400">
                        No log output captured for this step.
                      </p>
                    {/if}
                  </div>
                </div>
              {/each}
            {/if}
          </div>
        {/if}
      </div>
    </div>
  </div>
{/if}
