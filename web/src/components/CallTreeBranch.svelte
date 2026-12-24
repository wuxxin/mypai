<script lang="ts">
  import { fmtCompactNumber, fmtDuration, fmtRelativeTime } from '../lib/format';
  import { turnElapsedSeconds, type CallTreeNode } from '../lib/telemetry';
  import CallTreeBranch from './CallTreeBranch.svelte';

  interface Props {
    node: CallTreeNode;
    highlightCallId?: string | null;
    nowMs?: number;
  }

  let { node, highlightCallId = null, nowMs = Date.now() }: Props = $props();
  let collapsed = $state<boolean>(false);

  const isHighlighted = $derived(
    Boolean(
      highlightCallId &&
        (node.turn.call_id === highlightCallId ||
          node.turn.short_id.toLowerCase() === highlightCallId.toLowerCase()),
    ),
  );

  function statusClass(status: string): string {
    if (status === 'running') {
      return 'border-emerald-500/60 bg-emerald-500/20 text-emerald-700 ring-1 ring-emerald-400/40 shadow-[0_0_12px_rgba(16,185,129,0.28)] dark:text-emerald-300';
    }
    if (status === 'done' || status === 'completed') {
      return 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
    }
    if (status === 'error' || status === 'failed') {
      return 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200';
    }
    if (status === 'cancelled' || status === 'aborted') {
      return 'border-amber-500/40 bg-amber-500/15 text-amber-800 dark:text-amber-200';
    }
    return 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300';
  }
</script>

<div class={node.depth > 0 ? 'ml-4 border-l border-slate-300 pl-2.5 dark:border-slate-800' : ''}>
  <div
    class="flex flex-wrap items-center gap-1.5 rounded-lg border px-2 py-1.5 text-[11px] {isHighlighted
      ? 'border-sky-500 bg-sky-500/10 ring-1 ring-sky-400/40 dark:border-sky-400 dark:bg-sky-500/15'
      : node.turn.status === 'running'
        ? 'border-emerald-500/50 bg-emerald-500/5 dark:bg-emerald-500/10'
        : 'border-slate-200 bg-white dark:border-slate-800/80 dark:bg-slate-950/60'}"
  >
    {#if node.children.length > 0}
      <button
        type="button"
        onclick={() => (collapsed = !collapsed)}
        aria-expanded={!collapsed}
        class="w-4 text-center text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-white"
      >
        {collapsed ? '▸' : '▾'}
      </button>
    {:else}
      <span class="w-4 text-center text-slate-400 dark:text-slate-600">•</span>
    {/if}

    <code
      class="rounded bg-slate-100 px-1.5 py-0.2 font-semibold text-sky-700 dark:bg-slate-800 dark:text-sky-300"
      title={node.turn.call_id}
    >
      {node.turn.short_id}
    </code>
    <span class="rounded bg-slate-100 px-1.5 py-0.2 text-slate-700 dark:bg-slate-800/80 dark:text-slate-300">
      {node.turn.runner}
    </span>
    {#if node.turn.lane}
      <span class="rounded bg-slate-100 px-1.5 py-0.2 text-slate-600 dark:bg-slate-800/80 dark:text-slate-400">
        {node.turn.lane}
      </span>
    {/if}
    <span class="text-slate-800 dark:text-slate-200">{node.turn.source}</span>
    <code class="text-slate-600 dark:text-slate-400">{node.turn.model}</code>
    {#if node.turn.input_tokens !== null || node.turn.output_tokens !== null}
      <span class="text-slate-600 dark:text-slate-400">
        {fmtCompactNumber(node.turn.input_tokens ?? 0)}/{fmtCompactNumber(node.turn.output_tokens ?? 0)} tok
      </span>
    {/if}
    <span class="text-slate-500">{fmtDuration(turnElapsedSeconds(node.turn))}</span>
    {#if node.turn.started_at}
      <span
        class="whitespace-nowrap text-slate-500 dark:text-slate-400"
        title={node.turn.started_at}
      >
        {fmtRelativeTime(node.turn.started_at, nowMs)}
      </span>
    {/if}
    <span
      class="ml-auto inline-flex items-center gap-1 rounded-full border px-1.5 py-0.2 text-[10px] font-medium {statusClass(
        node.turn.status,
      )}"
    >
      {#if node.turn.status === 'running'}
        <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-400"></span>
      {/if}
      <span>{node.turn.status}</span>
    </span>
    {#if node.turn.error_summary}
      <div class="w-full pl-5 text-[11px] text-rose-700 dark:text-rose-300">
        {node.turn.error_summary}
      </div>
    {/if}
  </div>

  {#if !collapsed && node.children.length > 0}
    <div class="mt-1 space-y-1">
      {#each node.children as child (child.turn.call_id)}
        <CallTreeBranch node={child} {highlightCallId} {nowMs} />
      {/each}
    </div>
  {/if}
</div>
