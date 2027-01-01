<script lang="ts">
  import { untrack } from 'svelte';
  import {
    boardEvidenceDiffUrl,
    fetchApprovalPlan,
    fetchBoardCardDetail,
    fetchBoardCardPlan,
  } from '../lib/api';
  import { renderSafeMarkdown, shortHandle } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type {
    ApprovalPlanResponse,
    AttentionItem,
    BoardCardDetailResponse,
    BoardPlanResponse,
    BoardRevisionKind,
    UiSurface,
  } from '../lib/types';
  import Modal from './Modal.svelte';
  import UiSurfaceRenderer from './UiSurfaceRenderer.svelte';

  interface Props {
    reviewItem: AttentionItem | null;
    formItem: AttentionItem | null;
    formSurface: UiSurface | null;
    wishOpen: boolean;
    onCloseReview: () => void;
    onCloseForm: () => void;
    onCloseWish: () => void;
    onDiscussItem?: (item: AttentionItem) => void;
  }

  let {
    reviewItem,
    formItem,
    formSurface,
    wishOpen,
    onCloseReview,
    onCloseForm,
    onCloseWish,
    onDiscussItem,
  }: Props = $props();

  // Review overlay state
  let reviewTab = $state<'summary' | 'diff' | 'proofs' | 'plan'>('summary');
  let revisionKind = $state<BoardRevisionKind>('adjust');
  let revisionNote = $state<string>('');
  let highRiskArmed = $state<boolean>(false);
  let reviewLoading = $state<boolean>(false);
  let boardDetail = $state<BoardCardDetailResponse | null>(null);
  let boardPlan = $state<BoardPlanResponse | null>(null);
  let approvalPlan = $state<ApprovalPlanResponse | null>(null);
  let reviewError = $state<string | null>(null);

  // Form overlay state (fallback when no A2UI surface)
  let selectedOptions = $state<string[]>([]);
  let freeAnswer = $state<string>('');
  let formSubmitting = $state<boolean>(false);

  // Capture UI Wish modal state
  let wishDraft = $state<string>('');
  let wishSubmitting = $state<boolean>(false);

  const isBoardGate = $derived(
    reviewItem?.kind === 'board_plan' || reviewItem?.kind === 'board_review',
  );
  const isHighRisk = $derived(reviewItem?.risk === 'high');

  const latestPack = $derived(
    boardDetail?.evidence_packs && boardDetail.evidence_packs.length > 0
      ? boardDetail.evidence_packs[boardDetail.evidence_packs.length - 1]
      : null,
  );

  const diffUrl = $derived(
    boardDetail?.card && latestPack
      ? boardEvidenceDiffUrl(boardDetail.card.id, latestPack.id)
      : null,
  );

  const reviewItemKey = $derived(reviewItem ? `${reviewItem.kind}:${reviewItem.id}` : null);
  const formItemKey = $derived(formItem ? `${formItem.kind}:${formItem.id}` : null);

  $effect(() => {
    const key = reviewItemKey;
    const item = untrack(() => reviewItem);
    untrack(() => {
      highRiskArmed = false;
      revisionNote = '';
      reviewError = null;
      boardDetail = null;
      boardPlan = null;
      approvalPlan = null;
    });
    if (!key || !item) return;

    reviewTab = item.kind === 'board_plan' ? 'plan' : item.kind === 'board_review' ? 'diff' : 'summary';

    const meta = (item.metadata ?? {}) as Record<string, unknown>;
    const cardId =
      typeof meta.board_card_id === 'string'
        ? meta.board_card_id
        : typeof meta.card_id === 'string'
          ? meta.card_id
          : item.kind === 'board_plan' || item.kind === 'board_review'
            ? item.id
            : null;

    if (cardId) {
      reviewLoading = true;
      void Promise.allSettled([fetchBoardCardDetail(cardId), fetchBoardCardPlan(cardId)]).then(
        ([detRes, planRes]) => {
          if (detRes.status === 'fulfilled') boardDetail = detRes.value;
          if (planRes.status === 'fulfilled') boardPlan = planRes.value;
          if (detRes.status === 'rejected' && planRes.status === 'rejected') {
            reviewError = 'Could not load board card details.';
          }
          reviewLoading = false;
        },
      );
    } else if (item.plan_file_path) {
      reviewLoading = true;
      void fetchApprovalPlan(item.id)
        .then((p) => {
          approvalPlan = p;
        })
        .catch(() => {
          reviewError = 'Unable to load approval plan preview.';
        })
        .finally(() => {
          reviewLoading = false;
        });
    }
  });

  $effect(() => {
    if (formItemKey) {
      untrack(() => {
        selectedOptions = [];
        freeAnswer = '';
      });
    }
  });

  async function handleApproveReview(): Promise<void> {
    if (!reviewItem) return;
    if (isHighRisk && !highRiskArmed) {
      highRiskArmed = true;
      return;
    }
    if (reviewItem.kind === 'board_plan') {
      await appStore.approveCardPlan(reviewItem.id);
    } else if (reviewItem.kind === 'board_review') {
      await appStore.shipCard(reviewItem.id);
    } else {
      await appStore.resolveApproval(reviewItem.id, 'approve', revisionNote);
    }
    onCloseReview();
  }

  async function handleRejectOrRevise(): Promise<void> {
    if (!reviewItem) return;
    if (isBoardGate) {
      const fb = revisionNote.trim();
      if (!fb) {
        appStore.pushToast('Enter revision note before requesting changes', 'warn');
        return;
      }
      const ok = await appStore.requestCardChanges(reviewItem.id, {
        kind: revisionKind,
        feedback: fb,
      });
      if (ok) onCloseReview();
    } else {
      await appStore.resolveApproval(reviewItem.id, 'deny', revisionNote);
      onCloseReview();
    }
  }

  function toggleOption(opt: string): void {
    if (!formItem) return;
    if (formItem.allow_multiple) {
      selectedOptions = selectedOptions.includes(opt)
        ? selectedOptions.filter((o) => o !== opt)
        : [...selectedOptions, opt];
    } else {
      selectedOptions = [opt];
    }
  }

  async function submitSimpleForm(): Promise<void> {
    if (!formItem || formSubmitting) return;
    const ans = freeAnswer.trim();
    if (!selectedOptions.length && !ans) {
      appStore.pushToast('Select an option or enter an answer', 'warn');
      return;
    }
    formSubmitting = true;
    try {
      await appStore.answerAsk(formItem.id, {
        selectedOptions,
        answer: ans || undefined,
      });
      onCloseForm();
    } finally {
      formSubmitting = false;
    }
  }

  async function handleSurfaceSubmit(
    actionId: string,
    values: Record<string, unknown>,
  ): Promise<void> {
    if (!formItem) return;
    await appStore.submitUiSurface('ask', formItem.id, actionId, values);
    onCloseForm();
  }

  function handleFormKeydown(ev: KeyboardEvent): void {
    if ((ev.ctrlKey || ev.metaKey) && ev.key === 'Enter' && formItem && !formSurface) {
      ev.preventDefault();
      void submitSimpleForm();
    }
  }

  async function submitWish(): Promise<void> {
    const trimmed = wishDraft.trim();
    if (!trimmed || wishSubmitting) return;
    wishSubmitting = true;
    try {
      const ok = await appStore.submitChatMessage(`/wish ${trimmed}`, 'prompt');
      if (ok) {
        wishDraft = '';
        onCloseWish();
      }
    } finally {
      wishSubmitting = false;
    }
  }
