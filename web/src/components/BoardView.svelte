<script lang="ts">
  import { untrack } from 'svelte';
  import {
    BOARD_COLUMNS,
    formatStageRouteSummary,
    getCardFailureBadge,
    getCardWaitBadge,
    getColumnWaitSummary,
    groupCardsByColumn,
    readCollapsedBoardColumns,
    shouldCompactBoardColumn,
    toggleCollapsedBoardColumn,
    writeCollapsedBoardColumns,
    type BoardColumnKey,
  } from '../lib/board';
  import { clockStore } from '../lib/clock.svelte';
  import { fmtRelativeTime } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type {
    BoardCard,
    BoardParkReason,
    BoardPrivacyScope,
    BoardRiskLevel,
  } from '../lib/types';
  import BoardCardDetailModal from './BoardCardDetailModal.svelte';
  import ValidityCalibrationPanel from './ValidityCalibrationPanel.svelte';

  export type BoardSortMode = 'priority' | 'newest' | 'updated';

  interface Props {
    initialCards?: BoardCard[];
    initialCollapsedCols?: string[];
    initialSearch?: string;
    initialSort?: BoardSortMode;
    initialScope?: 'all' | BoardPrivacyScope;
  }

  let {
    initialCards,
    initialCollapsedCols,
    initialSearch,
    initialSort,
    initialScope,
  }: Props = $props();

  let subTab = $state<'kanban' | 'calibration'>('kanban');
  let searchQuery = $state<string>(untrack(() => initialSearch ?? ''));
  let sortMode = $state<BoardSortMode>(untrack(() => initialSort ?? 'priority'));
  let scopeFilter = $state<'all' | BoardPrivacyScope>(untrack(() => initialScope ?? 'all'));
  let showNewCardModal = $state<boolean>(false);
  let showEmptyColumns = $state<boolean>(false);
  let expandedEmptyCols = $state<Record<string, boolean>>({});
  let collapsedCols = $state<Set<string>>(readCollapsedBoardColumns());
  let reordering = $state<boolean>(false);
  let busyCardId = $state<string | null>(null);
  let pendingConfirm = $state<{
    cardId: string;
    action: 'ship' | 'park';
    parkReason: BoardParkReason;
  } | null>(null);
  const nowMs = $derived(clockStore.nowMs);

  $effect(() => {
    if (initialCollapsedCols) {
      collapsedCols = new Set(initialCollapsedCols);
    }
  });

  // New card form state
  let newTitle = $state<string>('');
  let newDescription = $state<string>('');
  let newScope = $state<BoardPrivacyScope>('private_required');
  let newStatus = $state<'ideas' | 'backlog'>('backlog');
  let newRisk = $state<BoardRiskLevel>('low');
  let newRepoPath = $state<string>('');
  let creating = $state<boolean>(false);

  const cards = $derived(initialCards ?? appStore.overview?.board?.cards ?? []);
  const wip = $derived(appStore.overview?.board?.wip ?? {});

  const normalizedQuery = $derived(searchQuery.trim().toLowerCase());

  const searchFilteredCards = $derived.by(() => {
    if (!normalizedQuery) return cards;
    return cards.filter((card) => {
      const hay = `${card.short_id ?? ''} ${card.id ?? ''} ${card.title ?? ''} ${card.description ?? ''}`.toLowerCase();
      return hay.includes(normalizedQuery);
    });
  });

  const baseGrouped = $derived(groupCardsByColumn(searchFilteredCards, scopeFilter));

  const grouped = $derived.by(() => {
    if (sortMode === 'priority') return baseGrouped;
    const next = { ...baseGrouped } as Record<BoardColumnKey, BoardCard[]>;
    for (const key of Object.keys(baseGrouped) as BoardColumnKey[]) {
      const copy = baseGrouped[key].slice();
      if (sortMode === 'newest') {
        copy.sort((a, b) => String(b.created_at ?? '').localeCompare(String(a.created_at ?? '')));
      } else {
        copy.sort((a, b) => String(b.updated_at ?? '').localeCompare(String(a.updated_at ?? '')));
      }
      next[key] = copy;
    }
    return next;
  });

  const matchingCount = $derived.by(() => {
    let total = 0;
    for (const list of Object.values(grouped)) {
      total += list.length;
    }
    return total;
  });

  const canReorderBacklog = $derived(
    !normalizedQuery && scopeFilter === 'all' && sortMode === 'priority',
  );

  const visibleColumns = $derived(
    BOARD_COLUMNS.filter((col) => !col.hideWhenEmpty || grouped[col.key].length > 0),
  );
  const effectiveCollapsedCols = $derived(
    initialCollapsedCols ? new Set(initialCollapsedCols) : collapsedCols,
  );
  const compactColMap = $derived(
    Object.fromEntries(
      visibleColumns.map((col) => [
        col.key,
        shouldCompactBoardColumn(col.key, grouped[col.key].length, {
          showAllEmpty: showEmptyColumns,
          expandedEmptyCols,
          collapsedCols: effectiveCollapsedCols,
        }),
      ]),
    ),
  );
  const visibleColumnRows = $derived(
    visibleColumns.map((col) => ({
      col,
      count: grouped[col.key].length,
      isCompact: compactColMap[col.key],
      isRunning: columnIsRunning(col.key),
      wait: columnWaitMap[col.key],
    })),
  );
  const cardWaitMap = $derived(
    Object.fromEntries(cards.map((card) => [card.id, getCardWaitBadge(card, nowMs)])),
  );
  const columnWaitMap = $derived(
    Object.fromEntries(
      visibleColumns.map((col) => [
        col.key,
        getColumnWaitSummary(col.key, grouped[col.key], nowMs),
      ]),
    ),
  );
  const cardFailureMap = $derived(
    Object.fromEntries(cards.map((card) => [card.id, getCardFailureBadge(card, { nowMs })])),
  );

  function collapseColumn(colKey: string): void {
    const next = toggleCollapsedBoardColumn(collapsedCols, colKey);
    if (!next.has(colKey)) {
      next.add(colKey);
    }
    collapsedCols = next;
    writeCollapsedBoardColumns(next);
  }

  function expandColumn(colKey: string, cardCount: number): void {
    if (collapsedCols.has(colKey)) {
      const next = toggleCollapsedBoardColumn(collapsedCols, colKey);
      collapsedCols = next;
      writeCollapsedBoardColumns(next);
    }
    if (cardCount === 0) {
      expandedEmptyCols = {
        ...expandedEmptyCols,
        [colKey]: true,
      };
    }
  }

  function handleNewCardKeydown(ev: KeyboardEvent): void {
    if (
      ev.key === 'Escape' &&
      showNewCardModal &&
      !appStore.selectedBoardCardId &&
      !appStore.planModalOpen
    ) {
      showNewCardModal = false;
    } else if (ev.key === 'Escape' && pendingConfirm) {
      pendingConfirm = null;
    }
  }

  function handleNewCardBackdropClick(ev: MouseEvent): void {
    if (ev.target === ev.currentTarget) {
      showNewCardModal = false;
    }
  }

  const RUNNING_COLUMNS = new Set(['planning', 'building', 'verifying']);

  function columnIsRunning(colKey: keyof typeof grouped): boolean {
    return RUNNING_COLUMNS.has(colKey) && grouped[colKey].length > 0;
  }

  function isRunningCard(status: string): boolean {
    const norm = String(status ?? '').toLowerCase();
    return norm === 'planning' || norm === 'building' || norm === 'verifying' || norm === 'shipping';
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

  function requestConfirm(cardId: string, action: 'ship' | 'park', colKey: BoardColumnKey): void {
    const defaultReason: BoardParkReason =
      colKey === 'review' ? 'paused-in-review' : colKey === 'ideas' ? 'someday' : 'blocked';
    pendingConfirm = { cardId, action, parkReason: defaultReason };
  }

  async function moveBacklogCard(colKey: BoardColumnKey, index: number, delta: -1 | 1): Promise<void> {
    if (!canReorderBacklog || reordering || colKey !== 'backlog') return;
    const list = grouped.backlog;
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
</script>

<section class="space-y-4">
  <!-- Header Bar -->
  <div class="flex flex-wrap items-center justify-between gap-3">
    <div class="flex flex-wrap items-center gap-3">
      <div>
        <h1 class="text-lg font-semibold tracking-tight text-slate-900 dark:text-slate-100">
          Hybrid Work Board
        </h1>
        <p class="text-xs text-slate-600 dark:text-slate-400">
          Privacy-scoped Local/Cloud lifecycle pipeline &amp; quick dogfooding controls.
        </p>
      </div>

      <!-- Sub-tab toggle -->
      <div class="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs dark:border-slate-800 dark:bg-slate-900">
        <button
          type="button"
          onclick={() => (subTab = 'kanban')}
          class="rounded-md px-3 py-1 font-medium transition {subTab === 'kanban'
            ? 'bg-white text-sky-700 shadow-xs dark:bg-sky-500/20 dark:text-sky-100'
            : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
        >
          Board ({cards.length})
        </button>
        <button
          type="button"
          onclick={() => {
            subTab = 'calibration';
            void appStore.refreshCalibration();
          }}
          class="rounded-md px-3 py-1 font-medium transition {subTab === 'calibration'
            ? 'bg-white text-sky-700 shadow-xs dark:bg-sky-500/20 dark:text-sky-100'
            : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
        >
          Validity Calibration
        </button>
      </div>
    </div>

    <div class="flex flex-wrap items-center gap-2">
      <!-- WIP telemetry badges -->
      <div class="hidden items-center gap-1.5 text-[11px] text-slate-600 xl:flex dark:text-slate-400">
        <span class="rounded-full border border-slate-200 bg-white px-2 py-0.5 dark:border-slate-800 dark:bg-slate-900">
          Local P:{wip.local_planning ?? 0}/{wip.local_planning_cap ?? 1} · B:{wip.local_building ?? 0}/{wip.local_building_cap ?? 1}
        </span>
        <span class="rounded-full border border-slate-200 bg-white px-2 py-0.5 dark:border-slate-800 dark:bg-slate-900">
          Cloud P:{wip.cloud_planning ?? 0}/{wip.cloud_planning_cap ?? 2} · B:{wip.cloud_building ?? 0}/{wip.cloud_building_cap ?? 2} · V:{wip.cloud_verifying ?? 0}/{wip.cloud_verifying_cap ?? 2}
        </span>
      </div>

      {#if subTab === 'kanban'}
        <button
          type="button"
          onclick={() => (showNewCardModal = true)}
          class="rounded-lg bg-sky-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-sky-500"
        >
          + New Card
        </button>
      {/if}
    </div>
  </div>

  {#if subTab === 'calibration'}
    <ValidityCalibrationPanel />
  {:else}
    <!-- Compact Search / Sort / Scope Toolbar -->
    <div class="flex flex-wrap items-center gap-2 rounded-xl border border-slate-200 bg-white px-3 py-2 shadow-xs dark:border-slate-800 dark:bg-slate-900/80">
      <div class="relative min-w-[200px] flex-1">
        <span
          class="pointer-events-none absolute top-1/2 left-2.5 -translate-y-1/2 text-[11px] font-semibold text-sky-700 dark:text-sky-300"
          aria-hidden="true"
        >
          Search
        </span>
        <input
          type="search"
          aria-label="Search board cards"
          bind:value={searchQuery}
          placeholder="Filter by WK- ID, title, or summary…"
          class="w-full rounded-lg border border-slate-300 bg-slate-50 py-1.5 pr-7 pl-14 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:placeholder-slate-500"
        />
        {#if searchQuery}
          <button
            type="button"
            onclick={() => (searchQuery = '')}
            aria-label="Clear search"
            class="absolute top-1/2 right-2 -translate-y-1/2 text-xs text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-white"
          >
            ✕
          </button>
        {/if}
      </div>

      <select
        aria-label="Sort board cards"
        bind:value={sortMode}
        class="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-800 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200"
      >
        <option value="priority">Sort: Priority / Rank</option>
        <option value="newest">Sort: Newest</option>
        <option value="updated">Sort: Updated</option>
      </select>

      <select
        aria-label="Filter by privacy scope"
        bind:value={scopeFilter}
        class="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-800 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200"
      >
        <option value="all">Scope: All Scopes</option>
        <option value="private_required">Scope: Private Only</option>
        <option value="non_private">Scope: Non-Private Hybrid</option>
      </select>

      <button
        type="button"
        onclick={() => (showEmptyColumns = !showEmptyColumns)}
        aria-pressed={showEmptyColumns}
        title={showEmptyColumns ? 'Auto-compact empty columns' : 'Expand all empty columns'}
        class="rounded-lg border px-2.5 py-1.5 text-xs font-medium transition {showEmptyColumns
          ? 'border-sky-500/60 bg-sky-500/10 text-sky-700 dark:bg-sky-500/20 dark:text-sky-200'
          : 'border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200 dark:hover:bg-slate-800'}"
      >
        {showEmptyColumns ? 'Compact Empty' : 'Show Empty'}
      </button>

      <span class="rounded-full border border-sky-500/40 bg-sky-500/10 px-2.5 py-1 font-mono text-[11px] font-medium text-sky-700 dark:bg-sky-500/15 dark:text-sky-300">
        {matchingCount === cards.length
          ? `${cards.length} total`
          : `${matchingCount} matching · ${cards.length} total`}
      </span>
    </div>

    <!-- Horizontal Scrollable Kanban Columns -->
    <div class="thin-scroll flex gap-3 overflow-x-auto pb-4">
      {#each visibleColumnRows as { col, count, isCompact, isRunning, wait } (col.key)}
        {#if isCompact}
          <button
            type="button"
            onclick={() => expandColumn(col.key, count)}
            title={`Expand ${col.label} column (${count})`}
            aria-label={`Expand ${col.label} column`}
            aria-expanded="false"
            class="flex min-h-[220px] w-[52px] shrink-0 flex-col items-center justify-between rounded-xl border px-1 py-3 transition {isRunning
              ? 'border-emerald-500/50 bg-emerald-500/[0.06] text-emerald-700 hover:border-emerald-400 dark:text-emerald-300'
              : wait?.severity === 'rose'
                ? 'border-rose-500/60 bg-rose-500/[0.06] text-rose-700 hover:border-rose-400 dark:text-rose-300'
                : wait?.severity === 'amber'
                  ? 'border-amber-500/60 bg-amber-500/[0.06] text-amber-800 hover:border-amber-400 dark:text-amber-300'
                  : 'border-slate-200 bg-slate-100/65 text-slate-500 hover:border-sky-500/50 hover:bg-slate-100 hover:text-slate-800 dark:border-slate-800/80 dark:bg-slate-900/45 dark:text-slate-400 dark:hover:border-slate-700 dark:hover:bg-slate-900 dark:hover:text-slate-200'}"
          >
            <span
              class="rounded-full px-1.5 py-0.5 font-mono text-[10px] font-semibold {isRunning
                ? 'border border-emerald-500/50 bg-emerald-500/20 text-emerald-700 dark:text-emerald-300'
                : wait?.severity === 'rose'
                  ? 'bg-rose-500/20 text-rose-700 dark:text-rose-200'
                  : wait?.severity === 'amber'
                    ? 'bg-amber-500/20 text-amber-800 dark:text-amber-200'
                    : 'bg-slate-200/90 text-slate-600 dark:bg-slate-800 dark:text-slate-400'}"
            >
              {count}
            </span>
            <span class="my-2 [writing-mode:vertical-rl] rotate-180 whitespace-nowrap text-[11px] font-medium tracking-wide">
              {col.label}
            </span>
            <span class="text-[11px] font-semibold opacity-75">+</span>
          </button>
        {:else}
        <div
          class="flex w-72 shrink-0 flex-col rounded-xl border {columnIsRunning(col.key)
            ? 'border-emerald-500/50 bg-emerald-500/[0.04] dark:bg-emerald-500/[0.06]'
            : columnWaitMap[col.key]?.severity === 'rose'
              ? 'border-rose-500/60 bg-rose-500/[0.04] dark:bg-rose-500/[0.06]'
              : columnWaitMap[col.key]?.severity === 'amber'
                ? 'border-amber-500/60 bg-amber-500/[0.04] dark:bg-amber-500/[0.06]'
                : 'border-slate-200 bg-slate-100/75 dark:border-slate-800/90 dark:bg-slate-900/60'}"
        >
          <!-- Whole-header click-to-collapse button -->
          <button
            type="button"
            onclick={() => collapseColumn(col.key)}
            title={`Click to collapse ${col.label} column`}
            aria-label={`Collapse ${col.label} column`}
            aria-expanded="true"
            class="flex w-full items-center justify-between gap-2 rounded-t-xl border-b border-slate-200/90 px-3 py-2.5 text-left transition hover:bg-slate-200/55 dark:border-slate-800/80 dark:hover:bg-slate-800/55"
          >
            <span class="inline-flex min-w-0 items-center gap-1.5 text-xs font-semibold text-slate-800 dark:text-slate-200">
              {#if columnIsRunning(col.key)}
                <span class="h-2 w-2 shrink-0 animate-pulse rounded-full bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.75)]"></span>
              {/if}
              <span class="truncate">{col.label}</span>
              {#if col.key === 'backlog'}
                <span class="shrink-0 rounded border border-sky-500/35 bg-sky-500/10 px-1.5 py-0 text-[9px] font-medium text-sky-700 dark:text-sky-300">
                  reorder ↑↓
                </span>
              {/if}
            </span>
            <div class="flex shrink-0 items-center gap-1.5">
              {#if columnWaitMap[col.key]}
                <span
                  class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold {columnWaitMap[
                    col.key
                  ]?.severity === 'rose'
                    ? 'border-rose-500/60 bg-rose-500/15 text-rose-800 dark:border-rose-400/50 dark:bg-rose-500/25 dark:text-rose-200'
                    : 'border-amber-500/60 bg-amber-500/15 text-amber-800 dark:border-amber-400/50 dark:bg-amber-500/25 dark:text-amber-200'}"
                >
                  <span
                    class="h-1.5 w-1.5 rounded-full {columnWaitMap[col.key]?.severity === 'rose'
                      ? 'animate-pulse bg-rose-500 dark:bg-rose-400'
                      : 'bg-amber-500 dark:bg-amber-400'}"
                  ></span>
                  <span>{columnWaitMap[col.key]?.label}</span>
                </span>
              {/if}
              <span
                class="rounded-full px-2 py-0.5 font-mono text-[11px] font-semibold {columnIsRunning(col.key)
                  ? 'border border-emerald-500/60 bg-emerald-500/20 text-emerald-700 ring-1 ring-emerald-400/40 dark:text-emerald-300'
                  : 'bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
              >
                {grouped[col.key].length}
              </span>
              <span class="px-0.5 text-[11px] font-medium text-slate-500 dark:text-slate-400" aria-hidden="true">
                −
              </span>
            </div>
          </button>

          <div class="thin-scroll flex max-h-[calc(100vh-270px)] flex-col gap-2 overflow-y-auto p-2.5">
            {#if grouped[col.key].length === 0}
              <div class="rounded-lg border border-dashed border-slate-300 py-6 text-center text-[11px] text-slate-500 dark:border-slate-800/80">
                Empty
              </div>
            {:else}
              {#each grouped[col.key] as card, idx (card.id)}
                <div
                  class="group rounded-lg border p-3 text-left transition {isRunningCard(card.status)
                    ? 'border-emerald-500/60 bg-white ring-1 ring-emerald-400/40 shadow-[0_0_12px_rgba(16,185,129,0.22)] hover:border-emerald-400 dark:bg-slate-950/90'
                    : cardWaitMap[card.id]?.severity === 'rose'
                      ? 'border-rose-500/70 bg-rose-50/60 ring-1 ring-rose-500/35 shadow-[0_0_12px_rgba(244,63,94,0.18)] hover:border-rose-500 dark:border-rose-500/60 dark:bg-rose-950/25 dark:ring-rose-400/35 dark:hover:border-rose-400'
                      : cardWaitMap[card.id]?.severity === 'amber'
                        ? 'border-amber-500/70 bg-amber-50/60 ring-1 ring-amber-400/40 shadow-[0_0_12px_rgba(245,158,11,0.16)] hover:border-amber-500 dark:border-amber-500/60 dark:bg-amber-950/20 dark:ring-amber-400/30 dark:hover:border-amber-400'
                        : 'border-slate-200 bg-white hover:border-sky-500/50 hover:bg-slate-50 dark:border-slate-800 dark:bg-slate-950/80 dark:hover:bg-slate-900'}"
                >
                  <!-- Top Metadata + Optional Backlog Reorder Controls -->
                  <div class="flex items-center justify-between gap-1.5">
                    <div class="flex min-w-0 items-center gap-1.5">
                      {#if isRunningCard(card.status)}
                        <span
                          class="h-2 w-2 shrink-0 animate-pulse rounded-full bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.75)]"
                          title="Stage running"
                        ></span>
                      {/if}
                      <code class="text-[11px] font-semibold text-sky-700 dark:text-sky-300">
                        {card.short_id}
                      </code>
                      <span
                        class="rounded-full border px-1.5 py-0.2 text-[9px] font-semibold {card.privacy_scope ===
                        'private_required'
                          ? 'border-sky-500/40 bg-sky-500/10 text-sky-700 dark:bg-sky-500/15 dark:text-sky-200'
                          : 'border-violet-500/40 bg-violet-500/10 text-violet-700 dark:bg-violet-500/15 dark:text-violet-200'}"
                      >
                        {card.privacy_scope === 'private_required' ? 'PRIVATE' : 'HYBRID'}
                      </span>
                    </div>

                    {#if col.key === 'backlog'}
                      <div class="flex shrink-0 items-center gap-0.5">
                        <span class="mr-1 font-mono text-[10px] text-slate-400">#{idx + 1}</span>
                        <button
                          type="button"
                          disabled={!canReorderBacklog || reordering || idx === 0}
                          onclick={(e) => {
                            e.stopPropagation();
                            void moveBacklogCard(col.key, idx, -1);
                          }}
                          aria-label={`Move ${card.short_id} up`}
                          title={canReorderBacklog
                            ? 'Move up in backlog (POST /ui/board/reorder)'
                            : 'Clear filters and sort by Priority / Rank to reorder'}
                          class="inline-flex h-5 w-5 items-center justify-center rounded border border-slate-300 bg-slate-50 text-[10px] text-slate-700 hover:bg-slate-200 disabled:opacity-35 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
                        >
                          ↑
                        </button>
                        <button
                          type="button"
                          disabled={!canReorderBacklog || reordering || idx === grouped[col.key].length - 1}
                          onclick={(e) => {
                            e.stopPropagation();
                            void moveBacklogCard(col.key, idx, 1);
                          }}
                          aria-label={`Move ${card.short_id} down`}
                          title={canReorderBacklog
                            ? 'Move down in backlog (POST /ui/board/reorder)'
                            : 'Clear filters and sort by Priority / Rank to reorder'}
                          class="inline-flex h-5 w-5 items-center justify-center rounded border border-slate-300 bg-slate-50 text-[10px] text-slate-700 hover:bg-slate-200 disabled:opacity-35 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
                        >
                          ↓
                        </button>
                      </div>
                    {/if}
                  </div>

                  <!-- Clickable Card Body to Open Detail Modal -->
                  <button
                    type="button"
                    onclick={() => void appStore.openBoardCard(card.id)}
                    class="mt-1.5 block w-full text-left"
                  >
                    <div class="line-clamp-2 text-xs font-semibold text-slate-900 group-hover:text-slate-950 dark:text-slate-100 dark:group-hover:text-white">
                      {card.title}
                    </div>

                    {#if card.description}
                      <p class="mt-1 line-clamp-2 text-[11px] text-slate-600 dark:text-slate-400">
                        {card.description}
                      </p>
                    {/if}

                    {#if cardWaitMap[card.id]}
                      <div class="mt-2">
                        <span
                          class="inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[10px] font-semibold {cardWaitMap[
                            card.id
                          ]?.severity === 'rose'
                            ? 'border-rose-500/50 bg-rose-500/15 text-rose-800 dark:border-rose-400/50 dark:bg-rose-500/20 dark:text-rose-200'
                            : 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:border-amber-400/50 dark:bg-amber-500/20 dark:text-amber-200'}"
                        >
                          <span
                            class="h-1.5 w-1.5 rounded-full {cardWaitMap[card.id]?.severity === 'rose'
                              ? 'animate-pulse bg-rose-500 dark:bg-rose-400'
                              : 'bg-amber-500 dark:bg-amber-400'}"
                          ></span>
                          <span>{cardWaitMap[card.id]?.label}</span>
                        </span>
                      </div>
                    {/if}

                    {#if cardFailureMap[card.id]}
                      <div
                        class="mt-2 space-y-1 rounded-md border px-2 py-1 text-[10px] {cardFailureMap[
                          card.id
                        ]?.tone === 'violet'
                          ? 'border-violet-500/40 bg-violet-500/10 text-violet-800 dark:text-violet-200'
                          : cardFailureMap[card.id]?.tone === 'amber'
                            ? 'border-amber-500/45 bg-amber-500/10 text-amber-800 dark:text-amber-200'
                            : 'border-rose-500/45 bg-rose-500/10 text-rose-800 dark:text-rose-200'}"
                      >
                        <div class="flex flex-wrap items-center justify-between gap-1 font-semibold">
                          <code class="font-mono text-[10px]">{cardFailureMap[card.id]?.label}</code>
                          <span class="font-mono opacity-90">
                            {cardFailureMap[card.id]?.attemptText}{#if cardFailureMap[card.id]?.retryText} · {cardFailureMap[card.id]?.retryText}{/if}
                          </span>
                        </div>
                        {#if cardFailureMap[card.id]?.backoffText}
                          <div class="font-mono text-[9px] opacity-85">{cardFailureMap[card.id]?.backoffText}</div>
                        {/if}
                        {#if cardFailureMap[card.id]?.snippet}
                          <div class="line-clamp-2 text-[10px] opacity-90">{cardFailureMap[card.id]?.snippet}</div>
                        {/if}
                      </div>
                    {/if}

                    <div class="mt-2 flex flex-wrap items-center gap-1.5 text-[10px] text-slate-600 dark:text-slate-400">
                      <span class="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-slate-700 dark:bg-slate-800/90 dark:text-slate-300">
                        {formatStageRouteSummary(card)}
                      </span>
                      {#if isRunningCard(card.status)}
                        <span
                          class="rounded-full border border-emerald-500/60 bg-emerald-500/20 px-1.5 py-0.2 font-semibold text-emerald-700 dark:text-emerald-300"
                        >
                          {card.status}
                        </span>
                      {/if}
                      {#if card.risk_level === 'high'}
                        <span class="rounded bg-rose-500/15 px-1.5 py-0.5 font-semibold text-rose-700 dark:bg-rose-500/20 dark:text-rose-200">
                          HIGH
                        </span>
                      {/if}
                      {#if card.revision_count > 0}
                        <span class="rounded bg-amber-500/15 px-1.5 py-0.5 text-amber-800 dark:text-amber-200">
                          rev {card.revision_count}
                        </span>
                      {/if}
                      {#if (card.merged_from_ids?.length ?? 0) > 0}
                        <span class="rounded bg-sky-500/15 px-1.5 py-0.5 text-sky-800 dark:text-sky-200">
                          +{card.merged_from_ids?.length} merged
                        </span>
                      {/if}
                    </div>

                    <div class="mt-1.5 flex items-center justify-between text-[10px] text-slate-500">
                      <span>p{card.priority}</span>
                      <span>{fmtRelativeTime(card.updated_at)}</span>
                    </div>
                  </button>

                  <!-- Inline Quick-Action Bar -->
                  {#if col.key !== 'shipped'}
                    <div class="mt-2 border-t border-slate-200/80 pt-2 dark:border-slate-800/80">
                      {#if pendingConfirm && pendingConfirm.cardId === card.id}
                        <div class="flex flex-wrap items-center justify-between gap-1.5 text-[10px]">
                          {#if pendingConfirm.action === 'park'}
                            <select
                              aria-label="Park reason"
                              value={pendingConfirm.parkReason}
                              onchange={(e) => {
                                if (pendingConfirm) {
                                  pendingConfirm = {
                                    ...pendingConfirm,
                                    parkReason: (e.currentTarget as HTMLSelectElement).value as BoardParkReason,
                                  };
                                }
                              }}
                              class="rounded border border-slate-300 bg-white px-1.5 py-0.5 text-[10px] text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
                            >
                              <option value="someday">someday</option>
                              <option value="blocked">blocked</option>
                              <option value="paused-in-review">paused</option>
                            </select>
                          {:else}
                            <span class="font-semibold text-emerald-700 dark:text-emerald-300">
                              Ship {card.short_id}?
                            </span>
                          {/if}
                          <div class="flex items-center gap-1">
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => void runConfirmedAction()}
                              class="rounded px-2 py-0.5 font-semibold text-white transition disabled:opacity-50 {pendingConfirm.action === 'ship'
                                ? 'bg-emerald-600 hover:bg-emerald-500'
                                : 'bg-slate-600 hover:bg-slate-500'}"
                            >
                              Confirm
                            </button>
                            <button
                              type="button"
                              onclick={() => (pendingConfirm = null)}
                              class="rounded border border-slate-300 px-1.5 py-0.5 text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
                            >
                              Cancel
                            </button>
                          </div>
                        </div>
                      {:else}
                        <div class="flex flex-wrap items-center gap-1.5">
                          {#if col.key === 'ideas'}
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => void runQuickPromote(card.id)}
                              class="rounded-md border border-sky-500/45 bg-sky-500/15 px-2.5 py-1 text-[11px] font-semibold text-sky-700 transition hover:bg-sky-500/25 disabled:opacity-50 dark:bg-sky-500/20 dark:text-sky-200"
                            >
                              Promote
                            </button>
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => requestConfirm(card.id, 'park', col.key)}
                              class="rounded-md border border-slate-300 bg-slate-50 px-2.5 py-1 text-[11px] font-medium text-slate-700 transition hover:bg-slate-200 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
                            >
                              Park
                            </button>
                          {:else if col.key === 'needs_plan_approval'}
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => void runQuickApprovePlan(card.id)}
                              class="rounded-md border border-emerald-500/50 bg-emerald-500/15 px-2.5 py-1 text-[11px] font-semibold text-emerald-700 transition hover:bg-emerald-500/25 disabled:opacity-50 dark:bg-emerald-500/20 dark:text-emerald-200"
                            >
                              Approve Plan
                            </button>
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => requestConfirm(card.id, 'park', col.key)}
                              class="rounded-md border border-slate-300 bg-slate-50 px-2.5 py-1 text-[11px] font-medium text-slate-700 transition hover:bg-slate-200 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
                            >
                              Park
                            </button>
                          {:else if col.key === 'review'}
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => requestConfirm(card.id, 'ship', col.key)}
                              class="rounded-md border border-emerald-500/50 bg-emerald-500/15 px-2.5 py-1 text-[11px] font-semibold text-emerald-700 transition hover:bg-emerald-500/25 disabled:opacity-50 dark:bg-emerald-500/20 dark:text-emerald-200"
                            >
                              Ship
                            </button>
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => requestConfirm(card.id, 'park', col.key)}
                              class="rounded-md border border-slate-300 bg-slate-50 px-2.5 py-1 text-[11px] font-medium text-slate-700 transition hover:bg-slate-200 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
                            >
                              Park
                            </button>
                          {:else if col.key === 'parked'}
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => void runQuickResume(card.id)}
                              class="rounded-md border border-sky-500/45 bg-sky-500/15 px-2.5 py-1 text-[11px] font-semibold text-sky-700 transition hover:bg-sky-500/25 disabled:opacity-50 dark:bg-sky-500/20 dark:text-sky-200"
                            >
                              Resume
                            </button>
                          {:else}
                            <button
                              type="button"
                              onclick={() => void appStore.openBoardCard(card.id)}
                              class="rounded-md border border-slate-300 bg-slate-50 px-2.5 py-1 text-[11px] font-medium text-slate-700 transition hover:bg-slate-200 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
                            >
                              Open
                            </button>
                            <button
                              type="button"
                              disabled={busyCardId === card.id}
                              onclick={() => requestConfirm(card.id, 'park', col.key)}
                              class="rounded-md border border-slate-300 bg-slate-50 px-2.5 py-1 text-[11px] font-medium text-slate-700 transition hover:bg-slate-200 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
                            >
                              Park
                            </button>
                          {/if}
                        </div>
                      {/if}
                    </div>
                  {/if}
                </div>
              {/each}
            {/if}
          </div>
        </div>
        {/if}
      {/each}
    </div>
  {/if}
</section>

<svelte:window onkeydown={handleNewCardKeydown} />

<!-- Card Detail Drawer/Modal -->
<BoardCardDetailModal />

<!-- New Card Modal -->
{#if showNewCardModal}
  <div
    role="dialog"
    aria-modal="true"
    aria-labelledby="new-card-title"
    tabindex="-1"
    onclick={handleNewCardBackdropClick}
    onkeydown={handleNewCardKeydown}
    class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/45 p-4 backdrop-blur-sm dark:bg-slate-950/80"
  >
    <form
      onsubmit={submitNewCard}
      class="w-full max-w-lg space-y-4 rounded-xl border border-slate-200 bg-white p-5 shadow-2xl dark:border-slate-700 dark:bg-slate-900"
    >
      <div class="flex items-center justify-between">
        <h2 id="new-card-title" class="text-sm font-semibold text-slate-900 dark:text-slate-100">
          Create Board Card
        </h2>
        <button
          type="button"
          onclick={() => (showNewCardModal = false)}
          class="text-xs text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-white"
        >
          ✕
        </button>
      </div>

      <label class="block space-y-1 text-xs">
        <span class="font-medium text-slate-700 dark:text-slate-300">Title</span>
        <input
          type="text"
          required
          bind:value={newTitle}
          placeholder="Concise task title"
          class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
        />
      </label>

      <label class="block space-y-1 text-xs">
        <span class="font-medium text-slate-700 dark:text-slate-300">Description (Markdown)</span>
        <textarea
          rows="4"
          required
          bind:value={newDescription}
          placeholder="Goal, acceptance criteria, and constraints…"
          class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
        ></textarea>
      </label>

      <div class="grid grid-cols-3 gap-2 text-xs">
        <label class="space-y-1">
          <span class="font-medium text-slate-700 dark:text-slate-300">Privacy Scope</span>
          <select
            bind:value={newScope}
            class="w-full rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
          >
            <option value="private_required">Private (Local)</option>
            <option value="non_private">Non-Private</option>
          </select>
        </label>

        <label class="space-y-1">
          <span class="font-medium text-slate-700 dark:text-slate-300">Initial Column</span>
          <select
            bind:value={newStatus}
            class="w-full rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
          >
            <option value="backlog">Backlog</option>
            <option value="ideas">Ideas</option>
          </select>
        </label>

        <label class="space-y-1">
          <span class="font-medium text-slate-700 dark:text-slate-300">Risk Level</span>
          <select
            bind:value={newRisk}
            class="w-full rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
          >
            <option value="low">Low</option>
            <option value="high">High</option>
          </select>
        </label>
      </div>

      <label class="block space-y-1 text-xs">
        <span class="font-medium text-slate-700 dark:text-slate-300">Repo Path (optional)</span>
        <input
          type="text"
          bind:value={newRepoPath}
          placeholder="/path/to/repo"
          class="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-mono text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
        />
      </label>

      <div class="flex justify-end gap-2 pt-2">
        <button
          type="button"
          onclick={() => (showNewCardModal = false)}
          class="rounded-lg border border-slate-300 px-3 py-1.5 text-xs text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
        >
          Cancel
        </button>
        <button
          type="submit"
          disabled={creating}
          class="rounded-lg bg-sky-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
        >
          {creating ? 'Creating…' : 'Create Card'}
        </button>
      </div>
    </form>
  </div>
{/if}
