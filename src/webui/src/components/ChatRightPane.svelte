<script lang="ts">
  import { clockStore } from '../lib/clock.svelte';
  import {
    fmtRelativeTime,
    isInlineImage,
    safeAttachmentUrl,
    shortHandle,
    truncateSafeMarkdown,
  } from '../lib/format';
  import {
    filterDecisionAudit,
    filterGatewayAuditEvents,
    groupInformsWithActionable,
    parseBoardDedupMeta,
  } from '../lib/inbox';
  import { appStore } from '../lib/store.svelte';
  import type {
    AttachmentRecord,
    AttentionItem,
    BoardCard,
    ChatRightTab,
    InformItem,
    UiSurface,
  } from '../lib/types';
  import BoardDedupCard from './BoardDedupCard.svelte';

  interface Props {
    compact?: boolean;
    activeTab?: ChatRightTab;
    onTabChange?: (tab: ChatRightTab) => void;
    onOpenReviewOverlay: (item: AttentionItem) => void;
    onOpenFormOverlay: (item: AttentionItem, surface: UiSurface | null) => void;
    onDiscussAttention: (item: AttentionItem) => void;
    onDiscussInform: (inf: InformItem) => void;
    onInsertAttachment: (att: AttachmentRecord) => void;
    focusedBox?: 'approvals' | 'questions' | 'notices' | null;
    onFocusBoxChange?: (box: 'approvals' | 'questions' | 'notices' | null) => void;
  }

  let {
    compact = false,
    activeTab,
    onTabChange,
    onOpenReviewOverlay,
    onOpenFormOverlay,
    onDiscussAttention,
    onDiscussInform,
    onInsertAttachment,
    focusedBox = null,
    onFocusBoxChange,
  }: Props = $props();

  const tab = $derived<ChatRightTab>(activeTab ?? appStore.chatRightTab);
  const items = $derived(appStore.attention?.items ?? []);
  const allInforms = $derived(appStore.overview?.informs ?? []);
  const allDecisions = $derived(appStore.overview?.decision_audit ?? []);
  const recentHistory = $derived(appStore.overview?.recent_history ?? []);
  const auditEvents = $derived(appStore.overview?.events ?? []);

  let selectedApprovalIdx = $state<number>(0);
  let selectedQuestionIdx = $state<number>(0);
  let selectedNoticeIdx = $state<number>(0);
  let highRiskArmedId = $state<string | null>(null);
  let askSelected = $state<Record<string, string[]>>({});
  let askDrafts = $state<Record<string, string>>({});
  let dedupBusyIds = $state<Record<string, boolean>>({});
  let dedupErrors = $state<Record<string, string>>({});

  // Decisions sub-tab & search
  let decisionSubTab = $state<'decisions' | 'resolved' | 'gateway'>('decisions');
  let decisionFilter = $state<string>('');

  const boardCardsById = $derived.by(() => {
    const map = new Map<string, BoardCard>();
    for (const c of appStore.overview?.board?.cards ?? []) {
      map.set(c.id, c);
      if (c.short_id) map.set(c.short_id, c);
    }
    return map;
  });

  const surfaceByRequestId = $derived.by(() => {
    const map = new Map<string, UiSurface>();
    for (const req of appStore.overview?.open_requests ?? []) {
      if (req.ui_surface) map.set(req.id, req.ui_surface);
    }
    return map;
  });

  const groupedInbox = $derived(groupInformsWithActionable(items, allInforms));

  const approvalGroups = $derived(
    groupedInbox.actionable.filter(
      (g) =>
        g.item.kind === 'approval' ||
        g.item.kind === 'board_plan' ||
        g.item.kind === 'board_review',
    ),
  );

  const questionGroups = $derived(
    groupedInbox.actionable.filter((g) => g.item.kind === 'ask'),
  );

  const unreadNotices = $derived(
    groupedInbox.standaloneInforms.filter(
      (inf) => !inf.read_at && inf.delivery_status !== 'suppressed',
    ),
  );

  const approvalRows = $derived(
    approvalGroups.map((grp, i) => ({
      grp,
      item: grp.item,
      idx: i,
      isSelected: focusedBox === 'approvals' && selectedApprovalIdx === i,
      armed: highRiskArmedId === grp.item.id,
    })),
  );

  const questionRows = $derived(
    questionGroups.map((grp, i) => {
      const dedup = parseBoardDedupMeta(grp.item);
      return {
        grp,
        item: grp.item,
        idx: i,
        dedup,
        surface: getSurface(grp.item),
        isSelected: focusedBox === 'questions' && selectedQuestionIdx === i,
      };
    }),
  );

  const noticeRows = $derived(
    unreadNotices.map((inf, i) => ({
      inf,
      idx: i,
      isSelected: focusedBox === 'notices' && selectedNoticeIdx === i,
    })),
  );

  // Media tray: collect unique attachments from informs + chat turns
  const mediaRows = $derived.by(() => {
    const seen = new Set<string>();
    const list: Array<{
      att: AttachmentRecord;
      source: string;
      created_at: string | null;
      url: string | null;
      mime: string;
    }> = [];
    const pushAtt = (raw: AttachmentRecord | string, source: string, createdAt: string | null) => {
      const rec: AttachmentRecord =
        typeof raw === 'string' ? { id: raw, filename: shortHandle(raw) || raw } : raw;
      if (!rec?.id || seen.has(rec.id)) return;
      seen.add(rec.id);
      list.push({
        att: rec,
        source,
        created_at: createdAt,
        url: safeAttachmentUrl(rec.id),
        mime: String(rec.mime_type ?? '').toLowerCase(),
      });
    };
    for (const inf of allInforms) {
      for (const rec of inf.attachment_records ?? []) {
        pushAtt(rec, inf.title || inf.source || 'Inform', inf.created_at ?? null);
      }
      for (const att of inf.attachments ?? []) {
        pushAtt(att, inf.title || inf.source || 'Inform', inf.created_at ?? null);
      }
    }
    for (let i = appStore.chatTurns.length - 1; i >= 0; i -= 1) {
      const t = appStore.chatTurns[i];
      for (const att of t.attachments ?? []) {
        pushAtt(att, t.source_channel || 'Chat', t.created_at ?? null);
      }
    }
    return list;
  });

  const filteredDecisions = $derived(
    filterDecisionAudit(allDecisions, { kind: 'all', verdict: 'all', card: decisionFilter }),
  );
  const filteredGateway = $derived(
    filterGatewayAuditEvents(auditEvents, { kind: 'all', verdict: 'all', card: decisionFilter }),
  );

  function getSurface(item: AttentionItem): UiSurface | null {
    const fromOverview = surfaceByRequestId.get(item.id);
    if (fromOverview) return fromOverview;
    const metaSurf = item.metadata?.ui_surface;
    if (metaSurf && typeof metaSurf === 'object') return metaSurf as UiSurface;
    return null;
  }

  function setTab(next: ChatRightTab): void {
    if (onTabChange) onTabChange(next);
    else appStore.setChatRightTab(next);
  }

  function focusBox(box: 'approvals' | 'questions' | 'notices'): void {
    onFocusBoxChange?.(box);
  }

  async function approveItem(item: AttentionItem): Promise<void> {
    if (item.risk === 'high' && highRiskArmedId !== item.id) {
      highRiskArmedId = item.id;
      return;
    }
    highRiskArmedId = null;
    if (item.kind === 'board_plan') {
      await appStore.approveCardPlan(item.id);
    } else if (item.kind === 'board_review') {
      await appStore.shipCard(item.id);
    } else {
      await appStore.resolveApproval(item.id, 'approve');
    }
  }

  async function denyItem(item: AttentionItem): Promise<void> {
    highRiskArmedId = null;
    if (item.kind === 'board_plan' || item.kind === 'board_review') {
      onOpenReviewOverlay(item);
      return;
    }
    await appStore.resolveApproval(item.id, 'deny');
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
    const sel = askSelected[item.id] ?? [];
    const ans = (askDrafts[item.id] ?? '').trim();
    if (!sel.length && !ans) {
      appStore.pushToast('Select an option or enter a reply', 'warn');
      return;
    }
    await appStore.answerAsk(item.id, {
      selectedOptions: sel,
      answer: ans || undefined,
    });
  }

  async function handleDedupApprove(
    item: AttentionItem,
    sourceId: string,
    targetId: string,
    swap = false,
  ): Promise<void> {
    dedupBusyIds = { ...dedupBusyIds, [item.id]: true };
    const nextErrs = { ...dedupErrors };
    delete nextErrs[item.id];
    dedupErrors = nextErrs;
    try {
      const res = await appStore.approveDedupMerge(item.id, targetId, sourceId, swap);
      if (!res.ok) {
        dedupErrors = { ...dedupErrors, [item.id]: res.error || 'Merge failed.' };
      }
    } finally {
      dedupBusyIds = { ...dedupBusyIds, [item.id]: false };
    }
  }

  export function handleFocusedBoxKey(ev: KeyboardEvent): boolean {
    if (!focusedBox || tab !== 'inbox') return false;
    const key = ev.key.toLowerCase();

    if (focusedBox === 'approvals' && approvalGroups.length > 0) {
      const idx = Math.min(selectedApprovalIdx, approvalGroups.length - 1);
      const current = approvalGroups[idx]?.item;
      if (key === 's' || ev.key === 'ArrowDown') {
        selectedApprovalIdx = (idx + 1) % approvalGroups.length;
        return true;
      }
      if (key === 'w' || ev.key === 'ArrowUp') {
        selectedApprovalIdx = (idx - 1 + approvalGroups.length) % approvalGroups.length;
        return true;
      }
      if (current) {
        if (key === 'a') {
          void approveItem(current);
          return true;
        }
        if (key === 'x') {
          void denyItem(current);
          return true;
        }
        if (key === 'e' || ev.key === 'Enter') {
          onOpenReviewOverlay(current);
          return true;
        }
        if (key === 'd') {
          onDiscussAttention(current);
          return true;
        }
      }
    }

    if (focusedBox === 'questions' && questionGroups.length > 0) {
      const idx = Math.min(selectedQuestionIdx, questionGroups.length - 1);
      const current = questionGroups[idx]?.item;
      if (key === 's' || ev.key === 'ArrowDown') {
        selectedQuestionIdx = (idx + 1) % questionGroups.length;
        return true;
      }
      if (key === 'w' || ev.key === 'ArrowUp') {
        selectedQuestionIdx = (idx - 1 + questionGroups.length) % questionGroups.length;
        return true;
      }
      if (current) {
        if (['1', '2', '3', '4'].includes(key)) {
          const optIdx = Number(key) - 1;
          const opt = current.options?.[optIdx];
          if (opt) {
            toggleAskOption(current, opt);
            return true;
          }
        }
        if (key === 'e' || ev.key === 'Enter') {
          onOpenFormOverlay(current, getSurface(current));
          return true;
        }
        if (key === 'd') {
          onDiscussAttention(current);
          return true;
        }
        if (key === 'x') {
          void appStore.cancelAsk(current.id);
          return true;
        }
      }
    }

    if (focusedBox === 'notices' && unreadNotices.length > 0) {
      const idx = Math.min(selectedNoticeIdx, unreadNotices.length - 1);
      const current = unreadNotices[idx];
      if (key === 's' || ev.key === 'ArrowDown') {
        selectedNoticeIdx = (idx + 1) % unreadNotices.length;
        return true;
      }
      if (key === 'w' || ev.key === 'ArrowUp') {
        selectedNoticeIdx = (idx - 1 + unreadNotices.length) % unreadNotices.length;
        return true;
      }
      if (current) {
        if (key === 'c') {
          void appStore.markInformRead(current.id, { silent: false });
          return true;
        }
        if (key === 'x') {
          void appStore.markInformRead(current.id, { silent: true });
          return true;
        }
        if (key === 'd') {
          onDiscussInform(current);
          return true;
        }
      }
    }

    return false;
  }
