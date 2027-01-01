<script lang="ts">
  import { untrack } from 'svelte';
  import { getEligibleMergeTargets } from '../lib/board';
  import type {
    BoardCard,
    BoardParkReason,
    BoardReplanMode,
    BoardRiskLevel,
  } from '../lib/types';
  import Modal from './Modal.svelte';

  export type BoardActionModalKind =
    | 'replan'
    | 'park'
    | 'ship'
    | 'merge'
    | 'edit'
    | 'deny'
    | 'delete'
    | null;

  interface Props {
    open: boolean;
    kind: BoardActionModalKind;
    card: BoardCard | null;
    allCards?: readonly BoardCard[];
    busy?: boolean;
    initialReplanMode?: BoardReplanMode;
    initialParkReason?: BoardParkReason;
    initialMergeTargetId?: string;
    initialMergeSwapped?: boolean;
    onClose: () => void;
    onConfirmReplan?: (mode: BoardReplanMode, note: string) => void | Promise<void>;
    onConfirmPark?: (reason: BoardParkReason, note: string) => void | Promise<void>;
    onConfirmShip?: (note: string) => void | Promise<void>;
    onConfirmDeny?: (note: string) => void | Promise<void>;
    onConfirmDelete?: () => void | Promise<void>;
    onConfirmMerge?: (targetId: string, sourceId: string, swap: boolean) => void | Promise<void>;
    onConfirmEdit?: (payload: {
      title: string;
      description: string;
      repo_path: string | null;
      priority: number;
      risk_level: BoardRiskLevel;
    }) => void | Promise<void>;
  }

  let {
    open,
    kind,
    card,
    allCards = [],
    busy = false,
    initialReplanMode = 'fresh',
    initialParkReason = 'blocked',
    initialMergeTargetId = '',
    initialMergeSwapped = false,
    onClose,
    onConfirmReplan,
    onConfirmPark,
    onConfirmShip,
    onConfirmDeny,
    onConfirmDelete,
    onConfirmMerge,
    onConfirmEdit,
  }: Props = $props();

  let note = $state<string>('');
  let replanMode = $state<BoardReplanMode>('fresh');
  let parkReason = $state<BoardParkReason>('blocked');
  let selectedTargetId = $state<string>('');
  let mergeSwapped = $state<boolean>(false);

  // Edit fields
  let editTitle = $state<string>('');
  let editDescription = $state<string>('');
  let editRepoPath = $state<string>('');
  let editPriority = $state<number>(100);
  let editRiskLevel = $state<BoardRiskLevel>('low');
  let editError = $state<string | null>(null);

  let noteInputEl = $state<HTMLInputElement | null>(null);
  let titleInputEl = $state<HTMLInputElement | null>(null);

  const mergeCandidates = $derived(
    card ? getEligibleMergeTargets(card, allCards) : [],
  );

  const baseTargetCard = $derived(
    mergeCandidates.find((c) => c.card.id === selectedTargetId)?.card ??
      mergeCandidates.find((c) => !c.privacyConflict)?.card ??
      mergeCandidates[0]?.card ??
      null,
  );

  const effectiveSourceCard = $derived(mergeSwapped ? baseTargetCard : card);
  const effectiveTargetCard = $derived(mergeSwapped ? card : baseTargetCard);
  const mergePrivacyConflict = $derived(
    Boolean(
      effectiveSourceCard &&
        effectiveTargetCard &&
        effectiveSourceCard.privacy_scope === 'private_required' &&
        effectiveTargetCard.privacy_scope === 'non_private',
    ),
  );

  const modalSessionKey = $derived(open && kind && card ? `${kind}:${card.id}` : null);

  // Initialize fields and focus ONLY when opening or switching (kind, card.id),
  // never on background SSE overview refreshes that replace `card`/`allCards` object references.
  $effect(() => {
    const key = modalSessionKey;
    if (!key) return;
    const currentCard = untrack(() => card);
    const currentKind = untrack(() => kind);
    const currentAllCards = untrack(() => allCards);
    if (!currentCard || !currentKind) return;

    untrack(() => {
      note = '';
      replanMode = initialReplanMode;
      parkReason =
        initialParkReason ||
        (currentCard.status === 'review'
          ? 'paused-in-review'
          : currentCard.status === 'ideas'
            ? 'someday'
            : 'blocked');
      mergeSwapped = initialMergeSwapped;
      selectedTargetId =
        initialMergeTargetId ||
        getEligibleMergeTargets(currentCard, currentAllCards).find((c) => !c.privacyConflict)?.card.id ||
        '';
      editTitle = currentCard.title;
      editDescription = currentCard.description;
      editRepoPath = currentCard.repo_path ?? '';
      editPriority = Number(currentCard.priority ?? 100);
      editRiskLevel = currentCard.risk_level;
      editError = null;
    });

    const timer = setTimeout(() => {
      if (currentKind === 'edit') {
        titleInputEl?.focus({ preventScroll: true });
      } else if (currentKind !== 'merge' && currentKind !== 'delete') {
        noteInputEl?.focus({ preventScroll: true });
      }
    }, 0);
    return () => clearTimeout(timer);
  });

  function submitCurrent(): void {
    if (busy || !card || !kind) return;
    if (kind === 'replan') {
      void onConfirmReplan?.(replanMode, note.trim());
    } else if (kind === 'park') {
      void onConfirmPark?.(parkReason, note.trim());
    } else if (kind === 'ship') {
      void onConfirmShip?.(note.trim());
    } else if (kind === 'deny') {
      void onConfirmDeny?.(note.trim());
    } else if (kind === 'delete') {
      if (card.active_dagu_run_id) return;
      void onConfirmDelete?.();
    } else if (kind === 'merge') {
      if (!effectiveTargetCard || !effectiveSourceCard || mergePrivacyConflict) return;
      void onConfirmMerge?.(effectiveTargetCard.id, effectiveSourceCard.id, mergeSwapped);
    } else if (kind === 'edit') {
      const cleanTitle = editTitle.trim();
      const cleanDesc = editDescription.trim();
      if (!cleanTitle || !cleanDesc) {
        editError = 'Title and description are required.';
        return;
      }
      const p = Number(editPriority);
      if (!Number.isFinite(p) || p < 0 || p > 10000) {
        editError = 'Priority must be between 0 and 10000.';
        return;
      }
      void onConfirmEdit?.({
        title: cleanTitle,
        description: cleanDesc,
        repo_path: editRepoPath.trim() || null,
        priority: Math.round(p),
        risk_level: editRiskLevel,
      });
    }
  }

  function handleModalKeydown(ev: KeyboardEvent): void {
    if (!open || !kind) return;
    if (kind === 'replan' && !ev.ctrlKey && !ev.altKey && !ev.metaKey) {
      if (ev.key === '1' && note.length === 0) {
        ev.preventDefault();
        replanMode = 'fresh';
        return;
      }
      if (ev.key === '2' && note.length === 0) {
        ev.preventDefault();
        replanMode = 'extend';
        return;
      }
    }
    if (kind === 'merge' && ev.key.toLowerCase() === 's' && !ev.ctrlKey && !ev.altKey && !ev.metaKey) {
      const tag = (ev.target as HTMLElement | null)?.tagName;
      if (tag !== 'INPUT' && tag !== 'TEXTAREA' && tag !== 'SELECT') {
        ev.preventDefault();
        mergeSwapped = !mergeSwapped;
        return;
      }
    }
    const isEnter =
      ev.key === 'Enter' ||
      ev.key === 'Return' ||
      ev.code === 'Enter' ||
      ev.code === 'NumpadEnter' ||
      ev.keyCode === 13;
    if (isEnter && kind !== 'edit' && !ev.shiftKey) {
      ev.preventDefault();
      submitCurrent();
    }
  }

  const badgeText = $derived.by(() => {
    switch (kind) {
      case 'replan':
        return 'REPLAN';
      case 'park':
        return 'PARK';
      case 'ship':
        return 'SHIP';
      case 'merge':
        return 'MERGE';
      case 'edit':
        return 'EDIT';
      case 'deny':
        return 'DENY';
      case 'delete':
        return 'DELETE';
      default:
        return '';
    }
  });

  const badgeClass = $derived.by(() => {
    switch (kind) {
      case 'replan':
      case 'deny':
      case 'delete':
        return 'border-rose-500/50 bg-rose-500/15 text-rose-700 dark:text-rose-200';
      case 'park':
        return 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:text-amber-200';
      case 'ship':
        return 'border-emerald-500/50 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
      case 'merge':
      case 'edit':
      default:
        return 'border-sky-500/50 bg-sky-500/15 text-sky-700 dark:text-sky-200';
    }
  });
