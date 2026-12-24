<script lang="ts">
  import { clockStore } from '../lib/clock.svelte';
  import { fmtCompactNumber, fmtCostUsd, fmtDuration, fmtRelativeTime } from '../lib/format';
  import { turnElapsedSeconds, type CallTreeNode } from '../lib/telemetry';
  import type { RouterSubRequest } from '../lib/types';
  import CallTreeBranch from './CallTreeBranch.svelte';

  interface Props {
    node: CallTreeNode;
    highlightCallId?: string | null;
    nowMs?: number;
    expandedCallId?: string | null;
    requestsByCallId?: Record<string, RouterSubRequest[]>;
    loadingCallId?: string | null;
    requestErrorByCallId?: Record<string, string>;
    onToggleExpand?: (callId: string) => void;
  }

  let {
    node,
    highlightCallId = null,
    nowMs,
    expandedCallId = null,
    requestsByCallId = {},
    loadingCallId = null,
    requestErrorByCallId = {},
    onToggleExpand,
  }: Props = $props();

  let collapsed = $state<boolean>(false);

  const effectiveNowMs = $derived(nowMs ?? clockStore.nowMs);
  const isHighlighted = $derived(
    Boolean(
      highlightCallId &&
        (node.turn.call_id === highlightCallId ||
          node.turn.short_id.toLowerCase() === highlightCallId.toLowerCase()),
    ),
  );
  const isExpanded = $derived(Boolean(expandedCallId && expandedCallId === node.turn.call_id));
  const subRequests = $derived(requestsByCallId[node.turn.call_id] ?? []);
  const reqError = $derived(requestErrorByCallId[node.turn.call_id] ?? null);
  const reqLoading = $derived(loadingCallId === node.turn.call_id);

  function statusClass(status: string): string {
    if (status === 'running') {
      return 'text-sky-600 dark:text-sky-300 font-semibold';
    }
    if (status === 'done' || status === 'completed' || status === 'success') {
      return 'text-emerald-700 dark:text-emerald-300';
    }
    if (status === 'error' || status === 'failed') {
      return 'text-rose-700 dark:text-rose-300 font-semibold';
    }
    if (status === 'cancelled' || status === 'aborted') {
      return 'text-amber-700 dark:text-amber-300';
    }
    return 'text-slate-600 dark:text-slate-400';
  }
</script>

<div
  class="grid min-w-[920px] grid-cols-[minmax(190px,1.4fr)_minmax(180px,1.5fr)_minmax(110px,0.9fr)_72px_74px_60px_68px_68px_68px_72px] items-center gap-x-2 border-b border-slate-200/80 px-3 py-2 text-xs transition dark:border-slate-800/70 {isHighlighted
    ? 'bg-sky-500/12 ring-1 ring-inset ring-sky-500/40 dark:bg-sky-500/15'
    : node.turn.status === 'running'
      ? 'bg-emerald-500/5 dark:bg-emerald-500/10'
      : 'hover:bg-slate-100/80 dark:hover:bg-slate-800/40'}"
