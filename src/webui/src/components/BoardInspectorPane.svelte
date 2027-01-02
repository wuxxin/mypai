<script lang="ts">
  import { untrack } from 'svelte';
  import {
    ApiError,
    boardCardArtifactUrl,
    boardEvidenceDiffUrl,
    fetchBoardCardArtifact,
    fetchBoardCardArtifacts,
    fetchBoardCardPlan,
    fetchBoardCardRun,
    mergeBoardCard,
    patchBoardCard,
  } from '../lib/api';
  import {
    BOARD_INSPECTOR_TABS,
    BOARD_STAGES,
    canReplanCard,
    defaultInspectorTabForCard,
    defaultStageRoutesForScope,
    formatArtifactSize,
    formatPlanJson,
    formatTimelineRow,
    getBoardDecisionOptions,
    getCardApplicabilityBadge,
    getCardFailureBadge,
    getCardLifecycleSummary,
    getEligibleMergeTargets,
    isDiffHtmlArtifact,
    isObsoleteParkedCard,
    isPlanStageStatus,
    isSafeExternalUrl,
    resolveMergeLane,
    type BoardInspectorTab,
  } from '../lib/board';
  import { clockStore } from '../lib/clock.svelte';
  import { fmtRelativeTime, fmtShortDateTime, renderSafeMarkdown, truncateAtWordBoundary } from '../lib/format';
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
  import BoardActionModal, { type BoardActionModalKind } from './BoardActionModal.svelte';
  import UiSurfaceRenderer from './UiSurfaceRenderer.svelte';

  interface Props {
    card?: BoardCard | null;
    detail?: BoardCardDetailResponse | null;
    allCards?: readonly BoardCard[];
    loading?: boolean;
    wide?: boolean;
    fullscreen?: boolean;
    activeTab?: BoardInspectorTab;
    initialPlan?: BoardPlanResponse | null;
    initialArtifacts?: BoardArtifactItem[] | null;
    initialArtifactContent?: BoardArtifactContentResponse | null;
    initialSelectedArtifactName?: string | null;
    initialRun?: BoardRunResponse | null;
    initialEditingCard?: boolean;
    initialMergeError?: string | null;
    onTabChange?: (tab: BoardInspectorTab) => void;
    onToggleFullscreen?: () => void;
    onBack?: () => void;
    onDiscuss?: (card: BoardCard) => void;
  }

  let {
    card: cardProp = null,
    detail: detailProp = null,
    allCards = [],
    loading = false,
    wide = true,
    fullscreen = false,
    activeTab: activeTabProp,
    initialPlan = null,
    initialArtifacts = null,
    initialArtifactContent = null,
    initialSelectedArtifactName = null,
    initialRun = null,
    initialEditingCard = false,
    initialMergeError = null,
    onTabChange,
    onToggleFullscreen,
    onBack,
    onDiscuss,
  }: Props = $props();

  let internalTab = $state<BoardInspectorTab>('overview');
  const currentTab = $derived<BoardInspectorTab>(
    activeTabProp ?? appStore.rememberedBoardTab ?? internalTab,
  );

  // Modal-driven action state (zero stray flat inputs!)
  let activeModalKind = $state<BoardActionModalKind>(null);
  let submittingDecision = $state<boolean>(false);
  let verifyingApplicable = $state<boolean>(false);
  let lastDecisionKey = $state<string>('');
  let lastCardTabKey = $state<string>('');
  let actionFeedback = $state<string | null>(null);

  // Evidence / diff state
  let selectedPackId = $state<string | null>(null);
  let reasoningExpanded = $state<boolean>(false);
  let showDiffFrame = $state<boolean>(true);

  // Routing editor state
  let editingRouting = $state<boolean>(false);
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

  // Plan, artifacts, run state
  let lastAssetsKey = $state<string>('');
  let planData = $state<BoardPlanResponse | null>(null);
  let planLoading = $state<boolean>(false);
  let planError = $state<string | null>(null);
  let showRawPlanJson = $state<boolean>(false);
  let planAdvisoryExpanded = $state<boolean>(false);

  let artifacts = $state<BoardArtifactItem[]>([]);
  let artifactsLoading = $state<boolean>(false);
  let artifactsError = $state<string | null>(null);
  let selectedArtifactName = $state<string | null>(null);
  let artifactContent = $state<BoardArtifactContentResponse | null>(null);
  let artifactContentLoading = $state<boolean>(false);
  let artifactContentError = $state<string | null>(null);

  let runData = $state<BoardRunResponse | null>(null);
  let runLoading = $state<boolean>(false);
  let runError = $state<string | null>(null);
  let lastRunCardId = $state<string>('');

  // Same-lane merge picker state
  let selectedMergeTargetId = $state<string>('');
  let mergingCard = $state<boolean>(false);
  let mergeError = $state<string | null>(null);

  const isPreviewMode = $derived(detailProp !== null);
  const detail = $derived(detailProp ?? appStore.boardCardDetail);
  const card = $derived<BoardCard | null>(
    detail?.card && (!cardProp || detail.card.id === cardProp.id)
      ? detail.card
      : (cardProp ?? detail?.card ?? null),
  );
  const packs = $derived<BoardEvidencePack[]>(
    detail && card && detail.card.id === card.id ? (detail.evidence_packs ?? []) : [],
  );
  const events = $derived(
    detail && card && detail.card.id === card.id ? (detail.events ?? []) : [],
  );

  const effectivePlan = $derived(planData ?? initialPlan);
  const effectiveArtifacts = $derived(
    initialArtifacts !== null && artifacts.length === 0 ? initialArtifacts : artifacts,
  );
  const effectiveSelectedArtifactName = $derived(
    selectedArtifactName ?? initialSelectedArtifactName,
  );
  const effectiveArtifactContent = $derived(artifactContent ?? initialArtifactContent);
  const effectiveRun = $derived(runData ?? initialRun);
  const effectiveEditingCard = $derived(editingCard || initialEditingCard);
  const effectiveMergeError = $derived(mergeError ?? initialMergeError);

  const activePack = $derived(packs.find((p) => p.id === selectedPackId) ?? packs[0] ?? null);
  const selectedDiffPack = $derived(
    effectiveSelectedArtifactName && isDiffHtmlArtifact(effectiveSelectedArtifactName)
      ? findEvidencePackForDiffArtifact(effectiveSelectedArtifactName, packs)
      : null,
  );
  const cardRunning = $derived(
    Boolean(
      card &&
        ['planning', 'building', 'verifying', 'shipping'].includes(
          String(card.status ?? '').toLowerCase(),
        ),
    ),
  );
  const failureBadge = $derived(card ? getCardFailureBadge(card, { nowMs: clockStore.nowMs }) : null);
  const applicabilityBadge = $derived(card ? getCardApplicabilityBadge(card) : null);
  const isObsoleteParked = $derived(card ? isObsoleteParkedCard(card) : false);
  const replanAllowed = $derived(card ? canReplanCard(card) : false);
  const isPlanStage = $derived(card ? isPlanStageStatus(card.status) : false);
  const isReviewStage = $derived(String(card?.status ?? '').toLowerCase() === 'review');
  const isApprovedToShipStage = $derived(
    String(card?.status ?? '').toLowerCase() === 'approved_to_ship',
  );
  const isIdeasStage = $derived(String(card?.status ?? '').toLowerCase() === 'ideas');
  const isParkedStage = $derived(String(card?.status ?? '').toLowerCase() === 'parked');
  const isShippedStage = $derived(
    ['done', 'shipped'].includes(String(card?.status ?? '').toLowerCase()),
  );

  const lifecycleSummary = $derived(
    card ? getCardLifecycleSummary(card, clockStore.nowMs) : null,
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

  const mergeLane = $derived(card ? resolveMergeLane(card) : null);
  const mergeCandidates = $derived(card ? getEligibleMergeTargets(card, allCards) : []);
  const selectedMergeCandidate = $derived(
    mergeCandidates.find((c) => c.card.id === selectedMergeTargetId) ??
      mergeCandidates.find((c) => !c.privacyConflict) ??
      mergeCandidates[0] ??
      null,
  );
  const canShowMergeSection = $derived(Boolean(card && mergeLane && !card.active_dagu_run_id));
  const formattedPlanJson = $derived(effectivePlan?.plan ? formatPlanJson(effectivePlan.plan) : '');
  const compactTimelineRows = $derived(
    events.slice(0, 30).map((ev) => formatTimelineRow(ev, clockStore.nowMs)),
  );
  const safeDaguUrl = $derived(
    effectiveRun?.dagu_url && isSafeExternalUrl(effectiveRun.dagu_url)
      ? effectiveRun.dagu_url
      : null,
  );

  function setTab(next: BoardInspectorTab): void {
    internalTab = next;
    appStore.setRememberedBoardTab(next);
    onTabChange?.(next);
  }

  export function openActionModal(kind: BoardActionModalKind): void {
    activeModalKind = kind;
  }

  function findEvidencePackForDiffArtifact(
    artifactName: string,
    evidencePacks: readonly BoardEvidencePack[],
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

  async function loadRun(cardId: string): Promise<void> {
    runLoading = true;
    runError = null;
    try {
      runData = await fetchBoardCardRun(cardId);
    } catch (err) {
      runError =
        err instanceof ApiError
          ? err.message
          : err instanceof Error
            ? err.message
            : 'Failed to load run log';
    } finally {
      runLoading = false;
    }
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
    if (matchedPack) return;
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
    if (!card) {
      lastDecisionKey = '';
      lastAssetsKey = '';
      lastCardTabKey = '';
      lastRunCardId = '';
      planData = null;
      artifacts = [];
      runData = null;
      selectedArtifactName = null;
      artifactContent = null;
      editingCard = false;
      editingRouting = false;
      mergeError = null;
      actionFeedback = null;
      return;
    }

    draftScope = card.privacy_scope;
    draftRoutes = structuredClone($state.snapshot(card.stage_routes));
    confirmDowngrade = false;
    selectedPackId = packs[0]?.id ?? null;
    reasoningExpanded = false;
    if (!untrack(() => editingCard)) {
      syncEditDraftFromCard(card);
    }

    const tabKey = `${card.id}`;
    if (tabKey !== untrack(() => lastCardTabKey)) {
      lastCardTabKey = tabKey;
      // Preserve Principal's remembered sub-tab across cards; only pick default if none remembered.
      if (!activeTabProp && !untrack(() => appStore.rememberedBoardTab)) {
        internalTab = defaultInspectorTabForCard(card);
      }
      actionFeedback = null;
    }

    const nextKey = `${card.id}:${card.status}:${card.plan_approved}:${card.needs_plan_approval}`;
    if (nextKey !== untrack(() => lastDecisionKey)) {
      lastDecisionKey = nextKey;
      void getBoardDecisionOptions(card);
      mergeError = null;
    }

    const assetsKey = `${card.id}:${card.plan_id ?? ''}`;
    if (!isPreviewMode && assetsKey !== untrack(() => lastAssetsKey)) {
      lastAssetsKey = assetsKey;
      selectedArtifactName = null;
      artifactContent = null;
      artifactContentError = null;
      showRawPlanJson = false;
      void loadCardAssets(card.id, Boolean(card.plan_id));
    }
  });

  $effect(() => {
    if (!card || currentTab !== 'activity' || isPreviewMode || initialRun) return;
    if (card.id !== untrack(() => lastRunCardId)) {
      lastRunCardId = card.id;
      void loadRun(card.id);
    }
  });

  function handleScopeDraftChange(nextScope: BoardPrivacyScope): void {
    draftScope = nextScope;
    draftRoutes = defaultStageRoutesForScope(nextScope);
  }

  function handleStageLaneChange(stage: BoardStage, lane: 'LOCAL' | 'CLOUD'): void {
    const runner = lane === 'LOCAL' ? 'lifeos-local' : 'agy';
    draftRoutes = { ...draftRoutes, [stage]: { lane, runner } };
  }

  function handleStageRunnerChange(
    stage: BoardStage,
    runner: 'lifeos-local' | 'agy' | 'omp-cloud',
  ): void {
    draftRoutes = { ...draftRoutes, [stage]: { ...draftRoutes[stage], runner } };
  }

  function startCardEdit(): void {
    if (!card) return;
    syncEditDraftFromCard(card);
    editingCard = true;
  }

  function cancelCardEdit(): void {
    if (card) syncEditDraftFromCard(card);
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
      await Promise.all([appStore.refreshOverview(false), appStore.refreshAttention()]);
      await appStore.openBoardCard(targetId);
    } catch (err) {
      mergeError =
        err instanceof ApiError && err.status === 409
          ? `Merge conflict (HTTP 409): ${err.message}`
          : err instanceof Error
            ? err.message
            : 'Failed to merge card';
      appStore.pushToast(mergeError, 'bad');
    } finally {
      mergingCard = false;
    }
  }

  async function executePrimaryApprove(): Promise<void> {
    if (!card || submittingDecision) return;
    submittingDecision = true;
    try {
      if (isReviewStage) {
        await appStore.shipCard(card.id);
        actionFeedback = 'Ship approved — merge queued.';
      } else if (isPlanStage) {
        await appStore.approveCardPlan(card.id);
        actionFeedback = 'Plan approved — build queued.';
      } else if (isIdeasStage) {
        await appStore.promoteCard(card.id);
        actionFeedback = 'Promoted to backlog.';
      } else if (isParkedStage) {
        await appStore.resumeCard(card.id);
        actionFeedback = isObsoleteParked ? 'Obsolete card restored.' : 'Card resumed.';
      }
    } finally {
      submittingDecision = false;
    }
  }

  async function executeVerifyApplicable(): Promise<void> {
    if (!card || verifyingApplicable) return;
    verifyingApplicable = true;
    try {
      await appStore.verifyCardApplicable(card.id);
      actionFeedback = 'Applicability verified against HEAD.';
    } finally {
      verifyingApplicable = false;
    }
  }

  async function handleModalReplan(mode: 'fresh' | 'extend', note: string): Promise<void> {
    if (!card || submittingDecision) return;
    submittingDecision = true;
    try {
      const ok = await appStore.replanCard(card.id, mode, note || undefined);
      if (ok) {
        activeModalKind = null;
        actionFeedback =
          mode === 'extend' ? 'Extend replan queued on branch.' : 'Fresh replan queued from main.';
      }
    } finally {
      submittingDecision = false;
    }
  }

  async function handleModalPark(
    reason: 'someday' | 'blocked' | 'paused-in-review' | 'obsolete',
    note: string,
  ): Promise<void> {
    if (!card || submittingDecision) return;
    submittingDecision = true;
    try {
      await appStore.parkCard(card.id, reason, note || undefined);
      activeModalKind = null;
      actionFeedback = `Card parked (${reason}).`;
    } finally {
      submittingDecision = false;
    }
  }

  async function handleModalShip(_note: string): Promise<void> {
    if (!card || submittingDecision) return;
    submittingDecision = true;
    try {
      await appStore.shipCard(card.id);
      activeModalKind = null;
      actionFeedback = 'Ship approved — merge queued.';
    } finally {
      submittingDecision = false;
    }
  }

  async function handleModalDeny(note: string): Promise<void> {
    if (!card || submittingDecision) return;
    submittingDecision = true;
    try {
      const reason = isReviewStage ? 'paused-in-review' : isIdeasStage ? 'someday' : 'blocked';
      await appStore.parkCard(card.id, reason, note || undefined);
      activeModalKind = null;
      actionFeedback = `Card dismissed (${reason}).`;
    } finally {
      submittingDecision = false;
    }
  }

  async function handleModalDelete(): Promise<void> {
    if (!card || submittingDecision || card.active_dagu_run_id) return;
    submittingDecision = true;
    try {
      const ok = await appStore.deleteCard(card.id);
      if (ok) {
        activeModalKind = null;
        actionFeedback = null;
      }
    } finally {
      submittingDecision = false;
    }
  }

  async function handleModalMerge(
    targetId: string,
    sourceId: string,
    swap: boolean,
  ): Promise<void> {
    if (submittingDecision) return;
    submittingDecision = true;
    try {
      const res = await appStore.mergeCard(targetId, sourceId, swap);
      if (res.ok) {
        activeModalKind = null;
        actionFeedback = 'Cards merged cleanly.';
      }
    } finally {
      submittingDecision = false;
    }
  }

  async function handleModalEdit(payload: {
    title: string;
    description: string;
    repo_path: string | null;
    priority: number;
    risk_level: BoardRiskLevel;
  }): Promise<void> {
    if (!card || submittingDecision) return;
    submittingDecision = true;
    try {
      await appStore.patchCard(card.id, payload);
      activeModalKind = null;
      actionFeedback = 'Card updated.';
    } finally {
      submittingDecision = false;
    }
  }

  function applicabilityBadgeClasses(tone: 'emerald' | 'amber' | 'rose'): string {
    if (tone === 'emerald') {
      return 'border-emerald-500/45 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
    }
    if (tone === 'amber') {
      return 'border-amber-500/45 bg-amber-500/15 text-amber-800 dark:text-amber-200';
    }
    return 'border-rose-500/45 bg-rose-500/15 text-rose-700 dark:text-rose-200';
  }

  function statusPillClasses(status: string): string {
    const st = status.toLowerCase();
    if (st === 'review' || st === 'shipped' || st === 'done') {
      return 'border-emerald-500/50 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
    }
    if (st === 'needs_plan_approval' || st === 'planned') {
      return 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:text-amber-200';
    }
    if (st === 'planning' || st === 'building' || st === 'verifying' || st === 'shipping') {
      return 'border-sky-500/50 bg-sky-500/15 text-sky-700 dark:text-sky-200';
    }
    return 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300';
  }

  function statusLabel(c: BoardCard): string {
    const st = String(c.status ?? '').toLowerCase();
    if (st === 'review') return 'VERIFY REVIEW';
    if (st === 'needs_plan_approval' || (st === 'planned' && (c.needs_plan_approval || !c.plan_approved))) {
      return 'PLAN REVIEW';
    }
    return st.replace(/_/g, ' ').toUpperCase();
  }

  function runStatusClasses(status: string | null | undefined): string {
    const st = String(status ?? '').toLowerCase();
    if (['success', 'succeeded', 'done', '4'].includes(st)) {
      return 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
    }
    if (['running', 'active', '1'].includes(st)) {
      return 'border-sky-500/50 bg-sky-500/15 text-sky-700 dark:text-sky-200';
    }
    if (['waiting', 'queued', '5', '7'].includes(st)) {
      return 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:text-amber-200';
    }
    if (['failed', 'error', 'rejected', 'aborted', '2', '3', '8'].includes(st)) {
      return 'border-rose-500/50 bg-rose-500/15 text-rose-700 dark:text-rose-200';
    }
    return 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300';
  }

  function failureBannerClasses(tone: 'rose' | 'amber' | 'violet'): string {
    if (tone === 'violet') {
      return 'border-violet-500/45 bg-violet-500/10 text-violet-800 dark:text-violet-200';
    }
    if (tone === 'amber') {
      return 'border-amber-500/45 bg-amber-500/10 text-amber-800 dark:text-amber-200';
    }
    return 'border-rose-500/45 bg-rose-500/10 text-rose-800 dark:text-rose-200';
  }
