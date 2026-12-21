<script lang="ts">
  import { fmtCompactNumber, fmtDuration } from '../lib/format';
  import { turnElapsedSeconds, type CallTreeNode } from '../lib/telemetry';
  import CallTreeBranch from './CallTreeBranch.svelte';

  interface Props {
    node: CallTreeNode;
    highlightCallId?: string | null;
  }

  let { node, highlightCallId = null }: Props = $props();
  let collapsed = $state<boolean>(false);

  const isHighlighted = $derived(
    Boolean(
      highlightCallId &&
        (node.turn.call_id === highlightCallId ||
          node.turn.short_id.toLowerCase() === highlightCallId.toLowerCase()),
    ),
  );

  function statusClass(status: string): string {
    if (status === 'running') return 'border-sky-500/40 bg-sky-500/15 text-sky-200';
    if (status === 'done' || status === 'completed')
      return 'border-emerald-500/40 bg-emerald-500/15 text-emerald-200';
    if (status === 'error' || status === 'failed')
      return 'border-rose-500/40 bg-rose-500/15 text-rose-200';
    if (status === 'cancelled' || status === 'aborted')
      return 'border-amber-500/40 bg-amber-500/15 text-amber-200';
    return 'border-slate-700 bg-slate-800 text-slate-300';
  }
</script>

<div class={node.depth > 0 ? 'ml-4 border-l border-slate-800 pl-2.5' : ''}>
  <div
    class="flex flex-wrap items-center gap-1.5 rounded-lg border px-2 py-1.5 text-[11px] {isHighlighted
      ? 'border-sky-400 bg-sky-500/15 ring-1 ring-sky-400/40'
      : 'border-slate-800/80 bg-slate-950/60'}"
  >
    {#if node.children.length > 0}
      <button
        type="button"
        onclick={() => (collapsed = !collapsed)}
        aria-expanded={!collapsed}
        class="w-4 text-center text-slate-400 hover:text-white"
      >
        {collapsed ? '▸' : '▾'}
      </button>
    {:else}
      <span class="w-4 text-center text-slate-600">•</span>
    {/if}

    <code class="rounded bg-slate-800 px-1.5 py-0.2 font-semibold text-sky-300" title={node.turn.call_id}>
      {node.turn.short_id}
    </code>
    <span class="rounded bg-slate-800/80 px-1.5 py-0.2 text-slate-300">{node.turn.runner}</span>
    {#if node.turn.lane}
      <span class="rounded bg-slate-800/80 px-1.5 py-0.2 text-slate-400">{node.turn.lane}</span>
    {/if}
    <span class="text-slate-200">{node.turn.source}</span>
    <code class="text-slate-400">{node.turn.model}</code>
    {#if node.turn.input_tokens !== null || node.turn.output_tokens !== null}
      <span class="text-slate-400">
        {fmtCompactNumber(node.turn.input_tokens ?? 0)}/{fmtCompactNumber(node.turn.output_tokens ?? 0)} tok
      </span>
    {/if}
    <span class="text-slate-500">{fmtDuration(turnElapsedSeconds(node.turn))}</span>
    <span class="ml-auto rounded-full border px-1.5 py-0.2 text-[10px] {statusClass(node.turn.status)}">
      {node.turn.status}
    </span>
    {#if node.turn.error_summary}
      <div class="w-full pl-5 text-[11px] text-rose-300">{node.turn.error_summary}</div>
    {/if}
  </div>

  {#if !collapsed && node.children.length > 0}
    <div class="mt-1 space-y-1">
      {#each node.children as child (child.turn.call_id)}
        <CallTreeBranch node={child} {highlightCallId} />
      {/each}
    </div>
  {/if}
</div>
