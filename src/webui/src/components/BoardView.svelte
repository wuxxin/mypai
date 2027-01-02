<script lang="ts">
  import { untrack } from 'svelte';
  import {
    BOARD_INSPECTOR_TABS,
    canReplanCard,
    formatCompactWip,
    formatStageRouteSummary,
    getCardApplicabilityBadge,
    getCardFailureBadge,
    getCardWaitBadge,
    groupCardsForPipeline,
    isObsoleteParkedCard,
    resolveCardColumn,
    type BoardInspectorTab,
    type BoardPipelineGroupKey,
  } from '../lib/board';
  import {
    CALIBRATION_OUTCOMES,
    OUTCOME_LABELS,
    PHASE14_FLIP_MIN_PRECISION,
    PHASE14_FLIP_MIN_SAMPLES,
    summarizeCalibration,
  } from '../lib/calibration';
  import { clockStore } from '../lib/clock.svelte';
  import { fmtDuration, fmtRelativeTime } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type {
    BoardCard,
    BoardCardDetailResponse,
    BoardParkReason,
    BoardPrivacyScope,
    BoardRiskLevel,
  } from '../lib/types';
  import BoardActionModal, { type BoardActionModalKind } from './BoardActionModal.svelte';
  import BoardInspectorPane from './BoardInspectorPane.svelte';
  import Modal from './Modal.svelte';

  export type BoardSortMode = 'priority' | 'newest' | 'updated';

  interface Props {
    wide?: boolean;
    halfPane?: 'left' | 'right';
    onHalfPaneChange?: (pane: 'left' | 'right') => void;
    inspectorFullscreen?: boolean;
    onInspectorFullscreenChange?: (open: boolean) => void;
    onDiscussItem?: (ctx: { kind: string; id: string; title: string; summary?: string }) => void;
    initialCards?: BoardCard[];
    initialCollapsedCols?: string[];
    initialSearch?: string;
    initialSort?: BoardSortMode;
    initialScope?: 'all' | BoardPrivacyScope;
    initialSubTab?: 'queue' | 'calibration';
    initialSelectedCardId?: string | null;
    initialDetail?: BoardCardDetailResponse | null;
    initialInspectorTab?: BoardInspectorTab;
  }

  let {
    wide = true,
    halfPane: halfPaneProp,
    onHalfPaneChange,
    inspectorFullscreen: fullscreenProp,
    onInspectorFullscreenChange,
    onDiscussItem,
    initialCards,
    initialCollapsedCols,
    initialSearch,
    initialSort,
    initialScope,
    initialSubTab = 'queue',
    initialSelectedCardId = null,
    initialDetail = null,
    initialInspectorTab,
  }: Props = $props();

  let subTab = $state<'queue' | 'calibration'>(untrack(() => initialSubTab));
  let searchQuery = $state<string>(untrack(() => initialSearch ?? ''));
  let sortMode = $state<BoardSortMode>(untrack(() => initialSort ?? 'priority'));
  let scopeFilter = $state<'all' | BoardPrivacyScope>(untrack(() => initialScope ?? 'all'));
  let showNewCardModal = $state<boolean>(false);
  let parkedExpanded = $state<boolean>(true);
  let shippedExpanded = $state<boolean>(false);
  let collapsedGroups = $state<Set<BoardPipelineGroupKey>>(
    untrack(() => new Set((initialCollapsedCols ?? []) as BoardPipelineGroupKey[])),
  );
  let internalHalfPane = $state<'left' | 'right'>('left');
  let internalFullscreen = $state<boolean>(false);
  let inspectorTab = $state<BoardInspectorTab | undefined>(untrack(() => initialInspectorTab));
  let selectedIdLocal = $state<string | null>(untrack(() => initialSelectedCardId));
  let preSearchSelectedId = $state<string | null>(null);
  let reordering = $state<boolean>(false);
  let busyCardId = $state<string | null>(null);
  let searchInputEl = $state<HTMLInputElement | null>(null);
  let boardModalKind = $state<BoardActionModalKind>(null);
  let pendingConfirm = $state<{
    cardId: string;
    action: 'ship' | 'park';
    parkReason: BoardParkReason;
  } | null>(null);

  // New card form state
  let newTitle = $state<string>('');
  let newDescription = $state<string>('');
  let newScope = $state<BoardPrivacyScope>('private_required');
  let newStatus = $state<'ideas' | 'backlog'>('backlog');
  let newRisk = $state<BoardRiskLevel>('low');
  let newRepoPath = $state<string>('');
  let creating = $state<boolean>(false);

  const nowMs = $derived(clockStore.nowMs);
  const activeHalfPane = $derived<'left' | 'right'>(halfPaneProp ?? internalHalfPane);
  const isFullscreen = $derived<boolean>(fullscreenProp ?? internalFullscreen);
  const cards = $derived(initialCards ?? appStore.overview?.board?.cards ?? []);
  const wip = $derived(appStore.overview?.board?.wip ?? {});
  const wipPill = $derived(formatCompactWip(wip));
  const normalizedQuery = $derived(searchQuery.trim().toLowerCase());

  const pipeline = $derived(
    groupCardsForPipeline(cards, {
      scopeFilter,
      searchQuery,
      sortMode,
    }),
  );

  const canReorderBacklog = $derived(
    !normalizedQuery && scopeFilter === 'all' && sortMode === 'priority',
  );

  const visibleOrder = $derived<BoardCard[]>([
    ...pipeline.needs_you,
    ...pipeline.in_flight,
    ...pipeline.backlog,
    ...pipeline.ideas,
    ...(parkedExpanded ? pipeline.parked : []),
    ...(shippedExpanded ? pipeline.shipped : []),
  ]);

  const effectiveSelectedId = $derived.by<string | null>(() => {
    const candidate = selectedIdLocal ?? appStore.selectedBoardCardId;
    if (candidate && cards.some((c) => c.id === candidate)) return candidate;
    return visibleOrder[0]?.id ?? cards[0]?.id ?? null;
  });

  const selectedCard = $derived<BoardCard | null>(
    effectiveSelectedId ? (cards.find((c) => c.id === effectiveSelectedId) ?? null) : null,
  );

  const cardWaitMap = $derived(
    Object.fromEntries(cards.map((card) => [card.id, getCardWaitBadge(card, nowMs)])),
  );
  const cardFailureMap = $derived(
    Object.fromEntries(cards.map((card) => [card.id, getCardFailureBadge(card, { nowMs })])),
  );

  const needsYouRows = $derived(
    pipeline.needs_you.map((card) => ({
      card,
      isReview: resolveCardColumn(card) === 'review',
      isSelected: effectiveSelectedId === card.id,
      wait: cardWaitMap[card.id],
      fail: cardFailureMap[card.id],
      applicability: getCardApplicabilityBadge(card),
    })),
  );
  const inFlightRows = $derived(
    pipeline.in_flight.map((card) => ({
      card,
      isSelected: effectiveSelectedId === card.id,
    })),
  );
  const backlogRows = $derived(
    pipeline.backlog.map((card, idx) => ({
      card,
      idx,
      isSelected: effectiveSelectedId === card.id,
    })),
  );
  const ideasRows = $derived(
    pipeline.ideas.map((card) => ({
      card,
      isSelected: effectiveSelectedId === card.id,
    })),
  );
  const parkedRows = $derived(
    pipeline.parked.map((card) => ({
      card,
      isSelected: effectiveSelectedId === card.id,
    })),
  );
  const shippedRows = $derived(
    pipeline.shipped.map((card) => ({
      card,
      isSelected: effectiveSelectedId === card.id,
    })),
  );

  // Calibration data (50/50 split sub-mode)
  const calData = $derived(appStore.calibration);
  const calSummary = $derived(summarizeCalibration(calData));

  $effect(() => {
    if (!initialDetail && effectiveSelectedId && effectiveSelectedId !== appStore.selectedBoardCardId) {
      if (!initialCards) {
        void appStore.openBoardCard(effectiveSelectedId);
      }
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

  function toggleGroup(key: BoardPipelineGroupKey): void {
    const next = new Set(collapsedGroups);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    collapsedGroups = next;
  }

  function handleTabChange(next: BoardInspectorTab): void {
    inspectorTab = next;
    appStore.setRememberedBoardTab(next);
  }

  function selectCard(card: BoardCard, tab?: BoardInspectorTab): void {
    selectedIdLocal = card.id;
    // Remember Principal's selected sub-tab across cards; only adopt caller tab if none remembered yet.
    const remembered = appStore.rememberedBoardTab;
    if (tab && !remembered) {
      inspectorTab = tab;
    } else if (remembered) {
      inspectorTab = remembered;
    }
    if (!initialCards) {
      void appStore.openBoardCard(card.id);
    }
    if (!wide) {
      setHalfPane('right');
    }
  }

  function handleDiscussCard(card: BoardCard): void {
    if (onDiscussItem) {
      onDiscussItem({
        kind: 'board_card',
        id: card.short_id,
        title: card.title,
        summary: card.description,
      });
      return;
    }
    appStore.setReplyInform({
      inform_id: card.short_id,
      title: `${card.short_id} · ${card.title}`,
      body: card.description,
    });
  }

  function formatElapsedSince(iso: string | null | undefined): string {
    if (!iso) return '0s';
    const ts = Date.parse(iso);
    if (Number.isNaN(ts)) return '—';
    const secs = Math.max(0, (nowMs - ts) / 1000);
    return fmtDuration(secs);
  }

  async function runQuickPromote(cardId: string): Promise<void> {
    if (busyCardId) return;
    busyCardId = cardId;
    try {
      await appStore.promoteCard(cardId);
    } finally {
      busyCardId = null;
    }
  }

  async function runQuickApprovePlan(cardId: string): Promise<void> {
    if (busyCardId) return;
    busyCardId = cardId;
    try {
      await appStore.approveCardPlan(cardId);
    } finally {
      busyCardId = null;
    }
  }

  async function runQuickResume(cardId: string): Promise<void> {
    if (busyCardId) return;
    busyCardId = cardId;
    try {
      await appStore.resumeCard(cardId);
    } finally {
      busyCardId = null;
    }
  }

  function requestConfirm(cardId: string, action: 'ship' | 'park', status: string): void {
    const defaultReason: BoardParkReason =
      status === 'review' ? 'paused-in-review' : status === 'ideas' ? 'someday' : 'blocked';
    pendingConfirm = { cardId, action, parkReason: defaultReason };
  }

  async function runConfirmedAction(): Promise<void> {
    const act = pendingConfirm;
    if (!act || busyCardId) return;
    busyCardId = act.cardId;
    pendingConfirm = null;
    try {
      if (act.action === 'ship') {
        await appStore.shipCard(act.cardId);
      } else {
        await appStore.parkCard(act.cardId, act.parkReason);
      }
    } finally {
      busyCardId = null;
    }
  }

  async function moveBacklogCard(index: number, delta: -1 | 1): Promise<void> {
    if (!canReorderBacklog || reordering) return;
    const list = pipeline.backlog;
    const targetIdx = index + delta;
    if (targetIdx < 0 || targetIdx >= list.length) return;
    const orderedIds = list.map((c) => c.id);
    const tmp = orderedIds[index];
    orderedIds[index] = orderedIds[targetIdx];
    orderedIds[targetIdx] = tmp;

    reordering = true;
    try {
      await appStore.reorderBacklog(orderedIds);
    } finally {
      reordering = false;
    }
  }

  async function submitNewCard(ev: Event): Promise<void> {
    ev.preventDefault();
    if (!newTitle.trim() || !newDescription.trim()) {
      appStore.pushToast('Title and description are required', 'warn');
      return;
    }
    creating = true;
    try {
      const ok = await appStore.createCard({
        title: newTitle.trim(),
        description: newDescription.trim(),
        privacy_scope: newScope,
        status: newStatus,
        risk_level: newRisk,
        repo_path: newRepoPath.trim() || null,
      });
      if (ok) {
        newTitle = '';
        newDescription = '';
        newRepoPath = '';
        showNewCardModal = false;
      }
    } finally {
      creating = false;
    }
  }

  function isEditableElement(target: EventTarget | null): boolean {
    if (!(target instanceof HTMLElement)) return false;
    const tag = target.tagName;
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable;
  }

  function focusBoardSearch(): void {
    preSearchSelectedId = effectiveSelectedId;
    searchInputEl?.focus();
    searchInputEl?.select();
  }

  function exitBoardSearch(restorePrevious: boolean): void {
    searchInputEl?.blur();
    const targetId =
      restorePrevious &&
      preSearchSelectedId &&
      visibleOrder.some((c) => c.id === preSearchSelectedId)
        ? preSearchSelectedId
        : effectiveSelectedId && visibleOrder.some((c) => c.id === effectiveSelectedId)
          ? effectiveSelectedId
          : (visibleOrder[0]?.id ?? null);
    if (targetId) {
      const found = visibleOrder.find((c) => c.id === targetId);
      if (found) selectCard(found);
      if (typeof document !== 'undefined') {
        const el = document.querySelector(`[data-board-card-id="${targetId}"]`);
        if (el instanceof HTMLElement) {
          el.scrollIntoView({ block: 'nearest' });
        }
      }
    }
  }

  function handleSearchKeydown(ev: KeyboardEvent): void {
    const isEnter =
      ev.key === 'Enter' ||
      ev.key === 'Return' ||
      ev.code === 'Enter' ||
      ev.code === 'NumpadEnter' ||
      ev.keyCode === 13;
    if (isEnter) {
      ev.preventDefault();
      ev.stopPropagation();
      exitBoardSearch(true);
      return;
    }
    if (ev.key === 'Escape') {
      ev.preventDefault();
      ev.stopPropagation();
      if (searchQuery.trim().length > 0) {
        searchQuery = '';
      } else {
        exitBoardSearch(true);
      }
    }
  }

  function handleWindowKeydown(ev: KeyboardEvent): void {
    // Only process Board single-key chords when Board row is active (or in standalone test renders)
    if (appStore.hotkeysModalOpen || boardModalKind !== null) return;
    if (typeof window !== 'undefined' && appStore.activeView !== 'board' && !initialCards) return;

    if (ev.key === 'Escape') {
      if (showNewCardModal) {
        showNewCardModal = false;
        return;
      }
      if (pendingConfirm) {
        pendingConfirm = null;
        return;
      }
      if (searchQuery.trim().length > 0) {
        searchQuery = '';
        return;
      }
      if (isFullscreen) {
        setFullscreen(false);
        return;
      }
      if (!wide && activeHalfPane === 'right') {
        setHalfPane('left');
      }
      return;
    }

    if (isEditableElement(ev.target) || ev.altKey || ev.ctrlKey || ev.metaKey || subTab !== 'queue') {
      return;
    }

    if (ev.key === '/') {
      ev.preventDefault();
      focusBoardSearch();
      return;
    }

    const key = ev.key.toLowerCase();
    // Remembered sub-tabs 1..4 (1 Overview · 2 Plan · 3 Evidence & Diff · 4 Activity)
    const tabIdx = ['1', '2', '3', '4'].indexOf(ev.key);
    if (tabIdx >= 0 && selectedCard && BOARD_INSPECTOR_TABS[tabIdx]) {
      ev.preventDefault();
      handleTabChange(BOARD_INSPECTOR_TABS[tabIdx].key);
      return;
    }

    // Focus Halo vertical movement: ↑/↓ + w/s + j/k
    if (key === 'w' || key === 'k' || ev.key === 'ArrowUp') {
      if (visibleOrder.length === 0) return;
      ev.preventDefault();
      const idx = visibleOrder.findIndex((c) => c.id === effectiveSelectedId);
      const next = visibleOrder[Math.max(0, (idx <= 0 ? 1 : idx) - 1)];
      if (next) {
        selectCard(next);
        if (typeof document !== 'undefined') {
          document.querySelector(`[data-board-card-id="${next.id}"]`)?.scrollIntoView({ block: 'nearest' });
        }
      }
    } else if (key === 's' || key === 'j' || ev.key === 'ArrowDown') {
      if (visibleOrder.length === 0) return;
      ev.preventDefault();
      const idx = visibleOrder.findIndex((c) => c.id === effectiveSelectedId);
      const next = visibleOrder[Math.min(visibleOrder.length - 1, idx + 1)];
      if (next) {
        selectCard(next);
        if (typeof document !== 'undefined') {
          document.querySelector(`[data-board-card-id="${next.id}"]`)?.scrollIntoView({ block: 'nearest' });
        }
      }
    } else if (key === 'v' && ev.shiftKey) {
      ev.preventDefault();
      void appStore.verifyAllCards();
    } else if (key === 'v' && !ev.shiftKey && selectedCard) {
      ev.preventDefault();
      void appStore.verifyCardApplicable(selectedCard.id);
    } else if (key === 'm' && !ev.shiftKey && selectedCard) {
      ev.preventDefault();
      boardModalKind = 'merge';
    } else if (key === 'r' && !ev.shiftKey && selectedCard && canReplanCard(selectedCard)) {
      ev.preventDefault();
      boardModalKind = 'replan';
    } else if (key === 'p' && !ev.shiftKey && selectedCard) {
      ev.preventDefault();
      if (selectedCard.status === 'parked') {
        void runQuickResume(selectedCard.id);
      } else {
        boardModalKind = 'park';
      }
    } else if (key === 'x' && !ev.shiftKey && selectedCard) {
      ev.preventDefault();
      boardModalKind = 'deny';
    } else if (ev.key === 'Delete' && !ev.shiftKey && selectedCard) {
      ev.preventDefault();
      boardModalKind = 'delete';
    } else if (key === 'd' && !ev.shiftKey && selectedCard) {
      ev.preventDefault();
      handleDiscussCard(selectedCard);
    } else if (key === 'e' && !ev.shiftKey && selectedCard) {
      ev.preventDefault();
      if (!wide && activeHalfPane === 'left') {
        setHalfPane('right');
      } else {
        boardModalKind = 'edit';
      }
    } else if (ev.key === 'Enter' && selectedCard && !wide && activeHalfPane === 'left') {
      ev.preventDefault();
      setHalfPane('right');
    } else if (key === 'a' && !ev.shiftKey && selectedCard) {
      const col = resolveCardColumn(selectedCard);
      if (col === 'needs_plan_approval') {
        ev.preventDefault();
        void runQuickApprovePlan(selectedCard.id);
      } else if (col === 'review') {
        ev.preventDefault();
        boardModalKind = 'ship';
      } else if (col === 'ideas') {
        ev.preventDefault();
        void runQuickPromote(selectedCard.id);
      } else if (col === 'parked') {
        ev.preventDefault();
        void runQuickResume(selectedCard.id);
      }
    }
  }

  function cellHeatClass(count: number, maxCell: number, isAligned: boolean): string {
    if (count === 0) return 'text-slate-400 dark:text-slate-600';
    const ratio = maxCell > 0 ? count / maxCell : 0;
    if (isAligned) {
      return ratio > 0.5
        ? 'bg-emerald-500/20 font-semibold text-emerald-900 dark:text-emerald-100'
        : 'bg-emerald-500/10 font-medium text-emerald-800 dark:text-emerald-200';
    }
    return ratio > 0.5
      ? 'bg-amber-500/20 font-semibold text-amber-900 dark:text-amber-100'
      : 'bg-amber-500/10 font-medium text-amber-800 dark:text-amber-200';
  }

  function verdictTone(verdict: string): string {
    if (verdict === 'approve') {
      return 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
    }
    if (verdict === 'revise') {
      return 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200';
    }
    return 'border-amber-500/40 bg-amber-500/15 text-amber-800 dark:text-amber-200';
  }

  const showLeftPane = $derived(!isFullscreen && (wide || activeHalfPane === 'left'));
  const showRightPane = $derived(isFullscreen || wide || activeHalfPane === 'right');
</script>

<svelte:window onkeydown={handleWindowKeydown} />

<section
  data-testid="board-5050-view"
  class="flex h-full min-h-0 flex-col gap-2 overflow-hidden"
>
  {#if subTab === 'calibration'}
    <!-- Calibration 50/50 Sub-Mode -->
    <div
      class="grid min-h-0 flex-1 gap-2.5 overflow-hidden {wide ? 'grid-cols-2' : 'grid-cols-1'}"
    >
      <!-- Left 50%: KPIs & Verdict Agreement Matrix -->
      {#if wide || activeHalfPane === 'left'}
        <div class="flex min-h-0 flex-col overflow-hidden rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/85">
          <div class="flex shrink-0 items-center justify-between gap-2 border-b border-slate-200 px-3 py-2 dark:border-slate-800">
            <div class="flex items-center gap-2">
              <button
                type="button"
                onclick={() => (subTab = 'queue')}
                class="rounded-md border border-slate-300 bg-slate-50 px-2 py-0.5 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
              >
                ← Pipeline
              </button>
              <span class="text-xs font-semibold text-slate-900 dark:text-slate-100">
                Validity Calibration
              </span>
              {#if calData?.auto_approve_low_risk}
                <span class="rounded-full border border-emerald-500/50 bg-emerald-500/15 px-2 py-0.5 text-[10px] font-semibold text-emerald-700 dark:text-emerald-200">
                  Auto-Approve ON
                </span>
              {:else}
                <span class="rounded-full border border-amber-500/40 bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-800 dark:text-amber-200">
                  Shadow Mode
                </span>
              {/if}
            </div>
            <div class="flex items-center gap-1.5">
              {#if !wide}
                <button
                  type="button"
                  onclick={() => setHalfPane('right')}
                  class="rounded-md border border-sky-500/45 bg-sky-500/10 px-2 py-0.5 text-[11px] font-medium text-sky-700 dark:text-sky-200"
                >
                  Verdicts ▸
                </button>
              {/if}
              <button
                type="button"
                onclick={() => void appStore.refreshCalibration()}
                class="rounded-md border border-slate-300 bg-white px-2 py-0.5 text-[11px] text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
              >
                {appStore.calibrationLoading ? '…' : '↻'}
              </button>
            </div>
          </div>

          <div class="thin-scroll min-h-0 flex-1 space-y-3 overflow-y-auto p-3">
            <div class="grid grid-cols-2 gap-2">
              <div class="rounded-lg border border-slate-200 bg-slate-50/80 p-2.5 dark:border-slate-800 dark:bg-slate-950/60">
                <div class="text-[10px] font-semibold text-slate-500 uppercase">Evaluated</div>
                <div class="mt-0.5 font-mono text-lg font-semibold text-slate-900 dark:text-slate-100">
                  {calData?.totals.evaluated ?? 0}
                </div>
                <div class="text-[10px] text-slate-500">
                  {calData?.totals.decided ?? 0} decided · {calData?.totals.undecided ?? 0} pending
                </div>
              </div>

              <div class="rounded-lg border border-emerald-500/35 bg-emerald-500/5 p-2.5 dark:bg-emerald-950/20">
                <div class="text-[10px] font-semibold text-emerald-700 uppercase dark:text-emerald-300">
                  Low-Risk Precision
                </div>
                <div class="mt-0.5 font-mono text-lg font-semibold text-emerald-700 dark:text-emerald-300">
                  {calSummary.lowRiskPrecisionPct !== null ? `${calSummary.lowRiskPrecisionPct}%` : '—'}
                </div>
                <div class="text-[10px] text-slate-500">
                  {calData?.low_risk_approve.shipped ?? 0} shipped / {calData?.low_risk_approve.overridden ?? 0} overridden
                </div>
              </div>

              <div class="rounded-lg border border-slate-200 bg-slate-50/80 p-2.5 dark:border-slate-800 dark:bg-slate-950/60">
                <div class="text-[10px] font-semibold text-slate-500 uppercase">Auto-Approved</div>
                <div class="mt-0.5 font-mono text-lg font-semibold text-sky-700 dark:text-sky-300">
                  {calData?.totals.auto_approved ?? 0}
                </div>
                <div class="text-[10px] text-slate-500">
                  {calData?.low_risk_approve.total ?? 0} low-risk approve
                </div>
              </div>

              <div class="rounded-lg border border-slate-200 bg-slate-50/80 p-2.5 dark:border-slate-800 dark:bg-slate-950/60">
                <div class="text-[10px] font-semibold text-slate-500 uppercase">Flip Gate</div>
                <div
                  class="mt-1 text-xs font-semibold {calSummary.flipReady
                    ? 'text-emerald-700 dark:text-emerald-300'
                    : 'text-amber-700 dark:text-amber-300'}"
                >
                  {calSummary.flipReady ? 'Ready to Enable' : 'Collecting Data'}
                </div>
                <div class="text-[10px] text-slate-500">
                  ≥{PHASE14_FLIP_MIN_SAMPLES} decided · ≥{Math.round(PHASE14_FLIP_MIN_PRECISION * 100)}%
                </div>
              </div>
            </div>

            <div class="overflow-hidden rounded-lg border border-slate-200 dark:border-slate-800">
              <div class="border-b border-slate-200 bg-slate-50 px-3 py-1.5 text-[11px] font-semibold text-slate-700 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-300">
                Verdict × Principal Outcome Matrix
              </div>
              <table class="w-full text-left text-xs">
                <thead class="border-b border-slate-200 bg-slate-50/60 text-[10px] text-slate-500 dark:border-slate-800 dark:bg-slate-950/40">
                  <tr>
                    <th class="px-2.5 py-1.5">Verdict</th>
                    {#each CALIBRATION_OUTCOMES as outcome (outcome)}
                      <th class="px-2 py-1.5 text-right">{OUTCOME_LABELS[outcome]}</th>
                    {/each}
                    <th class="px-2.5 py-1.5 text-right">Total</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-slate-200 dark:divide-slate-800/70">
                  {#each calSummary.rows as row (row.verdict)}
                    <tr>
                      <td class="px-2.5 py-1.5">
                        <span class="rounded-full border px-1.5 py-0.2 text-[10px] font-medium {verdictTone(row.verdict)}">
                          {row.label}
                        </span>
                      </td>
                      {#each CALIBRATION_OUTCOMES as outcome (outcome)}
                        <td
                          class="px-2 py-1.5 text-right font-mono text-[11px] {cellHeatClass(
                            row.counts[outcome],
                            calSummary.maxCell,
                            (row.verdict === 'approve' && outcome === 'shipped') ||
                              (row.verdict === 'revise' && outcome !== 'shipped'),
                          )}"
                        >
                          {row.counts[outcome]}
                        </td>
                      {/each}
                      <td class="px-2.5 py-1.5 text-right font-mono text-[11px] font-semibold">
                        {row.total}
                      </td>
                    </tr>
                  {/each}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      {/if}

      <!-- Right 50%: Per-Card Verdict Audit Rows -->
      {#if wide || activeHalfPane === 'right'}
        <div class="flex min-h-0 flex-col overflow-hidden rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/85">
          <div class="flex shrink-0 items-center justify-between gap-2 border-b border-slate-200 px-3 py-2 dark:border-slate-800">
            <div class="flex items-center gap-2">
              {#if !wide}
                <button
                  type="button"
                  onclick={() => setHalfPane('left')}
                  class="rounded-md border border-slate-300 bg-slate-50 px-2 py-0.5 text-[11px] font-medium text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
                >
                  ← Matrix
                </button>
              {/if}
              <span class="text-xs font-semibold text-slate-900 dark:text-slate-100">
                Verdict Audit Rows ({calData?.recent.length ?? 0})
              </span>
            </div>
          </div>

          <div class="thin-scroll min-h-0 flex-1 overflow-y-auto p-2.5">
            {#if !calData || calData.recent.length === 0}
              <p class="py-10 text-center text-xs text-slate-500 dark:text-slate-400">
                No evaluated evidence packs recorded yet.
              </p>
            {:else}
              <div class="space-y-1.5">
                {#each calData.recent as entry (entry.pack_id)}
                  <button
                    type="button"
                    onclick={() => {
                      subTab = 'queue';
                      selectedIdLocal = entry.card_id;
                      void appStore.openBoardCard(entry.card_id);
                    }}
                    class="flex w-full items-center justify-between gap-2 rounded-lg border border-slate-200 bg-slate-50/70 px-3 py-2 text-left text-xs transition hover:border-sky-500/50 dark:border-slate-800 dark:bg-slate-950/60"
                  >
                    <div class="min-w-0">
                      <div class="flex items-center gap-1.5">
                        <code class="font-mono text-[11px] font-semibold text-sky-700 dark:text-sky-300">
                          {entry.card_short_id}
                        </code>
                        <span class="truncate font-medium text-slate-900 dark:text-slate-100">
                          {entry.title}
                        </span>
                      </div>
                      <div class="mt-0.5 flex items-center gap-1.5 text-[10px] text-slate-500">
                        <span class="font-mono">{entry.pack_short_id}</span>
                        <span>· {entry.confidence}</span>
                        <span>· {fmtRelativeTime(entry.created_at, nowMs)}</span>
                      </div>
                    </div>
                    <div class="flex shrink-0 items-center gap-1.5">
                      <span class="rounded-full border px-2 py-0.5 text-[10px] font-semibold {verdictTone(entry.verdict)}">
                        {entry.verdict}
                      </span>
                      <span class="rounded-full border border-slate-300 bg-white px-2 py-0.5 text-[10px] text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300">
                        {entry.principal_outcome ?? 'pending'}
                      </span>
                    </div>
                  </button>
                {/each}
              </div>
            {/if}
          </div>
        </div>
      {/if}
    </div>
  {:else}
    <!-- Primary 50/50 Split: Left Pipeline Queue | Right Live Card Inspector -->
    <div
      class="grid min-h-0 flex-1 gap-2.5 overflow-hidden {wide && !isFullscreen
        ? 'grid-cols-2'
        : 'grid-cols-1'}"
    >
      {#if showLeftPane}
        <div
          data-testid="board-pipeline-queue"
          class="ui-panel flex min-h-0 flex-col overflow-hidden"
        >
          <!-- Slim 1-Row Inline Toolbar (Zero Top Page Banner) -->
          <div class="flex shrink-0 flex-wrap items-center gap-1.5 border-b border-[var(--border-hairline)] px-2.5 py-2">
            <div class="relative min-w-[96px] flex-1">
              <input
                bind:this={searchInputEl}
                type="search"
                aria-label="Search board cards"
                bind:value={searchQuery}
                onfocus={() => {
                  preSearchSelectedId = effectiveSelectedId;
                }}
                onkeydown={handleSearchKeydown}
                placeholder="Search (/)…"
                class="w-full rounded-md border border-[var(--border-subtle)] bg-[var(--surface-canvas)] py-1 pr-6 pl-2 text-xs text-[var(--text-primary)] placeholder:text-[var(--text-muted)] focus:border-[var(--accent-border)] focus:outline-none"
              />
              {#if searchQuery}
                <button
                  type="button"
                  onclick={() => (searchQuery = '')}
                  aria-label="Clear search"
                  class="absolute top-1/2 right-1.5 -translate-y-1/2 text-[11px] text-slate-500 hover:text-slate-900 dark:hover:text-white"
                >
                  ✕
                </button>
              {/if}
            </div>

            <!-- All | Priv | Hyb Scope Toggle -->
            <div
              role="group"
              aria-label="Filter by privacy scope"
              class="inline-flex rounded-md border border-slate-200 bg-slate-100 p-0.5 text-[11px] dark:border-slate-800 dark:bg-slate-950"
            >
              {#each [
                { key: 'all', label: 'All' },
                { key: 'private_required', label: 'Priv' },
                { key: 'non_private', label: 'Hyb' },
              ] as const as opt (opt.key)}
                <button
                  type="button"
                  onclick={() => (scopeFilter = opt.key)}
                  aria-pressed={scopeFilter === opt.key}
                  class="rounded px-1.5 py-0.5 font-medium transition {scopeFilter === opt.key
                    ? 'bg-sky-600 text-white'
                    : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
                >
                  {opt.label}
                </button>
              {/each}
            </div>

            <!-- Compact Sort Selector -->
            <select
              aria-label="Sort board cards"
              bind:value={sortMode}
              class="rounded-md border border-slate-300 bg-white px-1.5 py-1 text-[11px] text-slate-700 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200"
            >
              <option value="priority">Priority</option>
              <option value="newest">Newest</option>
              <option value="updated">Updated</option>
            </select>

            <!-- Always-Visible WIP Pill -->
            <span
              data-testid="board-wip-pill"
              title="Local & Cloud Work-In-Progress slots"
              class="rounded-md border border-[var(--border-hairline)] bg-[var(--surface-canvas)] px-1.5 py-1 font-mono text-[10px] font-medium tabular-nums text-[var(--text-muted)]"
            >
              {wipPill}
            </span>

            <button
              type="button"
              data-testid="board-verify-all-btn"
              disabled={appStore.boardVerifyAllBusy}
              onclick={() => void appStore.verifyAllCards()}
              title="Verify all backlog & ideas cards against HEAD (Shift+V)"
              class="rounded-md border border-[var(--ok-border)] bg-[var(--ok-surface)] px-1.5 py-1 text-[11px] font-semibold text-[var(--tone-ok)] hover:opacity-90 disabled:opacity-50"
            >
              {appStore.boardVerifyAllBusy ? 'Verifying…' : '✓ Verify'}
            </button>

            <button
              type="button"
              data-testid="board-dedup-merge-btn"
              onclick={() => {
                if (selectedCard) boardModalKind = 'merge';
              }}
              title="Open Target vs Source Merge Modal (m)"
              class="rounded-md border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-1.5 py-1 text-[11px] font-medium text-[var(--text-primary)] hover:border-[var(--border-strong)]"
            >
              ⇄ Merge
            </button>

            <button
              type="button"
              onclick={() => {
                subTab = 'calibration';
                void appStore.refreshCalibration();
              }}
              class="rounded-md border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-1.5 py-1 text-[11px] font-medium text-[var(--text-primary)] hover:border-[var(--border-strong)]"
            >
              Calib
            </button>

            <button
              type="button"
              onclick={() => (showNewCardModal = true)}
              class="rounded-md bg-[var(--accent)] px-2 py-1 text-[11px] font-semibold text-white hover:opacity-90 dark:text-[oklch(0.14_0.015_245)]"
            >
              + New
            </button>
          </div>

          <!-- Urgency-Ordered Vertical Pipeline Groups (Zero Horizontal Scroll) -->
          <div class="thin-scroll min-h-0 flex-1 space-y-2.5 overflow-y-auto p-2.5">
            <!-- 1. NEEDS YOU -->
            <div data-group="needs_you" class="space-y-1.5">
              <button
                type="button"
                onclick={() => toggleGroup('needs_you')}
                aria-expanded={!collapsedGroups.has('needs_you')}
                aria-label="Toggle Needs You group"
                class="flex w-full items-center justify-between px-1 py-0.5 text-left"
              >
                <span class="flex items-center gap-1.5 text-[11px] font-semibold tracking-wider text-amber-700 uppercase dark:text-amber-300">
                  <span>{collapsedGroups.has('needs_you') ? '▸' : '▾'}</span>
                  <span>NEEDS YOU</span>
                  <span class="rounded-full bg-amber-500/20 px-1.5 py-0.2 font-mono text-[10px]">
                    {pipeline.needs_you.length}
                  </span>
                </span>
              </button>

              {#if !collapsedGroups.has('needs_you')}
                {#if pipeline.needs_you.length === 0}
                  <div class="rounded-lg border border-dashed border-slate-200 px-3 py-2 text-[11px] text-slate-500 dark:border-slate-800">
                    Nothing waiting for your decision.
                  </div>
                {:else}
                  {#each needsYouRows as { card, isReview, isSelected, wait, fail, applicability } (card.id)}
                    <div
                      data-board-card-id={card.id}
                      data-focus-halo-item={isSelected ? 'true' : 'false'}
                      class="rounded-lg border px-3 py-2 transition {isSelected
                        ? 'mypai-focus-halo ui-card-selected'
                        : wait?.severity === 'rose'
                          ? 'border-[var(--border-hairline)] bg-[var(--bad-surface)] shadow-[inset_2px_0_0_var(--tone-bad)]'
                          : isReview
                            ? 'border-[var(--border-hairline)] bg-[var(--surface-elevated)] shadow-[inset_2px_0_0_var(--tone-ok)]'
                            : 'border-[var(--border-hairline)] bg-[var(--surface-elevated)] shadow-[inset_2px_0_0_var(--tone-warn)]'}"
                    >
                      <div class="flex items-start justify-between gap-2">
                        <button
                          type="button"
                          onclick={() => selectCard(card, isReview ? 'diff' : 'plan')}
                          class="min-w-0 flex-1 text-left"
                        >
                          <div class="flex flex-wrap items-center gap-1.5">
                            <code class="font-mono text-[11px] font-semibold text-sky-700 dark:text-sky-300">
                              {card.short_id}
                            </code>
                            <span
                              class="rounded border px-1.5 py-0.2 text-[9px] font-semibold uppercase {isReview
                                ? 'border-emerald-500/50 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
                                : 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:text-amber-200'}"
                            >
                              {isReview ? 'VERIFY REVIEW' : 'PLAN REVIEW'}
                            </span>
                            <span
                              class="rounded border px-1.5 py-0.2 text-[9px] font-semibold {card.privacy_scope === 'private_required'
                                ? 'border-sky-500/40 bg-sky-500/10 text-sky-700 dark:text-sky-200'
                                : 'border-violet-500/40 bg-violet-500/10 text-violet-700 dark:text-violet-200'}"
                            >
                              {card.privacy_scope === 'private_required' ? 'PRIVATE' : 'HYBRID'}
                            </span>
                            {#if card.risk_level === 'high'}
                              <span class="rounded bg-rose-500/15 px-1.5 py-0.2 text-[9px] font-semibold text-rose-700 dark:text-rose-200">
                                HIGH
                              </span>
                            {/if}
                            {#if card.revision_count > 0}
                              <span class="rounded bg-amber-500/15 px-1.5 py-0.2 text-[9px] font-semibold text-amber-800 dark:text-amber-200">
                                rev {card.revision_count}
                              </span>
                            {/if}
                            {#if applicability}
                              <span
                                data-applicability-badge={applicability.status}
                                class="rounded border px-1.5 py-0.2 text-[9px] font-semibold {applicability.tone === 'emerald'
                                  ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
                                  : applicability.tone === 'amber'
                                    ? 'border-amber-500/40 bg-amber-500/15 text-amber-800 dark:text-amber-200'
                                    : 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200'}"
                              >
                                {applicability.label}
                              </span>
                            {/if}
                          </div>
                          <div class="mt-1 truncate text-xs font-semibold text-slate-900 dark:text-slate-100">
                            {card.title}
                          </div>
                          <div class="mt-0.5 flex flex-wrap items-center gap-2 text-[10px] text-slate-500 dark:text-slate-400">
                            <span class="font-mono">{formatStageRouteSummary(card)}</span>
                            <span>· {fmtRelativeTime(card.updated_at, nowMs)}</span>
                            {#if wait?.severity === 'rose'}
                              <span class="font-semibold text-rose-700 dark:text-rose-300">· {wait.label}</span>
                            {/if}
                          </div>
                          {#if fail}
                            <div class="mt-1 truncate font-mono text-[10px] text-rose-700 dark:text-rose-300">
                              {fail.label} ({fail.attemptText}){fail.snippet ? ` · ${fail.snippet}` : ''}
                            </div>
                          {/if}
                        </button>

                        <div class="flex shrink-0 items-center gap-1">
                          {#if pendingConfirm && pendingConfirm.cardId === card.id}
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => void runConfirmedAction()}
                              class="rounded bg-emerald-600 px-2 py-0.5 text-[10px] font-semibold text-white hover:bg-emerald-500"
                            >
                              Confirm
                            </button>
                            <button
                              type="button"
                              onclick={() => (pendingConfirm = null)}
                              class="rounded border border-slate-300 px-1.5 py-0.5 text-[10px] text-slate-600 dark:border-slate-700 dark:text-slate-300"
                            >
                              Cancel
                            </button>
                          {:else if isReview}
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => requestConfirm(card.id, 'ship', card.status)}
                              class="rounded border border-emerald-500/50 bg-emerald-500/15 px-2 py-0.5 text-[10px] font-semibold text-emerald-700 hover:bg-emerald-500/25 dark:text-emerald-200"
                            >
                              Ship
                            </button>
                            <button
                              type="button"
                              onclick={() => selectCard(card, 'diff')}
                              class="rounded border border-sky-500/50 bg-sky-600 px-2 py-0.5 text-[10px] font-semibold text-white hover:bg-sky-500"
                            >
                              Inspect ▸
                            </button>
                          {:else}
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => void runQuickApprovePlan(card.id)}
                              class="rounded border border-emerald-500/50 bg-emerald-500/15 px-2 py-0.5 text-[10px] font-semibold text-emerald-700 hover:bg-emerald-500/25 dark:text-emerald-200"
                            >
                              Approve Plan
                            </button>
                          {/if}
                        </div>
                      </div>
                    </div>
                  {/each}
                {/if}
              {/if}
            </div>

            <!-- 2. IN FLIGHT -->
            <div data-group="in_flight" class="space-y-1.5">
              <button
                type="button"
                onclick={() => toggleGroup('in_flight')}
                aria-expanded={!collapsedGroups.has('in_flight')}
                aria-label="Toggle In Flight group"
                class="flex w-full items-center justify-between px-1 py-0.5 text-left"
              >
                <span class="flex items-center gap-1.5 text-[11px] font-semibold tracking-wider text-emerald-700 uppercase dark:text-emerald-300">
                  <span>{collapsedGroups.has('in_flight') ? '▸' : '▾'}</span>
                  <span>IN FLIGHT</span>
                  <span class="rounded-full bg-emerald-500/20 px-1.5 py-0.2 font-mono text-[10px]">
                    {pipeline.in_flight.length}
                  </span>
                </span>
              </button>

              {#if !collapsedGroups.has('in_flight') && pipeline.in_flight.length > 0}
                {#each inFlightRows as { card, isSelected } (card.id)}
                  <div
                    data-board-card-id={card.id}
                    data-focus-halo-item={isSelected ? 'true' : 'false'}
                    class="rounded-lg border px-3 py-2 transition {isSelected
                      ? 'mypai-focus-halo bg-sky-500/10 dark:bg-sky-500/15'
                      : 'border-emerald-500/40 bg-emerald-500/[0.04] dark:bg-emerald-950/15'}"
                  >
                    <div class="flex items-start justify-between gap-2">
                      <button
                        type="button"
                        onclick={() => selectCard(card, 'activity')}
                        class="min-w-0 flex-1 text-left"
                      >
                        <div class="flex flex-wrap items-center gap-1.5">
                          <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-400"></span>
                          <code class="font-mono text-[11px] font-semibold text-sky-700 dark:text-sky-300">
                            {card.short_id}
                          </code>
                          <span class="rounded border border-emerald-500/45 bg-emerald-500/15 px-1.5 py-0.2 text-[9px] font-semibold text-emerald-700 uppercase dark:text-emerald-200">
                            {card.status.replace(/_/g, ' ')}
                          </span>
                          <span class="rounded border border-slate-300 bg-slate-100 px-1.5 py-0.2 text-[9px] font-semibold text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300">
                            {card.privacy_scope === 'private_required' ? 'PRIVATE' : 'HYBRID'}
                          </span>
                        </div>
                        <div class="mt-1 truncate text-xs font-semibold text-slate-900 dark:text-slate-100">
                          {card.title}
                        </div>
                        <div class="mt-0.5 flex flex-wrap items-center gap-2 font-mono text-[10px] text-slate-500 dark:text-slate-400">
                          <span>{formatStageRouteSummary(card)}</span>
                          {#if card.active_dagu_dag}
                            <span>· {card.active_dagu_dag}</span>
                          {/if}
                          <span>· elapsed {formatElapsedSince(card.stage_started_at ?? card.updated_at)}</span>
                          {#if card.attempt_count > 0}
                            <span>· attempt {card.attempt_count}</span>
                          {/if}
                        </div>
                      </button>

                      <button
                        type="button"
                        onclick={() => selectCard(card, 'activity')}
                        class="shrink-0 rounded border border-slate-300 bg-white px-2 py-0.5 text-[10px] font-medium text-slate-700 hover:border-sky-500/50 hover:text-sky-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
                      >
                        Activity ↗
                      </button>
                    </div>
                  </div>
                {/each}
              {/if}
            </div>

            <!-- 3. BACKLOG -->
            <div data-group="backlog" class="space-y-1.5">
              <button
                type="button"
                onclick={() => toggleGroup('backlog')}
                aria-expanded={!collapsedGroups.has('backlog')}
                aria-label="Toggle Backlog group"
                class="flex w-full items-center justify-between px-1 py-0.5 text-left"
              >
                <span class="flex items-center gap-1.5 text-[11px] font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
                  <span>{collapsedGroups.has('backlog') ? '▸' : '▾'}</span>
                  <span>BACKLOG</span>
                  <span class="rounded-full bg-sky-500/15 px-1.5 py-0.2 font-mono text-[10px]">
                    {pipeline.backlog.length}
                  </span>
                </span>
              </button>

              {#if !collapsedGroups.has('backlog') && pipeline.backlog.length > 0}
                {#each backlogRows as { card, idx, isSelected } (card.id)}
                  <div
                    data-board-card-id={card.id}
                    data-focus-halo-item={isSelected ? 'true' : 'false'}
                    class="rounded-lg border px-3 py-2 transition {isSelected
                      ? 'mypai-focus-halo bg-sky-500/10 dark:bg-sky-500/15'
                      : 'border-slate-200 bg-slate-50/70 hover:border-sky-500/40 dark:border-slate-800 dark:bg-slate-950/60'}"
                  >
                    <div class="flex items-start justify-between gap-2">
                      <button
                        type="button"
                        onclick={() => selectCard(card, 'overview')}
                        class="min-w-0 flex-1 text-left"
                      >
                        <div class="flex flex-wrap items-center gap-1.5">
                          <code class="font-mono text-[11px] font-semibold text-sky-700 dark:text-sky-300">
                            {card.short_id}
                          </code>
                          <span class="font-mono text-[10px] text-slate-500">#{idx + 1} · p{card.priority}</span>
                          <span class="rounded border px-1.5 py-0.2 text-[9px] font-semibold {card.privacy_scope === 'private_required'
                            ? 'border-sky-500/40 bg-sky-500/10 text-sky-700 dark:text-sky-200'
                            : 'border-violet-500/40 bg-violet-500/10 text-violet-700 dark:text-violet-200'}">
                            {card.privacy_scope === 'private_required' ? 'PRIVATE' : 'HYBRID'}
                          </span>
                        </div>
                        <div class="mt-0.5 truncate text-xs font-semibold text-slate-900 dark:text-slate-100">
                          {card.title}
                        </div>
                        <div class="mt-0.5 font-mono text-[10px] text-slate-500 dark:text-slate-400">
                          {formatStageRouteSummary(card)} · {fmtRelativeTime(card.updated_at, nowMs)}
                        </div>
                      </button>

                      <div class="flex shrink-0 items-center gap-0.5">
                        <button
                          type="button"
                          disabled={!canReorderBacklog || reordering || idx === 0}
                          onclick={() => void moveBacklogCard(idx, -1)}
                          aria-label={`Move ${card.short_id} up`}
                          title={canReorderBacklog ? 'Move up in backlog' : 'Clear search/filters & sort by Priority to reorder'}
                          class="inline-flex h-5 w-5 items-center justify-center rounded border border-slate-300 bg-white text-[10px] text-slate-700 hover:bg-slate-100 disabled:opacity-35 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300"
                        >
                          ↑
                        </button>
                        <button
                          type="button"
                          disabled={!canReorderBacklog || reordering || idx === pipeline.backlog.length - 1}
                          onclick={() => void moveBacklogCard(idx, 1)}
                          aria-label={`Move ${card.short_id} down`}
                          title={canReorderBacklog ? 'Move down in backlog' : 'Clear search/filters & sort by Priority to reorder'}
                          class="inline-flex h-5 w-5 items-center justify-center rounded border border-slate-300 bg-white text-[10px] text-slate-700 hover:bg-slate-100 disabled:opacity-35 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300"
                        >
                          ↓
                        </button>
                      </div>
                    </div>
                  </div>
                {/each}
              {/if}
            </div>

            <!-- 4. IDEAS -->
            {#if pipeline.ideas.length > 0}
              <div data-group="ideas" class="space-y-1.5">
                <button
                  type="button"
                  onclick={() => toggleGroup('ideas')}
                  aria-expanded={!collapsedGroups.has('ideas')}
                  aria-label="Toggle Ideas group"
                  class="flex w-full items-center justify-between px-1 py-0.5 text-left"
                >
                  <span class="flex items-center gap-1.5 text-[11px] font-semibold tracking-wider text-slate-600 uppercase dark:text-slate-400">
                    <span>{collapsedGroups.has('ideas') ? '▸' : '▾'}</span>
                    <span>IDEAS</span>
                    <span class="rounded-full bg-slate-200 px-1.5 py-0.2 font-mono text-[10px] dark:bg-slate-800">
                      {pipeline.ideas.length}
                    </span>
                  </span>
                </button>

                {#if !collapsedGroups.has('ideas')}
                  {#each ideasRows as { card, isSelected } (card.id)}
                    <div
                      data-board-card-id={card.id}
                      data-focus-halo-item={isSelected ? 'true' : 'false'}
                      class="rounded-lg border px-3 py-2 transition {isSelected
                        ? 'mypai-focus-halo bg-sky-500/10 dark:bg-sky-500/15'
                        : 'border-slate-200 bg-slate-50/70 hover:border-sky-500/40 dark:border-slate-800 dark:bg-slate-950/60'}"
                    >
                      <div class="flex items-start justify-between gap-2">
                        <button
                          type="button"
                          onclick={() => selectCard(card, 'overview')}
                          class="min-w-0 flex-1 text-left"
                        >
                          <div class="flex flex-wrap items-center gap-1.5">
                            <code class="font-mono text-[11px] font-semibold text-sky-700 dark:text-sky-300">
                              {card.short_id}
                            </code>
                            <span class="rounded border border-slate-300 bg-slate-100 px-1.5 py-0.2 text-[9px] font-semibold text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300">
                              IDEA
                            </span>
                            <span class="rounded border px-1.5 py-0.2 text-[9px] font-semibold {card.privacy_scope === 'private_required'
                              ? 'border-sky-500/40 bg-sky-500/10 text-sky-700 dark:text-sky-200'
                              : 'border-violet-500/40 bg-violet-500/10 text-violet-700 dark:text-violet-200'}">
                              {card.privacy_scope === 'private_required' ? 'PRIVATE' : 'HYBRID'}
                            </span>
                          </div>
                          <div class="mt-0.5 truncate text-xs font-semibold text-slate-900 dark:text-slate-100">
                            {card.title}
                          </div>
                          <div class="mt-0.5 text-[10px] text-slate-500 dark:text-slate-400">
                            source: {card.source} · {fmtRelativeTime(card.updated_at, nowMs)}
                          </div>
                        </button>

                        <div class="flex shrink-0 items-center gap-1">
                          {#if pendingConfirm && pendingConfirm.cardId === card.id}
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => void runConfirmedAction()}
                              class="rounded bg-slate-700 px-2 py-0.5 text-[10px] font-semibold text-white"
                            >
                              Confirm
                            </button>
                            <button
                              type="button"
                              onclick={() => (pendingConfirm = null)}
                              class="rounded border border-slate-300 px-1.5 py-0.5 text-[10px]"
                            >
                              Cancel
                            </button>
                          {:else}
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => void runQuickPromote(card.id)}
                              class="rounded border border-sky-500/45 bg-sky-500/15 px-2 py-0.5 text-[10px] font-semibold text-sky-700 hover:bg-sky-500/25 dark:text-sky-200"
                            >
                              Promote
                            </button>
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => requestConfirm(card.id, 'park', card.status)}
                              class="rounded border border-slate-300 bg-white px-2 py-0.5 text-[10px] font-medium text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300"
                            >
                              Park
                            </button>
                          {/if}
                        </div>
                      </div>
                    </div>
                  {/each}
                {/if}
              </div>
            {/if}

            <!-- 5. PARKED (blocked / paused-in-review / someday / obsolete — strictly separate from Shipped) -->
            <div data-group="parked" class="space-y-1.5 pt-1">
              <button
                type="button"
                data-testid="board-parked-toggle"
                onclick={() => (parkedExpanded = !parkedExpanded)}
                aria-expanded={parkedExpanded}
                aria-label="Toggle Parked group"
                class="flex w-full items-center justify-between px-1 py-0.5 text-left"
              >
                <span class="flex items-center gap-1.5 text-[11px] font-semibold tracking-wider text-[var(--text-muted)] uppercase">
                  <span>{parkedExpanded ? '▾' : '▸'}</span>
                  <span>PARKED</span>
                  <span class="rounded-full bg-[color-mix(in_oklab,var(--text-primary)_8%,transparent)] px-1.5 py-0.2 font-mono text-[10px] tabular-nums">
                    {pipeline.parked.length}
                  </span>
                </span>
              </button>

              {#if parkedExpanded}
                {#if pipeline.parked.length === 0}
                  <div class="rounded-lg border border-dashed border-[var(--border-hairline)] px-3 py-1.5 text-[11px] text-[var(--text-muted)]">
                    No parked cards.
                  </div>
                {:else}
                  {#each parkedRows as { card, isSelected } (card.id)}
                    <div
                      data-board-card-id={card.id}
                      data-focus-halo-item={isSelected ? 'true' : 'false'}
                      class="flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 text-xs transition {isSelected
                        ? 'mypai-focus-halo ui-card-selected'
                        : 'border-[var(--border-hairline)] bg-[var(--surface-elevated)] hover:border-[var(--border-subtle)]'}"
                    >
                      <button
                        type="button"
                        onclick={() => selectCard(card, 'overview')}
                        class="flex min-w-0 flex-1 items-center gap-1.5 text-left"
                      >
                        <code class="font-mono text-[10px] font-semibold tabular-nums text-[var(--text-muted)]">
                          {card.short_id}
                        </code>
                        <span class="rounded bg-[color-mix(in_oklab,var(--text-primary)_8%,transparent)] px-1 py-0.2 text-[9px] font-semibold text-[var(--text-muted)] uppercase">
                          {card.park_reason || 'parked'}
                        </span>
                        <span class="truncate font-medium text-[var(--text-primary)]">{card.title}</span>
                      </button>
                      <button
                        type="button"
                        disabled={busyCardId === card.id}
                        onclick={() => void runQuickResume(card.id)}
                        class="shrink-0 rounded border border-[var(--accent-border)] bg-[var(--accent-surface)] px-2 py-0.5 text-[10px] font-semibold text-[var(--accent)]"
                      >
                        {isObsoleteParkedCard(card) ? '↺ Restore' : 'Resume'}
                      </button>
                    </div>
                  {/each}
                {/if}
              {/if}
            </div>

            <!-- 6. SHIPPED (dedicated last queue, collapsed by default) -->
            <div data-group="shipped" class="space-y-1.5 pt-1">
              <button
                type="button"
                data-testid="board-shipped-toggle"
                onclick={() => (shippedExpanded = !shippedExpanded)}
                aria-expanded={shippedExpanded}
                aria-label="Toggle Shipped group"
                class="flex w-full items-center justify-between rounded-lg border border-[var(--border-hairline)] bg-[var(--surface-canvas)] px-2.5 py-1.5 text-left text-[11px] font-semibold tracking-wider text-[var(--tone-ok)] uppercase hover:border-[var(--border-subtle)]"
              >
                <span class="flex items-center gap-1.5">
                  <span>{shippedExpanded ? '▾' : '▸'}</span>
                  <span>SHIPPED</span>
                  <span class="rounded-full bg-[var(--ok-surface)] px-1.5 py-0.2 font-mono text-[10px] tabular-nums">
                    {pipeline.shipped.length}
                  </span>
                </span>
                <span class="font-mono text-[10px] font-normal tracking-normal text-[var(--text-muted)] normal-case">
                  {shippedExpanded ? 'hide' : 'collapsed'}
                </span>
              </button>

              {#if shippedExpanded}
                {#if pipeline.shipped.length === 0}
                  <div class="rounded-lg border border-dashed border-[var(--border-hairline)] px-3 py-1.5 text-[11px] text-[var(--text-muted)]">
                    No shipped cards yet.
                  </div>
                {:else}
                  {#each shippedRows as { card, isSelected } (card.id)}
                    <div
                      data-board-card-id={card.id}
                      data-focus-halo-item={isSelected ? 'true' : 'false'}
                      class="rounded-lg border transition {isSelected
                        ? 'mypai-focus-halo ui-card-selected'
                        : 'border-[var(--ok-border)] bg-[var(--ok-surface)] hover:border-[var(--border-subtle)]'}"
                    >
                      <button
                        type="button"
                        onclick={() => selectCard(card, 'diff')}
                        class="flex w-full items-center justify-between gap-2 px-2.5 py-1.5 text-left text-xs"
                      >
                        <div class="flex min-w-0 items-center gap-1.5">
                          <code class="font-mono text-[10px] font-semibold tabular-nums text-[var(--tone-ok)]">
                            {card.short_id}
                          </code>
                          <span class="truncate font-medium text-[var(--text-primary)]">{card.title}</span>
                        </div>
                        <span class="shrink-0 font-mono text-[10px] tabular-nums text-[var(--text-muted)]">
                          {fmtRelativeTime(card.updated_at, nowMs)}
                        </span>
                      </button>
                    </div>
                  {/each}
                {/if}
              {/if}
            </div>
          </div>
        </div>
      {/if}

      {#if showRightPane}
        <BoardInspectorPane
          card={selectedCard}
          detail={initialDetail}
          allCards={cards}
          loading={appStore.boardCardDetailLoading}
          {wide}
          fullscreen={isFullscreen}
          activeTab={inspectorTab}
          onTabChange={handleTabChange}
          onToggleFullscreen={() => setFullscreen(!isFullscreen)}
          onBack={() => setHalfPane('left')}
          onDiscuss={handleDiscussCard}
        />
      {/if}
    </div>
  {/if}

  <BoardActionModal
    open={boardModalKind !== null}
    kind={boardModalKind}
    card={selectedCard}
    allCards={cards}
    busy={busyCardId !== null}
    onClose={() => (boardModalKind = null)}
    onConfirmReplan={async (mode, note) => {
      if (!selectedCard) return;
      const ok = await appStore.replanCard(selectedCard.id, mode, note || undefined);
      if (ok) boardModalKind = null;
    }}
    onConfirmPark={async (reason, note) => {
      if (!selectedCard) return;
      await appStore.parkCard(selectedCard.id, reason, note || undefined);
      boardModalKind = null;
    }}
    onConfirmShip={async () => {
      if (!selectedCard) return;
      await appStore.shipCard(selectedCard.id);
      boardModalKind = null;
    }}
    onConfirmDeny={async (note) => {
      if (!selectedCard) return;
      const reason: BoardParkReason =
        selectedCard.status === 'review'
          ? 'paused-in-review'
          : selectedCard.status === 'ideas'
            ? 'someday'
            : 'blocked';
      await appStore.parkCard(selectedCard.id, reason, note || undefined);
      boardModalKind = null;
    }}
    onConfirmDelete={async () => {
      if (!selectedCard || selectedCard.active_dagu_run_id) return;
      const deletedId = selectedCard.id;
      const idx = visibleOrder.findIndex((c) => c.id === deletedId);
      const neighborId =
        idx >= 0
          ? (visibleOrder[idx - 1]?.id ?? visibleOrder[idx + 1]?.id ?? null)
          : null;
      const ok = await appStore.deleteCard(deletedId, neighborId);
      if (ok) {
        selectedIdLocal = neighborId;
        boardModalKind = null;
      }
    }}
    onConfirmMerge={async (targetId, sourceId, swap) => {
      const res = await appStore.mergeCard(targetId, sourceId, swap);
      if (res.ok) boardModalKind = null;
    }}
    onConfirmEdit={async (payload) => {
      if (!selectedCard) return;
      await appStore.patchCard(selectedCard.id, payload);
      boardModalKind = null;
    }}
  />

  <!-- New Card Modal (reusable Modal primitive) -->
  <Modal
    open={showNewCardModal}
    onClose={() => (showNewCardModal = false)}
    ariaLabel="Create Work Board card"
    maxWidthClass="max-w-lg"
  >
    {#snippet header()}
      <div class="flex items-center justify-between">
        <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">New Work Board Card</h2>
        <button
          type="button"
          onclick={() => (showNewCardModal = false)}
          class="text-xs text-slate-500 hover:text-slate-900 dark:hover:text-white"
        >
          ✕
        </button>
      </div>
    {/snippet}

    <form onsubmit={submitNewCard} class="space-y-3 text-xs">
      <label class="block space-y-1">
        <span class="font-medium text-slate-700 dark:text-slate-300">Title</span>
        <input
          type="text"
          required
          bind:value={newTitle}
          placeholder="Concise task title…"
          class="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
        />
      </label>

      <label class="block space-y-1">
        <span class="font-medium text-slate-700 dark:text-slate-300">Description</span>
        <textarea
          rows="4"
          required
          bind:value={newDescription}
          placeholder="Scope, goals, acceptance criteria…"
          class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
        ></textarea>
      </label>

      <div class="grid grid-cols-3 gap-2">
        <label class="space-y-1">
          <span class="font-medium text-slate-700 dark:text-slate-300">Privacy Scope</span>
          <select
            bind:value={newScope}
            class="w-full rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
          >
            <option value="private_required">Private (Local)</option>
            <option value="non_private">Hybrid (Cloud)</option>
          </select>
        </label>
        <label class="space-y-1">
          <span class="font-medium text-slate-700 dark:text-slate-300">Initial Lane</span>
          <select
            bind:value={newStatus}
            class="w-full rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
          >
            <option value="backlog">Backlog</option>
            <option value="ideas">Ideas</option>
          </select>
        </label>
        <label class="space-y-1">
          <span class="font-medium text-slate-700 dark:text-slate-300">Risk</span>
          <select
            bind:value={newRisk}
            class="w-full rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
          >
            <option value="low">Low</option>
            <option value="high">High</option>
          </select>
        </label>
      </div>

      <label class="block space-y-1">
        <span class="font-medium text-slate-700 dark:text-slate-300">Repository Path (optional)</span>
        <input
          type="text"
          bind:value={newRepoPath}
          placeholder="/path/to/repo"
          class="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-mono text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
        />
      </label>

      <div class="flex justify-end gap-2 pt-1">
        <button
          type="button"
          onclick={() => (showNewCardModal = false)}
          class="rounded-lg border border-slate-300 px-3 py-1.5 text-xs text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300"
        >
          Cancel
        </button>
        <button
          type="submit"
          disabled={creating}
          class="rounded-lg bg-sky-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
        >
          {creating ? 'Creating…' : 'Create Card'}
        </button>
      </div>
    </form>
  </Modal>
</section>
