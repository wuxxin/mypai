<script lang="ts">
  import { formatPlanJson } from '../lib/board';
  import { renderSafeMarkdown } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type { BoardPlanResponse } from '../lib/types';
  import Modal, { type ModalBanner } from './Modal.svelte';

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

  let bannerDismissed = $state<boolean>(false);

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

  const statusBanner = $derived.by<ModalBanner | null>(() => {
    if (bannerDismissed) return null;
    if (errorText) return { tone: 'error', message: errorText, dismissible: true };
    if (isLoading) return { tone: 'running', message: 'Loading plan file…', dismissible: false };
    return null;
  });

  function closeModal(): void {
    bannerDismissed = false;
    if (isBoardMode) {
      onClose?.();
    } else {
      appStore.closePlanPreview();
    }
  }
</script>

<Modal
  open={isOpen}
  onClose={closeModal}
  ariaLabelledBy={isBoardMode ? 'board-plan-modal-title' : 'plan-modal-title'}
  maxWidthClass="max-w-4xl"
  banner={statusBanner}
  onDismissBanner={() => (bannerDismissed = true)}
>
  {#snippet header()}
    <div class="flex items-center justify-between gap-3">
      <div class="min-w-0">
        <div class="flex flex-wrap items-center gap-2">
          <h2
            id={isBoardMode ? 'board-plan-modal-title' : 'plan-modal-title'}
            class="text-sm font-semibold text-slate-900 dark:text-slate-100"
          >
            {isBoardMode ? 'Structured Plan Preview' : 'Plan Preview'}
          </h2>
          {#if isBoardMode}
            <span class="rounded border border-slate-300 bg-slate-100 px-1.5 py-0.5 text-[10px] font-semibold tracking-wide text-slate-600 uppercase dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300">
              Read-only
            </span>
          {/if}
          {#if headerShortId}
            <code class="rounded bg-sky-500/15 px-1.5 py-0.5 text-[11px] font-semibold text-sky-700 dark:bg-sky-500/20 dark:text-sky-200">
              {headerShortId}
            </code>
          {/if}
          {#if isTruncated}
            <span class="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800 dark:text-amber-200">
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
  {/snippet}

  {#if isLoading}
    <p class="text-sm text-slate-600 dark:text-slate-400">Loading plan file…</p>
  {:else if isBoardMode && boardPlan}
    <div class="space-y-3">
      {#if boardPlan.plan_summary}
        <div class="rounded-lg border border-sky-500/30 bg-sky-500/5 p-3 text-xs text-slate-800 dark:bg-sky-500/10 dark:text-slate-200">
          <div class="mb-1 text-[10px] font-semibold tracking-wide text-sky-700 uppercase dark:text-sky-300">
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
</Modal>
