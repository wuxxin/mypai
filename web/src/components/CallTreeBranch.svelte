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
    isLastChild?: boolean;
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
    isLastChild = false,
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

  const displaySource = $derived(node.turn.source || node.turn.session_name || node.turn.runner);
  const isHookTurn = $derived(
    displaySource.toLowerCase().startsWith('hook:') ||
      String(node.turn.caller_type ?? '').toLowerCase() === 'hook' ||
      String(node.turn.harness_call ?? '').toLowerCase().startsWith('hook:'),
  );
  const displayModel = $derived(node.turn.resolved_model || node.turn.model || '');
  const isUnreportedModel = $derived.by(() => {
    const m = displayModel.trim().toLowerCase();
    return m === '(unreported)' || m === 'unreported';
  });
  const apiEquivLabel = $derived.by(() => {
    const val = node.turn.api_equiv_usd;
    if (typeof val !== 'number' || !Number.isFinite(val) || val <= 0) return null;
    if (val < 0.0001) return 'eq <$0.0001';
    if (val < 0.01) return `eq $${val.toFixed(4)}`;
    if (val < 1) return `eq $${val.toFixed(3)}`;
    return `eq $${val.toFixed(2)}`;
  });

  const turnTimeRange = $derived.by(() => {
    const fmt = (iso: string | null | undefined): string | null => {
      if (!iso) return null;
      const d = new Date(iso);
      return Number.isNaN(d.getTime()) ? null : d.toLocaleTimeString([], { hour12: false });
    };
    const start = fmt(node.turn.started_at);
    if (!start) return null;
    const end = fmt(node.turn.finished_at);
    return end && end !== start ? `${start} → ${end}` : start;
  });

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
  data-hook-child={isHookTurn && node.depth > 0 ? 'true' : 'false'}
  class="grid min-w-[960px] grid-cols-[minmax(210px,1.5fr)_minmax(170px,1.4fr)_minmax(115px,0.9fr)_68px_72px_58px_64px_64px_64px_92px] items-center gap-x-2 border-b border-slate-200/80 px-3 py-2 text-xs transition dark:border-slate-800/70 {isHighlighted
    ? 'bg-sky-500/12 ring-1 ring-inset ring-sky-500/40 dark:bg-sky-500/15'
    : node.turn.status === 'running'
      ? 'bg-emerald-500/5 dark:bg-emerald-500/10'
      : isHookTurn && node.depth > 0
        ? 'bg-emerald-500/[0.03] hover:bg-emerald-500/[0.07] dark:bg-emerald-950/15 dark:hover:bg-emerald-950/30'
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
      <span class="shrink-0 font-mono text-[10px] text-slate-400 dark:text-slate-600" aria-hidden="true">
        {isLastChild ? '└─' : '├─'}
      </span>
    {:else}
      <span class="w-4 shrink-0"></span>
    {/if}
    <button
      type="button"
      onclick={() => onToggleExpand?.(node.turn.call_id)}
      title={node.turn.call_id}
      class="truncate text-left font-mono text-[11px] font-semibold hover:underline {isHookTurn
        ? 'text-emerald-700 dark:text-emerald-300'
        : 'text-sky-700 dark:text-sky-300'}"
    >
      {displaySource}
    </button>
    {#if isHookTurn}
      <span class="shrink-0 rounded border border-emerald-500/40 bg-emerald-500/10 px-1 py-0 text-[9px] font-semibold tracking-wide text-emerald-700 uppercase dark:text-emerald-300">
        hook
      </span>
    {/if}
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
  <div class="truncate font-mono text-[11px]" title={displayModel}>
    {#if isUnreportedModel}
      <span class="rounded border border-slate-300/80 bg-slate-200/70 px-1.5 py-0.2 text-[10px] italic text-slate-500 dark:border-slate-700 dark:bg-slate-800/80 dark:text-slate-400">
        (unreported)
      </span>
    {:else}
      <span class={isHookTurn ? 'text-emerald-700 dark:text-emerald-300' : 'text-sky-700 dark:text-sky-300'}>
        {displayModel}
      </span>
    {/if}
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
  <div class="text-right font-mono text-[11px] tabular-nums leading-tight">
    <div
      class={node.turn.cost_usd && node.turn.cost_usd > 0
        ? 'text-amber-700 dark:text-amber-300'
        : 'text-emerald-700 dark:text-emerald-400'}
    >
      {fmtCostUsd(node.turn.cost_usd, displayModel, node.turn.lane)}
    </div>
    {#if apiEquivLabel}
      <div class="text-[9px] text-amber-700/85 dark:text-amber-300/85">{apiEquivLabel}</div>
    {/if}
  </div>
</div>

{#if isExpanded}
  <div class="min-w-[960px] space-y-2 border-b border-sky-500/30 bg-sky-500/5 px-6 py-2.5 text-[11px] dark:bg-sky-950/30">
    <div class="flex flex-wrap items-center justify-between gap-2 text-slate-700 dark:text-slate-200">
      <div class="flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-[10px]">
        <span class="font-semibold text-slate-800 dark:text-slate-100">
          {node.turn.runner}{node.turn.lane ? ` · ${node.turn.lane}` : ''}
        </span>
        {#if node.turn.harness_call}
          <span class="text-slate-500 dark:text-slate-400">{node.turn.harness_call}</span>
        {/if}
        {#if node.turn.resolved_model && node.turn.model && node.turn.resolved_model !== node.turn.model}
          <span class="text-sky-700 dark:text-sky-300">{node.turn.model} → {node.turn.resolved_model}</span>
        {/if}
        {#if typeof node.turn.tool_calls === 'number' && node.turn.tool_calls > 0}
          <span>{node.turn.tool_calls} {node.turn.tool_calls === 1 ? 'tool' : 'tools'}</span>
        {/if}
        {#if turnTimeRange}
          <span class="text-slate-500 dark:text-slate-400">{turnTimeRange}</span>
        {/if}
      </div>
      <code class="text-[10px] text-slate-500 dark:text-slate-400" title={node.turn.call_id}>
        {node.turn.call_id}
      </code>
    </div>
    {#if node.turn.title}
      <div class="break-words text-[11px] text-slate-700 dark:text-slate-200">{node.turn.title}</div>
    {/if}
    {#if reqLoading}
      <p class="text-[10px] text-slate-500 dark:text-slate-400">Loading local-router calls…</p>
    {:else if reqError}
      <p class="text-[10px] text-rose-700 dark:text-rose-300">{reqError}</p>
    {:else if subRequests.length > 0}
      <div class="space-y-1 font-mono text-[11px]">
        <div class="text-[10px] font-semibold tracking-wider text-sky-800 uppercase dark:text-sky-200">
          Local-router calls ({subRequests.length})
        </div>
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
      <div class="rounded border border-rose-500/35 bg-rose-500/10 px-2.5 py-1 text-rose-700 dark:text-rose-200">
        {node.turn.error_summary}
      </div>
    {/if}
  </div>
{/if}

{#if !collapsed && node.children.length > 0}
  {#each node.children as child, idx (child.turn.call_id)}
    <CallTreeBranch
      node={child}
      {highlightCallId}
      {nowMs}
      {expandedCallId}
      {requestsByCallId}
      {loadingCallId}
      {requestErrorByCallId}
      isLastChild={idx === node.children.length - 1}
      {onToggleExpand}
    />
  {/each}
{/if}
