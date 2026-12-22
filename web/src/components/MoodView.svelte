<script lang="ts">
  import { onDestroy } from 'svelte';
  import { fmtRelativeTime, renderSafeMarkdown, shortHandle } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type {
    MoodHabitCode,
    MoodHistoryEntry,
    MoodReviewKind,
    MoodReviewResponse,
    MoodSignedRating,
  } from '../lib/types';

  const SIGNED_SCALE: readonly MoodSignedRating[] = [-3, -2, -1, 1, 2, 3] as const;

  let recapOpen = $state<boolean>(false);
  let expandedNotes = $state<Record<string, boolean>>({});
  let localNotes = $state<Record<string, string>>({});
  let dirtyNotes = $state<Record<string, boolean>>({});
  let localSessionNote = $state<string>('');
  let dirtySessionNote = $state<boolean>(false);
  let focusedField = $state<string | null>(null);
  let syncedReviewId = $state<string | null>(null);

  const noteTimers = new Map<string, ReturnType<typeof setTimeout>>();
  let sessionNoteTimer: ReturnType<typeof setTimeout> | null = null;

  const moodState = $derived(appStore.moodState);
  const selectedKind = $derived(appStore.moodSelectedKind);
  const protocolKind = $derived(
    moodState ? moodState.protocol[selectedKind] : null,
  );
  const activeReview = $derived<MoodReviewResponse | null>(
    moodState?.active_reviews?.[selectedKind] ?? null,
  );
  const eveningActive = $derived<MoodReviewResponse | null>(
    moodState?.active_reviews?.evening ?? null,
  );
  const morningActive = $derived<MoodReviewResponse | null>(
    moodState?.active_reviews?.morning ?? null,
  );

  function localDayIso(date = new Date()): string {
    const y = date.getFullYear();
    const m = String(date.getMonth() + 1).padStart(2, '0');
    const d = String(date.getDate()).padStart(2, '0');
    return `${y}-${m}-${d}`;
  }

  function isCompletedToday(kind: MoodReviewKind): boolean {
    const today = localDayIso();
    const recent = moodState?.recent_reviews ?? [];
    return recent.some((r) => {
      if (r.kind !== kind || r.status !== 'completed') return false;
      if (r.journal_day === today) return true;
      if (r.completed_at) {
        const parsed = new Date(r.completed_at);
        if (!Number.isNaN(parsed.getTime()) && localDayIso(parsed) === today) {
          return true;
        }
      }
      return false;
    });
  }

  const eveningCompletedToday = $derived(isCompletedToday('evening'));
  const morningCompletedToday = $derived(isCompletedToday('morning'));

  const currentHabits = $derived<MoodHabitCode[]>(activeReview?.habits ?? []);
  const ratedDimensionCount = $derived.by(() => {
    if (!activeReview) return 0;
    return Object.values(activeReview.answers ?? {}).filter(
      (v) => typeof v === 'number' && Number(v) !== 0,
    ).length;
  });
  const canSubmit = $derived(
    Boolean(activeReview) &&
      !appStore.moodSubmitting &&
      (ratedDimensionCount > 0 || currentHabits.length > 0),
  );
  const submitMarkdownBlock = $derived.by(() => {
    const sub = appStore.moodLastSubmit;
    if (!sub) return '';
    return [sub.mood_md_header, sub.mood_md_rule, sub.mood_md_row].filter(Boolean).join('\n');
  });

  const historyColumns = $derived.by(() => {
    const header = (moodState?.mood_md_header ?? '').trim();
    if (!header) return [] as string[];
    return header
      .split('|')
      .map((cell) => cell.trim())
      .filter((cell) => cell.length > 0);
  });

  // Reconcile inbound server/SSE snapshots cleanly without clobbering focused/dirty text inputs
  $effect(() => {
    const rev = activeReview;
    const revId = rev?.id ?? null;

    if (revId !== syncedReviewId) {
      for (const timer of noteTimers.values()) clearTimeout(timer);
      noteTimers.clear();
      if (sessionNoteTimer) {
        clearTimeout(sessionNoteTimer);
        sessionNoteTimer = null;
      }
      syncedReviewId = revId;
      dirtyNotes = {};
      dirtySessionNote = false;

      if (rev) {
        const nextNotes: Record<string, string> = {};
        const nextExpanded: Record<string, boolean> = { ...expandedNotes };
        for (const [code, text] of Object.entries(rev.notes ?? {})) {
          nextNotes[code] = text ?? '';
          if (text && text.trim()) {
            nextExpanded[code] = true;
          }
        }
        localNotes = nextNotes;
        expandedNotes = nextExpanded;
        localSessionNote = rev.session_note ?? '';
      } else {
        localNotes = {};
        expandedNotes = {};
        localSessionNote = '';
      }
      return;
    }

    if (!rev) return;

    if (focusedField !== 'session_note' && !dirtySessionNote) {
      const serverSession = rev.session_note ?? '';
      if (localSessionNote !== serverSession) {
        localSessionNote = serverSession;
      }
    }

    const serverNotes = rev.notes ?? {};
    const allCodes = new Set([...Object.keys(localNotes), ...Object.keys(serverNotes)]);
    let notesChanged = false;
    let expandedChanged = false;
    const nextNotes = { ...localNotes };
    const nextExpanded = { ...expandedNotes };

    for (const code of allCodes) {
      const fieldKey = `note:${code}`;
      const serverVal = serverNotes[code] ?? '';
      if (focusedField !== fieldKey && !dirtyNotes[code]) {
        if ((nextNotes[code] ?? '') !== serverVal) {
          nextNotes[code] = serverVal;
          notesChanged = true;
        }
      }
      if (serverVal.trim() && !nextExpanded[code]) {
        nextExpanded[code] = true;
        expandedChanged = true;
      }
    }

    if (notesChanged) localNotes = nextNotes;
    if (expandedChanged) expandedNotes = nextExpanded;
  });

  onDestroy(() => {
    for (const timer of noteTimers.values()) clearTimeout(timer);
    noteTimers.clear();
    if (sessionNoteTimer) {
      clearTimeout(sessionNoteTimer);
      sessionNoteTimer = null;
    }
  });

  function formatPillLabel(val: MoodSignedRating): string {
    return val > 0 ? `+${val}` : String(val);
  }

  function pillButtonClass(val: MoodSignedRating, selected: boolean): string {
    if (!selected) {
      return 'border-slate-300 bg-white text-slate-700 hover:border-slate-400 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300 dark:hover:border-slate-500 dark:hover:bg-slate-900';
    }
    if (val > 0) {
      return 'border-emerald-500 bg-emerald-500/15 text-emerald-800 ring-1 ring-emerald-500/40 dark:border-emerald-400 dark:bg-emerald-500/20 dark:text-emerald-100';
    }
    return 'border-rose-500 bg-rose-500/15 text-rose-800 ring-1 ring-rose-500/40 dark:border-rose-400 dark:bg-rose-500/20 dark:text-rose-100';
  }

  async function flushNoteSave(kind: MoodReviewKind, code: string, text: string): Promise<void> {
    await appStore.saveMoodNote(kind, code, text);
    if ((localNotes[code] ?? '') === text) {
      dirtyNotes = { ...dirtyNotes, [code]: false };
    }
  }

  function handleNoteInput(code: string, value: string): void {
    localNotes = { ...localNotes, [code]: value };
    dirtyNotes = { ...dirtyNotes, [code]: true };
    const prev = noteTimers.get(code);
    if (prev) clearTimeout(prev);
    const kind = selectedKind;
    noteTimers.set(
      code,
      setTimeout(() => {
        noteTimers.delete(code);
        void flushNoteSave(kind, code, value);
      }, 420),
    );
  }

  function handleNoteBlur(code: string): void {
    if (focusedField === `note:${code}`) {
      focusedField = null;
    }
    const pending = noteTimers.get(code);
    if (pending) {
      clearTimeout(pending);
      noteTimers.delete(code);
      void flushNoteSave(selectedKind, code, localNotes[code] ?? '');
    } else if (dirtyNotes[code]) {
      void flushNoteSave(selectedKind, code, localNotes[code] ?? '');
    }
  }

  async function flushSessionNoteSave(kind: MoodReviewKind, text: string): Promise<void> {
    await appStore.saveMoodSessionNote(kind, text);
    if (localSessionNote === text) {
      dirtySessionNote = false;
    }
  }

  function handleSessionNoteInput(value: string): void {
    localSessionNote = value;
    dirtySessionNote = true;
    if (sessionNoteTimer) clearTimeout(sessionNoteTimer);
    const kind = selectedKind;
    sessionNoteTimer = setTimeout(() => {
      sessionNoteTimer = null;
      void flushSessionNoteSave(kind, value);
    }, 420);
  }

  function handleSessionNoteBlur(): void {
    if (focusedField === 'session_note') {
      focusedField = null;
    }
    if (sessionNoteTimer) {
      clearTimeout(sessionNoteTimer);
      sessionNoteTimer = null;
      void flushSessionNoteSave(selectedKind, localSessionNote);
    } else if (dirtySessionNote) {
      void flushSessionNoteSave(selectedKind, localSessionNote);
    }
  }

  function isDimNoteOpen(code: string): boolean {
    return Boolean(expandedNotes[code] || (localNotes[code] ?? '').trim());
  }

  function hasDimNoteText(code: string): boolean {
    return Boolean((localNotes[code] ?? '').trim());
  }

  function dimAnswer(code: string): MoodReviewResponse['answers'][string] | null {
    return activeReview?.answers?.[code] ?? null;
  }

  function isDimSignalStep(code: string): boolean {
    return activeReview?.signal_step === code;
  }

  function isHabitChecked(code: MoodHabitCode): boolean {
    return currentHabits.includes(code);
  }

  function toggleNoteExpanded(code: string): void {
    expandedNotes = { ...expandedNotes, [code]: !expandedNotes[code] };
  }

  function parseHistoryCells(entry: MoodHistoryEntry): string[] {
    if (historyColumns.length > 0 && entry.markdown_row.includes('|')) {
      const cells = entry.markdown_row
        .split('|')
        .map((c) => c.trim())
        .filter((_, idx, arr) => !(idx === 0 && arr[0] === '') && !(idx === arr.length - 1 && arr[arr.length - 1] === ''));
      if (cells.length === historyColumns.length) {
        return cells;
      }
    }
    if (historyColumns.length > 0) {
      return historyColumns.map((col, idx) => {
        if (idx === 0) return entry.day;
        const v = entry.values?.[col];
        if (typeof v === 'number') {
          return v > 0 ? `+${v}` : String(v);
        }
        return '—';
      });
    }
    return [entry.day, entry.markdown_row];
  }

  async function copyMarkdownBlock(text: string): Promise<void> {
    if (!text.trim()) return;
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
        appStore.pushToast('Copied mood-md row to clipboard', 'ok');
      }
    } catch {
      appStore.pushToast('Unable to copy to clipboard', 'warn');
    }
  }

  function kindStatusPill(kind: MoodReviewKind): { label: string; cls: string } {
    const rev = kind === 'evening' ? eveningActive : morningActive;
    if (rev && rev.status === 'active') {
      return {
        label: `Active · ${rev.answered_count}/${rev.total_dimensions}`,
        cls: 'border-sky-500/40 bg-sky-500/15 text-sky-700 dark:text-sky-200',
      };
    }
    const done = kind === 'evening' ? eveningCompletedToday : morningCompletedToday;
    if (done) {
      return {
        label: 'Completed today',
        cls: 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200',
      };
    }
    return {
      label: 'Start Review',
      cls: 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300',
    };
  }