</script>

<aside
  data-chat-right-pane="true"
  class="flex h-full min-h-0 flex-col overflow-hidden rounded-xl border border-slate-200 bg-white/90 dark:border-slate-800 dark:bg-slate-900/70"
>
  <!-- Sub-tabs: Inbox | Media | Decisions -->
  <div class="flex shrink-0 items-center justify-between gap-2 border-b border-slate-200 px-2.5 py-1.5 dark:border-slate-800">
    <div class="flex items-center gap-1" role="tablist" aria-label="Chat side pane">
      <button
        type="button"
        role="tab"
        aria-selected={tab === 'inbox'}
        onclick={() => setTab('inbox')}
        class="inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-[11px] font-semibold transition {tab ===
        'inbox'
          ? 'bg-sky-500/15 text-sky-700 ring-1 ring-sky-500/40 dark:bg-sky-500/20 dark:text-sky-200'
          : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'}"
      >
        <span>Inbox</span>
        {#if approvalGroups.length + questionGroups.length + unreadNotices.length > 0}
          <span class="rounded-full bg-amber-500/20 px-1 font-mono text-[9px] text-amber-800 dark:text-amber-200">
            {approvalGroups.length + questionGroups.length + unreadNotices.length}
          </span>
        {/if}
      </button>

      <button
        type="button"
        role="tab"
        aria-selected={tab === 'media'}
        onclick={() => setTab('media')}
        class="inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-[11px] font-semibold transition {tab ===
        'media'
          ? 'bg-sky-500/15 text-sky-700 ring-1 ring-sky-500/40 dark:bg-sky-500/20 dark:text-sky-200'
          : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'}"
      >
        <span>Media</span>
        {#if mediaRows.length > 0}
          <span class="rounded-full bg-slate-200 px-1 font-mono text-[9px] text-slate-700 dark:bg-slate-800 dark:text-slate-300">
            {mediaRows.length}
          </span>
        {/if}
      </button>

      <button
        type="button"
        role="tab"
        aria-selected={tab === 'decisions'}
        onclick={() => setTab('decisions')}
        class="inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-[11px] font-semibold transition {tab ===
        'decisions'
          ? 'bg-sky-500/15 text-sky-700 ring-1 ring-sky-500/40 dark:bg-sky-500/20 dark:text-sky-200'
          : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'}"
      >
        <span>Decisions</span>
      </button>
    </div>

    {#if tab === 'inbox' && unreadNotices.length > 0}
      <button
        type="button"
        onclick={() => void appStore.markAllInformsRead(unreadNotices.map((n) => n.id))}
        class="rounded px-1.5 py-0.5 text-[10px] font-medium text-slate-500 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-slate-100"
      >
        Mark all read
      </button>
    {/if}
  </div>

  <!-- Tab Body -->
  <div class="thin-scroll flex-1 overflow-y-auto p-2.5">
    {#if tab === 'inbox'}
      <div class={compact ? 'grid grid-cols-1 gap-2 sm:grid-cols-2' : 'space-y-3'}>
        <!-- Box 1: Approvals & Board Reviews -->
        <section
          aria-label="Approvals and Board Reviews"
          data-inbox-box="approvals"
          onfocusin={() => focusBox('approvals')}
          class="rounded-lg border p-2 transition {focusedBox === 'approvals'
            ? 'mypai-focus-halo'
            : 'border-slate-200 dark:border-slate-800'}"
        >
          <button
            type="button"
            onclick={() => focusBox('approvals')}
            class="mb-1.5 flex w-full items-center justify-between text-left text-[10px] font-semibold tracking-wider text-slate-500 uppercase hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200"
          >
            <span>1 · Approvals &amp; Board Reviews</span>
            {#if approvalRows.length > 0}
              <span class="rounded-full bg-amber-500/20 px-1.5 py-0.2 font-mono text-amber-800 dark:text-amber-200">
                {approvalRows.length}
              </span>
            {/if}
          </button>

          {#if approvalRows.length === 0}
            <p class="py-2 text-center text-[11px] text-slate-400 dark:text-slate-500">
              No pending approvals or board reviews.
            </p>
          {:else}
            <div class="space-y-2">
              {#each approvalRows as { grp, item, idx, isSelected, armed } (item.id)}
                <article
                  onpointerdown={() => (selectedApprovalIdx = idx)}
                  onfocusin={() => (selectedApprovalIdx = idx)}
                  class="rounded-lg border p-2 text-xs transition {isSelected
                    ? 'mypai-focus-halo bg-sky-500/8'
                    : item.risk === 'high' || item.urgency === 'urgent'
                      ? 'border-rose-500/45 bg-rose-500/5'
                      : 'border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/50'}"
                >
                  <div class="flex flex-wrap items-center justify-between gap-1">
                    <div class="flex items-center gap-1.5">
                      <span
                        class="rounded px-1.5 py-0.2 font-mono text-[9px] font-bold {item.kind === 'board_plan'
                          ? 'bg-sky-500/20 text-sky-700 dark:text-sky-200'
                          : item.kind === 'board_review'
                            ? 'bg-emerald-500/20 text-emerald-700 dark:text-emerald-200'
                            : 'bg-amber-500/20 text-amber-800 dark:text-amber-200'}"
                      >
                        {item.kind === 'board_plan'
                          ? 'PLAN REVIEW'
                          : item.kind === 'board_review'
                            ? 'VERIFY REVIEW'
                            : 'APPROVAL'}
                      </span>
                      <code class="font-mono text-[10px] text-sky-700 dark:text-sky-300">
                        {shortHandle(item.short_id || item.id)}
                      </code>
                      {#if item.risk === 'high'}
                        <span class="rounded bg-rose-500/20 px-1 text-[9px] font-bold text-rose-700 dark:text-rose-200">
                          HIGH RISK
                        </span>
                      {/if}
                    </div>
                    <span class="text-[10px] text-slate-500">
                      {fmtRelativeTime(item.created_at, clockStore.nowMs)}
                    </span>
                  </div>

                  <div class="mt-1 font-semibold text-slate-900 dark:text-slate-100">
                    {item.title}
                  </div>
                  {#if item.summary}
                    <p class="mt-0.5 line-clamp-2 text-[11px] text-slate-600 dark:text-slate-400">
                      {truncateSafeMarkdown(item.summary, 180).text}
                    </p>
                  {/if}

                  {#if grp.relatedInforms.length > 0}
                    <div class="mt-1 text-[10px] text-sky-700 dark:text-sky-300">
                      + {grp.relatedInforms.length} correlated notice{grp.relatedInforms.length === 1 ? '' : 's'}
                    </div>
                  {/if}

                  <div class="mt-2 flex flex-wrap items-center gap-1">
                    <button
                      type="button"
                      onclick={() => void approveItem(item)}
                      class="rounded px-2 py-0.5 text-[10px] font-semibold text-white {armed
                        ? 'bg-rose-600 hover:bg-rose-500'
                        : 'bg-emerald-600 hover:bg-emerald-500'}"
                    >
                      {armed
                        ? 'Confirm High-Risk'
                        : item.kind === 'board_plan'
                          ? 'Approve Plan'
                          : item.kind === 'board_review'
                            ? 'Ship'
                            : 'Approve'}
                    </button>
                    <button
                      type="button"
                      onclick={() => void denyItem(item)}
                      class="rounded border border-rose-500/45 bg-rose-500/10 px-2 py-0.5 text-[10px] font-semibold text-rose-700 hover:bg-rose-500/20 dark:text-rose-200"
                    >
                      {item.kind === 'approval' ? 'Deny' : 'Revise'}
                    </button>
                    <button
                      type="button"
                      onclick={() => onOpenReviewOverlay(item)}
                      class="rounded border border-slate-300 bg-white px-2 py-0.5 text-[10px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
                    >
                      {item.kind === 'board_plan'
                        ? 'Plan Overlay ↗'
                        : item.kind === 'board_review'
                          ? 'Diff & Proofs ↗'
                          : 'Details ↗'}
                    </button>
                    <button
                      type="button"
                      onclick={() => onDiscussAttention(item)}
                      class="rounded border border-slate-300 bg-white px-2 py-0.5 text-[10px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
                    >
                      Discuss
                    </button>
                  </div>
                </article>
              {/each}
            </div>
          {/if}
        </section>

        <!-- Box 2: Structured Questions (AK-) -->
        <section
          aria-label="Structured Questions"
          data-inbox-box="questions"
          onfocusin={() => focusBox('questions')}
          class="rounded-lg border p-2 transition {focusedBox === 'questions'
            ? 'mypai-focus-halo'
            : 'border-slate-200 dark:border-slate-800'}"
        >
          <button
            type="button"
            onclick={() => focusBox('questions')}
            class="mb-1.5 flex w-full items-center justify-between text-left text-[10px] font-semibold tracking-wider text-slate-500 uppercase hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200"
          >
            <span>2 · Structured Questions</span>
            {#if questionRows.length > 0}
              <span class="rounded-full bg-sky-500/20 px-1.5 py-0.2 font-mono text-sky-700 dark:text-sky-200">
                {questionRows.length}
              </span>
            {/if}
          </button>

          {#if questionRows.length === 0}
            <p class="py-2 text-center text-[11px] text-slate-400 dark:text-slate-500">
              No waiting questions.
            </p>
          {:else}
            <div class="space-y-2">
              {#each questionRows as { item, idx, dedup, surface, isSelected } (item.id)}
                <article
                  onpointerdown={() => (selectedQuestionIdx = idx)}
                  onfocusin={() => (selectedQuestionIdx = idx)}
                  class="rounded-lg border p-2 text-xs transition {isSelected
                    ? 'mypai-focus-halo bg-sky-500/8'
                    : 'border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/50'}"
                >
                  <div class="flex items-center justify-between gap-1">
                    <div class="flex items-center gap-1.5">
                      <code class="font-mono text-[10px] font-semibold text-sky-700 dark:text-sky-300">
                        {shortHandle(item.short_id || item.id)}
                      </code>
                      <span class="font-semibold text-slate-900 dark:text-slate-100">{item.title}</span>
                    </div>
                    <span class="text-[10px] text-slate-500">
                      {fmtRelativeTime(item.created_at, clockStore.nowMs)}
                    </span>
                  </div>

                  {#if dedup}
                    <BoardDedupCard
                      {item}
                      {dedup}
                      sourceCard={boardCardsById.get(dedup.source_id) ?? null}
                      targetCard={boardCardsById.get(dedup.target_id) ?? null}
                      busy={Boolean(dedupBusyIds[item.id])}
                      errorMessage={dedupErrors[item.id] ?? null}
                      onApproveMerge={(opts) =>
                        void handleDedupApprove(
                          item,
                          opts?.sourceId ?? dedup.source_id,
                          opts?.targetId ?? dedup.target_id,
                          Boolean(opts?.swap),
                        )}
                      onDismiss={() => void appStore.cancelAsk(item.id)}
                    />
                  {:else}
                    {#if item.summary}
                      <p class="mt-0.5 line-clamp-2 text-[11px] text-slate-600 dark:text-slate-400">
                        {truncateSafeMarkdown(item.summary, 160).text}
                      </p>
                    {/if}

                    {#if item.options && item.options.length > 0}
                      <div class="mt-1.5 flex flex-wrap gap-1">
                        {#each item.options.slice(0, 4) as opt, oi (opt)}
                          <button
                            type="button"
                            onclick={() => toggleAskOption(item, opt)}
                            class="rounded border px-2 py-0.5 text-[10px] font-medium transition {(askSelected[
                              item.id
                            ] ?? []).includes(opt)
                              ? 'border-sky-500 bg-sky-500/20 text-sky-800 dark:text-sky-100'
                              : 'border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200'}"
                          >
                            <span class="mr-1 font-mono opacity-60">{oi + 1}</span>{opt}
                          </button>
                        {/each}
                      </div>
                    {/if}

                    {#if !surface}
                      <div class="mt-1.5 flex items-center gap-1">
                        <input
                          type="text"
                          value={askDrafts[item.id] ?? ''}
                          oninput={(e) => {
                            askDrafts = { ...askDrafts, [item.id]: (e.currentTarget as HTMLInputElement).value };
                          }}
                          onkeydown={(e) => {
                            if (e.key === 'Enter') {
                              e.preventDefault();
                              void submitAsk(item);
                            }
                          }}
                          placeholder="Quick reply…"
                          class="min-w-0 flex-1 rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] dark:border-slate-700 dark:bg-slate-900"
                        />
                        <button
                          type="button"
                          onclick={() => void submitAsk(item)}
                          class="rounded bg-sky-600 px-2 py-0.5 text-[10px] font-semibold text-white hover:bg-sky-500"
                        >
                          Send
                        </button>
                      </div>
                    {/if}

                    <div class="mt-1.5 flex flex-wrap items-center gap-1">
                      <button
                        type="button"
                        onclick={() => onOpenFormOverlay(item, surface)}
                        class="rounded border border-sky-500/45 bg-sky-500/10 px-2 py-0.5 text-[10px] font-semibold text-sky-700 hover:bg-sky-500/20 dark:text-sky-200"
                      >
                        {surface ? 'Open Form Overlay ↗' : 'Expand ↗'}
                      </button>
                      <button
                        type="button"
                        onclick={() => onDiscussAttention(item)}
                        class="rounded border border-slate-300 bg-white px-2 py-0.5 text-[10px] text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
                      >
                        Discuss
                      </button>
                      <button
                        type="button"
                        onclick={() => void appStore.cancelAsk(item.id)}
                        class="rounded px-1.5 py-0.5 text-[10px] text-slate-500 hover:text-rose-600"
                      >
                        Dismiss
                      </button>
                    </div>
                  {/if}
                </article>
              {/each}
            </div>
          {/if}
        </section>

        <!-- Box 3: Unread Notices & Incoming Media (IN-) -->
        <section
          aria-label="Unread Notices and Incoming Media"
          data-inbox-box="notices"
          onfocusin={() => focusBox('notices')}
          class="rounded-lg border p-2 transition {focusedBox === 'notices'
            ? 'mypai-focus-halo'
            : 'border-slate-200 dark:border-slate-800'}"
        >
          <button
            type="button"
            onclick={() => focusBox('notices')}
            class="mb-1.5 flex w-full items-center justify-between text-left text-[10px] font-semibold tracking-wider text-slate-500 uppercase hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200"
          >
            <span>3 · Unread Notices &amp; Media</span>
            {#if noticeRows.length > 0}
              <span class="rounded-full bg-slate-200 px-1.5 py-0.2 font-mono text-slate-700 dark:bg-slate-800 dark:text-slate-200">
                {noticeRows.length}
              </span>
            {/if}
          </button>

          {#if noticeRows.length === 0}
            <p class="py-2 text-center text-[11px] text-slate-400 dark:text-slate-500">
              All notices read.
            </p>
          {:else}
            <div class="space-y-1.5">
              {#each noticeRows as { inf, idx, isSelected } (inf.id)}
                <article
                  onpointerdown={() => (selectedNoticeIdx = idx)}
                  onfocusin={() => (selectedNoticeIdx = idx)}
                  class="rounded-lg border p-2 text-xs transition {isSelected
                    ? 'mypai-focus-halo bg-sky-500/8'
                    : 'border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/50'}"
                >
                  <div class="flex items-center justify-between gap-1">
                    <div class="flex min-w-0 items-center gap-1.5">
                      <code class="shrink-0 font-mono text-[10px] text-sky-700 dark:text-sky-300">
                        {shortHandle(inf.id)}
                      </code>
                      <span class="truncate font-semibold text-slate-900 dark:text-slate-100">
                        {inf.title || inf.source || 'Notice'}
                      </span>
                    </div>
                    <span class="shrink-0 text-[10px] text-slate-500">
                      {fmtRelativeTime(inf.created_at, clockStore.nowMs)}
                    </span>
                  </div>
                  {#if inf.body}
                    <p class="mt-0.5 line-clamp-2 text-[11px] text-slate-600 dark:text-slate-400">
                      {inf.body}
                    </p>
                  {/if}
                  <div class="mt-1.5 flex items-center gap-1">
                    <button
                      type="button"
                      onclick={() => void appStore.markInformRead(inf.id, { silent: false })}
                      class="rounded border border-emerald-500/45 bg-emerald-500/12 px-2 py-0.5 text-[10px] font-semibold text-emerald-700 hover:bg-emerald-500/20 dark:text-emerald-200"
                    >
                      Mark Read
                    </button>
                    <button
                      type="button"
                      onclick={() => onDiscussInform(inf)}
                      class="rounded border border-sky-500/45 bg-sky-500/10 px-2 py-0.5 text-[10px] font-semibold text-sky-700 hover:bg-sky-500/20 dark:text-sky-200"
                    >
                      Discuss
                    </button>
                    <button
                      type="button"
                      onclick={() => void appStore.markInformRead(inf.id, { silent: true })}
                      class="rounded px-1.5 py-0.5 text-[10px] text-slate-500 hover:text-slate-900 dark:hover:text-slate-200"
                    >
                      Dismiss
                    </button>
                  </div>
                </article>
              {/each}
            </div>
          {/if}
        </section>
      </div>

    {:else if tab === 'media'}
      <!-- Tab 2: Inbound Media Tray -->
      {#if mediaRows.length === 0}
        <p class="py-8 text-center text-xs text-slate-500">No inbound media or attachments yet.</p>
      {:else}
        <div class="space-y-2">
          {#each mediaRows as { att, source, created_at, url, mime } (att.id)}
            <div class="rounded-lg border border-slate-200 bg-slate-50/70 p-2.5 text-xs dark:border-slate-800 dark:bg-slate-950/60">
              <div class="flex items-center justify-between gap-2">
                <span class="truncate font-medium text-slate-900 dark:text-slate-100">
                  {att.filename || shortHandle(att.id)}
                </span>
                <span class="shrink-0 text-[10px] text-slate-500">
                  {source} · {fmtRelativeTime(created_at, clockStore.nowMs)}
                </span>
              </div>
              {#if url && isInlineImage(att)}
                <img
                  src={url}
                  alt={att.filename || att.id}
                  loading="lazy"
                  class="mt-1.5 max-h-32 rounded border border-slate-200 object-contain dark:border-slate-800"
                />
              {:else if url && mime.startsWith('audio/')}
                <audio controls preload="none" src={url} class="mt-1.5 h-7 w-full"></audio>
              {/if}
              <div class="mt-2 flex items-center gap-1.5">
                <button
                  type="button"
                  onclick={() => onInsertAttachment(att)}
                  class="rounded border border-sky-500/45 bg-sky-500/12 px-2 py-0.5 text-[10px] font-semibold text-sky-700 dark:text-sky-200"
                >
                  Insert into Composer
                </button>
                {#if url}
                  <a
                    href={url}
                    target="_blank"
                    rel="noopener noreferrer"
                    class="rounded border border-slate-300 bg-white px-2 py-0.5 text-[10px] text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
                  >
                    Open ↗
                  </a>
                {/if}
              </div>
            </div>
          {/each}
        </div>
      {/if}

    {:else}
      <!-- Tab 3: Decisions & Audit History (Alt+4) -->
      <div class="space-y-2.5">
        <div class="flex flex-wrap items-center justify-between gap-1.5">
          <div class="flex gap-1">
            {#each [
              { key: 'decisions', label: `Decisions (${allDecisions.length})` },
              { key: 'resolved', label: `Resolved (${recentHistory.length})` },
              { key: 'gateway', label: `Events (${auditEvents.length})` },
            ] as const as st (st.key)}
              <button
                type="button"
                onclick={() => (decisionSubTab = st.key)}
                class="rounded px-2 py-0.5 text-[10px] font-semibold {decisionSubTab === st.key
                  ? 'bg-sky-500/15 text-sky-700 dark:text-sky-200'
                  : 'text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800'}"
              >
                {st.label}
              </button>
            {/each}
          </div>
          <input
            type="search"
            bind:value={decisionFilter}
            onkeydown={(ev) => {
              if (ev.key === 'Enter' || ev.key === 'Return' || ev.code === 'NumpadEnter' || ev.keyCode === 13) {
                ev.preventDefault();
                ev.stopPropagation();
                ev.currentTarget.blur();
              } else if (ev.key === 'Escape') {
                ev.preventDefault();
                ev.stopPropagation();
                if (decisionFilter.trim()) {
                  decisionFilter = '';
                } else {
                  ev.currentTarget.blur();
                }
              }
            }}
            placeholder="Filter ID / source…"
            class="w-36 rounded border border-slate-300 bg-white px-2 py-0.5 text-[10px] dark:border-slate-700 dark:bg-slate-950"
          />
        </div>

        {#if decisionSubTab === 'decisions'}
          {#if filteredDecisions.length === 0}
            <p class="py-6 text-center text-xs text-slate-500">No decision audit entries.</p>
          {:else}
            <div class="space-y-1.5">
              {#each filteredDecisions as d (d.id)}
                <div class="rounded-lg border border-slate-200 bg-slate-50/70 p-2 text-[11px] dark:border-slate-800 dark:bg-slate-950/50">
                  <div class="flex items-center justify-between gap-1">
                    <span class="font-semibold text-slate-900 dark:text-slate-100">
                      {d.decision} · {d.kind}
                    </span>
                    <span class="text-[10px] text-slate-500">
                      {fmtRelativeTime(d.created_at, clockStore.nowMs)}
                    </span>
                  </div>
                  <p class="mt-0.5 text-[10px] text-slate-600 dark:text-slate-400">{d.reason}</p>
                </div>
              {/each}
            </div>
          {/if}
        {:else if decisionSubTab === 'resolved'}
          {#if recentHistory.length === 0}
            <p class="py-6 text-center text-xs text-slate-500">No resolved items yet.</p>
          {:else}
            <div class="space-y-1.5">
              {#each recentHistory as h (h.id)}
                <div class="rounded-lg border border-slate-200 bg-slate-50/70 p-2 text-[11px] dark:border-slate-800 dark:bg-slate-950/50">
                  <div class="flex items-center justify-between gap-1">
                    <span class="truncate font-semibold text-slate-900 dark:text-slate-100">
                      {shortHandle(h.id)} · {h.title}
                    </span>
                    <span class="shrink-0 font-mono text-[10px] text-emerald-700 dark:text-emerald-300">
                      {h.status}
                    </span>
                  </div>
                  {#if h.note}
                    <p class="mt-0.5 text-[10px] text-slate-600 dark:text-slate-400">{h.note}</p>
                  {/if}
                </div>
              {/each}
            </div>
          {/if}
        {:else}
          {#if filteredGateway.length === 0}
            <p class="py-6 text-center text-xs text-slate-500">No audit events.</p>
          {:else}
            <div class="space-y-1">
              {#each filteredGateway.slice(0, 40) as ev, idx (ev.id ?? idx)}
                <div class="rounded border border-slate-200 bg-slate-50/70 px-2 py-1 text-[10px] dark:border-slate-800 dark:bg-slate-950/50">
                  <div class="flex items-center justify-between gap-2">
                    <span class="font-mono font-semibold text-sky-700 dark:text-sky-300">
                      {ev.event_kind || 'event'}
                    </span>
                    <span class="text-slate-500">
                      {fmtRelativeTime(ev.created_at, clockStore.nowMs)}
                    </span>
                  </div>
                  {#if ev.summary}
                    <div class="mt-0.5 text-slate-700 dark:text-slate-300">{ev.summary}</div>
                  {/if}
                </div>
              {/each}
            </div>
          {/if}
        {/if}
      </div>
    {/if}
  </div>
</aside>