</script>

<!-- 1. Plan / Verify Review Overlay -->
<Modal
  open={reviewItem !== null}
  onClose={onCloseReview}
  maxWidthClass="max-w-4xl"
  ariaLabel="Review Overlay"
  bodyClass="p-4 space-y-3"
>
  {#snippet header()}
    {#if reviewItem}
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex min-w-0 items-center gap-2">
          <span
            class="shrink-0 rounded-full border px-2 py-0.5 font-mono text-[10px] font-semibold {reviewItem.kind === 'board_plan'
              ? 'border-sky-500/50 bg-sky-500/15 text-sky-700 dark:text-sky-200'
              : reviewItem.kind === 'board_review'
                ? 'border-emerald-500/50 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
                : 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:text-amber-200'}"
          >
            {reviewItem.kind === 'board_plan'
              ? 'PLAN REVIEW'
              : reviewItem.kind === 'board_review'
                ? 'VERIFY REVIEW'
                : 'APPROVAL'}
          </span>
          <code class="font-mono text-xs font-semibold text-sky-700 dark:text-sky-300">
            {shortHandle(reviewItem.short_id || reviewItem.id)}
          </code>
          <h2 class="truncate text-sm font-semibold text-slate-900 dark:text-slate-100">
            {reviewItem.title}
          </h2>
          {#if isHighRisk}
            <span class="rounded-full border border-rose-500/50 bg-rose-500/15 px-1.5 py-0.2 text-[10px] font-bold text-rose-700 dark:text-rose-200">
              HIGH RISK
            </span>
          {/if}
        </div>
        <div class="flex items-center gap-1.5">
          {#if onDiscussItem}
            <button
              type="button"
              onclick={() => {
                if (reviewItem) onDiscussItem(reviewItem);
                onCloseReview();
              }}
              class="rounded-md border border-slate-300 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
            >
              Discuss
            </button>
          {/if}
          <button
            type="button"
            onclick={onCloseReview}
            class="rounded-md border border-slate-300 px-2 py-1 text-xs text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300"
          >
            Esc ×
          </button>
        </div>
      </div>

      <div class="mt-2.5 flex gap-1">
        {#each [
          { key: 'summary', label: 'Summary & Advisory' },
          { key: 'diff', label: 'Diff (diff.html)' },
          { key: 'proofs', label: 'Proofs' },
          { key: 'plan', label: 'Plan' },
        ] as const as t (t.key)}
          <button
            type="button"
            onclick={() => (reviewTab = t.key)}
            class="rounded-md px-2.5 py-1 text-xs font-medium transition {reviewTab === t.key
              ? 'bg-sky-500/15 text-sky-700 ring-1 ring-sky-500/40 dark:bg-sky-500/20 dark:text-sky-200'
              : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'}"
          >
            {t.label}
          </button>
        {/each}
      </div>
    {/if}
  {/snippet}

  {#if reviewLoading}
    <p class="py-6 text-center text-xs text-slate-500">Loading review artifacts…</p>
  {:else if reviewError}
    <p class="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-200">
      {reviewError}
    </p>
  {:else if reviewItem}
    {#if reviewTab === 'summary'}
      <div class="space-y-3">
        {#if reviewItem.summary}
          <div class="md-prose rounded-lg border border-slate-200 bg-slate-50 p-3 dark:border-slate-800 dark:bg-slate-950/60">
            {@html renderSafeMarkdown(reviewItem.summary)}
          </div>
        {/if}
        {#if latestPack?.validity_json}
          <div class="rounded-lg border border-sky-500/35 bg-sky-500/8 p-3 text-xs">
            <div class="flex items-center justify-between font-semibold text-sky-800 dark:text-sky-200">
              <span>Validity Advisory: {latestPack.validity_json.verdict}</span>
              <span class="font-mono text-[10px]">confidence: {latestPack.validity_json.confidence}</span>
            </div>
            <p class="mt-1 text-slate-700 dark:text-slate-300">{latestPack.validity_json.reasoning}</p>
          </div>
        {/if}
      </div>
    {:else if reviewTab === 'diff'}
      {#if diffUrl}
        <div class="space-y-2">
          <div class="flex justify-end">
            <a
              href={diffUrl}
              target="_blank"
              rel="noopener noreferrer"
              class="text-xs font-medium text-sky-700 hover:underline dark:text-sky-300"
            >
              Open Full diff.html ↗
            </a>
          </div>
          <iframe
            src={diffUrl}
            title="Diff preview"
            sandbox="allow-scripts"
            class="h-[48vh] w-full rounded-lg border border-slate-200 bg-white dark:border-slate-800"
          ></iframe>
        </div>
      {:else}
        <p class="py-6 text-center text-xs text-slate-500">No diff artifact attached yet.</p>
      {/if}
    {:else if reviewTab === 'proofs'}
      {#if latestPack}
        <div class="space-y-2 text-xs">
          <div class="flex flex-wrap gap-2">
            <span class="rounded-full border border-emerald-500/40 bg-emerald-500/15 px-2.5 py-0.5 font-mono text-emerald-700 dark:text-emerald-200">
              Goal: {latestPack.goal_status}
            </span>
            <span class="rounded-full border border-sky-500/40 bg-sky-500/15 px-2.5 py-0.5 font-mono text-sky-700 dark:text-sky-200">
              Tests: {latestPack.test_status}
            </span>
          </div>
          {#if latestPack.validity_json?.checks?.length}
            <ul class="list-disc space-y-1 pl-5 text-slate-700 dark:text-slate-300">
              {#each latestPack.validity_json.checks as chk (chk)}
                <li>{chk}</li>
              {/each}
            </ul>
          {/if}
        </div>
      {:else}
        <p class="py-6 text-center text-xs text-slate-500">No proof checks available.</p>
      {/if}
    {:else if reviewTab === 'plan'}
      {#if boardPlan?.plan}
        <pre class="thin-scroll max-h-[48vh] overflow-auto rounded-lg border border-slate-200 bg-slate-950 p-3 font-mono text-[11px] text-slate-100 dark:border-slate-800">{JSON.stringify(boardPlan.plan, null, 2)}</pre>
      {:else if approvalPlan?.content}
        <div class="md-prose rounded-lg border border-slate-200 bg-slate-50 p-3 dark:border-slate-800 dark:bg-slate-950/60">
          {@html renderSafeMarkdown(approvalPlan.content)}
        </div>
      {:else}
        <p class="py-6 text-center text-xs text-slate-500">No plan document attached.</p>
      {/if}
    {/if}
  {/if}

  {#snippet footer()}
    {#if reviewItem}
      <div class="flex flex-wrap items-center gap-2">
        {#if isBoardGate}
          <select
            aria-label="Revision mode"
            bind:value={revisionKind}
            class="rounded-md border border-slate-300 bg-white px-2 py-1 text-xs font-medium dark:border-slate-700 dark:bg-slate-900"
          >
            <option value="adjust">adjust</option>
            <option value="extend">extend</option>
            <option value="replan">replan</option>
          </select>
        {/if}
        <input
          type="text"
          bind:value={revisionNote}
          placeholder={isBoardGate ? 'Revision feedback or approval note…' : 'Optional note…'}
          class="min-w-0 flex-1 rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs dark:border-slate-700 dark:bg-slate-900"
        />
        <button
          type="button"
          onclick={() => void handleRejectOrRevise()}
          class="rounded-md border border-rose-500/50 bg-rose-500/15 px-3 py-1 text-xs font-semibold text-rose-700 hover:bg-rose-500/25 dark:text-rose-200"
        >
          {isBoardGate ? 'Request Changes' : 'Deny'}
        </button>
        <button
          type="button"
          onclick={() => void handleApproveReview()}
          class="rounded-md px-3 py-1 text-xs font-semibold text-white transition {highRiskArmed
            ? 'bg-rose-600 hover:bg-rose-500'
            : 'bg-emerald-600 hover:bg-emerald-500'}"
        >
          {highRiskArmed
            ? 'Confirm High-Risk Approve'
            : reviewItem.kind === 'board_plan'
              ? 'Approve Plan'
              : reviewItem.kind === 'board_review'
                ? 'Approve & Ship'
                : 'Approve'}
        </button>
      </div>
    {/if}
  {/snippet}
</Modal>

<!-- 2. Long Question / A2UI Form Overlay -->
<Modal
  open={formItem !== null}
  onClose={onCloseForm}
  maxWidthClass="max-w-2xl"
  ariaLabel="Question Form Overlay"
  bodyClass="p-4 space-y-3"
>
  {#snippet header()}
    {#if formItem}
      <div class="flex items-center justify-between gap-2">
        <div class="flex min-w-0 items-center gap-2">
          <code class="font-mono text-xs font-semibold text-sky-700 dark:text-sky-300">
            {shortHandle(formItem.short_id || formItem.id)}
          </code>
          <h2 class="truncate text-sm font-semibold text-slate-900 dark:text-slate-100">
            {formItem.title}
          </h2>
        </div>
        <button
          type="button"
          onclick={onCloseForm}
          class="rounded-md border border-slate-300 px-2 py-1 text-xs text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300"
        >
          Esc ×
        </button>
      </div>
    {/if}
  {/snippet}

  {#if formItem}
    <!-- svelte-ignore a11y_no_static_element_interactions -->
    <div onkeydown={handleFormKeydown} class="space-y-3">
      {#if formItem.summary}
        <div class="md-prose text-xs">
          {@html renderSafeMarkdown(formItem.summary)}
        </div>
      {/if}

      {#if formSurface}
        <UiSurfaceRenderer surface={formSurface} onSubmit={handleSurfaceSubmit} />
      {:else}
        {#if formItem.options && formItem.options.length > 0}
          <div class="space-y-1.5">
            {#each formItem.options as opt, idx (opt)}
              <button
                type="button"
                onclick={() => toggleOption(opt)}
                aria-pressed={selectedOptions.includes(opt)}
                class="flex w-full items-center gap-2 rounded-lg border px-3 py-2 text-left text-xs transition {selectedOptions.includes(
                  opt,
                )
                  ? 'border-sky-500 bg-sky-500/15 text-sky-900 dark:text-sky-100'
                  : 'border-slate-200 bg-slate-50 text-slate-800 hover:bg-slate-100 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-200'}"
              >
                <span class="font-mono text-[10px] font-bold opacity-60">{idx + 1}</span>
                <span>{opt}</span>
              </button>
            {/each}
          </div>
        {/if}

        <textarea
          rows="3"
          bind:value={freeAnswer}
          placeholder="Type answer or optional note (Ctrl+Enter to submit)…"
          class="w-full rounded-lg border border-slate-300 bg-white p-2.5 text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
        ></textarea>

        <div class="flex justify-end gap-2">
          <button
            type="button"
            onclick={onCloseForm}
            class="rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-700 dark:border-slate-700 dark:text-slate-200"
          >
            Cancel
          </button>
          <button
            type="button"
            disabled={formSubmitting}
            onclick={() => void submitSimpleForm()}
            class="rounded-md bg-sky-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
          >
            {formSubmitting ? 'Submitting…' : 'Submit (Ctrl+Enter)'}
          </button>
        </div>
      {/if}
    </div>
  {/if}
</Modal>

<!-- 3. Capture UI Wish Modal (FB-<uuidv7>) -->
<Modal
  open={wishOpen}
  onClose={onCloseWish}
  maxWidthClass="max-w-lg"
  ariaLabel="Capture UI Wish"
  bodyClass="p-4 space-y-3"
>
  {#snippet header()}
    <div class="flex items-center justify-between gap-2">
      <div class="flex items-center gap-2">
        <span class="rounded-full border border-violet-500/45 bg-violet-500/15 px-2 py-0.5 font-mono text-[10px] font-semibold text-violet-700 dark:text-violet-200">
          FB-WISH
        </span>
        <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
          Capture UI Wish
        </h2>
      </div>
      <button
        type="button"
        onclick={onCloseWish}
        class="rounded-md border border-slate-300 px-2 py-0.5 text-xs text-slate-600 dark:border-slate-700 dark:text-slate-300"
      >
        Esc ×
      </button>
    </div>
  {/snippet}

  <textarea
    rows="4"
    bind:value={wishDraft}
    onkeydown={(e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
        e.preventDefault();
        void submitWish();
      }
    }}
    placeholder="Describe a UI wish, bug, or friction point (filed as FB- idea)…"
    class="w-full rounded-lg border border-slate-300 bg-white p-2.5 text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
  ></textarea>

  <div class="flex items-center justify-between gap-2">
    <button
      type="button"
      disabled={appStore.capturingScreen}
      onclick={() => void appStore.triggerCaptureScreen()}
      class="rounded-md border border-slate-300 bg-slate-50 px-2.5 py-1.5 text-xs text-slate-700 hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
    >
      {appStore.capturingScreen ? 'Capturing…' : '📷 Attach Screen'}
    </button>
    <div class="flex items-center gap-2">
      <button
        type="button"
        onclick={onCloseWish}
        class="rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-700 dark:border-slate-700 dark:text-slate-200"
      >
        Cancel
      </button>
      <button
        type="button"
        disabled={wishSubmitting || !wishDraft.trim()}
        onclick={() => void submitWish()}
        class="rounded-md bg-violet-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-violet-500 disabled:opacity-50"
      >
        {wishSubmitting ? 'Filing…' : 'File Wish (/wish)'}
      </button>
    </div>
  </div>
</Modal>