</script>

<section class="mx-auto max-w-6xl space-y-5">
  <!-- Header & Kind Switcher -->
  <div class="flex flex-wrap items-center justify-between gap-3">
    <div>
      <div class="flex flex-wrap items-center gap-2">
        <h1 class="text-lg font-semibold tracking-tight text-slate-900 dark:text-slate-100">
          Mood Review
        </h1>
        {#if activeReview}
          <span
            class="rounded-full border border-sky-500/40 bg-sky-500/15 px-2.5 py-0.5 text-[11px] font-semibold text-sky-700 dark:text-sky-200"
          >
            Active · {activeReview.answered_count}/{activeReview.total_dimensions}
          </span>
          <code class="rounded bg-slate-100 px-1.5 py-0.5 text-[11px] font-semibold text-slate-700 dark:bg-slate-800 dark:text-slate-300">
            {activeReview.journal_day}
          </code>
          <code class="rounded bg-slate-100 px-1.5 py-0.5 text-[11px] text-slate-600 dark:bg-slate-800 dark:text-slate-400">
            {activeReview.short_id || shortHandle(activeReview.id)}
          </code>
        {:else if selectedKind === 'evening' ? eveningCompletedToday : morningCompletedToday}
          <span
            class="rounded-full border border-emerald-500/40 bg-emerald-500/15 px-2.5 py-0.5 text-[11px] font-semibold text-emerald-700 dark:text-emerald-200"
          >
            Completed today
          </span>
        {/if}
        {#if appStore.moodSaving}
          <span class="text-[11px] text-amber-700 dark:text-amber-300">Syncing…</span>
        {:else if appStore.moodLastSyncedAt}
          <span class="text-[11px] text-slate-500 dark:text-slate-400">
            Synced {fmtRelativeTime(appStore.moodLastSyncedAt)}
          </span>
        {/if}
      </div>
      <p class="text-xs text-slate-600 dark:text-slate-400">
        Zero-LLM signed &plusmn;3 state check-in synced live across WebUI, Signal, and GNOME Attention.
      </p>
    </div>

    <div class="flex flex-wrap items-center gap-2">
      <!-- Evening / Morning Switcher -->
      <div
        role="tablist"
        aria-label="Mood review kind"
        class="inline-flex items-center rounded-xl border border-slate-300 bg-slate-100 p-1 dark:border-slate-700 dark:bg-slate-900"
      >
        {#each ['evening', 'morning'] as const as kind (kind)}
          <button
            type="button"
            role="tab"
            aria-selected={selectedKind === kind}
            onclick={() => appStore.selectMoodKind(kind)}
            class="inline-flex items-center gap-2 rounded-lg px-3 py-1.5 text-xs font-medium transition {selectedKind ===
            kind
              ? 'bg-white text-slate-950 shadow-xs ring-1 ring-slate-200 dark:bg-slate-800 dark:text-slate-100 dark:ring-slate-700'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            <span>{kind === 'evening' ? 'Evening Review' : 'Morning Review'}</span>
            <span class="rounded-full border px-1.5 py-0.2 text-[10px] font-semibold {kindStatusPill(kind).cls}">
              {kindStatusPill(kind).label}
            </span>
          </button>
        {/each}
      </div>

      {#if !activeReview}
        <button
          type="button"
          onclick={() => void appStore.startMood(selectedKind)}
          disabled={appStore.moodSaving}
          class="rounded-lg bg-sky-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-sky-500 disabled:opacity-50"
        >
          Start Review
        </button>
      {/if}

      <button
        type="button"
        onclick={() => void appStore.refreshMood()}
        class="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
      >
        {appStore.moodLoading ? 'Refreshing…' : 'Refresh'}
      </button>
    </div>
  </div>

  {#if appStore.moodError}
    <div class="rounded-xl border border-rose-500/40 bg-rose-500/10 p-4 text-xs text-rose-700 dark:text-rose-200">
      {appStore.moodError}
    </div>
  {/if}

  {#if moodState && !moodState.enabled}
    <div class="rounded-xl border border-dashed border-slate-300 bg-white/70 p-10 text-center dark:border-slate-800 dark:bg-slate-900/40">
      <div class="text-sm font-medium text-slate-800 dark:text-slate-200">
        Mood Review is disabled
      </div>
      <p class="mt-1 text-xs text-slate-600 dark:text-slate-400">
        Enable <code>mood.enabled</code> in gateway configuration to log reviews.
      </p>
    </div>
  {:else if moodState && !moodState.state_tool_available}
    <div class="rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-xs text-amber-900 dark:text-amber-200">
      <code>State.ts</code> is unavailable in this gateway environment; drafts can be edited but atomic saves require <code>State.ts</code>.
    </div>
  {/if}

  <!-- Submit Confirmation Card (copyable mood-md row + factual summary only) -->
  {#if appStore.moodLastSubmit}
    <div
      data-testid="mood-submit-result"
      class="rounded-xl border border-emerald-500/45 bg-emerald-500/10 p-4 shadow-xs dark:border-emerald-400/40 dark:bg-emerald-500/15"
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2 text-xs font-semibold text-emerald-900 dark:text-emerald-100">
          <span>{appStore.moodLastSubmit.review.kind === 'evening' ? 'Evening' : 'Morning'} Review Saved</span>
          <code class="rounded bg-white/70 px-1.5 py-0.5 text-[11px] dark:bg-slate-900/70">
            {appStore.moodLastSubmit.review.journal_day}
          </code>
        </div>
        <div class="flex items-center gap-2">
          <button
            type="button"
            onclick={() => void copyMarkdownBlock(submitMarkdownBlock)}
            class="rounded-lg border border-emerald-600/40 bg-white px-2.5 py-1 text-[11px] font-medium text-emerald-800 hover:bg-emerald-50 dark:border-emerald-400/40 dark:bg-slate-900 dark:text-emerald-200 dark:hover:bg-slate-800"
          >
            Copy mood-md
          </button>
          <button
            type="button"
            onclick={() => appStore.dismissMoodLastSubmit()}
            class="rounded-lg px-2 py-1 text-[11px] text-emerald-800 hover:bg-emerald-500/15 dark:text-emerald-200"
          >
            Dismiss
          </button>
        </div>
      </div>

      {#if submitMarkdownBlock}
        <pre class="mt-2.5 overflow-x-auto rounded-lg border border-emerald-500/30 bg-white/90 p-3 font-mono text-[11px] text-slate-900 dark:bg-slate-950/90 dark:text-slate-100">{submitMarkdownBlock}</pre>
      {/if}

      <div class="mt-2 flex flex-wrap gap-3 text-[11px] text-emerald-900/90 dark:text-emerald-100/90">
        <span>Logged: {appStore.moodLastSubmit.logged_dims.length > 0 ? appStore.moodLastSubmit.logged_dims.join(', ') : 'none'}</span>
        <span>· Skipped: {appStore.moodLastSubmit.skipped_dims.length > 0 ? appStore.moodLastSubmit.skipped_dims.join(', ') : 'none'}</span>
        <span>· Habits reset: {appStore.moodLastSubmit.reset_habits.length > 0 ? appStore.moodLastSubmit.reset_habits.join(', ') : 'none'}</span>
      </div>
    </div>
  {/if}

  <!-- Collapsible PIM Recap Block -->
  {#if activeReview?.recap_markdown?.trim()}
    <div class="rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/80">
      <button
        type="button"
        onclick={() => (recapOpen = !recapOpen)}
        aria-expanded={recapOpen}
        class="flex w-full items-center justify-between px-4 py-2.5 text-left text-xs font-semibold text-slate-800 hover:text-slate-950 dark:text-slate-200 dark:hover:text-white"
      >
        <span>Day Recap (PIM Snapshot)</span>
        <span class="text-slate-500">{recapOpen ? '▾' : '▸'}</span>
      </button>
      {#if recapOpen}
        <div class="border-t border-slate-200 px-4 py-3 dark:border-slate-800">
          <div class="md-prose">
            {@html renderSafeMarkdown(activeReview.recap_markdown)}
          </div>
        </div>
      {/if}
    </div>
  {/if}

  <!-- Main Form -->
  {#if appStore.moodLoading && !moodState}
    <div class="rounded-xl border border-slate-200 bg-white p-8 text-center text-xs text-slate-600 dark:border-slate-800 dark:bg-slate-900/60 dark:text-slate-400">
      Loading mood protocol…
    </div>
  {:else if protocolKind && (moodState?.enabled ?? true)}
    <div
      class={selectedKind === 'evening'
        ? 'grid grid-cols-1 gap-4 xl:grid-cols-3'
        : 'mx-auto max-w-2xl space-y-4'}
    >
      {#each protocolKind.blocks as block (block.id)}
        <section
          class="flex flex-col rounded-xl border border-slate-200 bg-white p-4 shadow-xs dark:border-slate-800 dark:bg-slate-900/80"
        >
          <header class="mb-3 flex items-center justify-between border-b border-slate-200 pb-2.5 dark:border-slate-800">
            <h2 class="text-sm font-semibold tracking-tight text-slate-900 dark:text-slate-100">
              {block.title}
            </h2>
            <span class="font-mono text-[11px] text-slate-500 dark:text-slate-400">
              {block.dimensions.map((d) => d.code).join(' · ')}
            </span>
          </header>

          <div class="space-y-4">
            {#each block.dimensions as dim (dim.code)}
              <div
                data-dim-code={dim.code}
                class="rounded-lg border p-3 transition {isDimSignalStep(dim.code)
                  ? 'border-sky-500/50 bg-sky-500/5 dark:border-sky-400/45 dark:bg-sky-500/10'
                  : 'border-slate-200/90 bg-slate-50/70 dark:border-slate-800/90 dark:bg-slate-950/40'}"
              >
                <div class="flex items-start justify-between gap-2">
                  <div class="min-w-0 flex-1">
                    <div class="flex flex-wrap items-center gap-1.5">
                      <code class="rounded bg-slate-200/80 px-1.5 py-0.5 text-[11px] font-bold text-slate-800 dark:bg-slate-800 dark:text-slate-200">
                        {dim.code}
                      </code>
                      <span class="text-xs font-semibold text-slate-900 dark:text-slate-100">
                        {dim.label || dim.name}
                      </span>
                      {#if isDimSignalStep(dim.code)}
                        <span class="rounded-full border border-sky-500/40 bg-sky-500/15 px-1.5 py-0.2 text-[10px] font-medium text-sky-700 dark:text-sky-200">
                          Signal step
                        </span>
                      {/if}
                    </div>
                    <p class="mt-1 text-xs leading-snug text-slate-700 dark:text-slate-300">
                      {dim.question}
                    </p>
                  </div>

                  <button
                    type="button"
                    onclick={() => toggleNoteExpanded(dim.code)}
                    aria-expanded={isDimNoteOpen(dim.code)}
                    class="shrink-0 rounded-md border px-2 py-0.5 text-[11px] font-medium transition {isDimNoteOpen(dim.code)
                      ? 'border-sky-500/40 bg-sky-500/10 text-sky-700 dark:text-sky-200'
                      : 'border-slate-300 bg-white text-slate-600 hover:border-slate-400 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400'}"
                  >
                    {hasDimNoteText(dim.code) ? 'Note ●' : '+ Note'}
                  </button>
                </div>

                <!-- Negative / Positive Anchor Labels -->
                <div class="mt-2 flex items-center justify-between gap-2 text-[11px] text-slate-500 dark:text-slate-400">
                  <span class="truncate" title={dim.neg_anchor}>− {dim.neg_anchor}</span>
                  <span class="truncate text-right" title={dim.pos_anchor}>+ {dim.pos_anchor}</span>
                </div>

                <!-- 6 Tactile Signed Pills (-3..-1, +1..+3 — NEVER 0) + subtle Skip -->
                <div class="mt-2 flex flex-wrap items-center gap-1.5">
                  {#each SIGNED_SCALE as val (val)}
                    <button
                      type="button"
                      aria-pressed={dimAnswer(dim.code) === val}
                      aria-label={`${dim.code} ${formatPillLabel(val)}`}
                      onclick={() => void appStore.toggleMoodRating(selectedKind, dim.code, val)}
                      class="min-w-[2.25rem] flex-1 rounded-lg border px-2 py-1.5 font-mono text-xs font-semibold transition {pillButtonClass(
                        val,
                        dimAnswer(dim.code) === val,
                      )}"
                    >
                      {formatPillLabel(val)}
                    </button>
                  {/each}

                  <button
                    type="button"
                    aria-pressed={dimAnswer(dim.code) === 'skip'}
                    aria-label={`${dim.code} Skip`}
                    onclick={() => void appStore.toggleMoodRating(selectedKind, dim.code, 'skip')}
                    class="rounded-lg border px-2 py-1.5 text-[11px] font-medium transition {dimAnswer(dim.code) ===
                    'skip'
                      ? 'border-amber-500 bg-amber-500/15 text-amber-800 dark:border-amber-400 dark:bg-amber-500/20 dark:text-amber-100'
                      : 'border-slate-300 bg-white text-slate-500 hover:border-slate-400 hover:text-slate-700 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-400 dark:hover:text-slate-200'}"
                  >
                    Skip
                  </button>
                </div>

                <!-- Collapsible Per-Dimension Verbatim Note -->
                {#if isDimNoteOpen(dim.code)}
                  <div class="mt-2">
                    <input
                      type="text"
                      aria-label={`${dim.code} verbatim note`}
                      placeholder={`Optional verbatim note for ${dim.code}…`}
                      value={localNotes[dim.code] ?? ''}
                      onfocus={() => (focusedField = `note:${dim.code}`)}
                      oninput={(e) =>
                        handleNoteInput(dim.code, (e.currentTarget as HTMLInputElement).value)}
                      onblur={() => handleNoteBlur(dim.code)}
                      class="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:placeholder-slate-500"
                    />
                  </div>
                {/if}
              </div>
            {/each}
          </div>
        </section>
      {/each}
    </div>

    <!-- Habits, Shared Session Note & Commit Controls -->
    <div class="rounded-xl border border-slate-200 bg-white p-4 shadow-xs dark:border-slate-800 dark:bg-slate-900/80">
      <div class="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <!-- Habits -->
        <div class="space-y-2">
          <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">
            Freshness Habits Reset
          </div>
          <p class="text-[11px] text-slate-600 dark:text-slate-400">
            Toggle habits completed for this check-in ({selectedKind === 'evening' ? 'K, W, A' : 'A'}).
          </p>
          <div class="flex flex-wrap gap-2 pt-1">
            {#each protocolKind.habits as habit (habit.code)}
              <button
                type="button"
                aria-pressed={isHabitChecked(habit.code)}
                onclick={() => void appStore.toggleMoodHabit(selectedKind, habit.code)}
                class="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium transition {isHabitChecked(habit.code)
                  ? 'border-emerald-500 bg-emerald-500/15 text-emerald-800 ring-1 ring-emerald-500/35 dark:border-emerald-400 dark:bg-emerald-500/20 dark:text-emerald-100'
                  : 'border-slate-300 bg-white text-slate-700 hover:border-slate-400 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300 dark:hover:border-slate-500'}"
              >
                <span
                  class="inline-flex h-4 w-4 items-center justify-center rounded border text-[10px] {isHabitChecked(habit.code)
                    ? 'border-emerald-500 bg-emerald-500 text-white'
                    : 'border-slate-400 dark:border-slate-600'}"
                >
                  {isHabitChecked(habit.code) ? '✓' : ''}
                </span>
                <span>{habit.label}</span>
              </button>
            {/each}
          </div>
        </div>

        <!-- Shared Session Note -->
        <div class="space-y-2">
          <label
            for="mood-session-note"
            class="block text-xs font-semibold text-slate-900 dark:text-slate-100"
          >
            Session Note (Verbatim)
          </label>
          <textarea
            id="mood-session-note"
            rows="2"
            placeholder="Optional overall context note…"
            value={localSessionNote}
            onfocus={() => (focusedField = 'session_note')}
            oninput={(e) =>
              handleSessionNoteInput((e.currentTarget as HTMLTextAreaElement).value)}
            onblur={handleSessionNoteBlur}
            class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:placeholder-slate-500"
          ></textarea>
        </div>
      </div>

      <!-- Submit & Cancel Bar -->
      <div class="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-slate-200 pt-3 dark:border-slate-800">
        <div class="text-[11px] text-slate-600 dark:text-slate-400">
          {#if activeReview}
            {#if !canSubmit}
              Rate at least one dimension or toggle a habit to save.
            {:else}
              Ready to commit {ratedDimensionCount} rated {ratedDimensionCount === 1 ? 'dimension' : 'dimensions'} and {currentHabits.length} {currentHabits.length === 1 ? 'habit' : 'habits'} to <code>State.ts</code>.
            {/if}
          {:else}
            Tap any rating pill, habit, or note field to start a draft automatically.
          {/if}
        </div>

        <div class="flex flex-wrap items-center gap-2">
          {#if activeReview}
            <button
              type="button"
              onclick={() => void appStore.cancelMood(selectedKind)}
              disabled={appStore.moodSubmitting}
              class="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300 dark:hover:bg-slate-700"
            >
              Cancel
            </button>
            <button
              type="button"
              onclick={() => void appStore.submitMood(selectedKind)}
              disabled={!canSubmit}
              class="rounded-lg bg-emerald-600 px-4 py-1.5 text-xs font-semibold text-white transition hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {appStore.moodSubmitting ? 'Saving…' : 'Save Review'}
            </button>
          {/if}
        </div>
      </div>
    </div>
  {/if}

  <!-- Compact Read-Only Recent mood-md History Table -->
  <div class="rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/80">
    <div class="flex items-center justify-between border-b border-slate-200 px-4 py-2.5 dark:border-slate-800">
      <h2 class="text-xs font-semibold tracking-wide text-slate-800 uppercase dark:text-slate-200">
        Recent Journal History (mood-md)
      </h2>
      {#if moodState?.recent_history?.length}
        <span class="text-[11px] text-slate-500 dark:text-slate-400">
          {moodState.recent_history.length} recent {moodState.recent_history.length === 1 ? 'day' : 'days'}
        </span>
      {/if}
    </div>

    {#if !moodState?.recent_history?.length}
      <div class="px-4 py-6 text-center text-xs text-slate-500 dark:text-slate-400">
        No recent <code>mood-md</code> entries available yet.
      </div>
    {:else}
      <div class="overflow-x-auto">
        <table class="w-full border-collapse text-left font-mono text-[11px]">
          {#if historyColumns.length > 0}
            <thead>
              <tr class="border-b border-slate-200 bg-slate-50 text-slate-600 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-300">
                {#each historyColumns as col, i (i)}
                  <th class="px-2.5 py-2 font-semibold whitespace-nowrap">{col}</th>
                {/each}
              </tr>
            </thead>
          {/if}
          <tbody class="divide-y divide-slate-200/80 dark:divide-slate-800/80">
            {#each moodState.recent_history as entry (entry.day + entry.markdown_row)}
              <tr class="hover:bg-slate-50/80 dark:hover:bg-slate-800/40">
                {#each parseHistoryCells(entry) as cell, idx (idx)}
                  <td
                    class="px-2.5 py-1.5 whitespace-nowrap {idx === 0
                      ? 'font-semibold text-slate-800 dark:text-slate-200'
                      : cell.startsWith('+')
                        ? 'text-emerald-700 dark:text-emerald-300'
                        : cell.startsWith('-')
                          ? 'text-rose-700 dark:text-rose-300'
                          : 'text-slate-600 dark:text-slate-400'}"
                  >
                    {cell}
                  </td>
                {/each}
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    {/if}
  </div>
</section>
