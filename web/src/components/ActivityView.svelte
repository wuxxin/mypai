<script lang="ts">
  import { fmtDuration, fmtRelativeTime, renderSafeMarkdown, shortHandle } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import type { InformItem } from '../lib/types';
  import AttachmentGallery from './AttachmentGallery.svelte';
  import UiSurfaceRenderer from './UiSurfaceRenderer.svelte';

  let filter = $state<'unread' | 'all'>('unread');
  let showDecisions = $state<boolean>(false);
  let decisionFilter = $state<'all' | 'auto' | 'advisory'>('all');
  let expandedDecisionIds = $state<Record<string, boolean>>({});
  let showAuditLog = $state<boolean>(false);

  const allInforms = $derived(appStore.overview?.informs ?? []);
  const unreadInforms = $derived(
    allInforms.filter((inf) => !inf.read_at && inf.delivery_status !== 'suppressed'),
  );
  const visibleInforms = $derived(filter === 'unread' ? unreadInforms : allInforms);
  const allDecisions = $derived(appStore.overview?.decision_audit ?? []);
  const visibleDecisions = $derived.by(() => {
    if (decisionFilter === 'auto') return allDecisions.filter((d) => d.auto_resolved);
    if (decisionFilter === 'advisory') {
      return allDecisions.filter((d) => !d.auto_resolved && Boolean(d.judge_name));
    }
    return allDecisions;
  });
  const auditEvents = $derived(appStore.overview?.events ?? []);

  const DEFAULT_EMOJIS = ['👍', '👎', '👀', '✅'];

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
</script>

