<script lang="ts">
  import { formatSimilarityPct } from '../lib/inbox';
  import { shortHandle } from '../lib/format';
  import type { AttentionItem, BoardCard, BoardDedupAskMetadata } from '../lib/types';

  interface Props {
    item: AttentionItem;
    dedup: BoardDedupAskMetadata;
    sourceCard?: BoardCard | null;
    targetCard?: BoardCard | null;
    busy?: boolean;
    errorMessage?: string | null;
    initialSwapped?: boolean;
    onApproveMerge?: (opts?: { targetId: string; sourceId: string; swap: boolean }) => void;
    onDismiss?: () => void;
  }

  let {
    item,
    dedup,
    sourceCard = null,
    targetCard = null,
    busy = false,
    errorMessage = null,
    initialSwapped = false,
    onApproveMerge,
    onDismiss,
  }: Props = $props();

  let swapped = $state<boolean>(false);
  $effect(() => {
    swapped = initialSwapped;
  });

  const simPct = $derived(formatSimilarityPct(dedup.similarity));
  const rawSourceTitle = $derived(sourceCard?.title ?? dedup.source_title ?? null);
  const rawTargetTitle = $derived(targetCard?.title ?? dedup.target_title ?? null);
  const rawSourceScope = $derived(sourceCard?.privacy_scope ?? dedup.source_scope ?? null);
  const rawTargetScope = $derived(targetCard?.privacy_scope ?? dedup.target_scope ?? null);

  const effectiveSourceId = $derived(swapped ? dedup.target_id : dedup.source_id);
  const effectiveTargetId = $derived(swapped ? dedup.source_id : dedup.target_id);
  const resolvedSourceTitle = $derived(swapped ? rawTargetTitle : rawSourceTitle);
  const resolvedTargetTitle = $derived(swapped ? rawSourceTitle : rawTargetTitle);
  const resolvedSourceScope = $derived(swapped ? rawTargetScope : rawSourceScope);
  const resolvedTargetScope = $derived(swapped ? rawSourceScope : rawTargetScope);
  const privacyConflict = $derived(
    resolvedSourceScope === 'private_required' && resolvedTargetScope === 'non_private',
  );
</script>

