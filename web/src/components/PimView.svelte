<script lang="ts">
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
    initialSubTab?: PimSubTab;
    initialPim?: PimUiSnapshotResponse | null;
    initialBioFeedback?: BioFeedbackUiSnapshotResponse | null;
    initialBioFeedbackError?: string | null;
  }

  let {
    initialSubTab,
    initialPim,
    initialBioFeedback,
    initialBioFeedbackError = null,
  }: Props = $props();

  const activeSubTab = $derived<PimSubTab>(initialSubTab ?? appStore.pimTab);
  const pim = $derived(initialPim !== undefined ? initialPim : appStore.pim);
  const bioData = $derived(
    initialBioFeedback !== undefined ? initialBioFeedback : appStore.bioFeedback,
  );
  const bioError = $derived(initialBioFeedbackError ?? appStore.bioFeedbackError);
  const todayEvents = $derived(pim?.calendar?.today ?? []);
  const upcomingEvents = $derived(pim?.calendar?.upcoming ?? []);
  const envelopes = $derived(pim?.mail?.envelopes ?? []);
  const errorMap = $derived<Record<string, string>>(pim?.errors ?? {});
  const errorEntries = $derived(Object.entries(errorMap));
  const isDegraded = $derived(
    Boolean(pim && ((pim as { degraded?: boolean }).degraded || errorEntries.length > 0)),
  );
  const calendarError = $derived(errorMap.calendar ?? errorMap.snapshot ?? null);
  const syncError = $derived(errorMap.sync ?? null);
  const mailError = $derived(errorMap.mail ?? errorMap.snapshot ?? null);
  const contactsError = $derived(errorMap.contacts ?? null);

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

  function mailIsUnread(env: PimMailEnvelope): boolean {
    if (typeof env.unread === 'boolean') return env.unread;
    if (typeof env.seen === 'boolean') return !env.seen;
    return false;
  }

  function handleRefresh(): void {
    if (activeSubTab === 'bio') {
      void appStore.refreshBioFeedback();
    } else {
      void appStore.refreshPim();
    }
  }
</script>