</script>

<div
  data-testid="board-inspector-pane"
  class="ui-panel flex h-full min-h-0 flex-col overflow-hidden"
>
  {#if !card}
    <div class="flex flex-1 flex-col items-center justify-center p-6 text-center">
      <div class="text-xs font-semibold text-slate-700 dark:text-slate-300">
        {loading ? 'Loading card…' : 'Select a card to inspect'}
      </div>
      <p class="mt-1 text-[11px] text-slate-500 dark:text-slate-400">
        Click any card in the pipeline queue to inspect plan, diff, proofs, logs, and routing.
      </p>
    </div>
  {:else}
    <!-- Top Header -->
    <div class="shrink-0 border-b border-slate-200 px-3 py-2 dark:border-slate-800">
      <div class="flex items-center justify-between gap-2">
        <div class="flex min-w-0 items-center gap-1.5">
          {#if !wide && onBack}
            <button
              type="button"
              onclick={onBack}
              class="shrink-0 rounded-md border border-slate-300 bg-slate-50 px-2 py-0.5 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
            >
              ← Back
            </button>
          {/if}
          <span
            class="inline-flex shrink-0 items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] font-semibold tracking-wide {statusPillClasses(card.status)}"
          >
            {#if cardRunning}
              <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-400"></span>
            {/if}
            {statusLabel(card)}
          </span>
          <code class="shrink-0 font-mono text-xs font-semibold text-sky-700 dark:text-sky-300">
            {card.short_id}
          </code>
          <span class="truncate text-xs font-semibold text-slate-900 dark:text-slate-100" title={card.title}>
            {card.title}
          </span>
        </div>

        <div class="flex shrink-0 items-center gap-1.5">
          {#if onToggleFullscreen}
            <button
              type="button"
              onclick={onToggleFullscreen}
              aria-pressed={fullscreen}
              title="Toggle fullscreen inspector (Alt+F)"
              class="rounded-md border px-2 py-0.5 text-[11px] font-medium transition {fullscreen
                ? 'border-sky-500 bg-sky-600 text-white'
                : 'border-slate-300 bg-slate-50 text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700'}"
            >
              {fullscreen ? '↙ 50/50' : '⤢ Full'}
            </button>
          {/if}
          {#if onDiscuss}
            <button
              type="button"
              onclick={() => onDiscuss(card)}
              class="rounded-md border border-sky-500/45 bg-sky-500/10 px-2 py-0.5 text-[11px] font-semibold text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200"
            >
              Discuss
            </button>
          {/if}
        </div>
      </div>

      <!-- Pinned Lifecycle Header: [Current Step] -> Next: [Expected Next Step] · In status: <duration> -->
      {#if lifecycleSummary}
        <div
          data-testid="board-lifecycle-header"
          class="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--border-hairline)] bg-[var(--surface-canvas)] px-2.5 py-1.5 text-[11px]"
        >
          <div class="flex min-w-0 flex-wrap items-center gap-1.5">
            <span class="rounded border border-[var(--accent-border)] bg-[var(--accent-surface)] px-1.5 py-0.2 text-[10px] font-semibold text-[var(--accent)]">
              {lifecycleSummary.currentLabel}
            </span>
            <span class="text-[var(--text-muted)]" aria-hidden="true">→</span>
            <span class="text-[var(--text-muted)]">
              Next: <strong class="font-semibold text-[var(--text-primary)]">{lifecycleSummary.nextLabel}</strong>
            </span>
            <span class="text-[var(--border-strong)]" aria-hidden="true">·</span>
            <span class="font-mono text-[10px] tabular-nums text-[var(--text-muted)]">
              ⏱ In status: {lifecycleSummary.inStatusText}
            </span>
          </div>
          <div class="flex shrink-0 items-center gap-1.5 font-mono text-[10px]">
            <span
              class="rounded border px-1.5 py-0.2 font-semibold {lifecycleSummary.privacyLabel === 'PRIVATE'
                ? 'border-[var(--accent-border)] bg-[var(--accent-surface)] text-[var(--accent)]'
                : 'border-violet-500/35 bg-violet-500/10 text-violet-700 dark:text-violet-300'}"
            >
              {lifecycleSummary.privacyLabel}
            </span>
            <span class="text-[var(--text-muted)]">{lifecycleSummary.laneLabel}</span>
          </div>
        </div>
      {/if}

      <!-- 4 Remembered Sub-Tabs (1 Overview · 2 Plan · 3 Evidence & Diff · 4 Activity) -->
      <div class="mt-2 flex flex-wrap items-center justify-between gap-2">
        <div role="tablist" aria-label="Card inspector tabs" class="flex flex-wrap items-center gap-1">
          {#each BOARD_INSPECTOR_TABS as tab (tab.key)}
            <button
              type="button"
              role="tab"
              aria-selected={currentTab === tab.key}
              onclick={() => setTab(tab.key)}
              class="rounded-md border px-2 py-0.5 text-[11px] font-medium transition {currentTab === tab.key
                ? 'border-[var(--accent-border)] bg-[var(--accent-surface)] text-[var(--text-heading)]'
                : 'border-transparent text-[var(--text-muted)] hover:bg-[color-mix(in_oklab,var(--text-primary)_6%,transparent)] hover:text-[var(--text-primary)]'}"
            >
              <span class="mr-1 font-mono text-[10px] tabular-nums opacity-70">{tab.hotkey}</span>{tab.label}
            </button>
          {/each}
        </div>

        <div class="flex flex-wrap items-center gap-1.5 font-mono text-[10px] text-slate-500 dark:text-slate-400">
          {#if activePack?.short_id}
            <span>{activePack.short_id}</span>
          {/if}
          {#if card.revision_count > 0}
            <span class="rounded bg-amber-500/15 px-1.5 py-0.2 font-semibold text-amber-800 dark:text-amber-200">
              rev {card.revision_count}
            </span>
          {/if}
          {#if card.risk_level === 'high'}
            <span class="rounded bg-rose-500/15 px-1.5 py-0.2 font-semibold text-rose-700 dark:text-rose-200">
              HIGH
            </span>
          {/if}
          {#if (card.merged_from_ids?.length ?? 0) > 0}
            <span class="rounded bg-sky-500/15 px-1.5 py-0.2 text-sky-700 dark:text-sky-200">
              merged from: {card.merged_from_ids?.join(', ')}
            </span>
          {/if}
          {#if card.base_commit_sha && card.build_commit_sha}
            <span>{card.base_commit_sha.slice(0, 7)}..{card.build_commit_sha.slice(0, 7)}</span>
          {/if}
        </div>
      </div>
    </div>

    {#if actionFeedback}
      <div class="flex shrink-0 items-center justify-between border-b border-emerald-500/30 bg-emerald-500/10 px-3 py-1.5 text-[11px] font-medium text-emerald-800 dark:text-emerald-200">
        <span>{actionFeedback}</span>
        <button
          type="button"
          onclick={() => (actionFeedback = null)}
          class="text-xs opacity-75 hover:opacity-100"
          aria-label="Dismiss status"
        >
          ✕
        </button>
      </div>
    {/if}

    <!-- Tab Content (Upper Passive/Inspection Area) -->
    <div class="thin-scroll min-h-0 flex-1 overflow-y-auto p-3">
      {#if currentTab === 'overview'}
        <div class="space-y-3">
          {#if applicabilityBadge}
            <div
              data-testid="board-applicability-banner"
              class="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs {applicabilityBadgeClasses(applicabilityBadge.tone)}"
            >
              <div class="min-w-0 space-y-0.5">
                <div class="flex flex-wrap items-center gap-1.5 font-semibold">
                  <span>Applicability: {applicabilityBadge.label}</span>
                  {#if applicabilityBadge.checkedAt}
                    <span class="font-mono text-[10px] opacity-75">
                      {fmtRelativeTime(applicabilityBadge.checkedAt, clockStore.nowMs)}
                    </span>
                  {/if}
                </div>
                {#if applicabilityBadge.summary}
                  <p class="text-[11px] opacity-90">{applicabilityBadge.summary}</p>
                {/if}
                {#if applicabilityBadge.evidenceRefs.length > 0}
                  <div class="flex flex-wrap gap-1 pt-0.5 font-mono text-[10px] opacity-80">
                    {#each applicabilityBadge.evidenceRefs as ref (ref)}
                      <span class="rounded bg-black/5 px-1 py-0.2 dark:bg-white/10">{ref}</span>
                    {/each}
                  </div>
                {/if}
              </div>
              {#if isObsoleteParked}
                <button
                  type="button"
                  data-testid="board-restore-obsolete-btn"
                  disabled={submittingDecision}
                  onclick={() => void executePrimaryApprove()}
                  class="shrink-0 rounded-md border border-current/40 bg-white/80 px-2.5 py-1 text-[11px] font-semibold hover:bg-white dark:bg-slate-900/70"
                >
                  ↺ Restore
                </button>
              {/if}
            </div>
          {/if}

          {#if failureBadge}
            <div class="space-y-1.5 rounded-lg border p-3 text-xs {failureBannerClasses(failureBadge.tone)}">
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
                    started {fmtRelativeTime(card.stage_started_at, clockStore.nowMs)}
                  </span>
                {/if}
              </div>
              {#if card.error_detail?.trim() || card.last_error}
                <pre class="thin-scroll max-h-36 overflow-auto whitespace-pre-wrap rounded bg-black/5 p-2 font-mono text-[11px] dark:bg-black/30">{card.error_detail?.trim() || card.last_error}</pre>
              {/if}
            </div>
          {/if}

          <!-- Description / Inline Edit -->
          <div class="rounded-lg border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-950/50">
            <div class="mb-2 flex items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <span class="text-xs font-semibold text-slate-800 dark:text-slate-200">
                  {effectiveEditingCard ? 'Edit Card' : 'Description'}
                </span>
                <span
                  class="rounded border px-1.5 py-0.2 text-[10px] font-semibold {card.privacy_scope === 'private_required'
                    ? 'border-sky-500/40 bg-sky-500/10 text-sky-700 dark:text-sky-200'
                    : 'border-violet-500/40 bg-violet-500/10 text-violet-700 dark:text-violet-200'}"
                >
                  {card.privacy_scope === 'private_required' ? 'PRIVATE' : 'HYBRID'}
                </span>
                <span class="font-mono text-[10px] text-slate-500">p{card.priority}</span>
              </div>
              <button
                type="button"
                onclick={() => (effectiveEditingCard ? cancelCardEdit() : startCardEdit())}
                class="rounded-md border border-slate-300 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
              >
                {effectiveEditingCard ? 'Cancel Edit' : 'Edit Card'}
              </button>
            </div>

            {#if effectiveEditingCard}
              <form onsubmit={saveCardEdit} class="space-y-2.5 text-xs">
                <label class="block space-y-1">
                  <span class="font-medium text-slate-700 dark:text-slate-300">Title</span>
                  <input
                    type="text"
                    required
                    aria-label="Edit card title"
                    bind:value={editTitle}
                    class="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
                  />
                </label>

                <label class="block space-y-1">
                  <span class="font-medium text-slate-700 dark:text-slate-300">Description</span>
                  <textarea
                    rows="4"
                    required
                    aria-label="Edit card description"
                    bind:value={editDescription}
                    class="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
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
                      class="w-full rounded-md border border-slate-300 bg-white px-2 py-1 font-mono text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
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
                      class="w-full rounded-md border border-slate-300 bg-white px-2 py-1 font-mono text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
                    />
                  </label>
                  <label class="space-y-1">
                    <span class="font-medium text-slate-700 dark:text-slate-300">Risk Level</span>
                    <select
                      aria-label="Edit risk level"
                      bind:value={editRiskLevel}
                      class="w-full rounded-md border border-slate-300 bg-white px-2 py-1 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
                    >
                      <option value="low">low</option>
                      <option value="high">high</option>
                    </select>
                  </label>
                </div>

                {#if cardEditError}
                  <div class="rounded-md border border-rose-500/40 bg-rose-500/10 p-2 text-xs text-rose-700 dark:text-rose-200">
                    {cardEditError}
                  </div>
                {/if}

                <div class="flex justify-end gap-2">
                  <button
                    type="button"
                    onclick={cancelCardEdit}
                    class="rounded-md border border-slate-300 px-2.5 py-1 text-xs text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
                  >
                    Cancel
                  </button>
                  <button
                    type="submit"
                    disabled={savingCardEdit}
                    class="rounded-md bg-sky-600 px-3 py-1 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
                  >
                    {savingCardEdit ? 'Saving…' : 'Save Changes'}
                  </button>
                </div>
              </form>
            {:else}
              <div class="md-prose text-xs">
                {@html renderSafeMarkdown(card.description)}
              </div>
              <div class="mt-2 flex flex-wrap items-center gap-3 text-[11px] text-slate-500 dark:text-slate-400">
                {#if card.repo_path}
                  <span>repo: <code class="font-mono text-slate-700 dark:text-slate-300">{card.repo_path}</code></span>
                {/if}
                {#if card.branch_name}
                  <span>branch: <code class="font-mono text-slate-700 dark:text-slate-300">{card.branch_name}</code></span>
                {/if}
                <span>source: {card.source}</span>
                <span>updated {fmtRelativeTime(card.updated_at, clockStore.nowMs)}</span>
              </div>
            {/if}
          </div>

          <!-- Same-Lane Merge Picker -->
          {#if canShowMergeSection}
            <div class="rounded-lg border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-950/50">
              <div class="mb-2 flex items-center justify-between gap-2">
                <span class="text-xs font-semibold text-slate-800 dark:text-slate-200">Merge into…</span>
                <span class="rounded border border-slate-300 bg-white px-1.5 py-0.2 font-mono text-[10px] text-slate-600 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400">
                  lane: {mergeLane}
                </span>
              </div>

              {#if mergeCandidates.length === 0}
                <p class="text-xs text-slate-500 dark:text-slate-400">
                  No eligible merge targets in the {mergeLane} lane.
                </p>
              {:else}
                <div class="space-y-2">
                  <div class="flex flex-wrap items-center gap-2">
                    <select
                      aria-label="Merge target card"
                      value={selectedMergeCandidate?.card.id ?? ''}
                      onchange={(e) => {
                        selectedMergeTargetId = (e.currentTarget as HTMLSelectElement).value;
                        mergeError = null;
                      }}
                      class="min-w-0 flex-1 rounded-md border border-slate-300 bg-white px-2 py-1 text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
                    >
                      {#each mergeCandidates as candidate (candidate.card.id)}
                        <option value={candidate.card.id} disabled={candidate.privacyConflict}>
                          {candidate.card.short_id} — {candidate.card.title} ({candidate.card.privacy_scope}){candidate.privacyConflict ? ' [409 privacy conflict]' : ''}
                        </option>
                      {/each}
                    </select>
                    <button
                      type="button"
                      disabled={mergingCard || !selectedMergeCandidate || selectedMergeCandidate.privacyConflict}
                      onclick={() => void submitMerge()}
                      class="rounded-md bg-amber-600 px-2.5 py-1 text-xs font-semibold text-white hover:bg-amber-500 disabled:opacity-45"
                    >
                      {mergingCard ? 'Merging…' : 'Merge into Target'}
                    </button>
                  </div>
                  {#if selectedMergeCandidate?.privacyConflict}
                    <div class="rounded border border-amber-500/45 bg-amber-500/10 p-2 text-[11px] text-amber-800 dark:text-amber-200">
                      {selectedMergeCandidate.conflictReason}
                    </div>
                  {/if}
                  {#if effectiveMergeError}
                    <div role="alert" class="rounded border border-rose-500/45 bg-rose-500/10 p-2 text-xs text-rose-700 dark:text-rose-200">
                      {effectiveMergeError}
                    </div>
                  {/if}
                </div>
              {/if}
            </div>
          {/if}
        </div>

      {:else if currentTab === 'plan'}
        <div class="space-y-3">
          {#if planReviewAdvisory}
            <div class="space-y-1.5 rounded-lg border border-violet-500/35 bg-violet-500/5 p-3 text-xs dark:border-violet-400/30 dark:bg-violet-500/10">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="font-semibold text-violet-800 dark:text-violet-200">Plan Review Advisory</span>
                  {#if planReviewAdvisory.decision}
                    <span class="rounded border border-violet-500/40 bg-violet-500/15 px-1.5 py-0.2 font-mono text-[10px] font-semibold text-violet-800 uppercase dark:text-violet-200">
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
                    {planAdvisoryExpanded ? 'Hide checks' : `${planReviewAdvisory.checks.length} checks`}
                  </button>
                {/if}
              </div>
              {#if planReviewAdvisory.reason}
                <p class="leading-relaxed text-slate-700 dark:text-slate-300">{planReviewAdvisory.reason}</p>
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

          {#if planLoading}
            <p class="py-6 text-center text-xs text-slate-500 dark:text-slate-400">Loading structured plan…</p>
          {:else if planError}
            <div class="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-200">
              {planError}
            </div>
          {:else if effectivePlan}
            <div class="space-y-2.5 rounded-lg border border-slate-200 bg-slate-50/70 p-3 text-xs dark:border-slate-800 dark:bg-slate-950/60">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex items-center gap-2">
                  <code class="rounded bg-sky-500/15 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-sky-700 dark:text-sky-200">
                    {effectivePlan.plan_short_id ?? effectivePlan.plan_id ?? card.plan_short_id ?? 'PL'}
                  </code>
                  {#if effectivePlan.plan_path}
                    <span class="truncate font-mono text-[11px] text-slate-500 dark:text-slate-400">
                      {effectivePlan.plan_path}
                    </span>
                  {/if}
                </div>
                {#if formattedPlanJson}
                  <button
                    type="button"
                    onclick={() => (showRawPlanJson = !showRawPlanJson)}
                    class="rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
                  >
                    {showRawPlanJson ? 'Structured' : 'Raw JSON'}
                  </button>
                {/if}
              </div>

              {#if effectivePlan.plan_summary}
                <p class="leading-relaxed text-slate-800 dark:text-slate-200">{effectivePlan.plan_summary}</p>
              {/if}

              {#if showRawPlanJson && formattedPlanJson}
                <pre class="thin-scroll max-h-[55vh] overflow-auto rounded-md border border-slate-200 bg-white p-3 font-mono text-[11px] leading-relaxed text-slate-800 dark:border-slate-800 dark:bg-slate-950 dark:text-slate-200">{formattedPlanJson}</pre>
              {:else if formattedPlanJson}
                <pre class="thin-scroll max-h-[52vh] overflow-auto rounded-md border border-slate-200 bg-white p-3 font-mono text-[11px] leading-relaxed text-slate-800 dark:border-slate-800 dark:bg-slate-950 dark:text-slate-200">{formattedPlanJson}</pre>
              {/if}
            </div>
          {:else}
            <p class="rounded-lg border border-dashed border-slate-300 py-8 text-center text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
              No plan generated for this card yet.
            </p>
          {/if}
        </div>

      {:else if currentTab === 'diff'}
        <!-- Diff & Proofs (Maximum code height — Stage Timeline kept in Tab 5 per §2.4!) -->
        <div class="space-y-3">
          {#if packs.length > 1}
            <div class="flex flex-wrap items-center gap-1.5">
              {#each packs as pack (pack.id)}
                <button
                  type="button"
                  onclick={() => {
                    selectedPackId = pack.id;
                    reasoningExpanded = false;
                  }}
                  class="rounded border px-2 py-0.5 font-mono text-[10px] {activePack?.id === pack.id
                    ? 'border-sky-500 bg-sky-500/15 font-semibold text-sky-800 dark:text-sky-100'
                    : 'border-slate-300 bg-white text-slate-600 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400'}"
                >
                  #{pack.attempt_no} · {pack.short_id}
                </button>
              {/each}
            </div>
          {/if}

          {#if activePack}
            <!-- AI Advisory Verdict & Proof Chips -->
            <div class="space-y-2 rounded-lg border border-emerald-500/35 bg-emerald-500/[0.04] p-3 text-xs dark:border-emerald-500/30 dark:bg-emerald-950/20">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex flex-wrap items-center gap-1.5">
                  {#if activePack.validity_json}
                    <span
                      class="rounded border px-2 py-0.5 text-[10px] font-semibold uppercase {activePack.validity_json.verdict === 'approve'
                        ? 'border-emerald-500/50 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
                        : activePack.validity_json.verdict === 'revise'
                          ? 'border-rose-500/50 bg-rose-500/15 text-rose-700 dark:text-rose-200'
                          : 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:text-amber-200'}"
                    >
                      AI ADVISORY · {activePack.validity_json.verdict} ({activePack.validity_json.confidence})
                    </span>
                    {#if activePack.validity_json.shadow_mode}
                      <span class="rounded border border-amber-500/40 bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800 dark:text-amber-200">
                        SHADOW
                      </span>
                    {/if}
                  {/if}
                  <span
                    class="rounded border px-1.5 py-0.5 text-[10px] font-semibold uppercase {activePack.goal_status === 'pass'
                      ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
                      : activePack.goal_status === 'partial'
                        ? 'border-amber-500/40 bg-amber-500/15 text-amber-800 dark:text-amber-200'
                        : 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200'}"
                  >
                    GOAL: {activePack.goal_status}
                  </span>
                  <span
                    class="rounded border px-1.5 py-0.5 text-[10px] font-semibold uppercase {activePack.test_status === 'pass'
                      ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
                      : activePack.test_status === 'fail'
                        ? 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200'
                        : 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
                  >
                    TESTS: {activePack.test_status}
                  </span>
                </div>
                {#if activePack.validity_json?.duration_ms}
                  <span class="font-mono text-[10px] text-slate-500 dark:text-slate-400">
                    {(activePack.validity_json.duration_ms / 1000).toFixed(1)}s
                  </span>
                {/if}
              </div>

              {#if activeReasoningPreview}
                <p class="leading-relaxed text-slate-800 dark:text-slate-200">
                  {reasoningExpanded ? activePack.validity_json?.reasoning : activeReasoningPreview.text}
                  {#if activeReasoningPreview.truncated}
                    <button
                      type="button"
                      onclick={() => (reasoningExpanded = !reasoningExpanded)}
                      class="ml-1 text-[11px] font-medium text-sky-700 hover:underline dark:text-sky-300"
                    >
                      {reasoningExpanded ? 'Show less' : 'Show more'}
                    </button>
                  {/if}
                </p>
              {/if}

              {#if activePack.validity_json?.checks?.length}
                <div class="flex flex-wrap gap-1.5">
                  {#each activePack.validity_json.checks as chk, i (i)}
                    <span class="rounded border border-emerald-500/35 bg-emerald-500/10 px-2 py-0.5 font-mono text-[10px] text-emerald-800 dark:text-emerald-200">
                      ✓ {chk}
                    </span>
                  {/each}
                </div>
              {/if}
            </div>

            {#if activePack.ui_surface}
              <UiSurfaceRenderer surface={activePack.ui_surface} readOnly={true} />
            {/if}

            <!-- Sandboxed Diff Frame (Maximized height) -->
            <div class="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-950">
              <div class="flex items-center justify-between gap-2 border-b border-slate-200 bg-slate-50 px-3 py-1.5 text-xs dark:border-slate-800 dark:bg-slate-900">
                <div class="flex items-center gap-2 font-medium text-slate-700 dark:text-slate-200">
                  <span>Diff Viewer</span>
                  <code class="rounded bg-slate-200/70 px-1.5 py-0.2 text-[10px] dark:bg-slate-800">
                    diff.html
                  </code>
                </div>
                <div class="flex items-center gap-2">
                  <button
                    type="button"
                    onclick={() => (showDiffFrame = !showDiffFrame)}
                    class="text-[11px] font-medium text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-white"
                  >
                    {showDiffFrame ? 'Hide' : 'Show'}
                  </button>
                  <a
                    href={boardEvidenceDiffUrl(card.id, activePack.id)}
                    target="_blank"
                    rel="noopener noreferrer"
                    class="text-[11px] font-semibold text-sky-700 hover:underline dark:text-sky-300"
                  >
                    Open Full diff.html ↗
                  </a>
                </div>
              </div>
              {#if showDiffFrame}
                <iframe
                  title={`Evidence diff ${activePack.short_id}`}
                  src={boardEvidenceDiffUrl(card.id, activePack.id)}
                  sandbox="allow-scripts"
                  referrerpolicy="no-referrer"
                  class="h-[46vh] min-h-[300px] w-full border-0 bg-white dark:bg-slate-950"
                ></iframe>
              {/if}
            </div>
          {:else if effectiveArtifacts.length === 0}
            <p class="rounded-lg border border-dashed border-slate-300 py-8 text-center text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
              No diff or evidence pack recorded yet.
            </p>
          {/if}

          <!-- Artifacts & Proofs Strip -->
          {#if artifactsLoading}
            <p class="text-xs text-slate-500 dark:text-slate-400">Loading artifacts…</p>
          {:else if artifactsError}
            <div class="rounded border border-rose-500/40 bg-rose-500/10 p-2 text-xs text-rose-700 dark:text-rose-200">
              {artifactsError}
            </div>
          {:else if effectiveArtifacts.length > 0}
            <div class="space-y-2 rounded-lg border border-slate-200 bg-slate-50/70 p-2.5 dark:border-slate-800 dark:bg-slate-950/50">
              <div class="text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
                Artifacts &amp; Proofs
              </div>
              <div class="flex flex-wrap gap-1.5">
                {#each effectiveArtifacts as art (art.name)}
                  <button
                    type="button"
                    onclick={() => void selectArtifact(art.name)}
                    class="inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 text-[11px] transition {effectiveSelectedArtifactName === art.name
                      ? 'border-sky-500 bg-sky-500/15 font-semibold text-sky-800 dark:text-sky-100'
                      : 'border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800'}"
                  >
                    <span class="font-mono">{art.name}</span>
                    <span class="font-mono text-[10px] opacity-70">{formatArtifactSize(art.size_bytes)}</span>
                  </button>
                {/each}
              </div>

              {#if effectiveSelectedArtifactName && selectedDiffPack}
                <div class="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-950">
                  <div class="flex items-center justify-between border-b border-slate-200 bg-slate-50 px-3 py-1 text-[11px] dark:border-slate-800 dark:bg-slate-900">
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
                    class="h-[360px] w-full border-0 bg-white dark:bg-slate-950"
                  ></iframe>
                </div>
              {:else if artifactContentLoading}
                <p class="text-xs text-slate-500 dark:text-slate-400">Loading artifact…</p>
              {:else if artifactContentError}
                <div class="rounded border border-rose-500/40 bg-rose-500/10 p-2 text-xs text-rose-700 dark:text-rose-200">
                  {artifactContentError}
                </div>
              {:else if effectiveArtifactContent}
                <div class="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-950">
                  <div class="flex items-center justify-between border-b border-slate-200 bg-slate-50 px-3 py-1 text-[11px] dark:border-slate-800 dark:bg-slate-900">
                    <code class="font-mono font-semibold text-slate-800 dark:text-slate-200">
                      {effectiveArtifactContent.name}
                    </code>
                    <a
                      href={boardCardArtifactUrl(card.id, effectiveArtifactContent.name)}
                      target="_blank"
                      rel="noopener noreferrer"
                      class="font-medium text-sky-700 hover:underline dark:text-sky-300"
                    >
                      Raw ↗
                    </a>
                  </div>
                  <pre class="thin-scroll max-h-64 overflow-auto p-2.5 font-mono text-[11px] leading-relaxed text-slate-800 dark:text-slate-200">{effectiveArtifactContent.content}</pre>
                </div>
              {/if}
            </div>
          {/if}
        </div>

      {:else}
        <!-- Tab 4: Activity (Unified Run Log + Stage Timeline + Revisions + Per-Stage Routing) -->
        <div class="space-y-3" data-testid="board-activity-tab">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2">
              <span class="text-xs font-semibold text-[var(--text-heading)]">
                Pipeline Run Log
              </span>
              {#if effectiveRun?.status}
                <span class="rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase {runStatusClasses(effectiveRun.status)}">
                  {effectiveRun.status}
                </span>
              {/if}
            </div>
            <div class="flex items-center gap-2">
              {#if safeDaguUrl}
                <a
                  href={safeDaguUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  class="rounded-md border border-[var(--accent-border)] bg-[var(--accent-surface)] px-2 py-0.5 text-[11px] font-medium text-[var(--accent)] hover:opacity-90"
                >
                  Open in Dagu ↗
                </a>
              {/if}
              <button
                type="button"
                disabled={runLoading}
                onclick={() => void loadRun(card.id)}
                class="rounded-md border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-0.5 text-[11px] font-medium text-[var(--text-primary)] disabled:opacity-50"
              >
                {runLoading ? 'Refreshing…' : '↻ Refresh'}
              </button>
            </div>
          </div>

          {#if runError}
            <div class="rounded-lg border border-[var(--bad-border)] bg-[var(--bad-surface)] p-3 text-xs text-[var(--tone-bad)]">
              {runError}
            </div>
          {:else if runLoading && !effectiveRun}
            <p class="py-4 text-center text-xs text-[var(--text-muted)]">Loading run status…</p>
          {:else if !effectiveRun || (!effectiveRun.run_id && !effectiveRun.dag_name && effectiveRun.steps.length === 0)}
            <div class="rounded-lg border border-dashed border-[var(--border-subtle)] py-5 text-center text-xs text-[var(--text-muted)]">
              No Dagu run attached to this card yet.
            </div>
          {:else}
            <div class="grid grid-cols-2 gap-2 rounded-lg border border-[var(--border-hairline)] bg-[var(--surface-canvas)] p-2.5 text-xs sm:grid-cols-4">
              <div>
                <div class="text-[10px] font-semibold text-[var(--text-muted)] uppercase">DAG</div>
                <div class="truncate font-mono text-[var(--text-primary)]">{effectiveRun.dag_name ?? '—'}</div>
              </div>
              <div>
                <div class="text-[10px] font-semibold text-[var(--text-muted)] uppercase">Run ID</div>
                <div class="truncate font-mono text-[var(--text-primary)]">{effectiveRun.run_id ?? '—'}</div>
              </div>
              <div>
                <div class="text-[10px] font-semibold text-[var(--text-muted)] uppercase">Started</div>
                <div class="tabular-nums text-[var(--text-primary)]" title={fmtShortDateTime(effectiveRun.started_at)}>
                  {fmtRelativeTime(effectiveRun.started_at, clockStore.nowMs)}
                </div>
              </div>
              <div>
                <div class="text-[10px] font-semibold text-[var(--text-muted)] uppercase">Finished</div>
                <div class="tabular-nums text-[var(--text-primary)]" title={fmtShortDateTime(effectiveRun.finished_at)}>
                  {effectiveRun.finished_at ? fmtRelativeTime(effectiveRun.finished_at, clockStore.nowMs) : 'In progress'}
                </div>
              </div>
            </div>

            {#if effectiveRun.error}
              <div class="rounded-lg border border-[var(--bad-border)] bg-[var(--bad-surface)] p-2.5 text-xs text-[var(--tone-bad)]">
                {effectiveRun.error}
              </div>
            {/if}

            <div class="space-y-2.5">
              {#each effectiveRun.steps as step (step.name)}
                <div class="overflow-hidden rounded-lg border border-[var(--border-hairline)] bg-[var(--surface-elevated)]">
                  <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-hairline)] bg-[var(--surface-canvas)] px-3 py-1.5 text-xs">
                    <div class="flex items-center gap-2">
                      <code class="font-semibold text-[var(--text-heading)]">{step.name}</code>
                      <span class="rounded-full border px-2 py-0.2 text-[10px] font-semibold uppercase {runStatusClasses(step.status)}">
                        {step.status}
                      </span>
                      {#if step.exit_code !== null && step.exit_code !== undefined}
                        <span class="font-mono text-[10px] tabular-nums text-[var(--text-muted)]">exit {step.exit_code}</span>
                      {/if}
                    </div>
                    <span class="font-mono text-[10px] tabular-nums text-[var(--text-muted)]">
                      {#if step.started_at}{fmtRelativeTime(step.started_at, clockStore.nowMs)}{/if}
                    </span>
                  </div>
                  <div class="space-y-2 p-2.5">
                    {#if step.stdout_tail}
                      <pre class="thin-scroll max-h-52 overflow-auto rounded border border-[var(--border-hairline)] bg-[var(--surface-canvas)] p-2 font-mono text-[11px] leading-relaxed text-[var(--text-primary)]">{step.stdout_tail}</pre>
                    {/if}
                    {#if step.stderr_tail}
                      <pre class="thin-scroll max-h-52 overflow-auto rounded border border-[var(--bad-border)] bg-[var(--bad-surface)] p-2 font-mono text-[11px] leading-relaxed text-[var(--tone-bad)]">{step.stderr_tail}</pre>
                    {/if}
                    {#if !step.stdout_tail && !step.stderr_tail}
                      <p class="text-[11px] text-[var(--text-muted)]">No step log output yet.</p>
                    {/if}
                  </div>
                </div>
              {/each}
            </div>
          {/if}

          <div class="rounded-lg border border-[var(--border-hairline)] bg-[var(--surface-canvas)] p-3">
            <div class="mb-2 flex items-center justify-between gap-2">
              <span class="text-xs font-semibold text-slate-800 dark:text-slate-200">
                Per-Stage Hybrid Routing
              </span>
              <button
                type="button"
                onclick={() => (editingRouting = !editingRouting)}
                class="rounded-md border border-slate-300 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
              >
                {editingRouting ? 'Cancel' : 'Edit Privacy / Routes'}
              </button>
            </div>

            {#if !editingRouting}
              <div class="grid grid-cols-5 gap-1.5">
                {#each BOARD_STAGES as stage (stage)}
                  <div class="rounded border border-slate-200 bg-white p-2 text-center dark:border-slate-800 dark:bg-slate-900">
                    <div class="text-[10px] font-semibold text-slate-500 uppercase">{stage}</div>
                    <div
                      class="mt-0.5 text-xs font-semibold {card.stage_routes[stage].lane === 'CLOUD'
                        ? 'text-violet-700 dark:text-violet-300'
                        : 'text-sky-700 dark:text-sky-300'}"
                    >
                      {card.stage_routes[stage].lane}
                    </div>
                    <div class="truncate font-mono text-[10px] text-slate-500">
                      {card.stage_routes[stage].runner}
                    </div>
                  </div>
                {/each}
              </div>
            {:else}
              <div class="space-y-2.5 text-xs">
                <div class="flex flex-wrap items-center gap-3">
                  <label class="text-slate-700 dark:text-slate-300">
                    Scope:
                    <select
                      value={draftScope}
                      onchange={(e) =>
                        handleScopeDraftChange(
                          (e.currentTarget as HTMLSelectElement).value as BoardPrivacyScope,
                        )}
                      class="ml-1.5 rounded border border-slate-300 bg-white px-2 py-1 text-xs dark:border-slate-700 dark:bg-slate-900"
                    >
                      <option value="private_required">private_required (Local Only)</option>
                      <option value="non_private">non_private (Hybrid Local/Cloud)</option>
                    </select>
                  </label>

                  {#if card.privacy_scope === 'private_required' && draftScope === 'non_private'}
                    <label class="flex items-center gap-1.5 text-amber-800 dark:text-amber-200">
                      <input type="checkbox" bind:checked={confirmDowngrade} class="accent-amber-500" />
                      <span>Confirm downgrade to non-private</span>
                    </label>
                  {/if}
                </div>

                <div class="grid grid-cols-5 gap-1.5">
                  {#each BOARD_STAGES as stage (stage)}
                    <div class="rounded border border-slate-200 bg-white p-2 dark:border-slate-800 dark:bg-slate-900">
                      <div class="text-[10px] font-semibold text-slate-600 uppercase dark:text-slate-300">{stage}</div>
                      <select
                        disabled={stage === 'intake' || stage === 'ship' || draftScope === 'private_required'}
                        value={draftRoutes[stage].lane}
                        onchange={(e) =>
                          handleStageLaneChange(
                            stage,
                            (e.currentTarget as HTMLSelectElement).value as 'LOCAL' | 'CLOUD',
                          )}
                        class="mt-1 w-full rounded border border-slate-300 bg-slate-50 px-1 py-0.5 text-[11px] disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950"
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
                        class="mt-1 w-full rounded border border-slate-300 bg-slate-50 px-1 py-0.5 text-[11px] disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950"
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
                  class="rounded-md bg-sky-600 px-3 py-1 text-xs font-semibold text-white hover:bg-sky-500"
                >
                  Save Privacy &amp; Stage Routes
                </button>
              </div>
            {/if}
          </div>

          {#if card.revisions_json.length > 0}
            <div class="rounded-lg border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-950/50">
              <div class="mb-2 text-xs font-semibold text-slate-800 dark:text-slate-200">
                Revisions ({card.revisions_json.length})
              </div>
              <div class="space-y-1.5">
                {#each card.revisions_json as rev (rev.revision_no)}
                  <div class="rounded border border-slate-200 bg-white p-2 text-xs dark:border-slate-800 dark:bg-slate-900">
                    <div class="flex items-center justify-between text-[11px] text-slate-500">
                      <span class="font-semibold text-amber-700 dark:text-amber-300">
                        Rev #{rev.revision_no} · {rev.kind} → {rev.target_stage}
                      </span>
                      <span>{fmtRelativeTime(rev.created_at, clockStore.nowMs)}</span>
                    </div>
                    <p class="mt-1 text-slate-800 dark:text-slate-200">{rev.feedback}</p>
                  </div>
                {/each}
              </div>
            </div>
          {/if}

          <!-- Stage Timeline (consolidated in Tab 4: Activity) -->
          <div
            data-testid="board-stage-timeline"
            class="rounded-lg border border-[var(--border-hairline)] bg-[var(--surface-canvas)] p-3"
          >
            <div class="mb-2 text-[11px] font-semibold tracking-wider text-[var(--text-muted)] uppercase">
              Stage Timeline ({compactTimelineRows.length})
            </div>
            {#if compactTimelineRows.length === 0}
              <p class="text-xs text-[var(--text-muted)]">No stage events recorded yet.</p>
            {:else}
              <div class="space-y-1 font-mono text-[11px]">
                {#each compactTimelineRows as row (row.id)}
                  <div class="flex items-center justify-between gap-2 rounded bg-[var(--surface-elevated)] px-2 py-1">
                    <div class="flex min-w-0 items-center gap-2">
                      <span class="shrink-0 tabular-nums text-[var(--text-muted)]">{row.relativeTime}</span>
                      <span class="font-semibold text-[var(--text-primary)]">{row.eventType}</span>
                      {#if row.stage}
                        <span class="rounded bg-[color-mix(in_oklab,var(--text-primary)_8%,transparent)] px-1 text-[10px] text-[var(--text-primary)]">
                          {row.stage}
                        </span>
                      {/if}
                      <span class="truncate text-[var(--text-muted)]">{row.actor}</span>
                      {#if row.errorClass}
                        <span class="rounded bg-[var(--bad-surface)] px-1 text-[10px] text-[var(--tone-bad)]">
                          {row.errorClass}
                        </span>
                      {/if}
                    </div>
                  </div>
                {/each}
              </div>
            {/if}
          </div>
        </div>
      {/if}
    </div>

    <!-- Sticky Bottom Action Bar (Zero Flat Inputs — Clustered Modal Triggers!) -->
    <div
      data-testid="board-decision-bar"
      class="shrink-0 border-t border-[var(--border-hairline)] bg-[var(--surface-canvas)] px-3 py-2"
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <!-- Left Cluster: Edit (e), Verify (v), Merge (m), Delete (Del) -->
        <div class="flex flex-wrap items-center gap-1.5">
          {#if !isShippedStage}
            <button
              type="button"
              data-action-btn="edit"
              onclick={() => (activeModalKind = 'edit')}
              class="rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
            >
              Edit (e)
            </button>
            <button
              type="button"
              data-action-btn="verify"
              disabled={verifyingApplicable}
              onclick={() => void executeVerifyApplicable()}
              class="rounded-md border border-sky-500/50 bg-sky-500/15 px-2.5 py-1 text-xs font-semibold text-sky-700 hover:bg-sky-500/25 disabled:opacity-45 dark:text-sky-200"
            >
              {verifyingApplicable ? 'Verifying…' : 'Verify (v)'}
            </button>
            <button
              type="button"
              data-action-btn="merge"
              onclick={() => (activeModalKind = 'merge')}
              class="rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
            >
              Merge (m)
            </button>
          {/if}
          <button
            type="button"
            data-action-btn="delete"
            disabled={submittingDecision || Boolean(card.active_dagu_run_id)}
            title={card.active_dagu_run_id
              ? 'Park active run before deleting'
              : 'Delete card permanently (Del)'}
            onclick={() => (activeModalKind = 'delete')}
            class="rounded-md border border-rose-500/45 bg-rose-500/10 px-2.5 py-1 text-xs font-medium text-rose-700 hover:bg-rose-500/20 disabled:opacity-45 dark:text-rose-200"
          >
            Delete (Del)
          </button>
        </div>

        <!-- Right Cluster: Park (p), Replan (r), Primary Approve/Ship/Restore (a) -->
        {#if !isShippedStage}
          <div class="flex flex-wrap items-center gap-1.5">
            {#if !isParkedStage}
              <button
                type="button"
                data-action-btn="park"
                disabled={submittingDecision}
                onclick={() => (activeModalKind = 'park')}
                class="rounded-md border border-amber-500/55 bg-amber-500/15 px-2.5 py-1 text-xs font-semibold text-amber-800 hover:bg-amber-500/25 disabled:opacity-45 dark:text-amber-200"
              >
                Park (p)
              </button>
            {/if}

            {#if replanAllowed}
              <button
                type="button"
                data-action-btn="replan"
                disabled={submittingDecision}
                onclick={() => (activeModalKind = 'replan')}
                class="rounded-md border border-rose-500/55 bg-rose-500/15 px-2.5 py-1 text-xs font-semibold text-rose-700 hover:bg-rose-500/25 disabled:opacity-45 dark:text-rose-200"
              >
                Replan (r)
              </button>
            {/if}

            {#if isReviewStage}
              <button
                type="button"
                data-action-btn="ship"
                disabled={submittingDecision}
                onclick={() => (activeModalKind = 'ship')}
                class="rounded-md bg-emerald-600 px-3 py-1 text-xs font-semibold text-white hover:bg-emerald-500 disabled:opacity-45"
              >
                ✓ Ship (a)
              </button>
            {:else if isPlanStage}
              <button
                type="button"
                data-action-btn="approve-plan"
                disabled={submittingDecision}
                onclick={() => void executePrimaryApprove()}
                class="rounded-md bg-emerald-600 px-3 py-1 text-xs font-semibold text-white hover:bg-emerald-500 disabled:opacity-45"
              >
                ✓ Approve Plan (a)
              </button>
            {:else if isIdeasStage}
              <button
                type="button"
                data-action-btn="promote"
                disabled={submittingDecision}
                onclick={() => void executePrimaryApprove()}
                class="rounded-md bg-sky-600 px-3 py-1 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-45"
              >
                Promote (a)
              </button>
            {:else if isParkedStage}
              <button
                type="button"
                data-action-btn="resume"
                disabled={submittingDecision}
                onclick={() => void executePrimaryApprove()}
                class="rounded-md bg-sky-600 px-3 py-1 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-45"
              >
                {isObsoleteParked ? '↺ Restore (a)' : 'Resume (a)'}
              </button>
            {:else if isApprovedToShipStage}
              <span class="rounded-md border border-emerald-500/40 bg-emerald-500/15 px-2.5 py-1 text-[11px] font-semibold text-emerald-700 dark:text-emerald-200">
                Queued to Ship
              </span>
            {/if}
          </div>
        {/if}
      </div>
    </div>

    <BoardActionModal
      open={activeModalKind !== null}
      kind={activeModalKind}
      {card}
      {allCards}
      busy={submittingDecision}
      onClose={() => (activeModalKind = null)}
      onConfirmReplan={handleModalReplan}
      onConfirmPark={handleModalPark}
      onConfirmShip={handleModalShip}
      onConfirmDeny={handleModalDeny}
      onConfirmDelete={handleModalDelete}
      onConfirmMerge={handleModalMerge}
      onConfirmEdit={handleModalEdit}
    />
  {/if}
</div>