<div class="mt-3 space-y-3 border-t border-slate-200 pt-3 dark:border-slate-800/80">
  <!-- Advisory Metadata Pills -->
  <div class="flex flex-wrap items-center gap-1.5 text-[10px]">
    <span class="rounded-full border border-violet-500/45 bg-violet-500/15 px-2 py-0.5 font-semibold tracking-wide text-violet-800 uppercase dark:border-violet-400/50 dark:bg-violet-500/20 dark:text-violet-200">
      Duplicate Merge Proposal
    </span>
    {#if simPct}
      <span class="rounded-full border border-sky-500/45 bg-sky-500/15 px-2 py-0.5 font-mono font-semibold text-sky-800 dark:border-sky-400/50 dark:bg-sky-500/20 dark:text-sky-200">
        {simPct} match
      </span>
    {/if}
    {#if dedup.lane}
      <span class="rounded-full border border-slate-300 bg-slate-100 px-2 py-0.5 font-mono font-medium text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300">
        lane: {dedup.lane}
      </span>
    {/if}
    {#if dedup.confidence}
      <span class="rounded-full border border-slate-300 bg-slate-100 px-2 py-0.5 font-medium text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300">
        confidence: {dedup.confidence}
      </span>
    {/if}
  </div>

  <!-- Side-by-Side Source -> Target Cards -->
  <div class="grid grid-cols-1 gap-2.5 md:grid-cols-[1fr_auto_1fr] md:items-stretch">
    <!-- Source Card -->
    <div class="rounded-lg border border-amber-500/40 bg-amber-500/5 p-3 dark:border-amber-400/35 dark:bg-amber-950/25">
      <div class="flex items-center justify-between gap-2 text-[10px]">
        <span class="font-semibold tracking-wider text-amber-800 uppercase dark:text-amber-300">
          Source (Merge &amp; Archive)
        </span>
        {#if resolvedSourceScope}
          <span class="rounded-full border border-slate-300 bg-white px-1.5 py-0.2 font-mono text-[9px] font-semibold text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300">
            {resolvedSourceScope === 'private_required' ? 'PRIVATE' : 'HYBRID'}
          </span>
        {/if}
      </div>
      <div class="mt-1 font-mono text-xs font-semibold text-sky-700 dark:text-sky-300">
        {shortHandle(effectiveSourceId)}
      </div>
      {#if resolvedSourceTitle}
        <div class="mt-0.5 text-xs font-medium text-slate-900 dark:text-slate-100">
          {resolvedSourceTitle}
        </div>
      {/if}
    </div>

    <!-- Direction Indicator -->
    <div class="flex items-center justify-center text-sm font-bold text-slate-400 dark:text-slate-500" aria-hidden="true">
      <span class="hidden md:inline">→</span>
      <span class="md:hidden">↓</span>
    </div>

    <!-- Target Card -->
    <div class="rounded-lg border border-emerald-500/45 bg-emerald-500/5 p-3 dark:border-emerald-400/40 dark:bg-emerald-950/25">
      <div class="flex items-center justify-between gap-2 text-[10px]">
        <span class="font-semibold tracking-wider text-emerald-800 uppercase dark:text-emerald-300">
          Target (Keep)
        </span>
        {#if resolvedTargetScope}
          <span class="rounded-full border border-slate-300 bg-white px-1.5 py-0.2 font-mono text-[9px] font-semibold text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300">
            {resolvedTargetScope === 'private_required' ? 'PRIVATE' : 'HYBRID'}
          </span>
        {/if}
      </div>
      <div class="mt-1 font-mono text-xs font-semibold text-sky-700 dark:text-sky-300">
        {shortHandle(effectiveTargetId)}
      </div>
      {#if resolvedTargetTitle}
        <div class="mt-0.5 text-xs font-medium text-slate-900 dark:text-slate-100">
          {resolvedTargetTitle}
        </div>
      {/if}
    </div>
  </div>

  <!-- Verifier Reason -->
  {#if dedup.reason}
    <p class="rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-700 dark:border-slate-800 dark:bg-slate-950/50 dark:text-slate-300">
      <span class="font-semibold text-slate-900 dark:text-slate-100">Reason:</span>
      {dedup.reason}
    </p>
  {/if}

  <!-- Privacy Conflict Pre-Warning -->
  {#if privacyConflict}
    <div
      role="alert"
      class="rounded-lg border border-rose-500/45 bg-rose-500/10 px-3 py-2 text-xs text-rose-800 dark:text-rose-200"
    >
      Privacy conflict detected: merging a <code>private_required</code> card into a <code>non_private</code> target is blocked by the Gateway (HTTP 409).
    </div>
  {/if}

  <!-- Merge Error Banner (e.g. HTTP 409 lane/privacy conflict) -->
  {#if errorMessage}
    <div
      role="alert"
      class="rounded-lg border border-rose-500/50 bg-rose-500/15 px-3 py-2 text-xs font-medium text-rose-800 dark:text-rose-200"
    >
      {errorMessage}
    </div>
  {/if}

  <!-- Actions -->
  <div class="flex flex-wrap items-center gap-2">
    <button
      type="button"
      disabled={busy}
      onclick={() =>
        onApproveMerge?.({
          targetId: effectiveTargetId,
          sourceId: effectiveSourceId,
          swap: swapped,
        })}
      class="rounded-lg bg-emerald-600 px-3.5 py-1.5 text-xs font-semibold text-white transition hover:bg-emerald-500 disabled:opacity-50"
      aria-label={`Approve merge of ${effectiveSourceId} into ${effectiveTargetId}`}
    >
      {busy ? 'Merging…' : 'Approve Merge'}
    </button>
    <button
      type="button"
      data-testid="dedup-swap-btn"
      disabled={busy}
      onclick={() => (swapped = !swapped)}
      class="rounded-lg border border-sky-500/50 bg-sky-500/15 px-3 py-1.5 text-xs font-semibold text-sky-700 transition hover:bg-sky-500/25 disabled:opacity-50 dark:text-sky-200"
    >
      ⇄ Swap Target ↔ Source
    </button>
    <button
      type="button"
      disabled={busy}
      onclick={() => onDismiss?.()}
      class="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
      aria-label={`Dismiss merge proposal ${item.short_id || item.id} and keep both cards`}
    >
      Dismiss / Keep Both
    </button>
  </div>
</div>
