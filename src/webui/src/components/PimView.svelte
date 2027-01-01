<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import type { BioHistoryFilter } from '../lib/biofeedback';
  import { fmtClockTime, fmtRelativeTime, fmtShortDateTime } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type {
    BioFeedbackUiSnapshotResponse,
    PimCalendarEvent,
    PimMailEnvelope,
    PimSubTab,
    PimUiSnapshotResponse,
  } from '../lib/types';
  import BioFeedbackPanel from './BioFeedbackPanel.svelte';

  interface Props {
    wide?: boolean;
    halfPane?: 'left' | 'right';
    onHalfPaneChange?: (pane: 'left' | 'right') => void;
    bioFocused?: boolean;
    onDiscussItem?: (ctx: { kind: string; id: string; title: string; summary?: string }) => void;
    initialSubTab?: PimSubTab;
    initialPim?: PimUiSnapshotResponse | null;
    initialBioFeedback?: BioFeedbackUiSnapshotResponse | null;
    initialBioFeedbackError?: string | null;
    initialBioHistoryFilter?: BioHistoryFilter;
  }

  let {
    wide = true,
    halfPane: halfPaneProp,
    onHalfPaneChange,
    bioFocused = false,
    onDiscussItem,
    initialSubTab,
    initialPim,
    initialBioFeedback,
    initialBioFeedbackError = null,
    initialBioHistoryFilter = 'all',
  }: Props = $props();

  const isBioFocused = $derived(
    bioFocused || initialSubTab === 'bio' || appStore.pimTab === 'bio',
  );

  let internalHalfPane = $state<'left' | 'right'>(
    untrack(() => (bioFocused || initialSubTab === 'bio' || appStore.pimTab === 'bio' ? 'right' : 'left')),
  );
  let focusedPimKey = $state<string | null>(null);

  $effect(() => {
    if (isBioFocused) {
      if (halfPaneProp !== 'right') {
        setHalfPane('right');
      } else {
        internalHalfPane = 'right';
      }
    }
  });

  onMount(() => {
    if (initialPim === undefined && !appStore.pim && !appStore.pimLoading) {
      void appStore.refreshPim();
    }
    if (initialBioFeedback === undefined && !appStore.bioFeedback && !appStore.bioFeedbackLoading) {
      void appStore.refreshBioFeedback();
    }
  });

  const activeHalfPane = $derived<'left' | 'right'>(halfPaneProp ?? internalHalfPane);
  const pim = $derived(initialPim !== undefined ? initialPim : appStore.pim);
  const bioData = $derived(
    initialBioFeedback !== undefined ? initialBioFeedback : appStore.bioFeedback,
  );
  const bioError = $derived(initialBioFeedbackError ?? appStore.bioFeedbackError);

  const todayEvents = $derived(pim?.calendar?.today ?? []);
  const upcomingEvents = $derived(pim?.calendar?.upcoming ?? []);
  const envelopes = $derived(pim?.mail?.envelopes ?? []);
  const unreadCount = $derived(pim?.mail?.unread_count ?? 0);
  const errorMap = $derived<Record<string, string>>(pim?.errors ?? {});
  const errorEntries = $derived(Object.entries(errorMap));
  const isDegraded = $derived(
    Boolean(pim && ((pim as { degraded?: boolean }).degraded || errorEntries.length > 0)),
  );
  const calendarError = $derived(errorMap.calendar ?? errorMap.snapshot ?? null);
  const syncError = $derived(errorMap.sync ?? null);
  const mailError = $derived(errorMap.mail ?? errorMap.snapshot ?? null);
  const contactsError = $derived(errorMap.contacts ?? null);

  function setHalfPane(next: 'left' | 'right'): void {
    internalHalfPane = next;
    onHalfPaneChange?.(next);
  }

  function eventTitle(ev: PimCalendarEvent): string {
    return ev.title || ev.summary || '(Untitled event)';
  }

  function eventStartRef(ev: PimCalendarEvent): string | null | undefined {
    return (ev as { start_iso?: string | null }).start_iso ?? ev.start;
  }

  function eventEndRef(ev: PimCalendarEvent): string | null | undefined {
    return (ev as { end_iso?: string | null }).end_iso ?? ev.end;
  }

  function eventTimeRange(ev: PimCalendarEvent): string {
    if (ev.all_day) return 'All day';
    const start = fmtClockTime(eventStartRef(ev));
    const endRaw = eventEndRef(ev);
    const end = endRaw ? fmtClockTime(endRaw) : null;
    return end ? `${start} – ${end}` : start;
  }

  function sameEvent(a: PimCalendarEvent | null | undefined, b: PimCalendarEvent): boolean {
    if (!a) return false;
    return (
      eventTitle(a) === eventTitle(b) &&
      String(eventStartRef(a) ?? '') === String(eventStartRef(b) ?? '')
    );
  }

  // Fold Active/Up-Next directly into Today list to eliminate duplicate cards
  const foldedTodayRows = $derived.by(() => {
    const out: Array<{
      ev: PimCalendarEvent;
      highlight: 'now' | 'next' | null;
      inMinutes: number | null;
    }> = [];
    const seen = new Set<string>();
    const add = (
      ev: PimCalendarEvent,
      highlight: 'now' | 'next' | null,
      inMinutes: number | null = null,
    ) => {
      const key = `${eventTitle(ev)}::${String(eventStartRef(ev) ?? '')}`;
      if (seen.has(key)) return;
      seen.add(key);
      out.push({ ev, highlight, inMinutes });
    };

    if (pim?.active_event) {
      add(pim.active_event, 'now');
    }
    if (pim?.next_event && !sameEvent(pim.active_event, pim.next_event)) {
      add(pim.next_event, 'next', pim.next_event_in_minutes ?? null);
    }
    for (const ev of todayEvents) {
      add(ev, null);
    }
    return out;
  });

  function mailIsUnread(env: PimMailEnvelope): boolean {
    if (typeof env.unread === 'boolean') return env.unread;
    if (typeof env.seen === 'boolean') return !env.seen;
    return false;
  }

  interface PimNavItem {
    key: string;
    title: string;
    summary: string;
  }

  const pimNavItems = $derived.by<PimNavItem[]>(() => {
    const items: PimNavItem[] = [];
    for (let i = 0; i < envelopes.length; i += 1) {
      const env = envelopes[i];
      items.push({
        key: `mail:${env.id ?? i}`,
        title: env.subject || '(No subject)',
        summary: `Mail from ${env.from || env.sender || 'Unknown sender'}`,
      });
    }
    for (let i = 0; i < foldedTodayRows.length; i += 1) {
      const row = foldedTodayRows[i];
      items.push({
        key: `today:${i}`,
        title: eventTitle(row.ev),
        summary: `Today · ${eventTimeRange(row.ev)}`,
      });
    }
    for (let i = 0; i < upcomingEvents.length; i += 1) {
      const ev = upcomingEvents[i];
      items.push({
        key: `upcoming:${i}`,
        title: eventTitle(ev),
        summary: `Upcoming · ${fmtShortDateTime(eventStartRef(ev))}`,
      });
    }
    return items;
  });

  function handleDiscussPim(focusedItem?: PimNavItem | null): void {
    const summaryParts: string[] = [];
    if (unreadCount > 0) summaryParts.push(`${unreadCount} unread mail`);
    if (todayEvents.length > 0) summaryParts.push(`${todayEvents.length} events today`);
    if (onDiscussItem) {
      onDiscussItem({
        kind: 'pim',
        id: focusedItem?.key ?? 'pim-today',
        title: focusedItem?.title ?? 'Today Agenda & Inbox',
        summary: focusedItem?.summary ?? (summaryParts.join(' · ') || 'Review today agenda and mail'),
      });
      return;
    }
    appStore.navigate('chat');
  }

  function handleWindowKeydown(ev: KeyboardEvent): void {
    if (appStore.hotkeysModalOpen) return;
    if (typeof window !== 'undefined' && appStore.activeView !== 'pim' && initialPim === undefined) {
      return;
    }
    if (ev.altKey && !ev.shiftKey && !ev.ctrlKey && !ev.metaKey && ev.key.toLowerCase() === 's') {
      ev.preventDefault();
      setHalfPane(activeHalfPane === 'left' ? 'right' : 'left');
      return;
    }
    const target = ev.target as HTMLElement | null;
    const editable =
      target &&
      (target.tagName === 'INPUT' ||
        target.tagName === 'TEXTAREA' ||
        target.tagName === 'SELECT' ||
        target.isContentEditable);
    if (editable || ev.altKey || ev.shiftKey || ev.ctrlKey || ev.metaKey) {
      return;
    }

    const key = ev.key.toLowerCase();
    if (ev.key === 'Escape') {
      if (focusedPimKey) {
        focusedPimKey = null;
        return;
      }
      if (activeHalfPane === 'right') {
        setHalfPane('left');
      }
      return;
    }
    if (ev.key === 'ArrowLeft' || key === 'a') {
      ev.preventDefault();
      setHalfPane('left');
      return;
    }
    if (ev.key === 'ArrowRight' || key === 'd') {
      ev.preventDefault();
      setHalfPane('right');
      return;
    }

    // Left pane (PIM) keyboard navigation: ↑/↓ + w/s + j/k, Enter (Discuss), r (Refresh)
    if (activeHalfPane === 'left') {
      if (key === 'r') {
        ev.preventDefault();
        void appStore.refreshPim();
        return;
      }
      const moveUp = ev.key === 'ArrowUp' || key === 'w' || key === 'k';
      const moveDown = ev.key === 'ArrowDown' || key === 's' || key === 'j';
      if (moveUp || moveDown) {
        if (pimNavItems.length === 0) return;
        ev.preventDefault();
        const curIdx = focusedPimKey ? pimNavItems.findIndex((item) => item.key === focusedPimKey) : -1;
        const nextIdx = moveDown
          ? curIdx < 0
            ? 0
            : Math.min(pimNavItems.length - 1, curIdx + 1)
          : curIdx <= 0
            ? 0
            : curIdx - 1;
        const next = pimNavItems[nextIdx];
        if (next) {
          focusedPimKey = next.key;
          if (typeof document !== 'undefined') {
            const esc =
              typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
                ? CSS.escape(next.key)
                : next.key.replace(/["\\]/g, '\\$&');
            document
              .querySelector(`[data-pim-item-key="${esc}"]`)
              ?.scrollIntoView({ block: 'nearest' });
          }
        }
        return;
      }
      if (ev.key === 'Enter') {
        if (target && target.tagName === 'BUTTON') return;
        ev.preventDefault();
        const focusedItem = focusedPimKey
          ? pimNavItems.find((item) => item.key === focusedPimKey) ?? null
          : null;
        handleDiscussPim(focusedItem);
      }
    }
  }
</script>

<svelte:window onkeydown={handleWindowKeydown} />

<!-- Read-Only Mail Inbox + Today Agenda (Left 50%) & Bio-Feedback (Right 50%) -->
<section
  data-testid="pim-bio-5050-view"
  class="flex h-full min-h-0 flex-col gap-2 overflow-hidden"
>
  {#if !wide}
    <!-- Half-Screen (<1180px) Pane Toggle -->
    <div class="flex shrink-0 items-center justify-between gap-2">
      <div
        role="tablist"
        aria-label="PIM and Bio-Feedback panes"
        class="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs dark:border-slate-800 dark:bg-slate-900"
      >
        <button
          type="button"
          role="tab"
          aria-selected={activeHalfPane === 'left'}
          onclick={() => setHalfPane('left')}
          class="rounded-md px-3 py-1 font-medium transition {activeHalfPane === 'left'
            ? 'bg-sky-600 text-white'
            : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
        >
          PIM
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeHalfPane === 'right'}
          onclick={() => setHalfPane('right')}
          class="rounded-md px-3 py-1 font-medium transition {activeHalfPane === 'right'
            ? 'bg-sky-600 text-white'
            : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
        >
          Bio-Feedback
        </button>
      </div>
    </div>
  {/if}

  <div class="grid min-h-0 flex-1 gap-2.5 overflow-hidden {wide ? 'grid-cols-2' : 'grid-cols-1'}">
    <!-- LEFT 50%: PIM (Upper Passive Read-Only Mail Inbox -> Lower Interactive Agenda) -->
    {#if wide || activeHalfPane === 'left'}
      <div
        role="region"
        aria-label="PIM Mail and Agenda"
        data-testid="pim-left-pane"
        onpointerdown={() => setHalfPane('left')}
        class="flex min-h-0 flex-col overflow-hidden rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/85 {activeHalfPane === 'left'
          ? 'mypai-focus-halo'
          : ''}"
      >
        {#if appStore.pimError}
          <div class="m-3 rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-200">
            {appStore.pimError}
          </div>
        {:else if pim && !pim.configured && !isDegraded}
          <div class="flex flex-1 flex-col items-center justify-center p-6 text-center">
            <div class="text-xs font-semibold text-slate-800 dark:text-slate-200">
              PIM not configured
            </div>
            <p class="mt-1 text-[11px] text-slate-500 dark:text-slate-400">
              Calendar and mail snapshots will appear here once synced.
            </p>
          </div>
        {:else if pim}
          <!-- UPPER HALF: Strictly Read-Only Mail Inbox (zero mutating buttons) -->
          <div class="flex min-h-0 flex-1 flex-col overflow-hidden">
            <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-3 py-2 dark:border-slate-800">
              <div class="flex items-center gap-2">
                <h2 class="text-[11px] font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
                  PIM · Mail Inbox
                </h2>
                {#if mailError}
                  <span
                    data-testid="pim-mail-error-badge"
                    class="rounded-full border border-rose-500/45 bg-rose-500/15 px-2 py-0.2 text-[10px] font-semibold text-rose-800 dark:text-rose-200"
                  >
                    Mail Error
                  </span>
                {:else if unreadCount > 0}
                  <span
                    data-testid="pim-unread-badge"
                    class="rounded-full border border-sky-500/40 bg-sky-500/10 px-2 py-0.2 text-[10px] font-semibold text-sky-700 dark:bg-sky-500/15 dark:text-sky-200"
                  >
                    {unreadCount} unread
                  </span>
                {/if}
              </div>

              {#if contactsError}
                <span
                  data-testid="pim-contacts-error-badge"
                  class="rounded-full border border-amber-500/45 bg-amber-500/15 px-2 py-0.2 text-[10px] font-semibold text-amber-800 dark:text-amber-200"
                  title={contactsError}
                >
                  Contacts error
                </span>
              {/if}
            </div>

            {#if mailError}
              <div
                data-testid="pim-mail-error"
                class="mx-3 mt-2 rounded-lg border border-rose-500/40 bg-rose-500/10 px-2.5 py-2 text-xs text-rose-800 dark:text-rose-200"
              >
                <strong>Mail unavailable:</strong> {mailError}
              </div>
            {/if}

            <div class="thin-scroll min-h-0 flex-1 overflow-y-auto px-3 py-1.5">
              {#if envelopes.length === 0}
                <p class="rounded-lg border border-dashed border-slate-200 py-6 text-center text-xs text-slate-500 dark:border-slate-800">
                  {#if mailError}
                    Inbox envelopes unavailable due to IMAP error.
                  {:else if pim.mail?.configured === false}
                    Mail source not configured.
                  {:else}
                    No recent mail envelopes.
                  {/if}
                </p>
              {:else}
                <div class="divide-y divide-slate-200/75 dark:divide-slate-800/70">
                  {#each envelopes as env, idx (env.id ?? idx)}
                    <div
                      data-pim-item-key={`mail:${env.id ?? idx}`}
                      class="rounded-md px-1.5 py-2 transition {activeHalfPane === 'left' && focusedPimKey === `mail:${env.id ?? idx}`
                        ? 'mypai-focus-halo bg-sky-500/10 dark:bg-sky-500/15'
                        : ''}"
                    >
                      <div class="flex items-start justify-between gap-2">
                        <div class="flex min-w-0 items-center gap-1.5">
                          {#if mailIsUnread(env)}
                            <span
                              class="h-1.5 w-1.5 shrink-0 rounded-full bg-sky-500 dark:bg-sky-400"
                              title="Unread"
                            ></span>
                          {/if}
                          <span
                            class="truncate text-xs {mailIsUnread(env)
                              ? 'font-semibold text-slate-900 dark:text-slate-100'
                              : 'font-medium text-slate-700 dark:text-slate-300'}"
                          >
                            {env.subject || '(No subject)'}
                          </span>
                        </div>
                        <span class="shrink-0 font-mono text-[10px] text-slate-500">
                          {fmtShortDateTime(env.date ?? env.received_at)}
                        </span>
                      </div>
                      <div class="mt-0.5 flex items-center justify-between gap-2 text-[11px] text-slate-500 dark:text-slate-400">
                        <span class="truncate">{env.from || env.sender || 'Unknown sender'}</span>
                        {#if env.folder || env.mailbox}
                          <span class="shrink-0 rounded bg-slate-100 px-1.5 py-0.2 font-mono text-[9px] uppercase text-slate-600 dark:bg-slate-800 dark:text-slate-400">
                            {env.folder || env.mailbox}
                          </span>
                        {/if}
                      </div>
                    </div>
                  {/each}
                </div>
              {/if}
            </div>
          </div>

          <!-- LOWER HALF: Today & Upcoming Agenda + Interactive Action Bar -->
          <div class="flex min-h-0 flex-1 flex-col border-t border-slate-200 bg-slate-50/50 dark:border-slate-800 dark:bg-slate-950/35">
            <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-slate-200/80 px-3 py-2 dark:border-slate-800">
              <div class="flex flex-wrap items-center gap-1.5">
                <h2 class="text-[11px] font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
                  Today &amp; Upcoming Agenda
                </h2>
                {#if pim.in_meeting}
                  <span class="rounded-full border border-amber-500/45 bg-amber-500/15 px-2 py-0.2 text-[10px] font-semibold text-amber-800 dark:text-amber-200">
                    In Meeting
                  </span>
                {:else if pim.next_event_in_minutes !== null && pim.next_event_in_minutes !== undefined}
                  <span class="rounded-full border border-sky-500/40 bg-sky-500/15 px-2 py-0.2 text-[10px] font-semibold text-sky-700 dark:text-sky-200">
                    Up Next in {pim.next_event_in_minutes}m
                  </span>
                {/if}
                {#if isDegraded}
                  <span
                    data-testid="pim-degraded-badge"
                    class="rounded-full border border-rose-500/50 bg-rose-500/15 px-2 py-0.2 text-[10px] font-semibold text-rose-800 dark:text-rose-200"
                  >
                    Degraded{errorEntries.length > 0 ? ` (${errorEntries.length})` : ''}
                  </span>
                {/if}
                {#if pim.stale}
                  <span class="rounded-full border border-amber-500/50 bg-amber-500/15 px-2 py-0.2 text-[10px] font-semibold text-amber-800 dark:text-amber-200">
                    Stale
                  </span>
                {/if}
                {#if calendarError}
                  <span
                    data-testid="pim-calendar-error-badge"
                    class="rounded-full border border-rose-500/45 bg-rose-500/15 px-2 py-0.2 text-[10px] font-semibold text-rose-800 dark:text-rose-200"
                  >
                    Calendar Error
                  </span>
                {:else if syncError}
                  <span
                    data-testid="pim-sync-degraded-badge"
                    class="rounded-full border border-amber-500/45 bg-amber-500/15 px-2 py-0.2 text-[10px] font-semibold text-amber-800 dark:text-amber-200"
                  >
                    Sync Degraded
                  </span>
                {/if}
              </div>

              {#if !calendarError && pim.calendar?.configured !== false}
                <span class="text-[10px] text-slate-500 dark:text-slate-400">
                  {todayEvents.length} today · {upcomingEvents.length} next 7d
                </span>
              {/if}
            </div>

            <div class="thin-scroll min-h-0 flex-1 space-y-2.5 overflow-y-auto p-3">
              {#if isDegraded}
                <div
                  role="alert"
                  data-testid="pim-degraded-banner"
                  class="rounded-lg border border-rose-500/45 bg-rose-500/10 p-2.5 text-xs text-rose-900 dark:text-rose-100"
                >
                  <div class="font-semibold">PIM sync degraded</div>
                  {#if errorEntries.length > 0}
                    <ul class="mt-1 space-y-0.5 text-[11px]">
                      {#each errorEntries as [source, msg] (source)}
                        <li>
                          <span class="font-mono font-semibold uppercase">{source}:</span>
                          <span class="ml-1">{msg}</span>
                        </li>
                      {/each}
                    </ul>
                  {/if}
                </div>
              {/if}

              {#if calendarError}
                <div
                  data-testid="pim-calendar-error"
                  class="rounded-lg border border-rose-500/40 bg-rose-500/10 p-2.5 text-xs text-rose-800 dark:text-rose-200"
                >
                  <strong>Calendar unavailable:</strong> {calendarError}
                </div>
              {:else if syncError}
                <div
                  data-testid="pim-sync-warning"
                  class="rounded-lg border border-amber-500/40 bg-amber-500/10 p-2 text-xs text-amber-900 dark:text-amber-200"
                >
                  <strong>CalDAV sync degraded:</strong> {syncError}
                </div>
              {/if}

              <!-- Folded Active/Up-Next + Today Events -->
              {#if foldedTodayRows.length === 0}
                <p class="rounded-lg border border-dashed border-slate-200 py-4 text-center text-xs text-slate-500 dark:border-slate-800">
                  {#if calendarError}
                    Calendar events unavailable due to sync error.
                  {:else if syncError}
                    No cached events for today while CalDAV sync is degraded.
                  {:else if pim.calendar?.configured === false}
                    Calendar source not configured.
                  {:else}
                    No events scheduled for today.
                  {/if}
                </p>
              {:else}
                <div class="space-y-1.5">
                  {#each foldedTodayRows as { ev, highlight, inMinutes }, idx (idx)}
                    <div
                      data-pim-item-key={`today:${idx}`}
                      class="rounded-lg border px-3 py-2 transition {activeHalfPane === 'left' && focusedPimKey === `today:${idx}`
                        ? 'mypai-focus-halo bg-sky-500/10 dark:bg-sky-500/15'
                        : highlight === 'now'
                          ? 'border-amber-500/55 bg-amber-500/10 dark:bg-amber-950/25'
                          : highlight === 'next'
                            ? 'border-sky-500/55 bg-sky-500/10 dark:bg-sky-950/25'
                            : 'border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/75'}"
                    >
                      <div class="flex items-start justify-between gap-2">
                        <div class="min-w-0">
                          <div class="truncate text-xs font-semibold text-slate-900 dark:text-slate-100">
                            {eventTitle(ev)}
                          </div>
                          <div class="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10px] text-slate-500 dark:text-slate-400">
                            {#if ev.calendar}
                              <span>{ev.calendar}</span>
                            {/if}
                            {#if ev.location}
                              <span>· 📍 {ev.location}</span>
                            {/if}
                          </div>
                        </div>
                        <span class="shrink-0 font-mono text-[11px] font-medium text-sky-700 dark:text-sky-300">
                          {eventTimeRange(ev)}{#if highlight === 'next' && inMinutes !== null} (in {inMinutes}m){/if}
                        </span>
                      </div>
                    </div>
                  {/each}
                </div>
              {/if}

              <!-- Compact Next 7 Days Rows -->
              {#if upcomingEvents.length > 0}
                <div class="space-y-1 border-t border-slate-200/80 pt-2 dark:border-slate-800/80">
                  {#each upcomingEvents as ev, idx (idx)}
                    <div
                      data-pim-item-key={`upcoming:${idx}`}
                      class="flex items-center justify-between gap-2 rounded-md border px-2.5 py-1.5 text-xs transition {activeHalfPane === 'left' && focusedPimKey === `upcoming:${idx}`
                        ? 'mypai-focus-halo border-sky-500/50 bg-sky-500/10 dark:bg-sky-500/15'
                        : 'border-slate-200/80 bg-white/80 dark:border-slate-800/70 dark:bg-slate-900/60'}"
                    >
                      <span class="shrink-0 font-mono text-[10px] text-slate-500">
                        {ev.all_day ? fmtShortDateTime(eventStartRef(ev)).split(',')[0] : fmtShortDateTime(eventStartRef(ev))}
                      </span>
                      <span class="min-w-0 flex-1 truncate font-medium text-slate-800 dark:text-slate-200">
                        {eventTitle(ev)}
                      </span>
                      {#if ev.calendar}
                        <span class="shrink-0 rounded bg-slate-100 px-1.5 py-0.2 text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-400">
                          {ev.calendar}
                        </span>
                      {/if}
                    </div>
                  {/each}
                </div>
              {/if}
            </div>

            <!-- Bottom Interactive PIM Action Bar -->
            <div class="flex shrink-0 items-center justify-between gap-2 border-t border-slate-200 bg-white px-3 py-2 dark:border-slate-800 dark:bg-slate-900/90">
              <span class="text-[11px] text-slate-500 dark:text-slate-400">
                {#if pim.generated_at}
                  Updated {fmtRelativeTime(pim.generated_at)}
                {:else}
                  PIM Snapshot
                {/if}
              </span>
              <div class="flex items-center gap-1.5">
                <button
                  type="button"
                  onclick={() => handleDiscussPim()}
                  class="rounded-md border border-sky-500/45 bg-sky-500/10 px-2.5 py-1 text-[11px] font-semibold text-sky-700 hover:bg-sky-500/20 dark:text-sky-200"
                >
                  Discuss in Chat
                </button>
                <button
                  type="button"
                  onclick={() => void appStore.refreshPim()}
                  class="rounded-md border border-slate-300 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
                >
                  {appStore.pimLoading ? 'Refreshing…' : '↻ Refresh PIM'}
                </button>
              </div>
            </div>
          </div>
        {:else}
          <div class="flex flex-1 items-center justify-center p-6 text-xs text-slate-500 dark:text-slate-400">
            Loading PIM…
          </div>
        {/if}
      </div>
    {/if}

    <!-- RIGHT 50%: Bio-Feedback (Upper 14-Day History -> Lower Current Mind & Body State) -->
    {#if wide || activeHalfPane === 'right'}
      <BioFeedbackPanel
        data={bioData}
        loading={appStore.bioFeedbackLoading}
        error={bioError}
        focused={activeHalfPane === 'right'}
        initialHistoryFilter={initialBioHistoryFilter}
        checkinBusy={appStore.bioCheckinBusy}
        onFocusRequest={() => setHalfPane('right')}
        onRefresh={() => void appStore.refreshBioFeedback()}
        onStartCheckin={() => void appStore.startBioFeedbackCheckin()}
      />
    {/if}
  </div>
</section>
