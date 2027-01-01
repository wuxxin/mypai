<script lang="ts">
  import {
    ALL_HOTKEYS,
    filterHotkeys,
    groupHotkeysByCategory,
    type HotkeyEntry,
  } from '../lib/hotkeys';
  import Modal from './Modal.svelte';

  interface Props {
    open: boolean;
    onClose: () => void;
    initialQuery?: string;
    entries?: readonly HotkeyEntry[];
  }

  let {
    open,
    onClose,
    initialQuery = '',
    entries = ALL_HOTKEYS,
  }: Props = $props();

  let searchQuery = $state<string>('');
  let searchInputEl = $state<HTMLInputElement | null>(null);

  $effect(() => {
    if (open) {
      searchQuery = initialQuery;
      const timer = setTimeout(() => {
        searchInputEl?.focus({ preventScroll: true });
        searchInputEl?.select();
      }, 0);
      return () => clearTimeout(timer);
    }
  });

  const filtered = $derived(filterHotkeys(searchQuery, entries));
  const grouped = $derived(groupHotkeysByCategory(filtered));

  function handleSearchKeydown(ev: KeyboardEvent): void {
    if (ev.key === 'Escape') {
      ev.preventDefault();
      ev.stopPropagation();
      if (searchQuery.trim().length > 0) {
        searchQuery = '';
      } else {
        onClose();
      }
    }
  }
</script>

<Modal
  {open}
  {onClose}
  ariaLabel="Hotkeys and Usage Reference"
  maxWidthClass="max-w-3xl"
  zIndexClass="z-[75]"
  bodyClass="p-4"
>
  {#snippet header()}
    <div class="space-y-2.5">
      <div class="flex items-center justify-between gap-2">
        <div>
          <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
            /hotkeys · Keyboard Reference
          </h2>
          <p class="text-[11px] text-slate-500 dark:text-slate-400">
            Conflict-free German ISO QWERTZ keymap · Press <kbd class="rounded border border-slate-300 bg-slate-100 px-1 py-0.2 font-mono text-[10px] dark:border-slate-700 dark:bg-slate-800">?</kbd> anytime · <kbd class="rounded border border-slate-300 bg-slate-100 px-1 py-0.2 font-mono text-[10px] dark:border-slate-700 dark:bg-slate-800">Esc</kbd> closes
          </p>
        </div>
        <button
          type="button"
          onclick={onClose}
          aria-label="Close hotkeys modal"
          class="rounded-md border border-slate-300 bg-slate-50 px-2 py-0.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
        >
          Esc
        </button>
      </div>

      <div class="relative">
        <input
          bind:this={searchInputEl}
          data-testid="hotkeys-search-input"
          type="search"
          aria-label="Filter hotkeys"
          bind:value={searchQuery}
          onkeydown={handleSearchKeydown}
          placeholder="Search shortcut chord, action, or description (e.g. replan, halo, Super+Shift)…"
          class="w-full rounded-lg border border-sky-500/70 bg-slate-50 py-1.5 pr-16 pl-3 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:ring-2 focus:ring-sky-500/25 focus:outline-none dark:bg-slate-950 dark:text-slate-100 dark:placeholder-slate-500"
        />
        <span class="pointer-events-none absolute top-1/2 right-2.5 -translate-y-1/2 font-mono text-[10px] text-slate-500">
          {filtered.length}/{entries.length}
        </span>
      </div>
    </div>
  {/snippet}

  {#if grouped.length === 0}
    <div
      data-testid="hotkeys-empty-state"
      class="rounded-lg border border-dashed border-slate-300 py-10 text-center text-xs text-slate-500 dark:border-slate-700 dark:text-slate-400"
    >
      No shortcuts match “{searchQuery}”. Press Esc to clear filter.
    </div>
  {:else}
    <div data-testid="hotkeys-list" class="space-y-4">
      {#each grouped as group (group.category)}
        <section data-hotkey-category={group.category} class="space-y-1.5">
          <h3 class="text-[10px] font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
            {group.label}
          </h3>
          <div class="divide-y divide-slate-200/80 overflow-hidden rounded-lg border border-slate-200 bg-slate-50/60 dark:divide-slate-800/80 dark:border-slate-800 dark:bg-slate-950/60">
            {#each group.items as item (item.id)}
              <div
                data-hotkey-id={item.id}
                class="flex flex-col gap-1 px-3 py-2 text-xs sm:flex-row sm:items-center sm:justify-between sm:gap-3"
              >
                <div class="flex flex-wrap items-center gap-1 sm:w-[210px] sm:shrink-0">
                  {#each item.chords as chord (chord)}
                    <kbd class="rounded border border-slate-300 bg-white px-1.5 py-0.5 font-mono text-[10px] font-semibold text-sky-700 shadow-xs dark:border-slate-700 dark:bg-slate-900 dark:text-sky-300">
                      {chord}
                    </kbd>
                  {/each}
                </div>
                <div class="min-w-0 flex-1">
                  <div class="font-medium text-slate-900 dark:text-slate-100">
                    {item.label}
                  </div>
                  <div class="text-[11px] text-slate-500 dark:text-slate-400">
                    {item.description}
                  </div>
                </div>
              </div>
            {/each}
          </div>
        </section>
      {/each}
    </div>
  {/if}
</Modal>
