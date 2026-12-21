<script lang="ts">
  import {
    BOARD_COLUMNS,
    formatStageRouteSummary,
    groupCardsByColumn,
  } from '../lib/board';
  import { fmtRelativeTime } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type { BoardPrivacyScope, BoardRiskLevel } from '../lib/types';
  import BoardCardDetailModal from './BoardCardDetailModal.svelte';
  import ValidityCalibrationPanel from './ValidityCalibrationPanel.svelte';

  let subTab = $state<'kanban' | 'calibration'>('kanban');
  let scopeFilter = $state<'all' | BoardPrivacyScope>('all');
  let showNewCardModal = $state<boolean>(false);

  // New card form state
  let newTitle = $state<string>('');
  let newDescription = $state<string>('');
  let newScope = $state<BoardPrivacyScope>('private_required');
  let newStatus = $state<'ideas' | 'backlog'>('backlog');
  let newRisk = $state<BoardRiskLevel>('low');
  let newRepoPath = $state<string>('');
  let creating = $state<boolean>(false);

  const cards = $derived(appStore.overview?.board?.cards ?? []);
  const wip = $derived(appStore.overview?.board?.wip ?? {});
  const grouped = $derived(groupCardsByColumn(cards, scopeFilter));

  const visibleColumns = $derived(
    BOARD_COLUMNS.filter((col) => !col.hideWhenEmpty || grouped[col.key].length > 0),
  );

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
        <h1 class="text-lg font-semibold tracking-tight text-slate-100">Hybrid Work Board</h1>
        <p class="text-xs text-slate-400">
          Privacy-scoped Local/Cloud lifecycle pipeline & Validity Gate calibration.
        </p>
      </div>

      <!-- Sub-tab toggle -->
      <div class="inline-flex rounded-lg border border-slate-800 bg-slate-900 p-0.5 text-xs">
        <button
          type="button"
          onclick={() => (subTab = 'kanban')}
          class="rounded-md px-3 py-1 font-medium transition {subTab === 'kanban'
            ? 'bg-sky-500/20 text-sky-100'
            : 'text-slate-400 hover:text-slate-200'}"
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
            ? 'bg-sky-500/20 text-sky-100'
            : 'text-slate-400 hover:text-slate-200'}"
        >
          Validity Calibration
        </button>
      </div>
    </div>

    <div class="flex flex-wrap items-center gap-2">
      <!-- WIP telemetry badges -->
      <div class="hidden items-center gap-1.5 text-[11px] text-slate-400 xl:flex">
        <span class="rounded-full border border-slate-800 bg-slate-900 px-2 py-0.5">
          Local P:{wip.local_planning ?? 0}/{wip.local_planning_cap ?? 1} · B:{wip.local_building ?? 0}/{wip.local_building_cap ?? 1}
        </span>
        <span class="rounded-full border border-slate-800 bg-slate-900 px-2 py-0.5">
          Cloud P:{wip.cloud_planning ?? 0}/{wip.cloud_planning_cap ?? 2} · B:{wip.cloud_building ?? 0}/{wip.cloud_building_cap ?? 2} · V:{wip.cloud_verifying ?? 0}/{wip.cloud_verifying_cap ?? 2}
        </span>
      </div>

      {#if subTab === 'kanban'}
        <select
          aria-label="Filter by privacy scope"
          bind:value={scopeFilter}
          class="rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-200"
        >
          <option value="all">All Scopes</option>
          <option value="private_required">Private Only</option>
          <option value="non_private">Non-Private Hybrid</option>
        </select>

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
    <!-- Horizontal Scrollable Kanban Columns -->
    <div class="thin-scroll flex gap-3 overflow-x-auto pb-4">
      {#each visibleColumns as col (col.key)}
        <div
          class="flex w-72 shrink-0 flex-col rounded-xl border border-slate-800/90 bg-slate-900/60"
        >
          <div class="flex items-center justify-between border-b border-slate-800/80 px-3 py-2.5">
            <span class="text-xs font-semibold text-slate-200">{col.label}</span>
            <span
              class="rounded-full bg-slate-800 px-2 py-0.5 font-mono text-[11px] font-semibold text-slate-300"
            >
              {grouped[col.key].length}
            </span>
          </div>

          <div class="thin-scroll flex max-h-[calc(100vh-230px)] flex-col gap-2 overflow-y-auto p-2.5">
            {#if grouped[col.key].length === 0}
              <div class="rounded-lg border border-dashed border-slate-800/80 py-6 text-center text-[11px] text-slate-500">
                Empty
              </div>
            {:else}
              {#each grouped[col.key] as card (card.id)}
                <button
                  type="button"
                  onclick={() => void appStore.openBoardCard(card.id)}
                  class="group rounded-lg border border-slate-800 bg-slate-950/80 p-3 text-left transition hover:border-sky-500/50 hover:bg-slate-900"
                >
                  <div class="flex items-center justify-between gap-1.5">
                    <code class="text-[11px] font-semibold text-sky-300">{card.short_id}</code>
                    <span
                      class="rounded-full border px-1.5 py-0.2 text-[10px] font-semibold {card.privacy_scope ===
                      'private_required'
                        ? 'border-sky-500/40 bg-sky-500/15 text-sky-200'
                        : 'border-violet-500/40 bg-violet-500/15 text-violet-200'}"
                    >
                      {card.privacy_scope === 'private_required' ? 'PRIVATE' : 'HYBRID'}
                    </span>
                  </div>

                  <div class="mt-1.5 line-clamp-2 text-xs font-semibold text-slate-100 group-hover:text-white">
                    {card.title}
                  </div>

                  <div class="mt-2 flex flex-wrap items-center gap-1.5 text-[10px] text-slate-400">
                    <span class="rounded bg-slate-800/90 px-1.5 py-0.5 font-mono text-slate-300">
                      {formatStageRouteSummary(card)}
                    </span>
                    {#if card.risk_level === 'high'}
                      <span class="rounded bg-rose-500/20 px-1.5 py-0.5 font-semibold text-rose-200">
                        HIGH
                      </span>
                    {/if}
                    {#if card.revision_count > 0}
                      <span class="rounded bg-amber-500/15 px-1.5 py-0.5 text-amber-200">
                        rev {card.revision_count}
                      </span>
                    {/if}
                  </div>

                  <div class="mt-2 flex items-center justify-between text-[10px] text-slate-500">
                    <span>p{card.priority}</span>
                    <span>{fmtRelativeTime(card.updated_at)}</span>
                  </div>
                </button>
              {/each}
            {/if}
          </div>
        </div>
      {/each}
    </div>
  {/if}
</section>

<!-- Card Detail Drawer/Modal -->
<BoardCardDetailModal />

<!-- New Card Modal -->
{#if showNewCardModal}
  <div
    role="dialog"
    aria-modal="true"
    aria-labelledby="new-card-title"
    class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4 backdrop-blur-sm"
  >
    <form
      onsubmit={submitNewCard}
      class="w-full max-w-lg space-y-4 rounded-xl border border-slate-700 bg-slate-900 p-5 shadow-2xl"
    >
      <div class="flex items-center justify-between">
        <h2 id="new-card-title" class="text-sm font-semibold text-slate-100">Create Board Card</h2>
        <button
          type="button"
          onclick={() => (showNewCardModal = false)}
          class="text-xs text-slate-400 hover:text-white"
        >
          ✕
        </button>
      </div>

      <label class="block space-y-1 text-xs">
        <span class="font-medium text-slate-300">Title</span>
        <input
          type="text"
          required
          bind:value={newTitle}
          placeholder="Concise task title"
          class="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100 focus:border-sky-500 focus:outline-none"
        />
      </label>

      <label class="block space-y-1 text-xs">
        <span class="font-medium text-slate-300">Description (Markdown)</span>
        <textarea
          rows="4"
          required
          bind:value={newDescription}
          placeholder="Goal, acceptance criteria, and constraints…"
          class="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100 focus:border-sky-500 focus:outline-none"
        ></textarea>
      </label>

      <div class="grid grid-cols-3 gap-2 text-xs">
        <label class="space-y-1">
          <span class="font-medium text-slate-300">Privacy Scope</span>
          <select
            bind:value={newScope}
            class="w-full rounded-lg border border-slate-700 bg-slate-950 px-2 py-1.5 text-slate-100"
          >
            <option value="private_required">Private (Local)</option>
            <option value="non_private">Non-Private</option>
          </select>
        </label>

        <label class="space-y-1">
          <span class="font-medium text-slate-300">Initial Column</span>
          <select
            bind:value={newStatus}
            class="w-full rounded-lg border border-slate-700 bg-slate-950 px-2 py-1.5 text-slate-100"
          >
            <option value="backlog">Backlog</option>
            <option value="ideas">Ideas</option>
          </select>
        </label>

        <label class="space-y-1">
          <span class="font-medium text-slate-300">Risk Level</span>
          <select
            bind:value={newRisk}
            class="w-full rounded-lg border border-slate-700 bg-slate-950 px-2 py-1.5 text-slate-100"
          >
            <option value="low">Low</option>
            <option value="high">High</option>
          </select>
        </label>
      </div>

      <label class="block space-y-1 text-xs">
        <span class="font-medium text-slate-300">Repo Path (optional)</span>
        <input
          type="text"
          bind:value={newRepoPath}
          placeholder="/path/to/repo"
          class="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-slate-100 focus:border-sky-500 focus:outline-none"
        />
      </label>

      <div class="flex justify-end gap-2 pt-2">
        <button
          type="button"
          onclick={() => (showNewCardModal = false)}
          class="rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800"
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