<section class="mx-auto max-w-5xl space-y-5">
  <!-- Header -->
  <div class="flex flex-wrap items-center justify-between gap-3">
    <div>
      <div class="flex flex-wrap items-center gap-2">
        <h1 class="text-lg font-semibold tracking-tight text-slate-900 dark:text-slate-100">
          Activity & News
        </h1>
        {#if appStore.activeRuns.total_running > 0}
          <button
            type="button"
            onclick={() => appStore.openDrawer('sessions')}
            class="inline-flex items-center gap-1.5 rounded-full border border-emerald-500/60 bg-emerald-500/20 px-2 py-0.5 text-[11px] font-semibold text-emerald-700 ring-1 ring-emerald-400/40 shadow-[0_0_12px_rgba(16,185,129,0.28)] dark:text-emerald-300"
          >
            <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-400"></span>
            <span>{appStore.activeRuns.total_running} running</span>
          </button>
        {/if}
      </div>
      <p class="text-xs text-slate-600 dark:text-slate-400">
        Principal informs, calendar reminders, digest cards, and gateway audit log.
      </p>
    </div>

    <div class="flex flex-wrap items-center gap-2">
      <div class="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs dark:border-slate-800 dark:bg-slate-900">
        <button
          type="button"
          onclick={() => (filter = 'unread')}
          class="rounded-md px-3 py-1 font-medium transition {filter === 'unread'
            ? 'bg-white text-sky-700 shadow-xs dark:bg-sky-500/20 dark:text-sky-100'
            : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
        >
          Unread ({unreadInforms.length})
        </button>
        <button
          type="button"
          onclick={() => (filter = 'all')}
          class="rounded-md px-3 py-1 font-medium transition {filter === 'all'
            ? 'bg-white text-sky-700 shadow-xs dark:bg-sky-500/20 dark:text-sky-100'
            : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
        >
          All ({allInforms.length})
        </button>
      </div>

      <button
        type="button"
        onclick={() => void appStore.toggleWorkComplete()}
        aria-pressed={Boolean(appStore.overview?.work_complete_enabled)}
        class="rounded-lg border px-2.5 py-1.5 text-xs font-medium transition {appStore.overview
          ?.work_complete_enabled
          ? 'border-emerald-500/60 bg-emerald-500/20 text-emerald-700 ring-1 ring-emerald-400/40 shadow-[0_0_12px_rgba(16,185,129,0.28)] dark:text-emerald-300'
          : 'border-slate-300 bg-white text-slate-600 hover:text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
      >
        Work Complete: {appStore.overview?.work_complete_enabled ? 'On' : 'Off'}
      </button>

      <button
        type="button"
        onclick={() => void appStore.refreshOverview(false)}
        class="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
      >
        Refresh
      </button>
    </div>
  </div>

  <!-- Informs Feed -->
  {#if visibleInforms.length === 0}
    <div
      class="rounded-xl border border-dashed border-slate-300 bg-white/70 px-6 py-12 text-center dark:border-slate-800 dark:bg-slate-900/40"
    >
      <div class="text-sm font-medium text-slate-800 dark:text-slate-200">
        {filter === 'unread' ? 'No unread informs' : 'No informs recorded yet'}
      </div>
      {#if filter === 'unread' && allInforms.length > 0}
        <button
          type="button"
          onclick={() => (filter = 'all')}
          class="mt-2 text-xs text-sky-700 hover:underline dark:text-sky-300"
        >
          View all {allInforms.length} recent informs
        </button>
      {/if}
    </div>
  {:else}
    <div class="space-y-3">
      {#each visibleInforms as inf (inf.id)}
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
                <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
                  {inf.title || inf.source || shortHandle(inf.id)}
                </h2>
                <code class="rounded bg-slate-100 px-1.5 py-0.5 text-[11px] text-sky-700 dark:bg-slate-800 dark:text-sky-300">
                  {shortHandle(inf.id)}
                </code>
              </div>

              <div class="mt-1 flex flex-wrap items-center gap-1.5 text-[11px] text-slate-600 dark:text-slate-400">
                <span class="rounded-full border px-2 py-0.2 font-medium {tierBadge(inf.tier)}">
                  {inf.tier}
                </span>
                {#if inf.source}
                  <span>from <code class="text-slate-700 dark:text-slate-300">{inf.source}</code></span>
                {/if}
                {#if inf.created_at}
                  <span>· {fmtRelativeTime(inf.created_at)}</span>
                {/if}
              </div>
            </div>

            <div class="flex items-center gap-1.5">
              {#if !inf.read_at}
                <button
                  type="button"
                  onclick={() => void appStore.markInformRead(inf.id)}
                  class="rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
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
                class="rounded-lg border border-sky-500/40 bg-sky-500/10 px-2.5 py-1 text-xs text-sky-700 hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200 dark:hover:bg-sky-500/25"
              >
                Reply in Chat
              </button>
            </div>
          </div>

          {#if inf.body}
            <div class="md-prose mt-3">
              {@html renderSafeMarkdown(inf.body)}
            </div>
          {/if}

          {#if normalizeFields(inf).length > 0}
            <dl class="mt-3 grid grid-cols-1 gap-1.5 rounded-lg border border-slate-200 bg-slate-50 p-2.5 text-xs sm:grid-cols-2 dark:border-slate-800 dark:bg-slate-950/60">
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

          <!-- Emoji Reactions -->
          <div class="mt-3 flex flex-wrap items-center gap-1.5 border-t border-slate-200 pt-2.5 dark:border-slate-800/70">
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

  <!-- Collapsible Decision Engine Audit Drawer -->
  <div class="rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/60">
    <button
      type="button"
      onclick={() => (showDecisions = !showDecisions)}
      aria-expanded={showDecisions}
      class="flex w-full items-center justify-between px-4 py-3 text-left text-xs font-semibold text-slate-800 hover:text-slate-950 dark:text-slate-200 dark:hover:text-white"
    >
      <span>Decision Engine Audit ({allDecisions.length})</span>
      <span>{showDecisions ? '▾' : '▸'}</span>
    </button>

    {#if showDecisions}
      <div class="border-t border-slate-200 dark:border-slate-800">
        <div class="flex flex-wrap items-center gap-1.5 border-b border-slate-200 px-4 py-2 text-[11px] dark:border-slate-800/80">
          {#each [
            { id: 'all', label: `All (${allDecisions.length})` },
            { id: 'auto', label: `AI Auto-Resolved (${allDecisions.filter((d) => d.auto_resolved).length})` },
            { id: 'advisory', label: `AI Advisory (${allDecisions.filter((d) => !d.auto_resolved && Boolean(d.judge_name)).length})` },
          ] as const as tab (tab.id)}
            <button
              type="button"
              onclick={() => (decisionFilter = tab.id)}
              class="rounded-md px-2 py-0.5 font-medium transition {decisionFilter === tab.id
                ? 'bg-violet-500/15 text-violet-800 dark:bg-violet-500/25 dark:text-violet-200'
                : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
            >
              {tab.label}
            </button>
          {/each}
        </div>

        {#if visibleDecisions.length === 0}
          <div class="p-4 text-center text-xs text-slate-500">No Decision Engine evaluations recorded.</div>
        {:else}
          <div class="divide-y divide-slate-200 dark:divide-slate-800/70">
            {#each visibleDecisions as d (d.id)}
              <div class="px-4 py-2.5 text-xs">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div class="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                    <span
                      class="rounded-full border px-2 py-0.2 text-[10px] font-semibold {d.auto_resolved
                        ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
                        : d.judge_name
                          ? 'border-violet-500/40 bg-violet-500/15 text-violet-800 dark:text-violet-200'
                          : 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
                    >
                      {d.auto_resolved ? 'AI Auto' : d.policy_mode}
                    </span>
                    {#if d.judge_name}
                      <code class="rounded bg-violet-500/10 px-1.5 py-0.2 text-[10px] text-violet-700 dark:text-violet-300">
                        {d.judge_name}
                      </code>
                    {/if}
                    <span class="font-medium text-slate-800 dark:text-slate-200">
                      {d.decision}{d.confidence ? ` (${d.confidence})` : ''}
                    </span>
                    <code class="text-[11px] text-slate-600 dark:text-slate-400">{d.source}</code>
                    {#if d.target_entity_id && d.target_entity_id.startsWith('WK-')}
                      <button
                        type="button"
                        onclick={() => void appStore.openBoardCard(d.target_entity_id!)}
                        class="rounded bg-sky-500/10 px-1.5 py-0.2 font-mono text-[10px] font-semibold text-sky-700 hover:bg-sky-500/20 dark:text-sky-300"
                      >
                        {shortHandle(d.target_entity_id)}
                      </button>
                    {:else if d.target_entity_id}
                      <code class="text-[10px] text-slate-500">{d.target_entity_id}</code>
                    {/if}
                  </div>
                  <div class="flex items-center gap-2 text-[11px] text-slate-500 dark:text-slate-400">
                    {#if d.duration_ms}
                      <span>{fmtDuration(d.duration_ms / 1000)}</span>
                    {/if}
                    <span>{fmtRelativeTime(d.created_at)}</span>
                    {#if d.reason || d.cited_rule || (d.checks?.length ?? 0) > 0}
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
                  <div class="mt-2 space-y-1.5 rounded-lg border border-slate-200 bg-slate-50 p-2.5 text-[11px] text-slate-700 dark:border-slate-800 dark:bg-slate-950/70 dark:text-slate-300">
                    {#if d.reason}
                      <p class="leading-relaxed">{d.reason}</p>
                    {/if}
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
      </div>
    {/if}
  </div>

  <!-- Collapsible Gateway Audit Log Drawer -->
  <div class="rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/60">
    <button
      type="button"
      onclick={() => (showAuditLog = !showAuditLog)}
      aria-expanded={showAuditLog}
      class="flex w-full items-center justify-between px-4 py-3 text-left text-xs font-semibold text-slate-800 hover:text-slate-950 dark:text-slate-200 dark:hover:text-white"
    >
      <span>Gateway Audit Log ({auditEvents.length})</span>
      <span>{showAuditLog ? '▾' : '▸'}</span>
    </button>

    {#if showAuditLog}
      <div class="border-t border-slate-200 dark:border-slate-800">
        {#if auditEvents.length === 0}
          <div class="p-4 text-center text-xs text-slate-500">No gateway events recorded.</div>
        {:else}
          <div class="divide-y divide-slate-200 dark:divide-slate-800/70">
            {#each auditEvents as ev, idx (ev.id ?? idx)}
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
                  <span>· {fmtRelativeTime(ev.created_at)}</span>
                </div>
              </div>
            {/each}
          </div>
        {/if}
      </div>
    {/if}
  </div>
</section>