<section class="mx-auto max-w-6xl space-y-5">
  <!-- Header with Segmented Sub-Tabs (Agenda & Mail | Bio-Feedback) -->
  <div class="flex flex-wrap items-center justify-between gap-3">
    <div>
      <div class="flex flex-wrap items-center gap-2">
        <h1 class="text-lg font-semibold tracking-tight text-slate-900 dark:text-slate-100">
          Personal Information (PIM)
        </h1>
        <span
          class="rounded-full border border-slate-300 bg-slate-100 px-2 py-0.5 text-[10px] font-semibold tracking-wide text-slate-700 uppercase dark:border-slate-700 dark:bg-slate-800/90 dark:text-slate-300"
        >
          Read-Only · Cookie-Only
        </span>
        {#if activeSubTab === 'bio'}
          <span
            class="rounded-full border border-sky-500/40 bg-sky-500/10 px-2 py-0.5 font-mono text-[10px] font-semibold text-sky-700 dark:bg-sky-500/15 dark:text-sky-300"
          >
            #/bio
          </span>
        {/if}
      </div>
      <p class="text-xs text-slate-600 dark:text-slate-400">
        {#if activeSubTab === 'bio'}
          Zero-LLM local snapshot of Mind/Mood (<code>State.ts</code>) and Body/Pain (WellTrack 0–5 model) · {bioData?.day_start || '05:00'} day boundary.
        {:else}
          Zero-LLM local calendar agenda and inbox envelope headers via authenticated session.
        {/if}
      </p>
    </div>

    <div class="flex flex-wrap items-center gap-2 text-xs">
      <!-- Segmented Sub-Tab Switch -->
      <div
        role="tablist"
        aria-label="PIM sections"
        class="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 dark:border-slate-800 dark:bg-slate-900"
      >
        <a
          href="#/pim"
          role="tab"
          aria-selected={activeSubTab === 'agenda'}
          onclick={(e) => {
            e.preventDefault();
            appStore.navigateToPimTab('agenda');
          }}
          class="rounded-md px-3 py-1 font-medium transition {activeSubTab === 'agenda'
            ? 'bg-white text-sky-700 shadow-xs ring-1 ring-slate-200/80 dark:bg-sky-500/20 dark:text-sky-200 dark:ring-sky-400/40'
            : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
        >
          Agenda &amp; Mail
        </a>
        <a
          href="#/bio"
          role="tab"
          aria-selected={activeSubTab === 'bio'}
          onclick={(e) => {
            e.preventDefault();
            appStore.navigateToPimTab('bio');
          }}
          class="rounded-md px-3 py-1 font-medium transition {activeSubTab === 'bio'
            ? 'bg-white text-sky-700 shadow-xs ring-1 ring-slate-200/80 dark:bg-sky-500/20 dark:text-sky-200 dark:ring-sky-400/40'
            : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
        >
          Bio-Feedback
        </a>
      </div>

      {#if activeSubTab === 'agenda'}
        {#if isDegraded}
          <span
            data-testid="pim-degraded-badge"
            class="rounded-full border border-rose-500/50 bg-rose-500/15 px-2.5 py-1 font-semibold text-rose-800 dark:text-rose-200"
          >
            Degraded{errorEntries.length > 0 ? ` (${errorEntries.length})` : ''}
          </span>
        {/if}
        {#if pim?.stale}
          <span
            class="rounded-full border border-amber-500/50 bg-amber-500/15 px-2.5 py-1 font-semibold text-amber-800 dark:text-amber-200"
          >
            Snapshot Stale
          </span>
        {/if}
        {#if pim?.in_meeting}
          <span
            class="rounded-full border border-amber-500/40 bg-amber-500/15 px-2.5 py-1 font-medium text-amber-800 dark:text-amber-200"
          >
            In Meeting
          </span>
        {/if}
        {#if pim?.generated_at}
          <span class="text-[11px] text-slate-600 dark:text-slate-400">
            Updated {fmtRelativeTime(pim.generated_at)}
          </span>
        {/if}
      {/if}

      <button
        type="button"
        onclick={handleRefresh}
        class="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
      >
        {(activeSubTab === 'bio' ? appStore.bioFeedbackLoading : appStore.pimLoading)
          ? 'Refreshing…'
          : 'Refresh'}
      </button>

      {#if activeSubTab === 'bio'}
        <button
          type="button"
          disabled={appStore.bioCheckinBusy}
          onclick={() => void appStore.startBioFeedbackCheckin()}
          class="rounded-lg bg-sky-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-sky-500 disabled:opacity-50"
        >
          {appStore.bioCheckinBusy ? 'Starting…' : '+ Start Check-In (Super+Shift+Y)'}
        </button>
      {/if}
    </div>
  </div>

  {#if activeSubTab === 'bio'}
    <BioFeedbackPanel
      data={bioData}
      loading={appStore.bioFeedbackLoading}
      error={bioError}
    />
  {:else if appStore.pimError}
    <div class="rounded-xl border border-rose-500/40 bg-rose-500/10 p-4 text-xs text-rose-700 dark:text-rose-200">
      {appStore.pimError}
    </div>
  {:else if pim && !pim.configured && !isDegraded}
    <div class="rounded-xl border border-dashed border-slate-300 bg-white/70 p-10 text-center dark:border-slate-800 dark:bg-slate-900/40">
      <div class="text-sm font-medium text-slate-800 dark:text-slate-200">
        PIM snapshot not configured
      </div>
      <p class="mt-1 text-xs text-slate-600 dark:text-slate-400">
        Waiting for local-pim to publish <code>$LIFEOS_CWD/PIM/state/latest.json</code>.
      </p>
    </div>
  {:else if pim}
    <!-- Active / Next Meeting Highlight -->
    {#if pim.active_event || pim.next_event}
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        {#if pim.active_event}
          <div class="rounded-xl border border-amber-500/40 bg-amber-500/10 p-4">
            <div class="text-[11px] font-semibold tracking-wide text-amber-800 uppercase dark:text-amber-300">
              Happening Now
            </div>
            <div class="mt-1 text-sm font-semibold text-slate-900 dark:text-slate-100">
              {eventTitle(pim.active_event)}
            </div>
            <div class="mt-1 text-xs text-amber-900/80 dark:text-amber-100/80">
              {eventTimeRange(pim.active_event)}
              {#if pim.active_event.calendar}
                · {pim.active_event.calendar}
              {/if}
              {#if pim.active_event.location}
                · {pim.active_event.location}
              {/if}
            </div>
          </div>
        {/if}

        {#if pim.next_event}
          <div class="rounded-xl border border-sky-500/35 bg-sky-500/10 p-4">
            <div class="flex items-center justify-between">
              <span class="text-[11px] font-semibold tracking-wide text-sky-700 uppercase dark:text-sky-300">
                Up Next
              </span>
              {#if pim.next_event_in_minutes !== null && pim.next_event_in_minutes !== undefined}
                <span class="rounded-full bg-sky-500/20 px-2 py-0.5 font-mono text-[11px] text-sky-800 dark:text-sky-200">
                  in {pim.next_event_in_minutes}m
                </span>
              {/if}
            </div>
            <div class="mt-1 text-sm font-semibold text-slate-900 dark:text-slate-100">
              {eventTitle(pim.next_event)}
            </div>
            <div class="mt-1 text-xs text-sky-900/80 dark:text-sky-100/80">
              {eventTimeRange(pim.next_event)}
              {#if pim.next_event.calendar}
                · {pim.next_event.calendar}
              {/if}
              {#if pim.next_event.location}
                · {pim.next_event.location}
              {/if}
            </div>
          </div>
        {/if}
      </div>
    {/if}

    {#if isDegraded}
      <div
        role="alert"
        data-testid="pim-degraded-banner"
        class="rounded-xl border border-rose-500/45 bg-rose-500/10 p-3.5 text-xs text-rose-900 dark:border-rose-500/40 dark:bg-rose-500/15 dark:text-rose-100"
      >
        <div class="font-semibold">
          PIM sync degraded — one or more sources could not be refreshed
        </div>
        {#if errorEntries.length > 0}
          <ul class="mt-1.5 space-y-1">
            {#each errorEntries as [source, msg] (source)}
              <li>
                <span class="font-mono font-semibold uppercase">{source}:</span>
                <span class="ml-1">{msg}</span>
              </li>
            {/each}
          </ul>
        {:else}
          <p class="mt-1">
            Snapshot reported a degraded state without detailed source messages.
          </p>
        {/if}
        <p class="mt-2 text-[11px] opacity-85">
          Run <code>local-pim doctor</code> locally to verify configs and KeePassXC credentials.
        </p>
      </div>
    {/if}

    <!-- Two-Column Agenda + Read-Only Inbox -->
    <div class="grid grid-cols-1 gap-5 lg:grid-cols-2">
      <!-- Agenda Panel -->
      <div class="rounded-xl border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900/75">
        <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">Agenda</h2>
            {#if calendarError}
              <span
                data-testid="pim-calendar-error-badge"
                class="rounded-full border border-rose-500/45 bg-rose-500/15 px-2 py-0.5 text-[10px] font-semibold text-rose-800 dark:text-rose-200"
              >
                Calendar Error
              </span>
            {:else if syncError}
              <span
                data-testid="pim-sync-degraded-badge"
                class="rounded-full border border-amber-500/45 bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-800 dark:text-amber-200"
              >
                Sync Degraded
              </span>
            {:else if pim.calendar?.configured === false}
              <span class="text-[11px] text-slate-500 dark:text-slate-400">Not configured</span>
            {/if}
          </div>
          {#if !calendarError && pim.calendar?.configured !== false}
            <span class="text-[11px] text-slate-600 dark:text-slate-400">
              {todayEvents.length} today · {upcomingEvents.length} next 7d
            </span>
          {/if}
        </div>

        {#if calendarError}
          <div
            data-testid="pim-calendar-error"
            class="mb-3 rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-800 dark:text-rose-200"
          >
            <strong>Calendar unavailable:</strong> {calendarError}
          </div>
        {:else if syncError}
          <div
            data-testid="pim-sync-warning"
            class="mb-3 rounded-lg border border-amber-500/40 bg-amber-500/10 p-2.5 text-xs text-amber-900 dark:text-amber-200"
          >
            <strong>CalDAV sync degraded:</strong> {syncError} — showing last locally cached calendar data.
          </div>
        {/if}

        <div class="space-y-4">
          <!-- Today -->
          <div>
            <h3 class="mb-2 text-[11px] font-semibold tracking-wide text-slate-600 uppercase dark:text-slate-400">
              Today
            </h3>
            {#if todayEvents.length === 0}
              <p class="rounded-lg border border-dashed border-slate-300 py-4 text-center text-xs text-slate-500 dark:border-slate-800">
                {#if calendarError}
                  Calendar data could not be loaded due to a sync/read error.
                {:else if syncError}
                  No cached events for today while CalDAV sync is degraded.
                {:else if pim.calendar?.configured === false}
                  Calendar is not configured yet (<code>khal.conf</code>).
                {:else}
                  No events scheduled for today.
                {/if}
              </p>
            {:else}
              <div class="space-y-2">
                {#each todayEvents as ev, idx (idx)}
                  <div class="rounded-lg border border-slate-200 bg-slate-50 p-3 dark:border-slate-800 dark:bg-slate-950/70">
                    <div class="flex items-start justify-between gap-2">
                      <span class="text-xs font-semibold text-slate-900 dark:text-slate-100">
                        {eventTitle(ev)}
                      </span>
                      <span class="shrink-0 font-mono text-[11px] text-sky-700 dark:text-sky-300">
                        {eventTimeRange(ev)}
                      </span>
                    </div>
                    <div class="mt-1 flex flex-wrap items-center gap-2 text-[11px] text-slate-600 dark:text-slate-400">
                      {#if ev.calendar}
                        <span class="rounded bg-slate-200 px-1.5 py-0.2 text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                          {ev.calendar}
                        </span>
                      {/if}
                      {#if ev.location}
                        <span>📍 {ev.location}</span>
                      {/if}
                    </div>
                  </div>
                {/each}
              </div>
            {/if}
          </div>

          <!-- Next 7 Days -->
          <div>
            <h3 class="mb-2 text-[11px] font-semibold tracking-wide text-slate-600 uppercase dark:text-slate-400">
              Next 7 Days
            </h3>
            {#if upcomingEvents.length === 0}
              <p class="rounded-lg border border-dashed border-slate-300 py-4 text-center text-xs text-slate-500 dark:border-slate-800">
                {#if calendarError}
                  Upcoming events unavailable due to a calendar error.
                {:else if syncError}
                  No cached upcoming events while CalDAV sync is degraded.
                {:else if pim.calendar?.configured === false}
                  Calendar is not configured yet.
                {:else}
                  No upcoming events in the next 7 days.
                {/if}
              </p>
            {:else}
              <div class="space-y-1.5">
                {#each upcomingEvents as ev, idx (idx)}
                  <div
                    class="flex items-start justify-between gap-3 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs dark:border-slate-800/80 dark:bg-slate-950/50"
                  >
                    <div class="min-w-0">
                      <div class="truncate font-medium text-slate-800 dark:text-slate-200">
                        {eventTitle(ev)}
                      </div>
                      <div class="mt-0.5 text-[11px] text-slate-600 dark:text-slate-400">
                        {ev.calendar ?? 'Calendar'}{ev.location ? ` · ${ev.location}` : ''}
                      </div>
                    </div>
                    <span class="shrink-0 font-mono text-[11px] text-slate-600 dark:text-slate-400">
                      {ev.all_day ? fmtShortDateTime(eventStartRef(ev)).split(',')[0] : fmtShortDateTime(eventStartRef(ev))}
                    </span>
                  </div>
                {/each}
              </div>
            {/if}
          </div>
        </div>
      </div>

      <!-- Inbox Panel (Strictly Read-Only — ZERO action buttons) -->
      <div class="rounded-xl border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900/75">
        <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">Inbox</h2>
            {#if mailError}
              <span
                data-testid="pim-mail-error-badge"
                class="rounded-full border border-rose-500/45 bg-rose-500/15 px-2 py-0.5 text-[11px] font-semibold text-rose-800 dark:text-rose-200"
              >
                Mail Error
              </span>
            {:else if pim.mail?.configured === false}
              <span class="text-[11px] text-slate-500 dark:text-slate-400">Not configured</span>
            {:else}
              <span
                class="rounded-full border border-sky-500/40 bg-sky-500/10 px-2 py-0.5 text-[11px] font-semibold text-sky-700 dark:bg-sky-500/15 dark:text-sky-200"
              >
                {pim.mail?.unread_count ?? 0} unread
              </span>
            {/if}
          </div>
          {#if contactsError}
            <span
              data-testid="pim-contacts-error-badge"
              class="rounded-full border border-amber-500/45 bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-800 dark:text-amber-200"
              title={contactsError}
            >
              Contacts error
            </span>
          {:else if pim.contacts?.count}
            <span class="text-[11px] text-slate-600 dark:text-slate-400">{pim.contacts.count} contacts</span>
          {/if}
        </div>

        {#if mailError}
          <div
            data-testid="pim-mail-error"
            class="mb-3 rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-800 dark:text-rose-200"
          >
            <strong>Mail unavailable:</strong> {mailError}
          </div>
        {/if}

        {#if envelopes.length === 0}
          <p class="rounded-lg border border-dashed border-slate-300 py-8 text-center text-xs text-slate-500 dark:border-slate-800">
            {#if mailError}
              Inbox envelopes could not be fetched due to an IMAP error.
            {:else if pim.mail?.configured === false}
              Mail is not configured yet (<code>himalaya.toml</code>).
            {:else}
              No recent mail envelopes in snapshot.
            {/if}
          </p>
        {:else}
          <div class="divide-y divide-slate-200 overflow-hidden rounded-lg border border-slate-200 bg-slate-50 dark:divide-slate-800/80 dark:border-slate-800 dark:bg-slate-950/60">
            {#each envelopes as env, idx (env.id ?? idx)}
              <div class="px-3.5 py-2.5">
                <div class="flex items-start justify-between gap-2">
                  <div class="flex min-w-0 items-center gap-2">
                    {#if mailIsUnread(env)}
                      <span
                        class="h-2 w-2 shrink-0 rounded-full bg-sky-500 dark:bg-sky-400"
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
                  <span class="shrink-0 text-[11px] text-slate-500">
                    {fmtShortDateTime(env.date ?? env.received_at)}
                  </span>
                </div>
                <div class="mt-0.5 flex items-center justify-between gap-2 text-[11px] text-slate-600 dark:text-slate-400">
                  <span class="truncate">{env.from || env.sender || 'Unknown sender'}</span>
                  {#if env.folder || env.mailbox}
                    <span class="shrink-0 rounded bg-slate-200 px-1.5 py-0.2 text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-400">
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
  {/if}
</section>
