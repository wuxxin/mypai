<script lang="ts">
  import { formatPlanJson } from '../lib/board';
  import { renderSafeMarkdown } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type { BoardPlanResponse } from '../lib/types';

  interface Props {
    open?: boolean;
    boardPlan?: BoardPlanResponse | null;
    boardPlanLoading?: boolean;
    boardPlanError?: string | null;
    onClose?: () => void;
  }

  let {
    open,
    boardPlan = null,
    boardPlanLoading = false,
    boardPlanError = null,
    onClose,
  }: Props = $props();

  const isBoardMode = $derived(open !== undefined);
  const isOpen = $derived(isBoardMode ? Boolean(open) : appStore.planModalOpen);
  const isLoading = $derived(isBoardMode ? boardPlanLoading : appStore.planModalLoading);
  const errorText = $derived(isBoardMode ? boardPlanError : appStore.planModalError);
  const renderedHtml = $derived(
    !isBoardMode && appStore.planModalData ? renderSafeMarkdown(appStore.planModalData.content) : '',
  );
  const renderedBoardJson = $derived(
    isBoardMode && boardPlan?.plan ? formatPlanJson(boardPlan.plan) : '',
  );
  const headerShortId = $derived(
    isBoardMode
      ? boardPlan?.plan_short_id ?? boardPlan?.plan_id ?? boardPlan?.short_id ?? null
      : appStore.planModalData?.short_id ?? null,
  );
  const headerPath = $derived(
    isBoardMode ? boardPlan?.plan_path ?? null : appStore.planModalData?.plan_file_path ?? null,
  );
  const isTruncated = $derived(
    isBoardMode ? Boolean(boardPlan?.truncated) : Boolean(appStore.planModalData?.truncated),
  );

  function closeModal(): void {
    if (isBoardMode) {
      onClose?.();
    } else {
      appStore.closePlanPreview();
    }
  }

  function handleKeydown(ev: KeyboardEvent): void {
    if (ev.key === 'Escape' && isOpen) {
      closeModal();
    }
  }

  function handleBackdropClick(ev: MouseEvent): void {
    if (ev.target === ev.currentTarget) {
      closeModal();
    }
  }
</script>

<svelte:window onkeydown={handleKeydown} />

{#if isOpen}
  <div
    role="dialog"
    aria-modal="true"
    aria-labelledby={isBoardMode ? 'board-plan-modal-title' : 'plan-modal-title'}
    tabindex="-1"
    onclick={handleBackdropClick}
    onkeydown={handleKeydown}
    class="fixed inset-0 z-[60] flex items-center justify-center bg-slate-900/45 p-4 backdrop-blur-sm dark:bg-slate-950/80"
  >
    <div
      class="flex max-h-[85vh] w-full max-w-4xl flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xl dark:border-slate-700/90 dark:bg-slate-900"
    >
      <div class="flex items-center justify-between border-b border-slate-200 px-4 py-3 dark:border-slate-800">
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2">
            <h2
              id={isBoardMode ? 'board-plan-modal-title' : 'plan-modal-title'}
              class="text-sm font-semibold text-slate-900 dark:text-slate-100"
            >
              {isBoardMode ? 'Structured Plan Preview' : 'Plan Preview'}
            </h2>
            {#if isBoardMode}
              <span class="rounded border border-slate-300 bg-slate-100 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300">
                Read-only
              </span>
            {/if}
            {#if headerShortId}
              <code
                class="rounded bg-sky-500/15 px-1.5 py-0.5 text-[11px] font-semibold text-sky-700 dark:bg-sky-500/20 dark:text-sky-200"
              >
                {headerShortId}
              </code>
            {/if}
            {#if isTruncated}
              <span
                class="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800 dark:text-amber-200"
              >
                Truncated (128 KiB limit)
              </span>
            {/if}
          </div>
          {#if headerPath}
            <p class="mt-0.5 truncate font-mono text-[11px] text-slate-600 dark:text-slate-400">
              {headerPath}
            </p>
          {/if}
        </div>
        <button
          type="button"
          onclick={closeModal}
          class="rounded-lg border border-slate-300 px-2.5 py-1 text-xs text-slate-700 hover:bg-slate-100 hover:text-slate-950 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800 dark:hover:text-white"
        >
          Close
        </button>
      </div>

      <div class="thin-scroll flex-1 overflow-y-auto p-5">
        {#if isLoading}
          <p class="text-sm text-slate-600 dark:text-slate-400">Loading plan file…</p>
        {:else if errorText}
          <div class="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-sm text-rose-700 dark:text-rose-200">
            {errorText}
          </div>
        {:else if isBoardMode && boardPlan}
          <div class="space-y-3">
            {#if boardPlan.plan_summary}
              <div class="rounded-lg border border-sky-500/30 bg-sky-500/5 p-3 text-xs text-slate-800 dark:bg-sky-500/10 dark:text-slate-200">
                <div class="mb-1 text-[10px] font-semibold uppercase tracking-wide text-sky-700 dark:text-sky-300">
                  Summary
                </div>
                <p>{boardPlan.plan_summary}</p>
              </div>
            {/if}
            {#if renderedBoardJson}
              <pre class="thin-scroll overflow-auto rounded-lg border border-slate-200 bg-slate-50 p-3.5 font-mono text-[11px] leading-relaxed text-slate-800 dark:border-slate-800 dark:bg-slate-950 dark:text-slate-200">{renderedBoardJson}</pre>
            {:else}
              <p class="text-xs text-slate-600 dark:text-slate-400">
                No structured plan payload available for this card yet.
              </p>
            {/if}
          </div>
        {:else if appStore.planModalData}
          <div class="md-prose">
            {@html renderedHtml}
          </div>
        {/if}
      </div>
    </div>
  </div>
{/if}