>
  <!-- Agent / Source (with tree indentation) -->
  <div class="flex min-w-0 items-center gap-1.5" style={`padding-left: ${node.depth * 16}px`}>
    {#if node.children.length > 0}
      <button
        type="button"
        onclick={(e) => {
          e.stopPropagation();
          collapsed = !collapsed;
        }}
        aria-expanded={!collapsed}
        aria-label={collapsed ? 'Expand child calls' : 'Collapse child calls'}
        class="w-4 shrink-0 text-center text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-white"
      >
        {collapsed ? '▸' : '▾'}
      </button>
    {:else if node.depth > 0}
      <span class="shrink-0 font-mono text-[10px] text-slate-400 dark:text-slate-600">|_</span>
    {:else}
      <span class="w-4 shrink-0"></span>
    {/if}
    <button
      type="button"
      onclick={() => onToggleExpand?.(node.turn.call_id)}
      title={node.turn.call_id}
      class="truncate text-left font-mono text-[11px] font-semibold text-sky-700 hover:underline dark:text-sky-300"
    >
      {node.turn.source || node.turn.session_name || node.turn.runner}
    </button>
  </div>

  <!-- Title / Harness -->
  <button
    type="button"
    onclick={() => onToggleExpand?.(node.turn.call_id)}
    class="truncate text-left text-[11px] text-slate-800 hover:text-slate-950 dark:text-slate-200 dark:hover:text-white"
    title={node.turn.title || `${node.turn.runner}${node.turn.harness_call ? ` · ${node.turn.harness_call}` : ''}`}
  >
    {#if node.turn.title}
      <span>{node.turn.title}</span>
      {#if node.turn.harness_call}
        <span class="ml-1 text-slate-500 dark:text-slate-400">· {node.turn.harness_call}</span>
      {/if}
    {:else}
      <span>{node.turn.harness_call || node.turn.runner}</span>
      {#if node.turn.lane}
        <span class="ml-1 text-slate-500 dark:text-slate-400">· {node.turn.lane}</span>
      {/if}
    {/if}
  </button>

  <!-- Model -->
  <div class="truncate font-mono text-[11px] text-sky-700 dark:text-sky-300" title={node.turn.resolved_model || node.turn.model}>
    {node.turn.resolved_model || node.turn.model}
  </div>

  <!-- Status -->
  <div class="truncate text-[11px] {statusClass(node.turn.status)}">
    {node.turn.status}
  </div>

  <!-- When -->
  <div class="truncate text-[11px] text-slate-500 dark:text-slate-400" title={node.turn.started_at ?? ''}>
    {node.turn.status === 'running' ? 'now' : fmtRelativeTime(node.turn.started_at, effectiveNowMs)}
  </div>

  <!-- Dur -->
  <div class="text-right font-mono text-[11px] tabular-nums text-slate-600 dark:text-slate-300">
    {fmtDuration(turnElapsedSeconds(node.turn, effectiveNowMs))}
  </div>

  <!-- Fixed-width right-aligned token/cost block: In | Cached | Out | Cost -->
  <div class="text-right font-mono text-[11px] tabular-nums text-slate-700 dark:text-slate-200">
    {node.turn.input_tokens !== null ? fmtCompactNumber(node.turn.input_tokens) : '—'}
  </div>
  <div class="text-right font-mono text-[11px] tabular-nums text-emerald-700 dark:text-emerald-300">
    {node.turn.cached_input_tokens !== null ? fmtCompactNumber(node.turn.cached_input_tokens) : '—'}
  </div>
  <div class="text-right font-mono text-[11px] tabular-nums text-slate-700 dark:text-slate-200">
    {node.turn.output_tokens !== null ? fmtCompactNumber(node.turn.output_tokens) : '—'}
  </div>
  <div
    class="text-right font-mono text-[11px] tabular-nums {node.turn.cost_usd && node.turn.cost_usd > 0
      ? 'text-amber-700 dark:text-amber-300'
      : 'text-emerald-700 dark:text-emerald-400'}"
  >
    {fmtCostUsd(node.turn.cost_usd, node.turn.resolved_model || node.turn.model, node.turn.lane)}
  </div>
</div>

{#if isExpanded}
  <div class="min-w-[920px] border-b border-sky-500/30 bg-sky-500/5 px-6 py-2.5 text-[11px] dark:bg-sky-950/30">
    <div class="mb-1.5 flex items-center justify-between gap-2 text-sky-800 dark:text-sky-200">
      <span class="font-medium">
        ↳ Linked local-router HTTP sub-requests (<code>GET /ui/telemetry/turns/{node.turn.call_id}/requests</code>)
      </span>
      <code class="text-[10px] opacity-75">{node.turn.short_id}</code>
    </div>
    {#if reqLoading}
      <p class="text-slate-500 dark:text-slate-400">Loading sub-requests…</p>
    {:else if reqError}
      <p class="text-rose-700 dark:text-rose-300">{reqError}</p>
    {:else if subRequests.length === 0}
      <p class="text-slate-500 dark:text-slate-400">No linked local-router requests recorded for this call ID.</p>
    {:else}
      <div class="space-y-1 font-mono text-[11px]">
        {#each subRequests as req, idx (req.id ?? idx)}
          <div class="grid grid-cols-[72px_180px_minmax(180px,1fr)_80px_84px_64px] items-center gap-2 rounded bg-white/70 px-2.5 py-1 dark:bg-slate-900/70">
            <span class="text-slate-500 dark:text-slate-400">
              {req.ts ? new Date(req.ts).toLocaleTimeString([], { hour12: false }) : '—'}
            </span>
            <span class="truncate text-slate-800 dark:text-slate-200">{req.endpoint || 'POST /v1/chat/completions'}</span>
            <span class="truncate text-sky-700 dark:text-sky-300">
              {req.model || '—'}{req.resolved_model && req.resolved_model !== req.model ? ` → ${req.resolved_model}` : ''}
            </span>
            <span class="{req.status_code && req.status_code >= 400 ? 'text-rose-700 dark:text-rose-300' : 'text-emerald-700 dark:text-emerald-300'}">
              {req.status_code ?? '—'} {req.status_code && req.status_code < 400 ? 'OK' : ''}
            </span>
            <span class="text-right tabular-nums text-sky-700 dark:text-sky-300">
              {typeof req.tok_per_sec === 'number' ? `${req.tok_per_sec.toFixed(1)} tok/s` : '—'}
            </span>
            <span class="text-right tabular-nums text-slate-600 dark:text-slate-400">
              {typeof req.duration_ms === 'number' ? fmtDuration(req.duration_ms / 1000) : '—'}
            </span>
          </div>
        {/each}
      </div>
    {/if}
    {#if node.turn.error_summary}
      <div class="mt-2 rounded border border-rose-500/35 bg-rose-500/10 px-2.5 py-1 text-rose-700 dark:text-rose-200">
        {node.turn.error_summary}
      </div>
    {/if}
  </div>
{/if}

{#if !collapsed && node.children.length > 0}
  {#each node.children as child (child.turn.call_id)}
    <CallTreeBranch
      node={child}
      {highlightCallId}
      {nowMs}
      {expandedCallId}
      {requestsByCallId}
      {loadingCallId}
      {requestErrorByCallId}
      {onToggleExpand}
    />
  {/each}
{/if}
