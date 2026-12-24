<script lang="ts">
  import {
    fmtRelativeTime,
    renderSafeMarkdown,
    shortHandle,
    truncateSafeMarkdown,
  } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type {
    AttentionItem,
    BoardRevisionKind,
    MoodReviewKind,
    MoodReviewResponse,
    UiSurface,
  } from '../lib/types';
  import UiSurfaceRenderer from './UiSurfaceRenderer.svelte';

  let approvalNotes = $state<Record<string, string>>({});
  let askAnswers = $state<Record<string, string>>({});
  let askSelected = $state<Record<string, string[]>>({});
  let boardFeedback = $state<Record<string, string>>({});
  let boardRevKind = $state<Record<string, BoardRevisionKind>>({});
  let expandedSummaries = $state<Record<string, boolean>>({});
  let showHistory = $state<boolean>(false);
  let expandedHistoryIds = $state<Record<string, boolean>>({});

  function llmJudgeLabel(h: { resolved_by?: string | null; delegated_to?: string | null }): string | null {
    const rb = String(h.resolved_by ?? '').trim();
    if (rb.startsWith('decision:') || rb.startsWith('controller:')) {
      return rb.split(':', 2)[1] || 'judge';
    }
    if (h.delegated_to) return String(h.delegated_to);
    return null;
  }

  function itemAdvisory(item: AttentionItem): {
    decision: string;
    confidence: string;
    reason: string;
    checks: string[];
  } | null {
    const raw = (item.metadata as Record<string, unknown> | undefined)?.advisory;
    if (!raw || typeof raw !== 'object') return null;
    const obj = raw as Record<string, unknown>;
    return {
      decision: String(obj.decision ?? ''),
      confidence: String(obj.confidence ?? ''),
      reason: String(obj.reason ?? ''),
      checks: Array.isArray(obj.checks) ? obj.checks.map((c) => String(c)) : [],
    };
  }

  const items = $derived(appStore.attention?.items ?? []);
  const recentHistory = $derived(appStore.overview?.recent_history ?? []);
  const itemAdvisoryMap = $derived.by(() => {
    const out: Record<
      string,
      { decision: string; confidence: string; reason: string; checks: string[] }
    > = {};
    for (const item of items) {
      const adv = itemAdvisory(item);
      if (adv) out[item.id] = adv;
    }
    return out;
  });
  const enrichedHistory = $derived(
    recentHistory.map((h) => ({
      item: h,
      judge: llmJudgeLabel(h),
      verdictObj:
        h.delegation_verdict && typeof h.delegation_verdict === 'object'
          ? h.delegation_verdict
          : null,
    })),
  );
  const activeMoodBanners = $derived.by(() => {
    const detailed = Object.values(appStore.moodState?.active_reviews ?? {}).filter(
      (r): r is MoodReviewResponse => r.status === 'active',
    );
    if (detailed.length > 0) {
      return detailed.map((r) => ({
        id: r.id,
        kind: r.kind,
        label: r.kind === 'evening' ? 'Evening Review active' : 'Morning Review active',
        progress: `${r.answered_count}/${r.total_dimensions} answered`,
        journalDay: r.journal_day,
        hasSignalPoll: r.signal_poll_ts !== null,
      }));
    }
    const overviewKinds = appStore.overview?.mood?.active_kinds ?? [];
    return overviewKinds.map((kind: MoodReviewKind) => ({
      id: `overview-${kind}`,
      kind,
      label: kind === 'evening' ? 'Evening Review active' : 'Morning Review active',
      progress: null as string | null,
      journalDay: null as string | null,
      hasSignalPoll: false,
    }));
  });
  const summaryPreviewMap = $derived(
    Object.fromEntries(
      items.map((item) => [item.id, truncateSafeMarkdown(item.summary ?? '', 420)]),
    ),
  );

  const surfaceByRequestId = $derived.by(() => {
    const map = new Map<string, UiSurface>();
    for (const req of appStore.overview?.open_requests ?? []) {
      if (req.ui_surface) {
        map.set(req.id, req.ui_surface);
      }
    }
    return map;
  });

  function getSurface(item: AttentionItem): UiSurface | null {
    const fromOverview = surfaceByRequestId.get(item.id);
    if (fromOverview) return fromOverview;
    const metaSurf = item.metadata?.ui_surface;
    if (metaSurf && typeof metaSurf === 'object') {
      return metaSurf as UiSurface;
    }
    return null;
  }

  function urgencyBadge(urgency: AttentionItem['urgency']): string {
    if (urgency === 'urgent') {
      return 'border-rose-500/50 bg-rose-500/15 text-rose-700 dark:text-rose-200';
    }
    if (urgency === 'normal') {
      return 'border-amber-500/40 bg-amber-500/15 text-amber-800 dark:text-amber-200';
    }
    return 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800/80 dark:text-slate-300';
  }

  function kindLabel(kind: AttentionItem['kind']): string {
    if (kind === 'approval') return 'Approval';
    if (kind === 'ask') return 'Question';
    if (kind === 'board_plan') return 'Plan Gate';
    if (kind === 'board_review') return 'Code Review';
    return 'Inform';
  }

  function toggleAskOption(item: AttentionItem, opt: string): void {
    const cur = askSelected[item.id] ?? [];
    if (item.allow_multiple) {
      const next = cur.includes(opt) ? cur.filter((x) => x !== opt) : [...cur, opt];
      askSelected = { ...askSelected, [item.id]: next };
    } else {
      askSelected = { ...askSelected, [item.id]: [opt] };
    }
  }

  async function submitAsk(item: AttentionItem): Promise<void> {
    const selected = askSelected[item.id] ?? [];
    const answer = (askAnswers[item.id] ?? '').trim();
    if (!selected.length && !answer) {
      appStore.pushToast('Select an option or type an answer first', 'warn');
      return;
    }
    await appStore.answerAsk(item.id, {
      selectedOptions: selected,
      answer: answer || undefined,
    });
  }

  async function submitBoardRevision(item: AttentionItem): Promise<void> {
    const feedback = (boardFeedback[item.id] ?? '').trim();
    const kind = boardRevKind[item.id] ?? 'adjust';
    if (!feedback) {
      appStore.pushToast('Enter revision feedback before requesting changes', 'warn');
      return;
    }
    const ok = await appStore.requestCardChanges(item.id, { kind, feedback });
    if (ok) {
      boardFeedback = { ...boardFeedback, [item.id]: '' };
    }
  }
