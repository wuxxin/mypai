<script lang="ts">
  import { boardEvidenceDiffUrl } from '../lib/api';
  import {
    BOARD_STAGES,
    canSubmitBoardDecision,
    defaultStageRoutesForScope,
    getBoardDecisionOptions,
    resolveBoardDecisionOption,
    type BoardDecisionActionId,
    type BoardDecisionTone,
  } from '../lib/board';
  import { fmtRelativeTime, renderSafeMarkdown, truncateAtWordBoundary } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type {
    BoardPrivacyScope,
    BoardStage,
    BoardStageRoutes,
  } from '../lib/types';
  import UiSurfaceRenderer from './UiSurfaceRenderer.svelte';

  let selectedDecisionId = $state<BoardDecisionActionId>('ship');
  let decisionNote = $state<string>('');
  let skipReplan = $state<boolean>(false);
  let submittingDecision = $state<boolean>(false);
  let lastDecisionKey = $state<string>('');
  let selectedPackId = $state<string | null>(null);
  let showDiffFrame = $state<boolean>(false);
  let reasoningExpanded = $state<boolean>(false);
  let editingRouting = $state<boolean>(false);
  let routingSectionEl = $state<HTMLDivElement | null>(null);
  let draftScope = $state<BoardPrivacyScope>('private_required');
  let draftRoutes = $state<BoardStageRoutes>(defaultStageRoutesForScope('private_required'));
  let confirmDowngrade = $state<boolean>(false);

  const detail = $derived(appStore.boardCardDetail);
  const card = $derived(detail?.card ?? null);
  const packs = $derived(detail?.evidence_packs ?? []);
  const events = $derived(detail?.events ?? []);
  const activePack = $derived(
    packs.find((p) => p.id === selectedPackId) ?? packs[0] ?? null,
  );
  const cardRunning = $derived(
    Boolean(
      card &&
        ['planning', 'building', 'verifying', 'shipping'].includes(
          String(card.status ?? '').toLowerCase(),
        ),
    ),
  );
  const decisionOptions = $derived(card ? getBoardDecisionOptions(card) : []);
  const activeDecision = $derived(resolveBoardDecisionOption(decisionOptions, selectedDecisionId));
  const canSubmit = $derived(
    canSubmitBoardDecision(activeDecision, decisionNote) && !submittingDecision,
  );
  const activeReasoningPreview = $derived(
    activePack?.validity_json?.reasoning
      ? truncateAtWordBoundary(activePack.validity_json.reasoning, 260)
      : null,
  );

  $effect(() => {
    if (card) {
      draftScope = card.privacy_scope;
      draftRoutes = structuredClone(card.stage_routes);
      confirmDowngrade = false;
      selectedPackId = packs[0]?.id ?? null;
      showDiffFrame = false;
      reasoningExpanded = false;
      const nextKey = `${card.id}:${card.status}:${card.plan_approved}:${card.needs_plan_approval}`;
      if (nextKey !== lastDecisionKey) {
        lastDecisionKey = nextKey;
        const opts = getBoardDecisionOptions(card);
        selectedDecisionId = opts[0]?.id ?? 'ship';
        decisionNote = '';
        skipReplan = false;
      }
    } else {
      lastDecisionKey = '';
    }
  });

  function decisionSubmitButtonClasses(tone: BoardDecisionTone): string {
    switch (tone) {
      case 'emerald':
        return 'bg-emerald-600 text-white hover:bg-emerald-500';
      case 'amber':
        return 'bg-amber-600 text-white hover:bg-amber-500';
      case 'sky':
        return 'bg-sky-600 text-white hover:bg-sky-500';
      case 'slate':
        return 'bg-slate-700 text-white hover:bg-slate-600 dark:bg-slate-600 dark:hover:bg-slate-500';
    }
  }

  function handleDecisionChange(nextId: BoardDecisionActionId): void {
    selectedDecisionId = nextId;
    if (nextId !== 'request_adjust') {
      skipReplan = false;
    }
  }

  function handleScopeDraftChange(nextScope: BoardPrivacyScope): void {
    draftScope = nextScope;
    draftRoutes = defaultStageRoutesForScope(nextScope);
  }

  function handleStageLaneChange(stage: BoardStage, lane: 'LOCAL' | 'CLOUD'): void {
    const runner = lane === 'LOCAL' ? 'lifeos-local' : 'agy';
    draftRoutes = {
      ...draftRoutes,
      [stage]: { lane, runner },
    };
  }

  function handleStageRunnerChange(stage: BoardStage, runner: 'lifeos-local' | 'agy' | 'omp-cloud'): void {
    draftRoutes = {
      ...draftRoutes,
      [stage]: { ...draftRoutes[stage], runner },
    };
  }

  async function saveRouting(): Promise<void> {
    if (!card) return;
    await appStore.updateCardPrivacyAndRoutes(card.id, {
      privacy_scope: draftScope,
      stage_routes: draftRoutes,
      confirm_downgrade: confirmDowngrade,
    });
    editingRouting = false;
  }

  async function submitDecision(): Promise<void> {
    if (!card || !activeDecision || submittingDecision) return;
    const note = decisionNote.trim();
    if (activeDecision.noteRequired && !note) {
      appStore.pushToast('Please enter a note / feedback for this decision', 'warn');
      return;
    }
    submittingDecision = true;
    try {
      switch (activeDecision.id) {
        case 'promote':
          await appStore.promoteCard(card.id);
          decisionNote = '';
          break;
        case 'approve_plan':
          await appStore.approveCardPlan(card.id);
          decisionNote = '';
          break;
        case 'replan':
          await appStore.replanCard(card.id);
          decisionNote = '';
          break;
        case 'ship':
          await appStore.shipCard(card.id);
          decisionNote = '';
          break;
        case 'request_adjust':
        case 'request_extend':
        case 'request_replan': {
          const ok = await appStore.requestCardChanges(card.id, {
            kind: activeDecision.revisionKind!,
            feedback: note,
            skip_replan: activeDecision.showSkipReplan ? skipReplan : false,
          });
          if (ok) {
            decisionNote = '';
            skipReplan = false;
          }
          break;
        }
        case 'resume':
          await appStore.resumeCard(card.id);
          decisionNote = '';
          break;
        case 'park_paused_in_review':
        case 'park_blocked':
        case 'park_someday':
          await appStore.parkCard(card.id, activeDecision.parkReason!, note || undefined);
          decisionNote = '';
          break;
      }
    } finally {
      submittingDecision = false;
    }
  }

  function toggleRoutingEditor(): void {
    editingRouting = !editingRouting;
    if (editingRouting) {
      routingSectionEl?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
  }

  function handleKeydown(ev: KeyboardEvent): void {
    if (ev.key === 'Escape' && appStore.selectedBoardCardId && !appStore.planModalOpen) {
      appStore.closeBoardCard();
    }
  }

  function handleBackdropClick(ev: MouseEvent): void {
    if (ev.target === ev.currentTarget) {
      appStore.closeBoardCard();
    }
  }
</script>

<svelte:window onkeydown={handleKeydown} />

{#if appStore.selectedBoardCardId}
  <div
    role="dialog"
    aria-modal="true"
    aria-label="Work Board card detail"
    tabindex="-1"
    onclick={handleBackdropClick}
    onkeydown={handleKeydown}
    class="fixed inset-0 z-50 flex justify-end bg-slate-900/40 backdrop-blur-sm dark:bg-slate-950/75"
  >
    <div
      class="flex h-full w-full max-w-5xl flex-col border-l border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900"
    >
      <!-- Modal Header -->
      <div class="flex items-start justify-between gap-3 border-b border-slate-200 px-5 py-3.5 dark:border-slate-800">
        {#if card}
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2">
              <code class="rounded bg-sky-500/15 px-1.5 py-0.5 text-xs font-semibold text-sky-700 dark:bg-sky-500/20 dark:text-sky-200">
                {card.short_id}
              </code>
              <h2 class="truncate text-base font-semibold text-slate-900 dark:text-slate-100">
                {card.title}
              </h2>
            </div>
            <div class="mt-1 flex flex-wrap items-center gap-1.5 text-[11px]">
              <span
                class="rounded-full border px-2 py-0.5 font-semibold {card.privacy_scope ===
                'private_required'
                  ? 'border-sky-500/50 bg-sky-500/10 text-sky-700 dark:bg-sky-500/15 dark:text-sky-200'
                  : 'border-violet-500/40 bg-violet-500/10 text-violet-700 dark:bg-violet-500/15 dark:text-violet-200'}"
              >
                {card.privacy_scope === 'private_required'
                  ? 'PRIVATE (LOCAL ONLY)'
                  : 'NON-PRIVATE (HYBRID)'}
              </span>
              <span
                class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 {cardRunning
                  ? 'border-emerald-500/60 bg-emerald-500/20 font-semibold text-emerald-700 ring-1 ring-emerald-400/40 shadow-[0_0_12px_rgba(16,185,129,0.28)] dark:text-emerald-300'
                  : 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200'}"
              >
                {#if cardRunning}
                  <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-400"></span>
                {/if}
                <span>{card.status}</span>
              </span>
              <span
                class="rounded-full border px-2 py-0.5 {card.risk_level === 'high'
                  ? 'border-rose-500/50 bg-rose-500/15 text-rose-700 dark:text-rose-200'
                  : 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
              >
                risk: {card.risk_level}
              </span>
              <span class="text-slate-600 dark:text-slate-400">
                attempt #{card.attempt_count} · {card.revision_count} rev
              </span>
            </div>
          </div>
        {:else}
          <div class="text-sm font-medium text-slate-700 dark:text-slate-300">Loading card…</div>
        {/if}

        <button
          type="button"
          onclick={() => appStore.closeBoardCard()}
          class="rounded-lg border border-slate-300 px-2.5 py-1 text-xs text-slate-700 hover:bg-slate-100 hover:text-slate-950 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800 dark:hover:text-white"
        >
          Close
        </button>
      </div>

      <!-- Body -->
      <div class="thin-scroll flex-1 space-y-5 overflow-y-auto p-5">
        {#if appStore.boardCardDetailLoading && !card}
          <p class="text-sm text-slate-600 dark:text-slate-400">Loading card details…</p>
        {:else if card}
          <!-- Unified Decision -->
          {#if activeDecision}
            <div class="space-y-3 rounded-xl border border-slate-200 bg-slate-50 p-3.5 dark:border-slate-800 dark:bg-slate-950/60">
              <div class="text-xs font-semibold text-slate-800 dark:text-slate-200">Decision</div>
              <div class="space-y-2.5">
                <div>
                  <label
                    for="board-decision-action"
                    class="mb-1 block text-[11px] font-medium text-slate-600 dark:text-slate-400"
                  >
                    Action
                  </label>
                  <select
                    id="board-decision-action"
                    aria-label="Decision action"
                    value={activeDecision.id}
                    onchange={(e) =>
                      handleDecisionChange(
                        (e.currentTarget as HTMLSelectElement).value as BoardDecisionActionId,
                      )}
                    class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
                  >
                    {#each decisionOptions as opt (opt.id)}
                      <option value={opt.id}>{opt.label}</option>
                    {/each}
                  </select>
                </div>

                <div>
                  <div class="mb-1 flex items-center justify-between gap-2">
                    <label
                      for="board-decision-note"
                      class="text-[11px] font-medium text-slate-600 dark:text-slate-400"
                    >
                      Note / Feedback
                    </label>
                    <span
                      class="rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide {activeDecision.noteRequired
                        ? 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:border-amber-400/50 dark:bg-amber-500/20 dark:text-amber-200'
                        : 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
                    >
                      {activeDecision.noteRequired ? 'Required' : 'Optional'}
                    </span>
                  </div>
                  <textarea
                    id="board-decision-note"
                    rows="3"
                    bind:value={decisionNote}
                    placeholder={activeDecision.notePlaceholder}
                    class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100 dark:placeholder-slate-500"
                  ></textarea>
                </div>

                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    {#if activeDecision.showSkipReplan}
                      <label class="flex items-center gap-1.5 text-xs text-slate-700 dark:text-slate-300">
                        <input
                          type="checkbox"
                          bind:checked={skipReplan}
                          class="accent-amber-500"
                        />
                        <span>Skip replan (go straight to Build)</span>
                      </label>
                    {/if}
                  </div>
                  <button
                    type="button"
                    disabled={!canSubmit}
                    onclick={() => void submitDecision()}
                    class="rounded-lg px-3.5 py-1.5 text-xs font-semibold transition disabled:cursor-not-allowed disabled:opacity-45 {decisionSubmitButtonClasses(
                      activeDecision.tone,
                    )}"
                  >
                    {submittingDecision ? 'Submitting…' : `Submit: ${activeDecision.submitLabel}`}
                  </button>
                </div>
              </div>
            </div>
          {/if}

          <!-- Per-Stage Route Summary / Editor -->
          <div
            bind:this={routingSectionEl}
            class="rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 dark:border-slate-800 dark:bg-slate-950/50"
          >
            <div class="mb-2 text-xs font-semibold text-slate-700 dark:text-slate-300">
              Per-Stage Hybrid Routing
            </div>
            {#if !editingRouting}
              <div class="grid grid-cols-2 gap-2 sm:grid-cols-5">
                {#each BOARD_STAGES as stage (stage)}
                  <div class="rounded-lg border border-slate-200 bg-white p-2 text-center dark:border-slate-800 dark:bg-slate-900/90">
                    <div class="text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
                      {stage}
                    </div>
                    <div
                      class="mt-1 text-xs font-semibold {card.stage_routes[stage].lane === 'CLOUD'
                        ? 'text-violet-700 dark:text-violet-300'
                        : 'text-sky-700 dark:text-sky-300'}"
                    >
                      {card.stage_routes[stage].lane}
                    </div>
                    <div class="font-mono text-[10px] text-slate-500 dark:text-slate-400">
                      {card.stage_routes[stage].runner}
                    </div>
                  </div>
                {/each}
              </div>
            {:else}
              <div class="space-y-3">
                <div class="flex flex-wrap items-center gap-3">
                  <label class="text-xs text-slate-700 dark:text-slate-300">
                    Privacy Scope:
                    <select
                      value={draftScope}
                      onchange={(e) =>
                        handleScopeDraftChange(
                          (e.currentTarget as HTMLSelectElement).value as BoardPrivacyScope,
                        )}
                      class="ml-1.5 rounded border border-slate-300 bg-white px-2 py-1 text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
                    >
                      <option value="private_required">private_required (Local Only)</option>
                      <option value="non_private">non_private (Hybrid Local/Cloud)</option>
                    </select>
                  </label>

                  {#if card.privacy_scope === 'private_required' && draftScope === 'non_private'}
                    <label class="flex items-center gap-1.5 text-xs text-amber-800 dark:text-amber-200">
                      <input
                        type="checkbox"
                        bind:checked={confirmDowngrade}
                        class="accent-amber-500"
                      />
                      <span>Confirm downgrade to non-private</span>
                    </label>
                  {/if}
                </div>

                <div class="grid grid-cols-1 gap-2 sm:grid-cols-5">
                  {#each BOARD_STAGES as stage (stage)}
                    <div class="rounded-lg border border-slate-200 bg-white p-2 text-xs dark:border-slate-800 dark:bg-slate-900">
                      <div class="font-semibold text-slate-700 uppercase dark:text-slate-300">{stage}</div>
                      <select
                        disabled={stage === 'intake' ||
                          stage === 'ship' ||
                          draftScope === 'private_required'}
                        value={draftRoutes[stage].lane}
                        onchange={(e) =>
                          handleStageLaneChange(
                            stage,
                            (e.currentTarget as HTMLSelectElement).value as 'LOCAL' | 'CLOUD',
                          )}
                        class="mt-1 w-full rounded border border-slate-300 bg-slate-50 px-1.5 py-1 text-[11px] text-slate-900 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                      >
                        <option value="LOCAL">LOCAL</option>
                        {#if !(stage === 'intake' || stage === 'ship' || draftScope === 'private_required')}
                          <option value="CLOUD">CLOUD</option>
                        {/if}
                      </select>
                      <select
                        disabled={draftRoutes[stage].lane === 'LOCAL'}
                        value={draftRoutes[stage].runner}
                        onchange={(e) =>
                          handleStageRunnerChange(
                            stage,
                            (e.currentTarget as HTMLSelectElement).value as
                              | 'lifeos-local'
                              | 'agy'
                              | 'omp-cloud',
                          )}
                        class="mt-1 w-full rounded border border-slate-300 bg-slate-50 px-1.5 py-1 text-[11px] text-slate-900 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                      >
                        {#if draftRoutes[stage].lane === 'LOCAL'}
                          <option value="lifeos-local">lifeos-local</option>
                        {:else}
                          <option value="agy">agy</option>
                          <option value="omp-cloud">omp-cloud</option>
                        {/if}
                      </select>
                    </div>
                  {/each}
                </div>

                <button
                  type="button"
                  onclick={() => void saveRouting()}
                  class="rounded-lg bg-sky-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-sky-500"
                >
                  Save Privacy & Stage Routes
                </button>
              </div>
            {/if}
          </div>

          <!-- Description -->
          <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-4 dark:border-slate-800 dark:bg-slate-950/50">
            <div class="mb-2 text-xs font-semibold text-slate-700 dark:text-slate-300">Description</div>
            <div class="md-prose">
              {@html renderSafeMarkdown(card.description)}
            </div>
            {#if card.last_error}
              <div class="mt-3 rounded-lg border border-rose-500/40 bg-rose-500/10 p-2.5 text-xs text-rose-700 dark:text-rose-200">
                <strong>Last error:</strong> {card.last_error}
              </div>
            {/if}
          </div>

          <!-- Evidence Packs & Sandboxed diff.html Viewer -->
          <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-4 dark:border-slate-800 dark:bg-slate-950/50">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="text-xs font-semibold text-slate-800 dark:text-slate-200">
                Evidence Packs ({packs.length})
              </div>
              {#if packs.length > 1}
                <div class="flex flex-wrap gap-1">
                  {#each packs as pack (pack.id)}
                    <button
                      type="button"
                      onclick={() => {
                        selectedPackId = pack.id;
                        showDiffFrame = false;
                        reasoningExpanded = false;
                      }}
                      class="rounded border px-2 py-0.5 font-mono text-[11px] {activePack?.id ===
                      pack.id
                        ? 'border-sky-500 bg-sky-500/15 text-sky-800 dark:border-sky-400 dark:bg-sky-500/20 dark:text-sky-100'
                        : 'border-slate-300 bg-white text-slate-600 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400'}"
                    >
                      #{pack.attempt_no} · {pack.short_id}
                    </button>
                  {/each}
                </div>
              {/if}
            </div>

            {#if !activePack}
              <p class="mt-2 text-xs text-slate-600 dark:text-slate-400">
                No evidence packs submitted yet.
              </p>
            {:else}
              <div class="mt-3 space-y-3">
                <div class="flex flex-wrap items-center gap-2 text-[11px]">
                  <span
                    class="rounded-full border px-2 py-0.5 font-semibold {activePack.goal_status ===
                    'pass'
                      ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
                      : activePack.goal_status === 'partial'
                        ? 'border-amber-500/40 bg-amber-500/15 text-amber-800 dark:text-amber-200'
                        : 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200'}"
                  >
                    GOAL: {activePack.goal_status.toUpperCase()}
                  </span>
                  <span
                    class="rounded-full border px-2 py-0.5 font-semibold {activePack.test_status ===
                    'pass'
                      ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
                      : activePack.test_status === 'fail'
                        ? 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200'
                        : 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
                  >
                    TESTS: {activePack.test_status.toUpperCase()}
                  </span>
                  {#if activePack.validity_json}
                    <span
                      class="rounded-full border border-sky-500/40 bg-sky-500/10 px-2 py-0.5 font-medium text-sky-700 dark:bg-sky-500/15 dark:text-sky-200"
                    >
                      Validity: {activePack.validity_json.verdict} ({activePack.validity_json.confidence})
                    </span>
                  {/if}
                  {#if activePack.principal_outcome}
                    <span class="rounded-full border border-slate-300 bg-slate-100 px-2 py-0.5 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200">
                      Outcome: {activePack.principal_outcome}
                    </span>
                  {/if}
                </div>

                {#if activeReasoningPreview}
                  <div class="rounded-lg border border-slate-200 bg-white p-2.5 text-xs leading-relaxed text-slate-700 dark:border-slate-800 dark:bg-slate-900/70 dark:text-slate-300">
                    <span class="font-semibold text-sky-700 dark:text-sky-300">Validity Gate Reasoning:</span>
                    <span>
                      {reasoningExpanded
                        ? activePack.validity_json?.reasoning
                        : activeReasoningPreview.text}
                    </span>
                    {#if activeReasoningPreview.truncated}
                      <button
                        type="button"
                        onclick={() => (reasoningExpanded = !reasoningExpanded)}
                        class="ml-1.5 text-[11px] font-medium text-sky-700 hover:underline dark:text-sky-300"
                      >
                        {reasoningExpanded ? 'Show less' : 'Show more'}
                      </button>
                    {/if}
                  </div>
                {/if}

                {#if activePack.ui_surface}
                  <UiSurfaceRenderer surface={activePack.ui_surface} readOnly={true} />
                {/if}

                <div class="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-950">
                  <div
                    class="flex items-center justify-between gap-2 bg-slate-50 px-3 py-2 dark:bg-slate-900 {showDiffFrame
                      ? 'border-b border-slate-200 dark:border-slate-700'
                      : ''}"
                  >
                    <div class="flex items-center gap-2 text-xs font-medium text-slate-700 dark:text-slate-200">
                      <span>Diff Viewer</span>
                      <code class="rounded bg-slate-200/70 px-1.5 py-0.5 text-[11px] text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                        diff.html
                      </code>
                    </div>
                    <button
                      type="button"
                      onclick={() => (showDiffFrame = !showDiffFrame)}
                      aria-expanded={showDiffFrame}
                      class="rounded-lg border border-sky-500/50 bg-sky-500/10 px-2.5 py-1 text-xs font-medium text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200 dark:hover:bg-sky-500/25"
                    >
                      {showDiffFrame ? 'Hide Diff' : 'Show Diff'}
                    </button>
                  </div>

                  {#if showDiffFrame}
                    <iframe
                      title={`Evidence diff ${activePack.short_id}`}
                      src={boardEvidenceDiffUrl(card.id, activePack.id)}
                      sandbox="allow-scripts"
                      referrerpolicy="no-referrer"
                      class="h-[560px] max-h-[68vh] w-full border-0 bg-white dark:bg-slate-950"
                    ></iframe>
                  {/if}
                </div>
              </div>
            {/if}
          </div>

          <!-- Revisions & Timeline -->
          {#if card.revisions_json.length > 0}
            <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-4 dark:border-slate-800 dark:bg-slate-950/50">
              <div class="mb-2 text-xs font-semibold text-slate-800 dark:text-slate-200">
                Revisions ({card.revisions_json.length})
              </div>
              <div class="space-y-2">
                {#each card.revisions_json as rev (rev.revision_no)}
                  <div class="rounded-lg border border-slate-200 bg-white p-2.5 text-xs dark:border-slate-800 dark:bg-slate-900/70">
                    <div class="flex items-center justify-between text-[11px] text-slate-500 dark:text-slate-400">
                      <span class="font-semibold text-amber-700 dark:text-amber-200">
                        Rev #{rev.revision_no} · {rev.kind} → {rev.target_stage}
                      </span>
                      <span>{fmtRelativeTime(rev.created_at)}</span>
                    </div>
                    <p class="mt-1 text-slate-800 dark:text-slate-200">{rev.feedback}</p>
                  </div>
                {/each}
              </div>
            </div>
          {/if}

          {#if events.length > 0}
            <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-4 dark:border-slate-800 dark:bg-slate-950/50">
              <div class="mb-2 text-xs font-semibold text-slate-800 dark:text-slate-200">
                Card Timeline ({events.length})
              </div>
              <div class="space-y-1.5 text-xs">
                {#each events.slice(0, 20) as ev (ev.id)}
                  <div class="flex items-center justify-between gap-2 text-slate-700 dark:text-slate-300">
                    <span>
                      <code class="text-[11px] text-sky-700 dark:text-sky-300">{ev.event_type}</code>
                      <span class="ml-1.5 text-slate-500 dark:text-slate-400">by {ev.actor}</span>
                    </span>
                    <span class="text-[11px] text-slate-500 dark:text-slate-400">
                      {fmtRelativeTime(ev.created_at)}
                    </span>
                  </div>
                {/each}
              </div>
            </div>
          {/if}
        {/if}
      </div>

      <!-- Dedicated Card Management Footer -->
      {#if card}
        <div class="flex flex-wrap items-center justify-between gap-2 border-t border-slate-200 bg-slate-50/90 px-5 py-2.5 dark:border-slate-800 dark:bg-slate-950/80">
          <div class="flex flex-wrap items-center gap-2 text-[11px] text-slate-500 dark:text-slate-400">
            <code class="font-mono">{card.id}</code>
            <span>· updated {fmtRelativeTime(card.updated_at)}</span>
          </div>
          <div class="flex items-center gap-2">
            <button
              type="button"
              onclick={toggleRoutingEditor}
              class="rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
            >
              {editingRouting ? 'Cancel Routing Edit' : 'Edit Privacy / Routes'}
            </button>
            <button
              type="button"
              onclick={() => void appStore.deleteCard(card.id)}
              class="rounded-lg border border-rose-500/40 bg-rose-500/10 px-2.5 py-1 text-xs font-medium text-rose-700 hover:bg-rose-500/20 dark:text-rose-200"
            >
              Delete
            </button>
          </div>
        </div>
      {/if}
    </div>
  </div>
{/if}
