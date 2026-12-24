<script lang="ts">
  import {
    ApiError,
    boardCardArtifactUrl,
    boardEvidenceDiffUrl,
    fetchBoardCardArtifact,
    fetchBoardCardArtifacts,
    fetchBoardCardPlan,
    mergeBoardCard,
    patchBoardCard,
  } from '../lib/api';
  import {
    BOARD_STAGES,
    canSubmitBoardDecision,
    defaultStageRoutesForScope,
    formatArtifactSize,
    formatPlanJson,
    formatTimelineRow,
    getBoardDecisionOptions,
    getCardFailureBadge,
    getEligibleMergeTargets,
    isDiffHtmlArtifact,
    isPlanStageStatus,
    resolveBoardDecisionOption,
    resolveMergeLane,
    type BoardDecisionActionId,
    type BoardDecisionTone,
  } from '../lib/board';
  import { fmtRelativeTime, renderSafeMarkdown, truncateAtWordBoundary } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type {
    BoardArtifactContentResponse,
    BoardArtifactItem,
    BoardCard,
    BoardCardDetailResponse,
    BoardEvidencePack,
    BoardPlanResponse,
    BoardPrivacyScope,
    BoardRiskLevel,
    BoardRunResponse,
    BoardStage,
    BoardStageRoutes,
  } from '../lib/types';
  import BoardRunLogModal from './BoardRunLogModal.svelte';
  import PlanPreviewModal from './PlanPreviewModal.svelte';
  import UiSurfaceRenderer from './UiSurfaceRenderer.svelte';

  interface Props {
    initialDetail?: BoardCardDetailResponse | null;
    initialCards?: BoardCard[] | null;
    initialPlan?: BoardPlanResponse | null;
    initialArtifacts?: BoardArtifactItem[] | null;
    initialArtifactContent?: BoardArtifactContentResponse | null;
    initialSelectedArtifactName?: string | null;
    initialRun?: BoardRunResponse | null;
    initialEditingCard?: boolean;
    initialMergeError?: string | null;
    initialRunModalOpen?: boolean;
  }

  let {
    initialDetail = null,
    initialCards = null,
    initialPlan = null,
    initialArtifacts = null,
    initialArtifactContent = null,
    initialSelectedArtifactName = null,
    initialRun = null,
    initialEditingCard = false,
    initialMergeError = null,
    initialRunModalOpen = false,
  }: Props = $props();

  let selectedDecisionId = $state<BoardDecisionActionId>('ship');
  let decisionNote = $state<string>('');
  let skipReplan = $state<boolean>(false);
  let submittingDecision = $state<boolean>(false);
  let lastDecisionKey = $state<string>('');
  let selectedPackId = $state<string | null>(null);
  let showDiffFrame = $state<boolean>(false);
  let showInFlightParkControls = $state<boolean>(false);
  let lastActionFeedback = $state<string | null>(null);
  let reasoningExpanded = $state<boolean>(false);
  let editingRouting = $state<boolean>(false);
  let routingSectionEl = $state<HTMLDivElement | null>(null);
  let draftScope = $state<BoardPrivacyScope>('private_required');
  let draftRoutes = $state<BoardStageRoutes>(defaultStageRoutesForScope('private_required'));
  let confirmDowngrade = $state<boolean>(false);

  // Inline card edit state
  let editingCard = $state<boolean>(false);
  let editTitle = $state<string>('');
  let editDescription = $state<string>('');
  let editRepoPath = $state<string>('');
  let editPriority = $state<number>(100);
  let editRiskLevel = $state<BoardRiskLevel>('low');
  let savingCardEdit = $state<boolean>(false);
  let cardEditError = $state<string | null>(null);

  // Read-only plan & artifact state
  let lastAssetsCardId = $state<string>('');
  let planData = $state<BoardPlanResponse | null>(null);
  let planLoading = $state<boolean>(false);
  let planError = $state<string | null>(null);
  let planModalOpen = $state<boolean>(false);
  let showInlinePlanJson = $state<boolean>(false);

  let artifacts = $state<BoardArtifactItem[]>([]);
  let artifactsLoading = $state<boolean>(false);
  let artifactsError = $state<string | null>(null);
  let selectedArtifactName = $state<string | null>(null);
  let artifactContent = $state<BoardArtifactContentResponse | null>(null);
  let artifactContentLoading = $state<boolean>(false);
  let artifactContentError = $state<string | null>(null);

  // Read-only live run viewer state
  let runModalOpen = $state<boolean>(false);

  // Same-lane merge picker state
  let selectedMergeTargetId = $state<string>('');
  let mergingCard = $state<boolean>(false);
  let mergeError = $state<string | null>(null);

  const isPreviewMode = $derived(initialDetail !== null);
  const modalVisible = $derived(isPreviewMode || Boolean(appStore.selectedBoardCardId));
  const detail = $derived(initialDetail ?? appStore.boardCardDetail);
  const card = $derived(detail?.card ?? null);
  const packs = $derived(detail?.evidence_packs ?? []);
  const events = $derived(detail?.events ?? []);
  const allBoardCards = $derived(initialCards ?? appStore.overview?.board?.cards ?? []);

  const effectivePlan = $derived(planData ?? initialPlan);
  const effectiveArtifacts = $derived(initialArtifacts !== null && artifacts.length === 0 ? initialArtifacts : artifacts);
  const effectiveSelectedArtifactName = $derived(
    selectedArtifactName ?? initialSelectedArtifactName,
  );
  const effectiveArtifactContent = $derived(artifactContent ?? initialArtifactContent);
  const selectedDiffPack = $derived(
    effectiveSelectedArtifactName && isDiffHtmlArtifact(effectiveSelectedArtifactName)
      ? findEvidencePackForDiffArtifact(effectiveSelectedArtifactName, packs)
      : null,
  );
  const effectiveEditingCard = $derived(editingCard || initialEditingCard);
  const effectiveMergeError = $derived(mergeError ?? initialMergeError);
  const effectiveRunModalOpen = $derived(runModalOpen || initialRunModalOpen);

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
  const failureBadge = $derived(card ? getCardFailureBadge(card) : null);
  const decisionOptions = $derived(card ? getBoardDecisionOptions(card) : []);
  const activeDecision = $derived(resolveBoardDecisionOption(decisionOptions, selectedDecisionId));
  const isParkOnlyInFlight = $derived(
    decisionOptions.length > 0 && decisionOptions.every((opt) => opt.id.startsWith('park_')),
  );
  const inFlightStatusMessage = $derived.by(() => {
    const st = String(card?.status ?? '').toLowerCase();
    switch (st) {
      case 'backlog':
        return 'Queued in Backlog — waiting for planner dispatch.';
      case 'planning':
        return 'Planning in progress — you can watch the live run or click outside to close.';
      case 'building':
        return 'Plan approved · Build in progress — you can watch the live run or click outside to close.';
      case 'verifying':
        return 'Build complete · Verification in progress — evidence pack and diff are being generated.';
      case 'approved_to_ship':
      case 'shipping':
        return 'Ship approved · Merging commit and cleaning up worktree.';
      default:
        return 'Stage in progress — click outside to close or open the live run viewer.';
    }
  });
  const showSkipReplanControl = $derived(
    Boolean(card && activeDecision?.showSkipReplan && !isPlanStageStatus(card.status)),
  );
  const canSubmit = $derived(
    canSubmitBoardDecision(activeDecision, decisionNote) && !submittingDecision,
  );
  const activeReasoningPreview = $derived(
    activePack?.validity_json?.reasoning
      ? truncateAtWordBoundary(activePack.validity_json.reasoning, 260)
      : null,
  );
  const planReviewAdvisory = $derived.by(() => {
    const raw = card?.metadata?.plan_review_advisory;
    if (!raw || typeof raw !== 'object') return null;
    const obj = raw as Record<string, unknown>;
    return {
      decision: String(obj.decision ?? ''),
      confidence: String(obj.confidence ?? ''),
      policy_mode: String(obj.policy_mode ?? 'advisory'),
      auto_resolved: Boolean(obj.auto_resolved),
      reason: String(obj.reason ?? ''),
      checks: Array.isArray(obj.checks) ? obj.checks.map((c) => String(c)) : [],
    };
  });
  let planAdvisoryExpanded = $state<boolean>(false);
  const mergeLane = $derived(card ? resolveMergeLane(card) : null);
  const mergeCandidates = $derived(
    card ? getEligibleMergeTargets(card, allBoardCards) : [],
  );
  const selectedMergeCandidate = $derived(
    mergeCandidates.find((c) => c.card.id === selectedMergeTargetId) ??
      mergeCandidates.find((c) => !c.privacyConflict) ??
      mergeCandidates[0] ??
      null,
  );
  const canShowMergeSection = $derived(
    Boolean(card && mergeLane && !card.active_dagu_run_id),
  );
  const hasRunHandle = $derived(
    Boolean(
      card &&
        (card.active_dagu_run_id || card.dagu_pipeline_run_id || cardRunning),
    ),
  );
  const formattedPlanJson = $derived(
    effectivePlan?.plan ? formatPlanJson(effectivePlan.plan) : '',
  );
  const compactTimelineRows = $derived(
    events.slice(0, 25).map((ev) => formatTimelineRow(ev)),
  );

  function syncEditDraftFromCard(target: BoardCard): void {
    editTitle = target.title;
    editDescription = target.description;
    editRepoPath = target.repo_path ?? '';
    editPriority = Number(target.priority ?? 100);
    editRiskLevel = target.risk_level;
    cardEditError = null;
  }

  async function loadCardAssets(cardId: string, hasPlanId: boolean): Promise<void> {
    planError = null;
    artifactsError = null;
    artifactsLoading = true;
    if (hasPlanId) {
      planLoading = true;
    }

    const tasks: Promise<void>[] = [];
    if (hasPlanId) {
      tasks.push(
        fetchBoardCardPlan(cardId)
          .then((res) => {
            planData = res;
          })
          .catch((err) => {
            planError = err instanceof Error ? err.message : 'Unable to load plan';
          })
          .finally(() => {
            planLoading = false;
          }),
      );
    } else {
      planData = null;
      planLoading = false;
    }

    tasks.push(
      fetchBoardCardArtifacts(cardId)
        .then((res) => {
          artifacts = Array.isArray(res.artifacts) ? res.artifacts : [];
        })
        .catch((err) => {
          artifacts = [];
          artifactsError = err instanceof Error ? err.message : 'Unable to list artifacts';
        })
        .finally(() => {
          artifactsLoading = false;
        }),
    );

    await Promise.all(tasks);
  }

  function findEvidencePackForDiffArtifact(
    artifactName: string,
    evidencePacks: BoardEvidencePack[],
  ): BoardEvidencePack | null {
    const clean = artifactName.trim().replace(/^\/+/, '').replace(/\\/g, '/');
    if (!isDiffHtmlArtifact(clean) || evidencePacks.length === 0) return null;

    const slashIdx = clean.lastIndexOf('/');
    if (slashIdx > 0) {
      const relDir = clean.slice(0, slashIdx).replace(/\/+$/, '');
      const dirMatch = evidencePacks.find((p) => {
        const packDir = String(p.artifact_dir ?? '').replace(/\\/g, '/').replace(/\/+$/, '');
        return packDir.length > 0 && (packDir === relDir || packDir.endsWith(`/${relDir}`));
      });
      if (dirMatch) return dirMatch;

      const evMatch = relDir.match(/(?:^|\/)evidence\/(\d+)$/i);
      if (evMatch) {
        const attemptNo = Number(evMatch[1]);
        const byAttempt = evidencePacks.find((p) => p.attempt_no === attemptNo);
        if (byAttempt) return byAttempt;
      }
      return null;
    }

    if (clean.toLowerCase() === 'diff.html') {
      const sorted = [...evidencePacks].sort((a, b) => b.attempt_no - a.attempt_no);
      return sorted[0] ?? null;
    }
    return null;
  }

  async function selectArtifact(name: string): Promise<void> {
    if (!card) return;
    const matchedPack = isDiffHtmlArtifact(name)
      ? findEvidencePackForDiffArtifact(name, packs)
      : null;
    if (
      selectedArtifactName === name &&
      (artifactContent || artifactContentError || matchedPack)
    ) {
      selectedArtifactName = null;
      artifactContent = null;
      artifactContentError = null;
      return;
    }
    selectedArtifactName = name;
    artifactContent = null;
    artifactContentError = null;
    if (matchedPack) {
      return;
    }
    artifactContentLoading = true;
    try {
      artifactContent = await fetchBoardCardArtifact(card.id, name);
    } catch (err) {
      artifactContentError = err instanceof Error ? err.message : 'Failed to load artifact';
    } finally {
      artifactContentLoading = false;
    }
  }

  $effect(() => {
    if (card) {
      draftScope = card.privacy_scope;
      draftRoutes = structuredClone(card.stage_routes);
      confirmDowngrade = false;
      selectedPackId = packs[0]?.id ?? null;
      showDiffFrame = false;
      reasoningExpanded = false;
      if (!editingCard) {
        syncEditDraftFromCard(card);
      }

      const nextKey = `${card.id}:${card.status}:${card.plan_approved}:${card.needs_plan_approval}`;
      if (nextKey !== lastDecisionKey) {
        lastDecisionKey = nextKey;
        const opts = getBoardDecisionOptions(card);
        selectedDecisionId = opts[0]?.id ?? 'ship';
        decisionNote = '';
        skipReplan = false;
        showInFlightParkControls = false;
        mergeError = null;
      }

      const assetsKey = `${card.id}:${card.plan_id ?? ''}`;
      if (!isPreviewMode && assetsKey !== lastAssetsCardId) {
        lastAssetsCardId = assetsKey;
        selectedArtifactName = null;
        artifactContent = null;
        artifactContentError = null;
        showInlinePlanJson = false;
        void loadCardAssets(card.id, Boolean(card.plan_id));
      }
    } else {
      lastDecisionKey = '';
      lastAssetsCardId = '';
      planData = null;
      artifacts = [];
      selectedArtifactName = null;
      artifactContent = null;
      editingCard = false;
      mergeError = null;
      runModalOpen = false;
      planModalOpen = false;
      lastActionFeedback = null;
      showInFlightParkControls = false;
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

  function failureBannerClasses(tone: 'rose' | 'amber' | 'violet'): string {
    switch (tone) {
      case 'violet':
        return 'border-violet-500/45 bg-violet-500/10 text-violet-800 dark:text-violet-200';
      case 'amber':
        return 'border-amber-500/45 bg-amber-500/10 text-amber-800 dark:text-amber-200';
      case 'rose':
        return 'border-rose-500/45 bg-rose-500/10 text-rose-800 dark:text-rose-200';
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

  function handleStageRunnerChange(
    stage: BoardStage,
    runner: 'lifeos-local' | 'agy' | 'omp-cloud',
  ): void {
    draftRoutes = {
      ...draftRoutes,
      [stage]: { ...draftRoutes[stage], runner },
    };
  }

  function startCardEdit(): void {
    if (!card) return;
    syncEditDraftFromCard(card);
    editingCard = true;
  }

  function cancelCardEdit(): void {
    if (card) {
      syncEditDraftFromCard(card);
    }
    editingCard = false;
    cardEditError = null;
  }

  async function saveCardEdit(ev: Event): Promise<void> {
    ev.preventDefault();
    if (!card || savingCardEdit) return;
    const cleanTitle = editTitle.trim();
    const cleanDescription = editDescription.trim();
    if (!cleanTitle || !cleanDescription) {
      cardEditError = 'Title and description are required.';
      return;
    }
    const parsedPriority = Number(editPriority);
    if (!Number.isFinite(parsedPriority) || parsedPriority < 0 || parsedPriority > 10000) {
      cardEditError = 'Priority must be between 0 and 10000.';
      return;
    }

    savingCardEdit = true;
    cardEditError = null;
    try {
      await patchBoardCard(card.id, {
        title: cleanTitle,
        description: cleanDescription,
        repo_path: editRepoPath.trim() || null,
        priority: Math.round(parsedPriority),
        risk_level: editRiskLevel,
      });
      editingCard = false;
      appStore.pushToast('Card updated', 'ok');
      await Promise.all([
        appStore.refreshOverview(false),
        appStore.refreshBoardCardDetail(card.id),
      ]);
    } catch (err) {
      cardEditError = err instanceof Error ? err.message : 'Failed to update card';
    } finally {
      savingCardEdit = false;
    }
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

  async function submitMerge(): Promise<void> {
    if (!card || !selectedMergeCandidate || mergingCard) return;
    if (selectedMergeCandidate.privacyConflict) {
      mergeError =
        selectedMergeCandidate.conflictReason ??
        'Cannot merge private_required card into non_private target.';
      return;
    }
    mergingCard = true;
    mergeError = null;
    try {
      const targetId = selectedMergeCandidate.card.id;
      const res = await mergeBoardCard(targetId, card.id);
      appStore.pushToast(`Merged ${card.short_id} into ${res.card.short_id}`, 'ok');
      await Promise.all([
        appStore.refreshOverview(false),
        appStore.refreshAttention(),
      ]);
      await appStore.openBoardCard(targetId);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        mergeError = `Merge conflict (HTTP 409): ${err.message}`;
      } else {
        mergeError = err instanceof Error ? err.message : 'Failed to merge card';
      }
      appStore.pushToast(mergeError, 'bad');
    } finally {
      mergingCard = false;
    }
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
          lastActionFeedback = 'Promoted to Backlog — planning queued.';
          decisionNote = '';
          break;
        case 'approve_plan':
          await appStore.approveCardPlan(card.id);
          lastActionFeedback = 'Plan approved — build queued.';
          decisionNote = '';
          break;
        case 'replan':
          await appStore.replanCard(card.id);
          lastActionFeedback = 'Replan requested — returning to planner.';
          decisionNote = '';
          break;
        case 'ship':
          await appStore.shipCard(card.id);
          lastActionFeedback = 'Ship approved — merge queued.';
          decisionNote = '';
          break;
        case 'request_adjust':
        case 'request_extend':
        case 'request_replan': {
          const ok = await appStore.requestCardChanges(card.id, {
            kind: activeDecision.revisionKind!,
            feedback: note,
            skip_replan: showSkipReplanControl ? skipReplan : false,
          });
          if (ok) {
            lastActionFeedback = `Revision (${activeDecision.revisionKind}) requested.`;
            decisionNote = '';
            skipReplan = false;
          }
          break;
        }
        case 'resume':
          await appStore.resumeCard(card.id);
          lastActionFeedback = 'Card resumed.';
          decisionNote = '';
          break;
        case 'park_paused_in_review':
        case 'park_blocked':
        case 'park_someday':
          await appStore.parkCard(card.id, activeDecision.parkReason!, note || undefined);
          lastActionFeedback = `Card parked (${activeDecision.parkReason}).`;
          decisionNote = '';
          showInFlightParkControls = false;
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
    if (
      ev.key === 'Escape' &&
      modalVisible &&
      !appStore.planModalOpen &&
      !planModalOpen &&
      !runModalOpen
    ) {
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

{#if modalVisible}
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
                p{card.priority} · attempt #{card.attempt_count} · {card.revision_count} rev
              </span>
              {#if (card.merged_from_ids?.length ?? 0) > 0}
                <span class="rounded-full border border-sky-500/40 bg-sky-500/10 px-2 py-0.5 text-sky-700 dark:text-sky-200">
                  merged from: {card.merged_from_ids?.join(', ')}
                </span>
              {/if}
            </div>
          </div>
        {:else}
          <div class="text-sm font-medium text-slate-700 dark:text-slate-300">Loading card…</div>
        {/if}

        <div class="flex shrink-0 items-center gap-2">
          {#if card && hasRunHandle}
            <button
              type="button"
              onclick={() => (runModalOpen = true)}
              class="rounded-lg border border-sky-500/45 bg-sky-500/10 px-2.5 py-1 text-xs font-medium text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200"
            >
              View Run
            </button>
          {/if}
          <button
            type="button"
            onclick={() => appStore.closeBoardCard()}
            class="rounded-lg border border-slate-300 px-2.5 py-1 text-xs text-slate-700 hover:bg-slate-100 hover:text-slate-950 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800 dark:hover:text-white"
          >
            Close
          </button>
        </div>
      </div>

      <!-- Body -->
      <div class="thin-scroll flex-1 space-y-5 overflow-y-auto p-5">
        {#if appStore.boardCardDetailLoading && !card}
          <p class="text-sm text-slate-600 dark:text-slate-400">Loading card details…</p>
        {:else if card}
          <!-- Failure / Retry Banner -->
          {#if failureBadge}
            <div class="space-y-1.5 rounded-xl border p-3.5 text-xs {failureBannerClasses(failureBadge.tone)}">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex flex-wrap items-center gap-2 font-semibold">
                  <code class="rounded bg-black/10 px-1.5 py-0.5 font-mono text-[11px] dark:bg-white/10">
                    {failureBadge.label}
                  </code>
                  <span class="font-mono text-[11px]">attempt {failureBadge.attemptText}</span>
                  {#if failureBadge.retryText}
                    <span class="font-mono text-[11px]">· {failureBadge.retryText}</span>
                  {/if}
                  {#if failureBadge.backoffText}
                    <span class="rounded border border-current/25 px-1.5 py-0.5 font-mono text-[10px]">
                      {failureBadge.backoffText}
                    </span>
                  {/if}
                </div>
                {#if card.stage_started_at}
                  <span class="text-[11px] opacity-80">
                    stage started {fmtRelativeTime(card.stage_started_at)}
                  </span>
                {/if}
              </div>
              {#if card.error_detail?.trim() || card.last_error}
                <pre class="thin-scroll max-h-40 overflow-auto whitespace-pre-wrap rounded-md bg-black/5 p-2 font-mono text-[11px] dark:bg-black/30">{card.error_detail?.trim() || card.last_error}</pre>
              {/if}
            </div>
          {/if}

          <!-- Unified Decision / In-Flight Status -->
          {#if lastActionFeedback}
            <button
              type="button"
              onclick={() => (lastActionFeedback = null)}
              class="flex w-full items-center justify-between gap-2 rounded-xl border border-emerald-500/45 bg-emerald-500/10 px-3.5 py-2.5 text-left text-xs font-medium text-emerald-800 hover:bg-emerald-500/15 dark:border-emerald-400/40 dark:bg-emerald-500/15 dark:text-emerald-200"
            >
              <span>✓ {lastActionFeedback}</span>
              <span class="text-[11px] opacity-75">Dismiss</span>
            </button>
          {/if}

          {#if activeDecision && isParkOnlyInFlight}
            <div class="space-y-2.5 rounded-xl border border-emerald-500/40 bg-emerald-500/5 p-3.5 text-xs dark:border-emerald-500/35 dark:bg-emerald-500/10">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex items-center gap-2 font-semibold text-emerald-800 dark:text-emerald-200">
                  <span class="h-2 w-2 animate-pulse rounded-full bg-emerald-500 dark:bg-emerald-400"></span>
                  <span class="capitalize">{card.status.replace(/_/g, ' ')}</span>
                </div>
                <div class="flex flex-wrap items-center gap-2">
                  {#if hasRunHandle}
                    <button
                      type="button"
                      onclick={() => (runModalOpen = true)}
                      class="rounded-lg border border-sky-500/45 bg-sky-500/10 px-2.5 py-1 text-[11px] font-medium text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200"
                    >
                      View Live Run
                    </button>
                  {/if}
                  <button
                    type="button"
                    onclick={() => (showInFlightParkControls = !showInFlightParkControls)}
                    aria-expanded={showInFlightParkControls}
                    class="rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
                  >
                    {showInFlightParkControls ? 'Hide Park Options ▾' : 'Park / Pause ▸'}
                  </button>
                </div>
              </div>
              <p class="text-[11px] text-slate-700 dark:text-slate-300">
                {inFlightStatusMessage}
              </p>

              {#if showInFlightParkControls}
                <div class="space-y-2.5 border-t border-emerald-500/20 pt-2.5">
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
                  <textarea
                    id="board-decision-note"
                    rows="2"
                    bind:value={decisionNote}
                    placeholder={activeDecision.notePlaceholder}
                    class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100 dark:placeholder-slate-500"
                  ></textarea>
                  <div class="flex justify-end">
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
              {/if}
            </div>
          {:else if activeDecision}
            <div class="space-y-3 rounded-xl border border-slate-200 bg-slate-50 p-3.5 dark:border-slate-800 dark:bg-slate-950/60">
              <div class="flex items-center justify-between gap-2">
                <div class="text-xs font-semibold text-slate-800 dark:text-slate-200">Decision</div>
                {#if card.dagu_hitl_step}
                  <span class="rounded-full border border-amber-500/40 bg-amber-500/10 px-2 py-0.5 font-mono text-[10px] font-semibold text-amber-800 dark:text-amber-200">
                    HITL: {card.dagu_hitl_step}
                  </span>
                {/if}
              </div>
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
                    {#if showSkipReplanControl}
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

          <!-- Description / Inline Card Edit -->
          <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-4 dark:border-slate-800 dark:bg-slate-950/50">
            <div class="mb-2 flex items-center justify-between gap-2">
              <div class="text-xs font-semibold text-slate-700 dark:text-slate-300">
                {effectiveEditingCard ? 'Edit Card Fields' : 'Description'}
              </div>
              <button
                type="button"
                onclick={() => (effectiveEditingCard ? cancelCardEdit() : startCardEdit())}
                class="rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
              >
                {effectiveEditingCard ? 'Cancel Edit' : 'Edit Card'}
              </button>
            </div>

            {#if effectiveEditingCard}
              <form onsubmit={saveCardEdit} class="space-y-3 text-xs">
                <label class="block space-y-1">
                  <span class="font-medium text-slate-700 dark:text-slate-300">Title</span>
                  <input
                    type="text"
                    required
                    aria-label="Edit card title"
                    bind:value={editTitle}
                    placeholder={card.title}
                    class="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
                  />
                </label>

                <label class="block space-y-1">
                  <span class="font-medium text-slate-700 dark:text-slate-300">Description (Markdown)</span>
                  <textarea
                    rows="5"
                    required
                    aria-label="Edit card description"
                    bind:value={editDescription}
                    placeholder={card.description}
                    class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
                  ></textarea>
                </label>

                <div class="grid grid-cols-1 gap-2 sm:grid-cols-3">
                  <label class="space-y-1">
                    <span class="font-medium text-slate-700 dark:text-slate-300">Repo Path</span>
                    <input
                      type="text"
                      aria-label="Edit repo path"
                      bind:value={editRepoPath}
                      placeholder="/path/to/repo"
                      class="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
                    />
                  </label>
                  <label class="space-y-1">
                    <span class="font-medium text-slate-700 dark:text-slate-300">Priority</span>
                    <input
                      type="number"
                      min="0"
                      max="10000"
                      aria-label="Edit priority"
                      bind:value={editPriority}
                      class="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
                    />
                  </label>
                  <label class="space-y-1">
                    <span class="font-medium text-slate-700 dark:text-slate-300">Risk Level</span>
                    <select
                      aria-label="Edit risk level"
                      bind:value={editRiskLevel}
                      class="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
                    >
                      <option value="low">low</option>
                      <option value="high">high</option>
                    </select>
                  </label>
                </div>

                {#if cardEditError}
                  <div class="rounded-lg border border-rose-500/40 bg-rose-500/10 p-2 text-xs text-rose-700 dark:text-rose-200">
                    {cardEditError}
                  </div>
                {/if}

                <div class="flex justify-end gap-2">
                  <button
                    type="button"
                    onclick={cancelCardEdit}
                    class="rounded-lg border border-slate-300 px-3 py-1.5 text-xs text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
                  >
                    Cancel
                  </button>
                  <button
                    type="submit"
                    disabled={savingCardEdit}
                    class="rounded-lg bg-sky-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
                  >
                    {savingCardEdit ? 'Saving…' : 'Save Changes'}
                  </button>
                </div>
              </form>
            {:else}
              <div class="md-prose">
                {@html renderSafeMarkdown(card.description)}
              </div>
              {#if card.repo_path}
                <div class="mt-2 text-[11px] text-slate-500 dark:text-slate-400">
                  repo: <code class="font-mono text-slate-700 dark:text-slate-300">{card.repo_path}</code>
                </div>
              {/if}
            {/if}
          </div>

          <!-- Read-Only Plan & Stage Artifact Viewer -->
          <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-4 dark:border-slate-800 dark:bg-slate-950/50">
            <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <div class="text-xs font-semibold text-slate-800 dark:text-slate-200">
                  Plan &amp; Stage Artifacts
                </div>
                <span class="rounded border border-slate-300 bg-slate-100 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300">
                  Read-only
                </span>
              </div>
              {#if effectivePlan?.plan_short_id || effectivePlan?.plan_id || card.plan_short_id}
                <div class="flex items-center gap-2">
                  <code class="rounded bg-sky-500/15 px-1.5 py-0.5 text-[11px] font-semibold text-sky-700 dark:bg-sky-500/20 dark:text-sky-200">
                    {effectivePlan?.plan_short_id ?? effectivePlan?.plan_id ?? card.plan_short_id}
                  </code>
                  {#if effectivePlan?.plan}
                    <button
                      type="button"
                      onclick={() => (planModalOpen = true)}
                      class="rounded-lg border border-sky-500/40 bg-sky-500/10 px-2.5 py-1 text-[11px] font-medium text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200"
                    >
                      Open Plan Modal
                    </button>
                  {/if}
                </div>
              {/if}
            </div>

            <!-- Plan summary block -->
            {#if planLoading}
              <p class="text-xs text-slate-600 dark:text-slate-400">Loading structured plan…</p>
            {:else if planError}
              <div class="mb-3 rounded-lg border border-rose-500/40 bg-rose-500/10 p-2 text-xs text-rose-700 dark:text-rose-200">
                {planError}
              </div>
            {:else if effectivePlan}
              <div class="mb-3 space-y-2 rounded-lg border border-slate-200 bg-white p-3 text-xs dark:border-slate-800 dark:bg-slate-900/70">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <span class="truncate font-mono text-[11px] text-slate-600 dark:text-slate-400">
                    {effectivePlan.plan_path ?? effectivePlan.plan_id ?? 'PL-*'}
                  </span>
                  {#if formattedPlanJson}
                    <button
                      type="button"
                      onclick={() => (showInlinePlanJson = !showInlinePlanJson)}
                      class="text-[11px] font-medium text-sky-700 hover:underline dark:text-sky-300"
                    >
                      {showInlinePlanJson ? 'Hide Plan JSON' : 'Show Plan JSON'}
                    </button>
                  {/if}
                </div>
                {#if effectivePlan.plan_summary}
                  <p class="text-slate-800 dark:text-slate-200">{effectivePlan.plan_summary}</p>
                {/if}
                {#if showInlinePlanJson && formattedPlanJson}
                  <pre class="thin-scroll max-h-64 overflow-auto rounded-md border border-slate-200 bg-slate-50 p-2.5 font-mono text-[11px] text-slate-800 dark:border-slate-800 dark:bg-slate-950 dark:text-slate-200">{formattedPlanJson}</pre>
                {/if}
              </div>
            {/if}

            {#if planReviewAdvisory}
              <div class="mb-3 space-y-2 rounded-lg border border-violet-500/35 bg-violet-500/5 p-3 text-xs dark:border-violet-400/30 dark:bg-violet-500/10">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div class="flex flex-wrap items-center gap-1.5">
                    <span class="font-semibold text-violet-800 dark:text-violet-200">
                      Plan Review Judge
                    </span>
                    <span class="rounded-full border border-violet-500/40 bg-violet-500/15 px-2 py-0.5 text-[10px] font-semibold text-violet-800 dark:text-violet-200">
                      {planReviewAdvisory.auto_resolved
                        ? 'AI Auto-Approved (delegate)'
                        : `AI ${planReviewAdvisory.policy_mode}`}
                    </span>
                    {#if planReviewAdvisory.decision}
                      <span class="rounded-full border border-slate-300 bg-white px-2 py-0.5 font-mono text-[10px] text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200">
                        {planReviewAdvisory.decision}{planReviewAdvisory.confidence ? ` (${planReviewAdvisory.confidence})` : ''}
                      </span>
                    {/if}
                  </div>
                  {#if planReviewAdvisory.checks.length > 0}
                    <button
                      type="button"
                      onclick={() => (planAdvisoryExpanded = !planAdvisoryExpanded)}
                      class="text-[11px] font-medium text-violet-700 hover:underline dark:text-violet-300"
                    >
                      {planAdvisoryExpanded
                        ? 'Hide checks'
                        : `Show ${planReviewAdvisory.checks.length} checks`}
                    </button>
                  {/if}
                </div>
                {#if planReviewAdvisory.reason}
                  <p class="leading-relaxed text-slate-700 dark:text-slate-300">
                    {planReviewAdvisory.reason}
                  </p>
                {/if}
                {#if planAdvisoryExpanded && planReviewAdvisory.checks.length > 0}
                  <ul class="list-disc space-y-1 pl-4 text-[11px] text-slate-700 dark:text-slate-300">
                    {#each planReviewAdvisory.checks as chk, idx (idx)}
                      <li>{chk}</li>
                    {/each}
                  </ul>
                {/if}
              </div>
            {/if}

            <!-- Artifact list -->
            {#if artifactsLoading}
              <p class="text-xs text-slate-600 dark:text-slate-400">Loading stage artifacts…</p>
            {:else if artifactsError}
              <div class="rounded-lg border border-rose-500/40 bg-rose-500/10 p-2 text-xs text-rose-700 dark:text-rose-200">
                {artifactsError}
              </div>
            {:else if effectiveArtifacts.length === 0}
              <p class="text-xs text-slate-500 dark:text-slate-400">No stage artifacts recorded yet.</p>
            {:else}
              <div class="space-y-2">
                <div class="flex flex-wrap gap-1.5">
                  {#each effectiveArtifacts as art (art.name)}
                    <button
                      type="button"
                      onclick={() => void selectArtifact(art.name)}
                      class="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] transition {effectiveSelectedArtifactName ===
                      art.name
                        ? 'border-sky-500 bg-sky-500/15 font-semibold text-sky-800 dark:border-sky-400 dark:bg-sky-500/20 dark:text-sky-100'
                        : 'border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800'}"
                    >
                      <span class="font-mono">{art.name}</span>
                      {#if art.kind}
                        <span class="rounded bg-slate-200/70 px-1 text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-400">
                          {art.kind}
                        </span>
                      {/if}
                      <span class="font-mono text-[10px] opacity-70">
                        {formatArtifactSize(art.size_bytes)}
                      </span>
                    </button>
                  {/each}
                </div>

                {#if effectiveSelectedArtifactName && selectedDiffPack}
                  <div class="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-950">
                    <div class="flex items-center justify-between border-b border-slate-200 bg-slate-50 px-3 py-1.5 text-[11px] dark:border-slate-700 dark:bg-slate-900">
                      <code class="font-mono">{effectiveSelectedArtifactName}</code>
                      <a
                        href={boardEvidenceDiffUrl(card.id, selectedDiffPack.id)}
                        target="_blank"
                        rel="noopener noreferrer"
                        class="font-medium text-sky-700 hover:underline dark:text-sky-300"
                      >
                        Open diff ↗
                      </a>
                    </div>
                    <iframe
                      title={`Artifact ${effectiveSelectedArtifactName}`}
                      src={boardEvidenceDiffUrl(card.id, selectedDiffPack.id)}
                      sandbox="allow-scripts"
                      referrerpolicy="no-referrer"
                      class="h-[460px] max-h-[60vh] w-full border-0 bg-white dark:bg-slate-950"
                    ></iframe>
                  </div>
                {:else if artifactContentLoading}
                  <p class="text-xs text-slate-600 dark:text-slate-400">Loading artifact content…</p>
                {:else if artifactContentError}
                  <div class="rounded-lg border border-rose-500/40 bg-rose-500/10 p-2 text-xs text-rose-700 dark:text-rose-200">
                    {artifactContentError}
                  </div>
                {:else if effectiveArtifactContent}
                  <div class="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-950">
                    <div class="flex items-center justify-between border-b border-slate-200 bg-slate-50 px-3 py-1.5 text-[11px] dark:border-slate-700 dark:bg-slate-900">
                      <div class="flex items-center gap-2">
                        <code class="font-mono font-semibold text-slate-800 dark:text-slate-200">
                          {effectiveArtifactContent.name}
                        </code>
                        {#if effectiveArtifactContent.content_type}
                          <span class="text-slate-500 dark:text-slate-400">
                            {effectiveArtifactContent.content_type}
                          </span>
                        {/if}
                        {#if effectiveArtifactContent.truncated}
                          <span class="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800 dark:text-amber-200">
                            Truncated
                          </span>
                        {/if}
                      </div>
                      <a
                        href={boardCardArtifactUrl(card.id, effectiveArtifactContent.name)}
                        target="_blank"
                        rel="noopener noreferrer"
                        class="font-medium text-sky-700 hover:underline dark:text-sky-300"
                      >
                        Raw ↗
                      </a>
                    </div>
                    <pre class="thin-scroll max-h-72 overflow-auto p-3 font-mono text-[11px] leading-relaxed text-slate-800 dark:text-slate-200">{effectiveArtifactContent.content}</pre>
                  </div>
                {/if}
              </div>
            {/if}
          </div>

          <!-- Per-Stage Route Summary / Editor -->
          <div
            bind:this={routingSectionEl}
            class="rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 dark:border-slate-800 dark:bg-slate-950/50"
          >
            <div class="mb-2 flex items-center justify-between gap-2">
              <div class="text-xs font-semibold text-slate-700 dark:text-slate-300">
                Per-Stage Hybrid Routing
              </div>
              <button
                type="button"
                onclick={toggleRoutingEditor}
                class="rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
              >
                {editingRouting ? 'Cancel Routing Edit' : 'Edit Privacy / Routes'}
              </button>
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
                  Save Privacy &amp; Stage Routes
                </button>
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
                    <div class="flex items-center gap-2">
                      <a
                        href={boardEvidenceDiffUrl(card.id, activePack.id)}
                        target="_blank"
                        rel="noopener noreferrer"
                        class="text-[11px] font-medium text-sky-700 hover:underline dark:text-sky-300"
                      >
                        Open ↗
                      </a>
                      <button
                        type="button"
                        onclick={() => (showDiffFrame = !showDiffFrame)}
                        aria-expanded={showDiffFrame}
                        class="rounded-lg border border-sky-500/50 bg-sky-500/10 px-2.5 py-1 text-xs font-medium text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200 dark:hover:bg-sky-500/25"
                      >
                        {showDiffFrame ? 'Hide Diff' : 'Show Diff'}
                      </button>
                    </div>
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

          <!-- Same-Lane Merge Picker -->
          {#if canShowMergeSection}
            <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-4 dark:border-slate-800 dark:bg-slate-950/50">
              <div class="mb-2 flex items-center justify-between gap-2">
                <div class="text-xs font-semibold text-slate-800 dark:text-slate-200">
                  Merge into…
                </div>
                <span class="rounded border border-slate-300 bg-white px-1.5 py-0.5 font-mono text-[10px] text-slate-600 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400">
                  lane: {mergeLane}
                </span>
              </div>

              {#if mergeCandidates.length === 0}
                <p class="text-xs text-slate-500 dark:text-slate-400">
                  No eligible target cards in the <code>{mergeLane}</code> lane (cards must have no active run).
                </p>
              {:else}
                <div class="space-y-2.5">
                  <div class="flex flex-wrap items-center gap-2">
                    <select
                      aria-label="Merge target card"
                      value={selectedMergeCandidate?.card.id ?? ''}
                      onchange={(e) => {
                        selectedMergeTargetId = (e.currentTarget as HTMLSelectElement).value;
                        mergeError = null;
                      }}
                      class="min-w-0 flex-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
                    >
                      {#each mergeCandidates as candidate (candidate.card.id)}
                        <option
                          value={candidate.card.id}
                          disabled={candidate.privacyConflict}
                        >
                          {candidate.card.short_id} — {candidate.card.title} ({candidate.card.privacy_scope}){candidate.privacyConflict ? ' [409 privacy conflict]' : ''}
                        </option>
                      {/each}
                    </select>
                    <button
                      type="button"
                      disabled={mergingCard ||
                        !selectedMergeCandidate ||
                        selectedMergeCandidate.privacyConflict}
                      onclick={() => void submitMerge()}
                      class="rounded-lg border border-amber-500/50 bg-amber-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-amber-500 disabled:cursor-not-allowed disabled:opacity-45"
                    >
                      {mergingCard ? 'Merging…' : 'Merge into Target'}
                    </button>
                  </div>

                  {#if selectedMergeCandidate?.privacyConflict}
                    <div class="rounded-lg border border-amber-500/45 bg-amber-500/10 p-2 text-[11px] text-amber-800 dark:text-amber-200">
                      {selectedMergeCandidate.conflictReason}
                    </div>
                  {/if}

                  {#if mergeCandidates.some((c) => c.privacyConflict) && !selectedMergeCandidate?.privacyConflict}
                    <p class="text-[11px] text-slate-500 dark:text-slate-400">
                      Non-private targets are disabled for <code>private_required</code> cards (HTTP 409 conflict guard).
                    </p>
                  {/if}

                  {#if effectiveMergeError}
                    <div
                      role="alert"
                      class="rounded-lg border border-rose-500/45 bg-rose-500/10 p-2.5 text-xs text-rose-700 dark:text-rose-200"
                    >
                      {effectiveMergeError}
                    </div>
                  {/if}
                </div>
              {/if}
            </div>
          {/if}

          <!-- Revisions -->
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

          <!-- Enriched Compact Single-Line Timeline -->
          {#if compactTimelineRows.length > 0}
            <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-4 dark:border-slate-800 dark:bg-slate-950/50">
              <div class="mb-2 text-xs font-semibold text-slate-800 dark:text-slate-200">
                Card Timeline ({events.length})
              </div>
              <div class="divide-y divide-slate-200/70 text-[11px] dark:divide-slate-800/80">
                {#each compactTimelineRows as row (row.id)}
                  <div class="flex items-center justify-between gap-2 py-1.5 text-slate-700 dark:text-slate-300">
                    <div class="flex min-w-0 items-center gap-1.5 overflow-hidden">
                      <span class="shrink-0 font-medium text-slate-600 dark:text-slate-400">
                        {row.actor}
                      </span>
                      {#if row.stage}
                        <span class="shrink-0 rounded bg-slate-200/80 px-1.5 py-0.5 font-mono text-[10px] text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                          {row.stage}
                        </span>
                      {/if}
                      <code class="truncate font-mono text-[11px] text-sky-700 dark:text-sky-300">
                        {row.eventType}
                      </code>
                      {#if row.errorClass}
                        <code class="shrink-0 rounded border border-rose-500/40 bg-rose-500/10 px-1.5 py-0.5 font-mono text-[10px] text-rose-700 dark:text-rose-200">
                          {row.errorClass}
                        </code>
                      {/if}
                    </div>
                    <span class="shrink-0 text-[11px] text-slate-500 dark:text-slate-400">
                      {row.relativeTime}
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
          <div class="flex flex-wrap items-center gap-2">
            {#if hasRunHandle}
              <button
                type="button"
                onclick={() => (runModalOpen = true)}
                class="rounded-lg border border-sky-500/40 bg-sky-500/10 px-2.5 py-1 text-xs font-medium text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200"
              >
                View Run
              </button>
            {/if}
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

<BoardRunLogModal
  open={effectiveRunModalOpen && Boolean(card)}
  cardId={card?.id ?? null}
  cardShortId={card?.short_id ?? null}
  cardTitle={card?.title ?? null}
  {initialRun}
  onClose={() => (runModalOpen = false)}
/>

<PlanPreviewModal
  open={planModalOpen && Boolean(effectivePlan)}
  boardPlan={effectivePlan}
  boardPlanLoading={planLoading}
  boardPlanError={planError}
  onClose={() => (planModalOpen = false)}
/>