</script>

<svelte:window onkeydown={handleModalKeydown} />

<Modal
  open={open && Boolean(kind) && Boolean(card)}
  {onClose}
  ariaLabel={`${badgeText} ${card?.short_id ?? ''}`}
  maxWidthClass={kind === 'merge' ? 'max-w-2xl' : 'max-w-lg'}
  zIndexClass="z-[72]"
  bodyClass="p-4"
>
  {#snippet header()}
    <div class="flex items-center justify-between gap-2">
      <div class="flex min-w-0 items-center gap-2">
        <span class="rounded border px-1.5 py-0.5 font-mono text-[10px] font-semibold tracking-wider {badgeClass}">
          {badgeText}
        </span>
        <code class="font-mono text-xs font-semibold text-sky-700 dark:text-sky-300">
          {card?.short_id}
        </code>
        <span class="truncate text-xs font-medium text-slate-800 dark:text-slate-200">
          {card?.title}
        </span>
      </div>
      <button
        type="button"
        onclick={onClose}
        class="rounded-md border border-slate-300 bg-slate-50 px-2 py-0.5 text-[11px] font-medium text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300"
      >
        Esc
      </button>
    </div>
  {/snippet}

  {#if kind === 'replan' && card}
    <div data-testid="board-replan-modal" class="space-y-3 text-xs">
      <div class="text-[11px] font-medium text-slate-600 dark:text-slate-300">
        Choose replan strategy:
      </div>

      <div class="space-y-2">
        <button
          type="button"
          data-replan-mode="fresh"
          aria-pressed={replanMode === 'fresh'}
          onclick={() => (replanMode = 'fresh')}
          class="flex w-full items-start gap-2.5 rounded-lg border px-3 py-2.5 text-left transition {replanMode === 'fresh'
            ? 'border-sky-500 bg-sky-500/10 ring-1 ring-sky-500/40 dark:bg-sky-500/15'
            : 'border-slate-200 bg-slate-50/70 hover:border-slate-400 dark:border-slate-700 dark:bg-slate-950/60'}"
        >
          <span
            class="mt-0.5 h-3.5 w-3.5 shrink-0 rounded-full border-2 {replanMode === 'fresh'
              ? 'border-sky-500 bg-sky-500 ring-2 ring-inset ring-white dark:ring-slate-900'
              : 'border-slate-400 dark:border-slate-600'}"
          ></span>
          <div>
            <div class="font-semibold text-slate-900 dark:text-slate-100">
              1 · Replan Fresh
            </div>
            <div class="text-[11px] text-slate-500 dark:text-slate-400">
              Wipe old worktree &amp; branch, start clean spec pass from main.
            </div>
          </div>
        </button>

        <button
          type="button"
          data-replan-mode="extend"
          aria-pressed={replanMode === 'extend'}
          onclick={() => (replanMode = 'extend')}
          class="flex w-full items-start gap-2.5 rounded-lg border px-3 py-2.5 text-left transition {replanMode === 'extend'
            ? 'border-sky-500 bg-sky-500/10 ring-1 ring-sky-500/40 dark:bg-sky-500/15'
            : 'border-slate-200 bg-slate-50/70 hover:border-slate-400 dark:border-slate-700 dark:bg-slate-950/60'}"
        >
          <span
            class="mt-0.5 h-3.5 w-3.5 shrink-0 rounded-full border-2 {replanMode === 'extend'
              ? 'border-sky-500 bg-sky-500 ring-2 ring-inset ring-white dark:ring-slate-900'
              : 'border-slate-400 dark:border-slate-600'}"
          ></span>
          <div>
            <div class="font-semibold text-slate-900 dark:text-slate-100">
              2 · Extend on Branch
            </div>
            <div class="text-[11px] text-slate-500 dark:text-slate-400">
              Keep current diff &amp; worktree as base for follow-up planning.
            </div>
          </div>
        </button>
      </div>

      <label class="block space-y-1">
        <div class="flex items-center justify-between text-[10px] font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
          <span>Optional note (auto-focused)</span>
          <span class="font-normal text-slate-500 normal-case">blank OK</span>
        </div>
        <input
          bind:this={noteInputEl}
          type="text"
          aria-label="Optional replan note"
          bind:value={note}
          placeholder="Optional guidance for planner (leave blank to skip)…"
          class="w-full rounded-lg border border-sky-500/70 bg-white px-3 py-2 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:ring-2 focus:ring-sky-500/25 focus:outline-none dark:bg-slate-950 dark:text-slate-100 dark:placeholder-slate-500"
        />
      </label>
    </div>
  {:else if kind === 'park' && card}
    <div data-testid="board-park-modal" class="space-y-3 text-xs">
      <div class="flex flex-wrap gap-1.5" role="group" aria-label="Park reason">
        {#each [
          { key: 'paused-in-review', label: 'Paused in Review' },
          { key: 'blocked', label: 'Blocked' },
          { key: 'someday', label: 'Someday' },
        ] as const as opt (opt.key)}
          <button
            type="button"
            onclick={() => (parkReason = opt.key)}
            aria-pressed={parkReason === opt.key}
            class="rounded-md border px-2.5 py-1 text-[11px] font-medium transition {parkReason === opt.key
              ? 'border-amber-500 bg-amber-500/20 text-amber-900 dark:text-amber-100'
              : 'border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300'}"
          >
            {opt.label}
          </button>
        {/each}
      </div>

      <label class="block space-y-1">
        <span class="text-[10px] font-semibold tracking-wider text-slate-500 uppercase">
          Optional note (blank OK)
        </span>
        <input
          bind:this={noteInputEl}
          type="text"
          aria-label="Optional park note"
          bind:value={note}
          placeholder="Optional reason for parking (Enter confirms immediately)…"
          class="w-full rounded-lg border border-sky-500/60 bg-white px-3 py-2 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:bg-slate-950 dark:text-slate-100"
        />
      </label>
    </div>
  {:else if kind === 'ship' && card}
    <div data-testid="board-ship-modal" class="space-y-3 text-xs">
      <p class="text-slate-700 dark:text-slate-300">
        Approve and queue <strong>{card.short_id}</strong> for serial ship &amp; merge.
      </p>
      <label class="block space-y-1">
        <span class="text-[10px] font-semibold tracking-wider text-slate-500 uppercase">
          Optional shipping note (blank OK)
        </span>
        <input
          bind:this={noteInputEl}
          type="text"
          aria-label="Optional ship note"
          bind:value={note}
          placeholder="Optional note (Enter ships immediately)…"
          class="w-full rounded-lg border border-emerald-500/60 bg-white px-3 py-2 text-xs text-slate-900 placeholder-slate-400 focus:border-emerald-500 focus:outline-none dark:bg-slate-950 dark:text-slate-100"
        />
      </label>
    </div>
  {:else if kind === 'deny' && card}
    <div data-testid="board-deny-modal" class="space-y-3 text-xs">
      <p class="text-slate-700 dark:text-slate-300">
        Dismiss / park <strong>{card.short_id}</strong>.
      </p>
      <label class="block space-y-1">
        <span class="text-[10px] font-semibold tracking-wider text-rose-700 uppercase dark:text-rose-300">
          Optional reason (blank OK)
        </span>
        <input
          bind:this={noteInputEl}
          type="text"
          aria-label="Optional deny note"
          bind:value={note}
          placeholder="Optional reason (Enter confirms immediately)…"
          class="w-full rounded-lg border border-rose-500/60 bg-white px-3 py-2 text-xs text-slate-900 placeholder-slate-400 focus:border-rose-500 focus:outline-none dark:bg-slate-950 dark:text-slate-100"
        />
      </label>
    </div>
  {:else if kind === 'delete' && card}
    <div data-testid="board-delete-modal" class="space-y-3 text-xs">
      <p class="text-slate-700 dark:text-slate-300">
        Permanently delete <strong>{card.short_id}</strong> ({card.status})?
      </p>
      <div class="rounded-lg border border-slate-200 bg-slate-50/80 px-3 py-2 text-[11px] text-slate-700 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-300">
        <div class="font-medium text-slate-900 dark:text-slate-100">{card.title}</div>
        <p class="mt-1 text-slate-500 dark:text-slate-400">
          This removes the card from Postgres, cleans up its worktree/artifacts, and settles any pending gate notices. This cannot be undone.
        </p>
      </div>
      {#if card.active_dagu_run_id}
        <div
          role="alert"
          class="rounded-lg border border-rose-500/50 bg-rose-500/10 px-3 py-2 text-[11px] text-rose-700 dark:text-rose-200"
        >
          Cannot delete while run <code>{card.active_dagu_run_id}</code> is active — Park this card first.
        </div>
      {/if}
    </div>
  {:else if kind === 'merge' && card}
    <div data-testid="board-merge-modal" class="space-y-3 text-xs">
      {#if mergeCandidates.length === 0}
        <p class="rounded-lg border border-dashed border-slate-300 py-6 text-center text-slate-500 dark:border-slate-700">
          No eligible merge candidates in the same lane ({card.status}{card.park_reason ? ` / ${card.park_reason}` : ''}).
        </p>
      {:else}
        <div class="flex flex-wrap items-center justify-between gap-2">
          <label class="flex min-w-0 flex-1 items-center gap-2">
            <span class="shrink-0 font-medium text-slate-600 dark:text-slate-400">Pair with:</span>
            <select
              aria-label="Merge pair card"
              bind:value={selectedTargetId}
              class="min-w-0 flex-1 rounded-md border border-slate-300 bg-white px-2 py-1 text-xs dark:border-slate-700 dark:bg-slate-950"
            >
              {#each mergeCandidates as cand (cand.card.id)}
                <option value={cand.card.id}>
                  {cand.card.short_id} — {cand.card.title} ({cand.card.privacy_scope})
                </option>
              {/each}
            </select>
          </label>

          <button
            type="button"
            data-testid="merge-swap-btn"
            onclick={() => (mergeSwapped = !mergeSwapped)}
            class="shrink-0 rounded-md border border-sky-500/50 bg-sky-500/15 px-2.5 py-1 text-[11px] font-semibold text-sky-700 hover:bg-sky-500/25 dark:text-sky-200"
          >
            ⇄ Swap Target ↔ Source (s)
          </button>
        </div>

        {#if effectiveSourceCard && effectiveTargetCard}
          <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-[1fr_auto_1fr] sm:items-stretch">
            <div class="rounded-lg border border-emerald-500/45 bg-emerald-500/5 p-3 dark:bg-emerald-950/20">
              <div class="flex items-center justify-between text-[10px]">
                <span class="font-semibold tracking-wider text-emerald-700 uppercase dark:text-emerald-300">
                  Target (Keep)
                </span>
                <span class="font-mono text-[9px] text-slate-500">
                  {effectiveTargetCard.privacy_scope === 'private_required' ? 'PRIVATE' : 'HYBRID'}
                </span>
              </div>
              <div class="mt-1 font-mono text-xs font-semibold text-sky-700 dark:text-sky-300">
                {effectiveTargetCard.short_id}
              </div>
              <div class="mt-0.5 font-medium text-slate-900 dark:text-slate-100">
                {effectiveTargetCard.title}
              </div>
              <p class="mt-1 line-clamp-3 text-[11px] text-slate-500 dark:text-slate-400">
                {effectiveTargetCard.description}
              </p>
            </div>

            <div class="flex items-center justify-center font-bold text-slate-400">
              <span class="hidden sm:inline">←</span>
              <span class="sm:hidden">↑</span>
            </div>

            <div class="rounded-lg border border-amber-500/45 bg-amber-500/5 p-3 dark:bg-amber-950/20">
              <div class="flex items-center justify-between text-[10px]">
                <span class="font-semibold tracking-wider text-amber-800 uppercase dark:text-amber-300">
                  Source (Merge &amp; Archive)
                </span>
                <span class="font-mono text-[9px] text-slate-500">
                  {effectiveSourceCard.privacy_scope === 'private_required' ? 'PRIVATE' : 'HYBRID'}
                </span>
              </div>
              <div class="mt-1 font-mono text-xs font-semibold text-sky-700 dark:text-sky-300">
                {effectiveSourceCard.short_id}
              </div>
              <div class="mt-0.5 font-medium text-slate-900 dark:text-slate-100">
                {effectiveSourceCard.title}
              </div>
              <p class="mt-1 line-clamp-3 text-[11px] text-slate-500 dark:text-slate-400">
                {effectiveSourceCard.description}
              </p>
            </div>
          </div>
        {/if}

        {#if mergePrivacyConflict}
          <div
            role="alert"
            class="rounded-lg border border-rose-500/50 bg-rose-500/10 px-3 py-2 text-[11px] text-rose-700 dark:text-rose-200"
          >
            Cannot merge <code>private_required</code> into <code>non_private</code>. Press <strong>Swap (s)</strong> to keep the private card as Target.
          </div>
        {/if}
      {/if}
    </div>
  {:else if kind === 'edit' && card}
    <form
      data-testid="board-edit-modal"
      onsubmit={(e) => {
        e.preventDefault();
        submitCurrent();
      }}
      class="space-y-3 text-xs"
    >
      <label class="block space-y-1">
        <span class="font-medium text-slate-700 dark:text-slate-300">Title</span>
        <input
          bind:this={titleInputEl}
          type="text"
          aria-label="Edit title"
          bind:value={editTitle}
          class="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
        />
      </label>

      <label class="block space-y-1">
        <span class="font-medium text-slate-700 dark:text-slate-300">Description</span>
        <textarea
          rows="4"
          aria-label="Edit description"
          bind:value={editDescription}
          class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
        ></textarea>
      </label>

      <div class="grid grid-cols-3 gap-2">
        <label class="space-y-1">
          <span class="font-medium text-slate-700 dark:text-slate-300">Repo Path</span>
          <input
            type="text"
            aria-label="Edit repository path"
            bind:value={editRepoPath}
            class="w-full rounded-md border border-slate-300 bg-white px-2 py-1 font-mono text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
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
            class="w-full rounded-md border border-slate-300 bg-white px-2 py-1 font-mono text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
          />
        </label>
        <label class="space-y-1">
          <span class="font-medium text-slate-700 dark:text-slate-300">Risk</span>
          <select
            aria-label="Edit risk level"
            bind:value={editRiskLevel}
            class="w-full rounded-md border border-slate-300 bg-white px-2 py-1 text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
          >
            <option value="low">low</option>
            <option value="high">high</option>
          </select>
        </label>
      </div>

      {#if editError}
        <div role="alert" class="rounded-md border border-rose-500/45 bg-rose-500/10 p-2 text-rose-700 dark:text-rose-200">
          {editError}
        </div>
      {/if}
    </form>
  {/if}

  {#snippet footer()}
    <div class="flex flex-wrap items-center justify-between gap-2 text-[11px]">
      <span class="text-slate-500 dark:text-slate-400">
        {kind === 'edit'
          ? 'Save or Esc to cancel'
          : kind === 'delete'
            ? 'Enter = Permanently delete · Esc = Cancel'
            : 'Enter = Confirm (note optional) · Esc = Cancel'}
      </span>
      <div class="flex items-center gap-2">
        <button
          type="button"
          onclick={onClose}
          class="rounded-md border border-slate-300 bg-white px-3 py-1 font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
        >
          Cancel (Esc)
        </button>
        <button
          type="button"
          disabled={busy ||
            (kind === 'delete' && Boolean(card?.active_dagu_run_id)) ||
            (kind === 'merge' && (!effectiveTargetCard || mergePrivacyConflict || mergeCandidates.length === 0))}
          onclick={submitCurrent}
          class="rounded-md px-3.5 py-1 font-semibold text-white transition disabled:opacity-45 {kind === 'ship'
            ? 'bg-emerald-600 hover:bg-emerald-500'
            : kind === 'deny' || kind === 'replan' || kind === 'delete'
              ? 'bg-rose-600 hover:bg-rose-500'
              : kind === 'park'
                ? 'bg-amber-600 hover:bg-amber-500'
                : 'bg-sky-600 hover:bg-sky-500'}"
        >
          {#if busy}
            Working…
          {:else if kind === 'replan'}
            Confirm Replan (Enter)
          {:else if kind === 'park'}
            Confirm Park (Enter)
          {:else if kind === 'ship'}
            Confirm Ship (Enter)
          {:else if kind === 'deny'}
            Confirm Deny (Enter)
          {:else if kind === 'delete'}
            Confirm Delete (Enter)
          {:else if kind === 'merge'}
            Confirm Merge (Enter)
          {:else}
            Save Changes
          {/if}
        </button>
      </div>
    </div>
  {/snippet}
</Modal>
