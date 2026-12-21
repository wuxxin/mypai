<script lang="ts">
  import type { ProcNode } from '../lib/types';
  import ProcTreeBranch from './ProcTreeBranch.svelte';

  interface Props {
    nodes: ProcNode[];
    depth?: number;
  }

  let { nodes, depth = 0 }: Props = $props();
</script>

{#each nodes as node (node.pid)}
  <div class="font-mono text-[11px] leading-relaxed text-slate-700 dark:text-slate-300" style={`padding-left: ${depth * 14}px`}>
    {#if depth > 0}
      <span class="text-slate-400 dark:text-slate-600">└─ </span>
    {/if}
    <span class="text-sky-700 dark:text-sky-300">[{node.pid}]</span>
    <span class="ml-1 font-semibold text-slate-900 dark:text-slate-100">{node.comm || '?'}</span>
    <span class="ml-1 text-slate-600 dark:text-slate-400">({node.rss_mib ?? 0} MiB)</span>
    {#if node.cmdline}
      <span class="ml-1.5 break-all text-slate-500">{node.cmdline}</span>
    {/if}
  </div>
  {#if node.children && node.children.length > 0}
    <ProcTreeBranch nodes={node.children} depth={depth + 1} />
  {/if}
{/each}