</script>

<section class="mx-auto max-w-5xl space-y-5">
  <!-- Header & controls -->
  <div class="flex flex-wrap items-center justify-between gap-3">
    <div>
      <h1 class="text-lg font-semibold tracking-tight text-slate-900 dark:text-slate-100">
        Attention Queue
      </h1>
      <p class="text-xs text-slate-600 dark:text-slate-400">
        Prioritized approvals, questions, and Work-Board gates requiring Principal review.
      </p>
    </div>

    <div class="flex flex-wrap items-center gap-2">
      {#if appStore.attention}
        <div class="flex items-center gap-1.5 text-[11px]">
          {#if appStore.attention.urgent_count > 0}
            <span class="rounded-full border border-rose-500/40 bg-rose-500/15 px-2 py-0.5 font-medium text-rose-700 dark:text-rose-200">
              {appStore.attention.urgent_count} urgent
            </span>
          {/if}
          <span class="rounded-full border border-slate-300 bg-white px-2 py-0.5 text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300">
            {appStore.attention.count} open
          </span>
        </div>
      {/if}

      <label
        class="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs text-slate-700 hover:border-slate-300 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300 dark:hover:border-slate-700"
      >
        <input
          type="checkbox"
          checked={appStore.attentionIncludeInforms}
          onchange={(e) =>
            void appStore.setAttentionIncludeInforms((e.currentTarget as HTMLInputElement).checked)}
          class="h-3.5 w-3.5 rounded border-slate-400 bg-white accent-sky-500 dark:border-slate-600 dark:bg-slate-950"
        />
        <span>Include unread informs</span>
      </label>

      <button
        type="button"
        onclick={() => void appStore.refreshAttention()}
        class="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
      >
        Refresh
      </button>
    </div>
  </div>

  <!-- Active Mood Review Callout Banner -->
  {#if activeMoodBanners.length > 0}
    <div class="space-y-2" data-testid="mood-active-banner">
      {#each activeMoodBanners as banner (banner.id)}
        <div
          class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-sky-500/40 bg-sky-500/10 px-4 py-2.5 text-xs dark:border-sky-400/35 dark:bg-sky-500/15"
        >
          <div class="flex flex-wrap items-center gap-2 text-slate-900 dark:text-slate-100">
            <span class="h-2 w-2 rounded-full bg-sky-500 dark:bg-sky-400"></span>
            <span class="font-semibold">{banner.label}</span>
            {#if banner.progress}
              <span class="text-slate-600 dark:text-slate-300">· {banner.progress}</span>
            {/if}
            {#if banner.journalDay}
              <code class="rounded bg-white/80 px-1.5 py-0.5 text-[11px] text-slate-700 dark:bg-slate-900/80 dark:text-slate-300">
                {banner.journalDay}
              </code>
            {/if}
            {#if banner.hasSignalPoll}
              <span class="rounded-full border border-emerald-500/40 bg-emerald-500/15 px-2 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-200">
                Signal synced
              </span>
            {/if}
          </div>
          <button
            type="button"
            onclick={() => appStore.openMoodForm(banner.kind)}
            class="rounded-lg bg-sky-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-sky-500"
          >
            Open Mood Form
          </button>
        </div>
      {/each}
    </div>
  {/if}

  <!-- Queue List -->
  {#if items.length === 0}
    <div
      class="flex flex-col items-center justify-center rounded-xl border border-dashed border-slate-300 bg-white/70 px-6 py-14 text-center dark:border-slate-800 dark:bg-slate-900/40"
    >
      <div class="text-sm font-medium text-slate-800 dark:text-slate-200">
        All clear — nothing waiting on you
      </div>
      <p class="mt-1 text-xs text-slate-600 dark:text-slate-400">
        New approvals, questions, and Work-Board reviews appear here in real time via SSE.
      </p>
    </div>
  {:else}
    <div class="space-y-3">
      {#each items as item (item.id)}
        <article
          class="rounded-xl border bg-white p-4 shadow-sm transition dark:bg-slate-900/80 {item.urgency === 'urgent'
            ? 'border-rose-500/45 ring-1 ring-rose-500/20'
            : 'border-slate-200 hover:border-slate-300 dark:border-slate-800 dark:hover:border-slate-700'}"
        >
          <!-- Top row: Title + Short Handle + Badges -->
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div class="min-w-0 flex-1">
              <div class="flex flex-wrap items-center gap-2">
                <h2 class="text-base font-semibold tracking-tight text-slate-950 dark:text-slate-50">
                  {item.title}
                </h2>
                <code
                  class="rounded bg-slate-100 px-1.5 py-0.5 text-[11px] font-semibold text-sky-700 dark:bg-slate-800 dark:text-sky-300"
                  title={item.id}
                >
                  {item.short_id || shortHandle(item.id)}
                </code>
              </div>

              <div class="mt-1 flex flex-wrap items-center gap-1.5 text-[11px] text-slate-600 dark:text-slate-400">
                <span class="rounded-full border px-2 py-0.5 font-medium {urgencyBadge(item.urgency)}">
                  {item.urgency}
                </span>
                <span class="rounded-full border border-slate-300 bg-slate-100 px-2 py-0.5 text-slate-700 dark:border-slate-700/80 dark:bg-slate-800/80 dark:text-slate-200">
                  {kindLabel(item.kind)}
                </span>
                {#if item.risk === 'high'}
                  <span
                    class="rounded-full border border-rose-500/50 bg-rose-500/15 px-2 py-0.5 font-semibold text-rose-700 dark:bg-rose-500/20 dark:text-rose-200"
                  >
                    HIGH RISK
                  </span>
                {/if}
                {#if item.source}
                  <span>via <code class="text-slate-700 dark:text-slate-300">{item.source}</code></span>
                {/if}
                {#if item.created_at}
                  <span>· {fmtRelativeTime(item.created_at)}</span>
                {/if}
                {#if item.expires_at}
                  <span>· expires {fmtRelativeTime(item.expires_at)}</span>
                {/if}
              </div>
            </div>

            <!-- Deep links: Plan Preview + Tool Call-Tree -->
            <div class="flex flex-wrap items-center gap-1.5">
              {#if item.plan_file_path && item.kind === 'approval'}
                <button
                  type="button"
                  onclick={() => void appStore.openPlanPreview(item.id)}
                  class="inline-flex items-center gap-1 rounded-lg border border-sky-500/40 bg-sky-500/10 px-2.5 py-1 text-xs font-medium text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200 dark:hover:bg-sky-500/25"
                >
                  <span>Plan Preview</span>
                </button>
              {/if}

              {#if item.tool_call_id || item.parent_tool_call_id}
                <button
                  type="button"
                  onclick={() =>
                    appStore.openCallTreeForId(item.tool_call_id || item.parent_tool_call_id || '')}
                  title={`Inspect call tree (${item.tool_call_id || item.parent_tool_call_id || ''})`}
                  class="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-slate-50 px-2.5 py-1 font-mono text-[11px] text-slate-700 hover:border-sky-500/50 hover:text-sky-700 dark:border-slate-700 dark:bg-slate-800/90 dark:text-slate-200 dark:hover:text-sky-200"
                >
                  <span>Call Tree</span>
                  <span class="text-sky-700 dark:text-sky-300">
                    {shortHandle(item.tool_call_id || item.parent_tool_call_id || '')}
                  </span>
                </button>
              {/if}
            </div>
          </div>

          <!-- Summary body (sanitized markdown with safe backtick-aware truncation) -->
          {#if item.summary}
            <div class="mt-3 rounded-lg border border-slate-200 bg-slate-50 p-3 dark:border-slate-800/80 dark:bg-slate-950/50">
              <div class="md-prose">
                {@html renderSafeMarkdown(
                  expandedSummaries[item.id]
                    ? item.summary
                    : (summaryPreviewMap[item.id]?.text ?? item.summary),
                )}
              </div>
              {#if summaryPreviewMap[item.id]?.truncated}
                <button
                  type="button"
                  onclick={() =>
                    (expandedSummaries = {
                      ...expandedSummaries,
                      [item.id]: !expandedSummaries[item.id],
                    })}
                  class="mt-2 text-[11px] font-medium text-sky-700 hover:underline dark:text-sky-300"
                >
                  {expandedSummaries[item.id] ? 'Show less' : 'Show full summary'}
                </button>
              {/if}
            </div>
          {/if}

          {#if itemAdvisoryMap[item.id]}
            <div class="mt-2.5 rounded-lg border border-violet-500/35 bg-violet-500/5 p-2.5 text-xs dark:border-violet-400/30 dark:bg-violet-500/10">
              <div class="flex flex-wrap items-center gap-1.5">
                <span class="font-semibold text-violet-800 dark:text-violet-200">AI Advisory</span>
                {#if itemAdvisoryMap[item.id].decision}
                  <span class="rounded-full border border-violet-500/40 bg-violet-500/15 px-1.5 py-0.2 font-mono text-[10px] text-violet-800 dark:text-violet-200">
                    {itemAdvisoryMap[item.id].decision}{itemAdvisoryMap[item.id].confidence ? ` (${itemAdvisoryMap[item.id].confidence})` : ''}
                  </span>
                {/if}
              </div>
              {#if itemAdvisoryMap[item.id].reason}
                <p class="mt-1 text-slate-700 dark:text-slate-300">{itemAdvisoryMap[item.id].reason}</p>
              {/if}
            </div>
          {/if}

          <!-- A2UI Surface (if attached) -->
          {#if getSurface(item)}
            <UiSurfaceRenderer
              surface={getSurface(item)!}
              onSubmit={(actionId, vals) => {
                const targetKind =
                  item.kind === 'ask'
                    ? 'ask'
                    : item.kind === 'inform'
                      ? 'inform'
                      : 'approval';
                return appStore.submitUiSurface(targetKind, item.id, actionId, vals);
              }}
            />
          {/if}

          <!-- Inline Controls by Item Kind -->
          {#if item.kind === 'approval'}
            <div class="mt-3.5 flex flex-wrap items-center gap-2 border-t border-slate-200 pt-3 dark:border-slate-800/80">
              <input
                type="text"
                placeholder="Optional note…"
                value={approvalNotes[item.id] ?? ''}
                oninput={(e) => {
                  approvalNotes = {
                    ...approvalNotes,
                    [item.id]: (e.currentTarget as HTMLInputElement).value,
                  };
                }}
                class="min-w-[180px] flex-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700/90 dark:bg-slate-950 dark:text-slate-100 dark:placeholder-slate-500"
              />
              <button
                type="button"
                onclick={() => void appStore.resolveApproval(item.id, 'approve', approvalNotes[item.id])}
                class="rounded-lg bg-emerald-600 px-3.5 py-1.5 text-xs font-semibold text-white transition hover:bg-emerald-500"
              >
                Approve
              </button>
              <button
                type="button"
                onclick={() => void appStore.resolveApproval(item.id, 'deny', approvalNotes[item.id])}
                class="rounded-lg bg-rose-600 px-3.5 py-1.5 text-xs font-semibold text-white transition hover:bg-rose-500"
              >
                Deny
              </button>
              <button
                type="button"
                onclick={() =>
                  void appStore.resolveApproval(item.id, 'cancel_approval', approvalNotes[item.id])}
                class="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300 dark:hover:bg-slate-700"
              >
                Cancel
              </button>
            </div>
          {:else if item.kind === 'ask'}
            <div class="mt-3.5 space-y-2.5 border-t border-slate-200 pt-3 dark:border-slate-800/80">
              {#if item.options.length > 0}
                <div class="flex flex-wrap gap-1.5">
                  {#each item.options as opt (opt)}
                    <button
                      type="button"
                      onclick={() => toggleAskOption(item, opt)}
                      aria-pressed={(askSelected[item.id] ?? []).includes(opt)}
                      class="rounded-lg border px-2.5 py-1 text-xs font-medium transition {(askSelected[item.id] ?? []).includes(opt)
                        ? 'border-sky-500 bg-sky-500/15 text-sky-800 dark:border-sky-400 dark:bg-sky-500/20 dark:text-sky-100'
                        : 'border-slate-300 bg-white text-slate-700 hover:border-slate-400 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300 dark:hover:border-slate-500'}"
                    >
                      {opt}
                    </button>
                  {/each}
                </div>
              {/if}

              <div class="flex flex-wrap items-center gap-2">
                {#if item.free_text || item.options.length === 0}
                  <input
                    type="text"
                    placeholder="Type your answer…"
                    value={askAnswers[item.id] ?? ''}
                    oninput={(e) => {
                      askAnswers = {
                        ...askAnswers,
                        [item.id]: (e.currentTarget as HTMLInputElement).value,
                      };
                    }}
                    onkeydown={(e) => {
                      if (e.key === 'Enter') {
                        e.preventDefault();
                        void submitAsk(item);
                      }
                    }}
                    class="min-w-[200px] flex-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700/90 dark:bg-slate-950 dark:text-slate-100 dark:placeholder-slate-500"
                  />
                {/if}
                <button
                  type="button"
                  onclick={() => void submitAsk(item)}
                  class="rounded-lg bg-sky-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-sky-500"
                >
                  Submit Answer
                </button>
                <button
                  type="button"
                  onclick={() => void appStore.cancelAsk(item.id)}
                  class="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300 dark:hover:bg-slate-700"
                >
                  Dismiss
                </button>
              </div>
            </div>
          {:else if item.kind === 'board_plan'}
            <div class="mt-3.5 flex flex-wrap items-center gap-2 border-t border-slate-200 pt-3 dark:border-slate-800/80">
              <button
                type="button"
                onclick={() => void appStore.approveCardPlan(item.id)}
                class="rounded-lg bg-emerald-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500"
              >
                Approve Plan
              </button>
              <button
                type="button"
                onclick={() => void appStore.replanCard(item.id)}
                class="rounded-lg border border-amber-500/40 bg-amber-500/15 px-3 py-1.5 text-xs font-medium text-amber-800 hover:bg-amber-500/25 dark:text-amber-200"
              >
                Replan
              </button>
              <button
                type="button"
                onclick={() => appStore.navigate('board', { card: item.id })}
                class="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
              >
                Inspect on Board →
              </button>
            </div>
          {:else if item.kind === 'board_review'}
            <div class="mt-3.5 space-y-2 border-t border-slate-200 pt-3 dark:border-slate-800/80">
              <div class="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  onclick={() => void appStore.shipCard(item.id)}
                  class="rounded-lg bg-emerald-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500"
                >
                  Approve & Ship
                </button>
                <button
                  type="button"
                  onclick={() => appStore.navigate('board', { card: item.id })}
                  class="rounded-lg border border-sky-500/40 bg-sky-500/10 px-3 py-1.5 text-xs font-medium text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200 dark:hover:bg-sky-500/25"
                >
                  Inspect Diff & Evidence →
                </button>
                <button
                  type="button"
                  onclick={() => void appStore.parkCard(item.id, 'paused-in-review')}
                  class="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300 dark:hover:bg-slate-700"
                >
                  Park
                </button>
              </div>

              <div class="flex flex-wrap items-center gap-2">
                <select
                  aria-label="Revision kind"
                  value={boardRevKind[item.id] ?? 'adjust'}
                  onchange={(e) => {
                    boardRevKind = {
                      ...boardRevKind,
                      [item.id]: (e.currentTarget as HTMLSelectElement).value as BoardRevisionKind,
                    };
                  }}
                  class="rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-xs text-slate-800 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200"
                >
                  <option value="adjust">Adjust</option>
                  <option value="extend">Extend</option>
                  <option value="replan">Replan</option>
                </select>
                <input
                  type="text"
                  placeholder="Request changes feedback…"
                  value={boardFeedback[item.id] ?? ''}
                  oninput={(e) => {
                    boardFeedback = {
                      ...boardFeedback,
                      [item.id]: (e.currentTarget as HTMLInputElement).value,
                    };
                  }}
                  class="min-w-[200px] flex-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:placeholder-slate-500"
                />
                <button
                  type="button"
                  onclick={() => void submitBoardRevision(item)}
                  class="rounded-lg border border-amber-500/40 bg-amber-500/15 px-3 py-1.5 text-xs font-medium text-amber-800 hover:bg-amber-500/25 dark:text-amber-200"
                >
                  Request Changes
                </button>
              </div>
            </div>
          {:else if item.kind === 'inform'}
            <div class="mt-3.5 flex flex-wrap items-center gap-2 border-t border-slate-200 pt-3 dark:border-slate-800/80">
              <button
                type="button"
                onclick={() => void appStore.markInformRead(item.id)}
                class="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
              >
                Mark Read
              </button>
              <button
                type="button"
                onclick={() =>
                  appStore.setReplyInform({
                    inform_id: item.id,
                    title: item.title,
                    body: item.summary,
                  })}
                class="rounded-lg border border-sky-500/40 bg-sky-500/10 px-3 py-1.5 text-xs font-medium text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200 dark:hover:bg-sky-500/25"
              >
                Reply in Chat
              </button>
            </div>
          {/if}
        </article>
      {/each}
    </div>
  {/if}

  <!-- Collapsible Recent History -->
  {#if recentHistory.length > 0}
    <div class="rounded-xl border border-slate-200 bg-white/80 dark:border-slate-800/90 dark:bg-slate-900/50">
      <button
        type="button"
        onclick={() => (showHistory = !showHistory)}
        class="flex w-full items-center justify-between px-4 py-3 text-left text-xs font-semibold text-slate-700 hover:text-slate-950 dark:text-slate-300 dark:hover:text-white"
      >
        <span>Recent Resolved Decisions ({recentHistory.length})</span>
        <span>{showHistory ? '▾' : '▸'}</span>
      </button>

      {#if showHistory}
        <div class="divide-y divide-slate-200 border-t border-slate-200 dark:divide-slate-800/80 dark:border-slate-800/80">
          {#each enrichedHistory as { item: h, judge, verdictObj } (h.id)}
            <div class="px-4 py-2.5 text-xs">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="min-w-0 flex-1">
                  <div class="flex flex-wrap items-center gap-1.5">
                    <span class="font-medium text-slate-800 dark:text-slate-200">{h.title}</span>
                    <code class="text-[11px] text-slate-500 dark:text-slate-400">{shortHandle(h.id)}</code>
                    {#if judge}
                      <span class="rounded-full border border-violet-500/40 bg-violet-500/15 px-2 py-0.2 text-[10px] font-semibold text-violet-800 dark:text-violet-200">
                        AI · {judge}
                      </span>
                    {/if}
                  </div>
                  {#if h.note}
                    <p class="mt-0.5 truncate text-[11px] text-slate-600 dark:text-slate-400">{h.note}</p>
                  {/if}
                </div>
                <div class="flex items-center gap-2 text-[11px]">
                  {#if verdictObj || h.note}
                    <button
                      type="button"
                      onclick={() =>
                        (expandedHistoryIds = {
                          ...expandedHistoryIds,
                          [h.id]: !expandedHistoryIds[h.id],
                        })}
                      class="text-[11px] font-medium text-sky-700 hover:underline dark:text-sky-300"
                    >
                      {expandedHistoryIds[h.id] ? 'Hide' : 'Details'}
                    </button>
                  {/if}
                  <span
                    class="rounded-full border px-2 py-0.5 font-medium {h.status === 'approved' ||
                    h.status === 'answered'
                      ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
                      : h.status === 'denied'
                        ? 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200'
                        : 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
                  >
                    {h.status}
                  </span>
                  {#if h.resolved_by}
                    <span class="text-slate-600 dark:text-slate-400">by {h.resolved_by}</span>
                  {/if}
                  {#if h.resolved_at}
                    <span class="text-slate-500">{fmtRelativeTime(h.resolved_at)}</span>
                  {/if}
                </div>
              </div>
              {#if expandedHistoryIds[h.id]}
                <div class="mt-2 space-y-1 rounded-lg border border-slate-200 bg-slate-50 p-2.5 text-[11px] text-slate-700 dark:border-slate-800 dark:bg-slate-950/70 dark:text-slate-300">
                  {#if h.note}
                    <div><span class="font-semibold">Note / Answer:</span> {h.note}</div>
                  {/if}
                  {#if verdictObj?.reason}
                    <div><span class="font-semibold">Judge Reason:</span> {String(verdictObj.reason)}</div>
                  {/if}
                  {#if verdictObj?.cited_rule}
                    <div>
                      <span class="font-semibold">Cited Rule:</span>
                      <code class="ml-1 font-mono text-violet-700 dark:text-violet-300">{String(verdictObj.cited_rule)}</code>
                    </div>
                  {/if}
                  {#if verdictObj?.confidence}
                    <div><span class="font-semibold">Confidence:</span> {String(verdictObj.confidence)}</div>
                  {/if}
                </div>
              {/if}
            </div>
          {/each}
        </div>
      {/if}
    </div>
  {/if}
</section>
