<script lang="ts">
  import { clockStore } from '../lib/clock.svelte';
  import {
    fmtDuration,
    fmtRelativeTime,
    renderSafeMarkdown,
    shortHandle,
    truncateSafeMarkdown,
  } from '../lib/format';
  import {
    extractInformBoardCardId,
    filterDecisionAudit,
    filterGatewayAuditEvents,
    groupInformsWithActionable,
    parseBoardDedupMeta,
  } from '../lib/inbox';
  import { appStore } from '../lib/store.svelte';
  import type {
    AttentionItem,
    BoardCard,
    BoardRevisionKind,
    InformItem,
    UiSurface,
  } from '../lib/types';
  import AttachmentGallery from './AttachmentGallery.svelte';
  import BoardDedupCard from './BoardDedupCard.svelte';
  import UiSurfaceRenderer from './UiSurfaceRenderer.svelte';

  let approvalNotes = $state<Record<string, string>>({});
  let askAnswers = $state<Record<string, string>>({});
  let askSelected = $state<Record<string, string[]>>({});
  let boardFeedback = $state<Record<string, string>>({});
  let boardRevKind = $state<Record<string, BoardRevisionKind>>({});
  let dedupBusyIds = $state<Record<string, boolean>>({});
  let dedupErrors = $state<Record<string, string>>({});
  let expandedSummaries = $state<Record<string, boolean>>({});
  let expandedContextIds = $state<Record<string, boolean>>({});

  // Standalone New Information state
  let newsFilter = $state<'unread' | 'all'>('unread');

  // Collapsible Audit & Decision Log Drawer state
  let showAuditDrawer = $state<boolean>(false);
  let auditTab = $state<'decisions' | 'gateway' | 'resolved'>('decisions');
  let filterKind = $state<string>('all');
  let filterVerdict = $state<string>('all');
  let filterCard = $state<string>('');
  let expandedDecisionIds = $state<Record<string, boolean>>({});
  let expandedHistoryIds = $state<Record<string, boolean>>({});

  let actionableEl = $state<HTMLDivElement | null>(null);
  let newsEl = $state<HTMLDivElement | null>(null);

  const DEFAULT_EMOJIS = ['👍', '👎', '👀', '✅'];

  const items = $derived(appStore.attention?.items ?? []);
  const allInforms = $derived(appStore.overview?.informs ?? []);
  const allDecisions = $derived(appStore.overview?.decision_audit ?? []);
  const auditEvents = $derived(appStore.overview?.events ?? []);
  const recentHistory = $derived(appStore.overview?.recent_history ?? []);

  const boardCardsById = $derived.by(() => {
    const map = new Map<string, BoardCard>();
    for (const c of appStore.overview?.board?.cards ?? []) {
      map.set(c.id, c);
      if (c.short_id) map.set(c.short_id, c);
    }
    return map;
  });

  const groupedInbox = $derived(groupInformsWithActionable(items, allInforms));
  const actionableViewRows = $derived(
    groupedInbox.actionable.map((group) => {
      const dedup = parseBoardDedupMeta(group.item);
      return {
        item: group.item,
        related: group.relatedInforms,
        contextOpen: isContextExpanded(group.item),
        dedup,
        dedupSourceCard: dedup ? (boardCardsById.get(dedup.source_id) ?? null) : null,
        dedupTargetCard: dedup ? (boardCardsById.get(dedup.target_id) ?? null) : null,
      };
    }),
  );
  const urgentPinnedCount = $derived(
    groupedInbox.actionable.filter((g) => g.item.urgency === 'urgent').length,
  );
  const unreadStandaloneInforms = $derived(
    groupedInbox.standaloneInforms.filter(
      (inf) => !inf.read_at && inf.delivery_status !== 'suppressed',
    ),
  );
  const visibleStandaloneInforms = $derived(
    newsFilter === 'unread' ? unreadStandaloneInforms : groupedInbox.standaloneInforms,
  );
  const standaloneInformRows = $derived(
    visibleStandaloneInforms.map((inf) => ({
      inf,
      boardCardId: extractInformBoardCardId(inf),
    })),
  );
  const resolvedHistoryRows = $derived(
    recentHistory.map((h) => ({
      h,
      judge: llmJudgeLabel(h),
      verdictObj:
        h.delegation_verdict && typeof h.delegation_verdict === 'object'
          ? h.delegation_verdict
          : null,
    })),
  );

  const auditFilterState = $derived({
    kind: filterKind,
    verdict: filterVerdict,
    card: filterCard,
  });
  const filteredDecisions = $derived(filterDecisionAudit(allDecisions, auditFilterState));
  const filteredGatewayEvents = $derived(filterGatewayAuditEvents(auditEvents, auditFilterState));
  const uniqueDecisionVerdicts = $derived(
    [...new Set(allDecisions.map((d) => String(d.decision ?? '').trim()).filter(Boolean))].sort(),
  );
  const uniqueDecisionKinds = $derived(
    [...new Set(allDecisions.map((d) => String(d.kind ?? '').trim()).filter(Boolean))].sort(),
  );

  const itemAdvisoryMap = $derived.by(() => {
    const out: Record<
      string,
      { decision: string; confidence: string; reason: string; checks: string[] }
    > = {};
    for (const item of items) {
      const raw = (item.metadata as Record<string, unknown> | undefined)?.advisory;
      if (!raw || typeof raw !== 'object') continue;
      const obj = raw as Record<string, unknown>;
      out[item.id] = {
        decision: String(obj.decision ?? ''),
        confidence: String(obj.confidence ?? ''),
        reason: String(obj.reason ?? ''),
        checks: Array.isArray(obj.checks) ? obj.checks.map((c) => String(c)) : [],
      };
    }
    return out;
  });

  const summaryPreviewMap = $derived(
    Object.fromEntries(
      groupedInbox.actionable.map((g) => [
        g.item.id,
        truncateSafeMarkdown(g.item.summary ?? '', 420),
      ]),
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

  $effect(() => {
    const seq = appStore.inboxFocusSeq;
    const section = appStore.inboxFocusSection;
    if (!seq || !section) return;
    const target = section === 'news' ? newsEl : actionableEl;
    if (target && typeof target.scrollIntoView === 'function') {
      target.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  });

  $effect(() => {
    const sectionParam = appStore.routeParams.get('section');
    if (sectionParam === 'news' && newsEl && typeof newsEl.scrollIntoView === 'function') {
      newsEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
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

  function isContextExpanded(item: AttentionItem): boolean {
    if (item.id in expandedContextIds) {
      return expandedContextIds[item.id];
    }
    return item.urgency === 'urgent';
  }

  function toggleContext(item: AttentionItem): void {
    expandedContextIds = {
      ...expandedContextIds,
      [item.id]: !isContextExpanded(item),
    };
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
    if (kind === 'approval') return 'APPROVAL';
    if (kind === 'ask') return 'QUESTION';
    if (kind === 'board_plan') return 'PLAN GATE';
    if (kind === 'board_review') return 'CODE REVIEW';
    return 'INFORM';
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

  async function handleApproveDedupMerge(
    item: AttentionItem,
    sourceId: string,
    targetId: string,
  ): Promise<void> {
    dedupBusyIds = { ...dedupBusyIds, [item.id]: true };
    const nextErrs = { ...dedupErrors };
    delete nextErrs[item.id];
    dedupErrors = nextErrs;
    try {
      const res = await appStore.approveDedupMerge(item.id, targetId, sourceId);
      if (!res.ok) {
        dedupErrors = {
          ...dedupErrors,
          [item.id]:
            res.error ||
            (res.status === 409
              ? 'Merge blocked by privacy or lane conflict (HTTP 409).'
              : 'Failed to merge duplicate card.'),
        };
      }
    } finally {
      dedupBusyIds = { ...dedupBusyIds, [item.id]: false };
    }
  }

  function emojisForInform(inf: InformItem): string[] {
    const set = new Set<string>();
    if (inf.reaction_actions && typeof inf.reaction_actions === 'object') {
      for (const k of Object.keys(inf.reaction_actions)) {
        if (k.trim()) set.add(k.trim());
      }
    }
    for (const e of DEFAULT_EMOJIS) {
      set.add(e);
    }
    return [...set];
  }

  function normalizeFields(inf: InformItem): Array<[string, string]> {
    if (Array.isArray(inf.fields)) {
      return inf.fields
        .filter((f) => Array.isArray(f) && f.length >= 2)
        .map((f) => [String(f[0]), String(f[1])]);
    }
    if (inf.fields && typeof inf.fields === 'object') {
      return Object.entries(inf.fields).map(([k, v]) => [k, String(v)]);
    }
    return [];
  }

  function tierBadge(tier: string): string {
    if (tier === 'alert') {
      return 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200';
    }
    if (tier === 'work_complete') {
      return 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
    }
    return 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300';
  }

  function llmJudgeLabel(h: { resolved_by?: string | null; delegated_to?: string | null }): string | null {
    const rb = String(h.resolved_by ?? '').trim();
    if (rb.startsWith('decision:') || rb.startsWith('controller:')) {
      return rb.split(':', 2)[1] || 'judge';
    }
    if (h.delegated_to) return String(h.delegated_to);
    return null;
  }
</script>

<section class="mx-auto max-w-6xl space-y-6">
  <!-- SECTION 1: Pinned Urgent & Actionable -->
  <div bind:this={actionableEl} id="inbox-actionable" class="scroll-mt-20 space-y-3">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-2">
        <h1 class="text-base font-semibold tracking-tight text-slate-900 dark:text-slate-100">
          Attention Needed ({groupedInbox.actionable.length})
        </h1>
        {#if urgentPinnedCount > 0}
          <span class="rounded-full border border-rose-500/50 bg-rose-500/15 px-2.5 py-0.5 text-[11px] font-semibold text-rose-700 dark:text-rose-200">
            {urgentPinnedCount} Urgent pinned
          </span>
        {/if}
      </div>

      <button
        type="button"
        onclick={() => void Promise.all([appStore.refreshAttention(), appStore.refreshOverview(false)])}
        class="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
      >
        Refresh
      </button>
    </div>

    {#if groupedInbox.actionable.length === 0}
      <div
        class="flex flex-col items-center justify-center rounded-xl border border-dashed border-slate-300 bg-white/70 px-6 py-10 text-center dark:border-slate-800 dark:bg-slate-900/40"
      >
        <div class="text-sm font-medium text-slate-800 dark:text-slate-200">
          All clear — nothing waiting on you
        </div>
        <p class="mt-1 text-xs text-slate-600 dark:text-slate-400">
          Approvals, questions, Work-Board gates, and Dagu HITL tasks appear here in real time.
        </p>
      </div>
    {:else}
      <div class="space-y-3">
        {#each actionableViewRows as { item, related, contextOpen, dedup, dedupSourceCard, dedupTargetCard } (item.id)}
          <article
            class="rounded-xl border bg-white p-4 shadow-sm transition dark:bg-slate-900/85 {item.urgency === 'urgent'
              ? 'border-rose-500/50 ring-1 ring-rose-500/20'
              : 'border-slate-200 hover:border-slate-300 dark:border-slate-800 dark:hover:border-slate-700'}"
          >
            <!-- Top Metadata Row -->
            <div class="flex flex-wrap items-start justify-between gap-2">
              <div class="min-w-0 flex-1 space-y-1.5">
                <div class="flex flex-wrap items-center gap-1.5 text-[11px]">
                  {#if item.risk === 'high'}
                    <span class="rounded-full border border-rose-500/55 bg-rose-500/15 px-2 py-0.5 font-semibold text-rose-700 dark:bg-rose-500/20 dark:text-rose-200">
                      HIGH RISK
                    </span>
                  {/if}
                  <span class="rounded-full border border-slate-300 bg-slate-100 px-2 py-0.5 font-medium text-slate-700 dark:border-slate-700/80 dark:bg-slate-800/80 dark:text-slate-200">
                    {kindLabel(item.kind)}
                  </span>
                  <span class="rounded-full border px-2 py-0.5 font-medium {urgencyBadge(item.urgency)}">
                    {item.urgency}
                  </span>
                  <code class="rounded bg-slate-100 px-1.5 py-0.5 font-semibold text-sky-700 dark:bg-slate-800 dark:text-sky-300" title={item.id}>
                    {item.short_id || shortHandle(item.id)}
                  </code>
                  {#if itemAdvisoryMap[item.id]}
                    <span class="rounded-full border border-emerald-500/40 bg-emerald-500/10 px-2 py-0.5 font-medium text-emerald-700 dark:text-emerald-200">
                      AI advisory: {itemAdvisoryMap[item.id].decision}{itemAdvisoryMap[item.id].confidence ? ` (${itemAdvisoryMap[item.id].confidence})` : ''}
                    </span>
                  {/if}
                  {#if item.source}
                    <span class="text-slate-500 dark:text-slate-400">
                      via <code class="text-slate-700 dark:text-slate-300">{item.source}</code>
                    </span>
                  {/if}
                  {#if item.created_at}
                    <span class="text-slate-500 dark:text-slate-400">· {fmtRelativeTime(item.created_at, clockStore.nowMs)}</span>
                  {/if}
                </div>

                <h2 class="text-base font-semibold tracking-tight text-slate-950 dark:text-slate-50">
                  {item.title}
                </h2>
              </div>

              <div class="flex shrink-0 flex-wrap items-center gap-1.5">
                {#if item.expires_at}
                  <span class="rounded-full border border-amber-500/45 bg-amber-500/15 px-2.5 py-0.5 text-[11px] font-medium text-amber-800 dark:text-amber-200">
                    Expires {fmtRelativeTime(item.expires_at, clockStore.nowMs)}
                  </span>
                {/if}
                {#if related.length > 0 && !contextOpen}
                  <button
                    type="button"
                    onclick={() => toggleContext(item)}
                    class="rounded-full border border-sky-500/40 bg-sky-500/10 px-2.5 py-0.5 text-[11px] font-medium text-sky-700 hover:bg-sky-500/20 dark:text-sky-200"
                  >
                    Related context ({related.length}) ▸
                  </button>
                {/if}
                {#if item.plan_file_path && item.kind === 'approval'}
                  <button
                    type="button"
                    onclick={() => void appStore.openPlanPreview(item.id)}
                    class="rounded-lg border border-sky-500/40 bg-sky-500/10 px-2.5 py-1 text-xs font-medium text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200"
                  >
                    Plan Preview
                  </button>
                {/if}
                {#if item.tool_call_id || item.parent_tool_call_id}
                  <button
                    type="button"
                    onclick={() =>
                      appStore.openCallTreeForId(item.tool_call_id || item.parent_tool_call_id || '')}
                    class="rounded-lg border border-slate-300 bg-slate-50 px-2.5 py-1 font-mono text-[11px] text-slate-700 hover:border-sky-500/50 hover:text-sky-700 dark:border-slate-700 dark:bg-slate-800/90 dark:text-slate-200 dark:hover:text-sky-200"
                  >
                    Call Tree {shortHandle(item.tool_call_id || item.parent_tool_call_id || '')}
                  </button>
                {/if}
              </div>
            </div>

            <!-- Summary body -->
            {#if item.summary}
              <div class="mt-2.5 rounded-lg border border-slate-200 bg-slate-50 p-3 dark:border-slate-800/80 dark:bg-slate-950/50">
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

            <!-- Correlated Inform Grouping Strip -->
            {#if related.length > 0 && contextOpen}
              <div class="mt-2.5 rounded-lg border border-sky-500/35 bg-sky-500/5 p-3 text-xs dark:border-sky-400/30 dark:bg-sky-950/35">
                <button
                  type="button"
                  onclick={() => toggleContext(item)}
                  class="flex w-full items-center justify-between gap-2 text-left text-[11px] font-semibold text-sky-800 dark:text-sky-200"
                >
                  <span>
                    ▾ Related context ({related.length} correlated inform{related.length === 1 ? '' : 's'} · {related[0].matchKey}={related[0].matchValue})
                  </span>
                  <span class="font-normal opacity-75">Auto-grouped from New Information</span>
                </button>
                <ul class="mt-2 space-y-1.5 text-[11px] text-slate-700 dark:text-slate-200">
                  {#each related as entry (entry.inform.id)}
                    <li class="flex flex-wrap items-center justify-between gap-2">
                      <div class="flex min-w-0 items-center gap-1.5">
                        <span class="h-1.5 w-1.5 shrink-0 rounded-full {!entry.inform.read_at ? 'bg-sky-500' : 'bg-slate-400'}"></span>
                        <code class="font-mono text-sky-700 dark:text-sky-300">{shortHandle(entry.inform.id)}</code>
                        <span class="truncate">{entry.inform.title || entry.inform.body}</span>
                      </div>
                      <div class="flex shrink-0 items-center gap-1.5">
                        {#if !entry.inform.read_at}
                          <button
                            type="button"
                            onclick={() => void appStore.markInformRead(entry.inform.id)}
                            class="text-[10px] font-medium text-sky-700 hover:underline dark:text-sky-300"
                          >
                            Mark read
                          </button>
                        {/if}
                      </div>
                    </li>
                  {/each}
                </ul>
              </div>
            {/if}

            {#if itemAdvisoryMap[item.id]?.reason}
              <p class="mt-2 text-xs text-slate-600 dark:text-slate-300">
                <span class="font-semibold text-violet-700 dark:text-violet-300">Advisory:</span>
                {itemAdvisoryMap[item.id].reason}
              </p>
            {/if}

            {#if getSurface(item)}
              <UiSurfaceRenderer
                surface={getSurface(item)!}
                onSubmit={(actionId, vals) => {
                  const targetKind = item.kind === 'ask' ? 'ask' : 'approval';
                  return appStore.submitUiSurface(targetKind, item.id, actionId, vals);
                }}
              />
            {/if}

            <!-- Inline Controls -->
            {#if item.kind === 'approval'}
              <div class="mt-3 flex flex-wrap items-center gap-2 border-t border-slate-200 pt-3 dark:border-slate-800/80">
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
            {:else if dedup}
              <BoardDedupCard
                {item}
                {dedup}
                sourceCard={dedupSourceCard}
                targetCard={dedupTargetCard}
                busy={Boolean(dedupBusyIds[item.id])}
                errorMessage={dedupErrors[item.id] ?? null}
                onApproveMerge={() =>
                  void handleApproveDedupMerge(item, dedup.source_id, dedup.target_id)}
                onDismiss={() => void appStore.cancelAsk(item.id)}
              />
            {:else if item.kind === 'ask'}
              <div class="mt-3 space-y-2 border-t border-slate-200 pt-3 dark:border-slate-800/80">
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
              <div class="mt-3 flex flex-wrap items-center gap-2 border-t border-slate-200 pt-3 dark:border-slate-800/80">
                <button
                  type="button"
                  onclick={() => appStore.navigate('board', { card: item.id })}
                  class="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
                >
                  Preview Plan
                </button>
                <button
                  type="button"
                  onclick={() => void appStore.approveCardPlan(item.id)}
                  class="rounded-lg bg-sky-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-sky-500"
                >
                  Approve Plan
                </button>
                <button
                  type="button"
                  onclick={() => void appStore.replanCard(item.id)}
                  class="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
                >
                  Request Changes
                </button>
              </div>
            {:else if item.kind === 'board_review'}
              <div class="mt-3 space-y-2 border-t border-slate-200 pt-3 dark:border-slate-800/80">
                <div class="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    onclick={() => void appStore.shipCard(item.id)}
                    class="rounded-lg bg-emerald-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500"
                  >
                    Approve &amp; Ship
                  </button>
                  <button
                    type="button"
                    onclick={() => appStore.navigate('board', { card: item.id })}
                    class="rounded-lg border border-sky-500/40 bg-sky-500/10 px-3 py-1.5 text-xs font-medium text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200"
                  >
                    Inspect Diff &amp; Evidence →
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
            {/if}
          </article>
        {/each}
      </div>
    {/if}
  </div>

  <!-- SECTION 2: Standalone New Information -->
  <div bind:this={newsEl} id="inbox-news" class="scroll-mt-20 space-y-3">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-2">
        <h2 class="text-base font-semibold tracking-tight text-slate-900 dark:text-slate-100">
          New Information
        </h2>
        <span class="rounded-full border border-sky-500/40 bg-sky-500/10 px-2 py-0.5 text-[11px] font-semibold text-sky-700 dark:text-sky-200">
          {unreadStandaloneInforms.length} unread
        </span>
        <span class="text-xs text-slate-500 dark:text-slate-400">
          Standalone informs{groupedInbox.groupedInformIds.size > 0
            ? ` (${groupedInbox.groupedInformIds.size} correlated grouped above)`
            : ''}
        </span>
      </div>

      <div class="flex flex-wrap items-center gap-2">
        <div class="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs dark:border-slate-800 dark:bg-slate-900">
          <button
            type="button"
            onclick={() => (newsFilter = 'unread')}
            class="rounded-md px-2.5 py-1 font-medium transition {newsFilter === 'unread'
              ? 'bg-sky-600 text-white'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            Unread
          </button>
          <button
            type="button"
            onclick={() => (newsFilter = 'all')}
            class="rounded-md px-2.5 py-1 font-medium transition {newsFilter === 'all'
              ? 'bg-sky-600 text-white'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            All
          </button>
        </div>

        {#if unreadStandaloneInforms.length > 0}
          <button
            type="button"
            onclick={() =>
              void appStore.markAllInformsRead(unreadStandaloneInforms.map((inf) => inf.id))}
            class="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
          >
            Mark All Read
          </button>
        {/if}

        <button
          type="button"
          onclick={() => void appStore.toggleWorkComplete()}
          aria-pressed={Boolean(appStore.overview?.work_complete_enabled)}
          class="rounded-lg border px-2.5 py-1.5 text-xs font-medium transition {appStore.overview
            ?.work_complete_enabled
            ? 'border-emerald-500/50 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
            : 'border-slate-300 bg-white text-slate-600 hover:text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
        >
          Work Complete: {appStore.overview?.work_complete_enabled ? 'On' : 'Off'}
        </button>
      </div>
    </div>

    {#if visibleStandaloneInforms.length === 0}
      <div class="rounded-xl border border-dashed border-slate-300 bg-white/70 px-6 py-8 text-center dark:border-slate-800 dark:bg-slate-900/40">
        <div class="text-sm font-medium text-slate-800 dark:text-slate-200">
          {newsFilter === 'unread' ? 'No unread standalone informs' : 'No informs recorded yet'}
        </div>
        {#if newsFilter === 'unread' && groupedInbox.standaloneInforms.length > 0}
          <button
            type="button"
            onclick={() => (newsFilter = 'all')}
            class="mt-2 text-xs font-medium text-sky-700 hover:underline dark:text-sky-300"
          >
            View all {groupedInbox.standaloneInforms.length} standalone informs
          </button>
        {/if}
      </div>
    {:else}
      <div class="space-y-2.5">
        {#each standaloneInformRows as { inf, boardCardId } (inf.id)}
          <article
            class="rounded-xl border p-4 shadow-xs transition {!inf.read_at
              ? 'border-sky-500/40 bg-white dark:border-sky-500/35 dark:bg-slate-900/90'
              : 'border-slate-200 bg-white/80 dark:border-slate-800/80 dark:bg-slate-900/50'}"
          >
            <div class="flex flex-wrap items-start justify-between gap-2">
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-2">
                  {#if !inf.read_at}
                    <span class="h-2 w-2 rounded-full bg-sky-500 dark:bg-sky-400" title="Unread"></span>
                  {/if}
                  <code class="font-mono text-[11px] font-semibold text-sky-700 dark:text-sky-300">
                    {shortHandle(inf.id)}
                  </code>
                  <h3 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
                    {inf.title || inf.source || shortHandle(inf.id)}
                  </h3>
                  <span class="rounded-full border px-2 py-0.2 text-[10px] font-medium {tierBadge(inf.tier)}">
                    {inf.tier}
                  </span>
                  {#if inf.created_at}
                    <span class="text-[11px] text-slate-500 dark:text-slate-400">
                      · {fmtRelativeTime(inf.created_at, clockStore.nowMs)}
                    </span>
                  {/if}
                </div>
              </div>

              <div class="flex flex-wrap items-center gap-1.5">
                {#if !inf.read_at}
                  <button
                    type="button"
                    onclick={() => void appStore.markInformRead(inf.id)}
                    class="rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
                  >
                    Mark Read
                  </button>
                {/if}
                <button
                  type="button"
                  onclick={() =>
                    appStore.setReplyInform({
                      inform_id: inf.id,
                      title: inf.title || inf.source || shortHandle(inf.id),
                      body: inf.body || '',
                    })}
                  class="rounded-lg border border-sky-500/40 bg-sky-500/10 px-2.5 py-1 text-xs font-medium text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200"
                >
                  Reply in Chat
                </button>
                {#if boardCardId}
                  <button
                    type="button"
                    onclick={() => appStore.navigate('board', { card: boardCardId })}
                    class="rounded-lg border border-sky-500/35 bg-white px-2.5 py-1 font-mono text-[11px] text-sky-700 hover:bg-sky-500/10 dark:border-sky-500/40 dark:bg-slate-900 dark:text-sky-300"
                  >
                    #/board?card={shortHandle(boardCardId)}
                  </button>
                {/if}
              </div>
            </div>

            {#if inf.body}
              <div class="md-prose mt-2.5">
                {@html renderSafeMarkdown(inf.body)}
              </div>
            {/if}

            {#if normalizeFields(inf).length > 0}
              <dl class="mt-2.5 grid grid-cols-1 gap-1.5 rounded-lg border border-slate-200 bg-slate-50 p-2.5 text-xs sm:grid-cols-2 dark:border-slate-800 dark:bg-slate-950/60">
                {#each normalizeFields(inf) as [k, v], idx (idx)}
                  <div class="flex gap-2">
                    <dt class="font-medium text-slate-600 dark:text-slate-400">{k}:</dt>
                    <dd class="font-mono text-slate-800 dark:text-slate-200">{v}</dd>
                  </div>
                {/each}
              </dl>
            {/if}

            <AttachmentGallery attachments={inf.attachments} records={inf.attachment_records} />

            {#if inf.ui_surface}
              <UiSurfaceRenderer
                surface={inf.ui_surface}
                onSubmit={(actionId, vals) =>
                  appStore.submitUiSurface('inform', inf.id, actionId, vals)}
              />
            {/if}

            <div class="mt-2.5 flex flex-wrap items-center gap-1.5 border-t border-slate-200 pt-2 dark:border-slate-800/70">
              {#each emojisForInform(inf) as emoji (emoji)}
                <button
                  type="button"
                  onclick={() => void appStore.reactInform(inf.id, emoji)}
                  class="rounded-full border px-2 py-0.5 text-xs transition {inf.reacted_emoji === emoji
                    ? 'border-sky-500 bg-sky-500/20 text-sky-900 dark:border-sky-400 dark:bg-sky-500/25 dark:text-white'
                    : 'border-slate-300 bg-slate-50 text-slate-700 hover:border-slate-400 hover:bg-slate-100 dark:border-slate-700/90 dark:bg-slate-950/80 dark:text-slate-300 dark:hover:border-slate-500 dark:hover:bg-slate-800'}"
                >
                  {emoji}
                </button>
              {/each}
            </div>
          </article>
        {/each}
      </div>
    {/if}
  </div>

  <!-- SECTION 3: Collapsible Audit & Decision Log Drawer -->
  <div class="rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/60">
    <div class="flex flex-wrap items-center justify-between gap-2 px-4 py-3">
      <div class="flex flex-wrap items-center gap-2">
        <button
          type="button"
          onclick={() => (showAuditDrawer = !showAuditDrawer)}
          aria-expanded={showAuditDrawer}
          class="inline-flex items-center gap-1.5 text-xs font-semibold text-slate-800 hover:text-slate-950 dark:text-slate-100 dark:hover:text-white"
        >
          <span>{showAuditDrawer ? '▾' : '▸'}</span>
          <span>Audit &amp; Decision Log</span>
        </button>

        <button
          type="button"
          onclick={() => {
            showAuditDrawer = true;
            auditTab = 'gateway';
          }}
          class="rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition {showAuditDrawer &&
          auditTab === 'gateway'
            ? 'border-sky-500/50 bg-sky-500/15 text-sky-700 dark:text-sky-200'
            : 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
        >
          Gateway Audit ({auditEvents.length})
        </button>

        <button
          type="button"
          onclick={() => {
            showAuditDrawer = true;
            auditTab = 'decisions';
          }}
          class="rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition {showAuditDrawer &&
          auditTab === 'decisions'
            ? 'border-sky-500/50 bg-sky-500/15 text-sky-700 dark:text-sky-200'
            : 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
        >
          Decision Engine ({allDecisions.length})
        </button>

        {#if recentHistory.length > 0}
          <button
            type="button"
            onclick={() => {
              showAuditDrawer = true;
              auditTab = 'resolved';
            }}
            class="rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition {showAuditDrawer &&
            auditTab === 'resolved'
              ? 'border-sky-500/50 bg-sky-500/15 text-sky-700 dark:text-sky-200'
              : 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
          >
            Resolved ({recentHistory.length})
          </button>
        {/if}
      </div>

      {#if showAuditDrawer && auditTab !== 'resolved'}
        <div class="flex flex-wrap items-center gap-1.5 text-[11px]">
          <select
            aria-label="Filter by kind"
            bind:value={filterKind}
            class="rounded-md border border-slate-300 bg-white px-2 py-1 text-slate-700 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300"
          >
            <option value="all">kind: all</option>
            <option value="auto">kind: auto</option>
            <option value="advisory">kind: advisory</option>
            {#each uniqueDecisionKinds as k (k)}
              <option value={k}>{k}</option>
            {/each}
          </select>

          {#if auditTab === 'decisions'}
            <select
              aria-label="Filter by verdict"
              bind:value={filterVerdict}
              class="rounded-md border border-slate-300 bg-white px-2 py-1 text-slate-700 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300"
            >
              <option value="all">verdict: all</option>
              {#each uniqueDecisionVerdicts as v (v)}
                <option value={v}>{v}</option>
              {/each}
            </select>
          {/if}

          <input
            type="text"
            aria-label="Filter by card or source"
            bind:value={filterCard}
            placeholder="card: WK-*"
            class="w-32 rounded-md border border-slate-300 bg-white px-2 py-1 text-slate-700 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200 dark:placeholder-slate-500"
          />
        </div>
      {/if}
    </div>

    {#if showAuditDrawer}
      <div class="border-t border-slate-200 dark:border-slate-800">
        {#if auditTab === 'decisions'}
          {#if filteredDecisions.length === 0}
            <div class="p-4 text-center text-xs text-slate-500">No Decision Engine evaluations match current filters.</div>
          {:else}
            <div class="divide-y divide-slate-200 dark:divide-slate-800/70">
              {#each filteredDecisions as d (d.id)}
                <div class="px-4 py-2.5 text-xs">
                  <div class="flex flex-wrap items-center justify-between gap-2">
                    <div class="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                      <span class="font-mono text-[10px] text-slate-500 dark:text-slate-400">
                        {fmtRelativeTime(d.created_at, clockStore.nowMs)}
                      </span>
                      <span
                        class="rounded-full border px-2 py-0.2 text-[10px] font-semibold {d.auto_resolved
                          ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
                          : d.judge_name
                            ? 'border-violet-500/40 bg-violet-500/15 text-violet-800 dark:text-violet-200'
                            : 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
                      >
                        {d.auto_resolved ? 'delegate' : d.policy_mode || 'advisory'}
                      </span>
                      <span class="font-medium text-slate-800 dark:text-slate-200">
                        {d.judge_name ? `${d.judge_name} → ` : ''}{d.decision}{d.confidence ? ` (${d.confidence})` : ''}
                      </span>
                      <span class="truncate text-slate-600 dark:text-slate-300">{d.reason || d.source}</span>
                      {#if d.target_entity_id && d.target_entity_id.startsWith('WK-')}
                        <button
                          type="button"
                          onclick={() => appStore.navigate('board', { card: d.target_entity_id! })}
                          class="rounded bg-sky-500/10 px-1.5 py-0.2 font-mono text-[10px] font-semibold text-sky-700 hover:bg-sky-500/20 dark:text-sky-300"
                        >
                          {shortHandle(d.target_entity_id)}
                        </button>
                      {/if}
                    </div>
                    <div class="flex shrink-0 items-center gap-2 text-[11px] text-slate-500">
                      {#if d.duration_ms}
                        <span>{fmtDuration(d.duration_ms / 1000)}</span>
                      {/if}
                      {#if d.cited_rule || (d.checks?.length ?? 0) > 0}
                        <button
                          type="button"
                          onclick={() =>
                            (expandedDecisionIds = {
                              ...expandedDecisionIds,
                              [d.id]: !expandedDecisionIds[d.id],
                            })}
                          class="font-medium text-sky-700 hover:underline dark:text-sky-300"
                        >
                          {expandedDecisionIds[d.id] ? 'Hide' : 'Details'}
                        </button>
                      {/if}
                    </div>
                  </div>
                  {#if expandedDecisionIds[d.id]}
                    <div class="mt-2 space-y-1 rounded-lg border border-slate-200 bg-slate-50 p-2.5 text-[11px] text-slate-700 dark:border-slate-800 dark:bg-slate-950/70 dark:text-slate-300">
                      {#if d.cited_rule}
                        <div>
                          <span class="font-semibold">Cited Rule:</span>
                          <code class="ml-1 font-mono text-violet-700 dark:text-violet-300">{d.cited_rule}</code>
                        </div>
                      {/if}
                      {#if d.checks && d.checks.length > 0}
                        <ul class="list-disc space-y-0.5 pl-4">
                          {#each d.checks as chk, idx (idx)}
                            <li>{chk}</li>
                          {/each}
                        </ul>
                      {/if}
                    </div>
                  {/if}
                </div>
              {/each}
            </div>
          {/if}
        {:else if auditTab === 'gateway'}
          {#if filteredGatewayEvents.length === 0}
            <div class="p-4 text-center text-xs text-slate-500">No gateway events match current filters.</div>
          {:else}
            <div class="divide-y divide-slate-200 dark:divide-slate-800/70">
              {#each filteredGatewayEvents as ev, idx (ev.id ?? idx)}
                <div class="flex flex-wrap items-center justify-between gap-2 px-4 py-2 text-xs">
                  <div class="min-w-0 flex-1">
                    <span class="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-sky-700 dark:bg-slate-800 dark:text-sky-300">
                      {ev.event_kind || 'event'}
                    </span>
                    <span class="ml-2 text-slate-800 dark:text-slate-200">{ev.summary || '—'}</span>
                  </div>
                  <div class="flex items-center gap-2 text-[11px] text-slate-600 dark:text-slate-400">
                    {#if ev.source}
                      <code>{ev.source}</code>
                    {/if}
                    {#if ev.channel}
                      <span>· {ev.channel}</span>
                    {/if}
                    <span>· {fmtRelativeTime(ev.created_at, clockStore.nowMs)}</span>
                  </div>
                </div>
              {/each}
            </div>
          {/if}
        {:else}
          <div class="divide-y divide-slate-200 dark:divide-slate-800/80">
            {#each resolvedHistoryRows as { h, judge, verdictObj } (h.id)}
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
                    {#if h.resolved_at}
                      <span class="text-slate-500">{fmtRelativeTime(h.resolved_at, clockStore.nowMs)}</span>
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
                  </div>
                {/if}
              </div>
            {/each}
          </div>
        {/if}
      </div>
    {/if}
  </div>
</section>
