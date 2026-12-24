<script lang="ts">
  import { tick } from 'svelte';
  import { appStore } from '../lib/store.svelte';
  import type { LiveTraceTimelineEntry, LiveTraceToolStatus } from '../lib/types';

  let collapsed = $state<boolean>(false);
  let toolsAutoScroll = $state<boolean>(true);
  let thinkingAutoScroll = $state<boolean>(true);
  let mergedAutoScroll = $state<boolean>(true);

  let toolsEl = $state<HTMLDivElement | null>(null);
  let thinkingEl = $state<HTMLPreElement | null>(null);
  let mergedEl = $state<HTMLDivElement | null>(null);

  const trace = $derived(appStore.chatLiveTrace);
  const mode = $derived(appStore.liveTraceMode);
  const timeline = $derived<LiveTraceTimelineEntry[]>(trace.timeline ?? []);
  const runningToolCount = $derived(
    trace.tools.filter((t) => t.status === 'running').length,
  );
  const isStreaming = $derived(appStore.liveTraceStreaming);
  const isExpanded = $derived(appStore.liveTraceOpen && !collapsed);
  const hasContent = $derived(
    trace.tools.length > 0 || trace.thinkingText.length > 0 || Boolean(trace.lastError),
  );

  const totalElapsedLabel = $derived.by(() => {
    const sum = trace.tools.reduce((acc, t) => acc + (t.durationMs ?? 0), 0);
    if (sum <= 0) return '';
    return sum < 1000 ? `${sum}ms` : `${(sum / 1000).toFixed(1)}s`;
  });

  function isNearBottom(el: HTMLElement, threshold = 32): boolean {
    return el.scrollHeight - el.scrollTop - el.clientHeight <= threshold;
  }

  function handleToolsScroll(): void {
    if (!toolsEl) return;
    toolsAutoScroll = isNearBottom(toolsEl);
  }

  function handleThinkingScroll(): void {
    if (!thinkingEl) return;
    thinkingAutoScroll = isNearBottom(thinkingEl);
  }

  function handleMergedScroll(): void {
    if (!mergedEl) return;
    mergedAutoScroll = isNearBottom(mergedEl);
  }

  $effect(() => {
    const toolsCount = trace.tools.length;
    if (isExpanded && mode === 'split' && toolsAutoScroll && toolsCount > 0 && toolsEl) {
      void tick().then(() => {
        if (toolsEl && toolsAutoScroll) {
          toolsEl.scrollTop = toolsEl.scrollHeight;
        }
      });
    }
  });

  $effect(() => {
    const len = trace.thinkingText.length;
    if (isExpanded && mode === 'split' && thinkingAutoScroll && len > 0 && thinkingEl) {
      void tick().then(() => {
        if (thinkingEl && thinkingAutoScroll) {
          thinkingEl.scrollTop = thinkingEl.scrollHeight;
        }
      });
    }
  });

  $effect(() => {
    const tlLen = timeline.length;
    const thinkLen = trace.thinkingText.length;
    if (
      isExpanded &&
      mode === 'merged' &&
      mergedAutoScroll &&
      (tlLen > 0 || thinkLen > 0) &&
      mergedEl
    ) {
      void tick().then(() => {
        if (mergedEl && mergedAutoScroll) {
          mergedEl.scrollTop = mergedEl.scrollHeight;
        }
      });
    }
  });

  function formatDurationMs(ms: number | null | undefined): string {
    if (ms === null || ms === undefined) return '';
    if (ms < 1000) return `${ms}ms`;
    return `${(ms / 1000).toFixed(1)}s`;
  }

  function toolCardClass(status: LiveTraceToolStatus): string {
    if (status === 'running') {
      return 'border-sky-500/45 bg-sky-500/10 text-sky-900 dark:text-sky-100';
    }
    if (status === 'error') {
      return 'border-rose-500/45 bg-rose-500/10 text-rose-800 dark:text-rose-200';
    }
    return 'border-emerald-500/40 bg-emerald-500/10 text-emerald-900 dark:text-emerald-100';
  }

  function toolBadgeClass(status: LiveTraceToolStatus): string {
    if (status === 'running') {
      return 'border-sky-500/50 bg-sky-500/15 text-sky-700 dark:text-sky-200';
    }
    if (status === 'error') {
      return 'border-rose-500/50 bg-rose-500/15 text-rose-700 dark:text-rose-200';
    }
    return 'border-emerald-500/45 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
  }

  function toggleExpand(): void {
    if (!appStore.liveTraceOpen) {
      collapsed = false;
      appStore.setLiveTraceOpen(true);
    } else {
      collapsed = !collapsed;
    }
  }
</script>

<section
  aria-label="Live Trace (Tools & Thinking)"
  class="flex shrink-0 flex-col overflow-hidden rounded-xl border transition {isStreaming
    ? 'border-emerald-500/55 bg-white/95 shadow-sm dark:bg-slate-900/95'
    : 'border-slate-200 bg-white/90 dark:border-slate-800 dark:bg-slate-900/85'} {isExpanded
    ? 'max-h-[34vh] min-h-[168px]'
    : ''}"
>
  <!-- Dockable Header / Slim Idle Bar -->
  <div
    class="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5 {isExpanded
      ? 'border-b border-slate-200 bg-slate-50/90 dark:border-slate-800 dark:bg-slate-950/80'
      : 'bg-slate-50/70 dark:bg-slate-950/60'}"
  >
    <div class="flex flex-wrap items-center gap-2">
      <button
        type="button"
        onclick={toggleExpand}
        aria-expanded={isExpanded}
        class="inline-flex items-center gap-1.5 text-xs font-semibold {isStreaming
          ? 'text-emerald-700 dark:text-emerald-300'
          : 'text-slate-700 dark:text-slate-200'}"
      >
        <span
          class="h-2 w-2 rounded-full {isStreaming
            ? 'animate-pulse bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.75)]'
            : 'bg-slate-400 dark:bg-slate-500'}"
        ></span>
        <span>Live Trace · Tools &amp; Thinking</span>
      </button>

      <span
        class="rounded-full border px-2 py-0.2 text-[10px] font-medium {isStreaming
          ? 'border-emerald-500/45 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
          : 'border-slate-300 bg-white text-slate-600 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400'}"
      >
        {#if isStreaming}
          {runningToolCount > 0
            ? `${runningToolCount} running`
            : `${trace.tools.length} tools`}
        {:else}
          {trace.tools.length} tool{trace.tools.length === 1 ? '' : 's'}
        {/if}
        {#if totalElapsedLabel}
          · {totalElapsedLabel}
        {/if}
      </span>

      {#if trace.lastError}
        <span class="rounded-full border border-rose-500/40 bg-rose-500/15 px-2 py-0.2 text-[10px] text-rose-700 dark:text-rose-200">
          {trace.lastError}
        </span>
      {/if}
    </div>

    <div class="flex flex-wrap items-center gap-1.5">
      <!-- Persistent Split | Merged Toggle -->
      <div
        role="group"
        aria-label="Live trace layout mode"
        class="inline-flex rounded-lg border border-slate-300 bg-slate-100 p-0.5 text-[11px] dark:border-slate-700 dark:bg-slate-900"
      >
        <button
          type="button"
          onclick={() => {
            appStore.setLiveTraceMode('split');
            if (!appStore.liveTraceOpen) {
              collapsed = false;
              appStore.setLiveTraceOpen(true);
            }
          }}
          aria-pressed={mode === 'split'}
          class="rounded-md px-2 py-0.5 font-medium transition {mode === 'split'
            ? 'bg-sky-600 text-white'
            : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
        >
          Split
        </button>
        <button
          type="button"
          onclick={() => {
            appStore.setLiveTraceMode('merged');
            if (!appStore.liveTraceOpen) {
              collapsed = false;
              appStore.setLiveTraceOpen(true);
            }
          }}
          aria-pressed={mode === 'merged'}
          class="rounded-md px-2 py-0.5 font-medium transition {mode === 'merged'
            ? 'bg-sky-600 text-white'
            : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
        >
          Merged
        </button>
      </div>

      {#if hasContent}
        <button
          type="button"
          onclick={() => appStore.clearLiveTrace()}
          class="rounded-lg border border-slate-300 bg-white px-2 py-0.5 text-[11px] text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
        >
          Clear
        </button>
      {/if}

      <button
        type="button"
        onclick={toggleExpand}
        aria-expanded={isExpanded}
        class="rounded-lg border border-slate-300 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
      >
        {isExpanded ? 'Collapse ▾' : 'Expand ▸'}
      </button>
    </div>
  </div>

  {#if isExpanded}
    {#if !hasContent}
      <div class="px-4 py-3 text-center text-xs text-slate-500 dark:text-slate-400">
        Waiting for thinking or tool execution events… (collapses cleanly when idle)
      </div>
    {:else if mode === 'split'}
      <!-- SPLIT MODE (default desktop: side-by-side Tools + Thinking, stacks on narrow screens) -->
      <div class="grid flex-1 grid-cols-1 divide-y divide-slate-200 overflow-hidden md:grid-cols-2 md:divide-x md:divide-y-0 dark:divide-slate-800">
        <!-- Left Pane: Tools -->
        <div class="flex min-h-0 flex-col overflow-hidden p-2.5">
          <div class="mb-1.5 flex items-center justify-between gap-2 text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
            <span>Tools ({trace.tools.length})</span>
            <span class="font-normal normal-case {toolsAutoScroll ? 'text-emerald-600 dark:text-emerald-400' : 'text-amber-600 dark:text-amber-400'}">
              {toolsAutoScroll ? 'Auto-scroll: ON' : 'Paused (scroll ↓)'}
            </span>
          </div>
          <div
            bind:this={toolsEl}
            onscroll={handleToolsScroll}
            class="thin-scroll flex-1 space-y-1.5 overflow-y-auto pr-1"
          >
            {#if trace.tools.length === 0}
              <p class="py-4 text-center text-[11px] text-slate-400">No tool calls yet.</p>
            {:else}
              {#each trace.tools as item (item.id)}
                <div class="rounded-lg border px-2.5 py-2 text-xs {toolCardClass(item.status)}">
                  <div class="flex items-center justify-between gap-2">
                    <code class="truncate font-mono text-[11px] font-semibold">{item.tool}</code>
                    <div class="flex shrink-0 items-center gap-1.5">
                      {#if item.durationMs !== null}
                        <span class="font-mono text-[10px] opacity-80">
                          {formatDurationMs(item.durationMs)}
                        </span>
                      {/if}
                      <span class="rounded-full border px-1.5 py-0.2 text-[9px] font-semibold uppercase {toolBadgeClass(item.status)}">
                        {item.status}
                      </span>
                    </div>
                  </div>
                  {#if item.resultPreview || item.partialOutput}
                    <div class="mt-1 line-clamp-2 font-mono text-[10px] opacity-85">
                      {item.resultPreview ?? item.partialOutput}
                    </div>
                  {:else if item.argsPreview}
                    <div class="mt-1 truncate font-mono text-[10px] opacity-70">
                      {item.argsPreview}
                    </div>
                  {/if}
                </div>
              {/each}
            {/if}
          </div>
        </div>

        <!-- Right Pane: Thinking Stream -->
        <div class="flex min-h-0 flex-col overflow-hidden p-2.5">
          <div class="mb-1.5 flex items-center justify-between gap-2 text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
            <span>Thinking Stream</span>
            <span class="font-normal normal-case {thinkingAutoScroll ? 'text-emerald-600 dark:text-emerald-400' : 'text-amber-600 dark:text-amber-400'}">
              {thinkingAutoScroll ? 'Auto-scroll: ON' : 'Paused (scroll ↓)'}
            </span>
          </div>
          <pre
            bind:this={thinkingEl}
            onscroll={handleThinkingScroll}
            class="thin-scroll flex-1 overflow-y-auto rounded-lg border border-slate-200 bg-slate-50 p-2.5 font-mono text-[11px] leading-relaxed whitespace-pre-wrap text-slate-700 dark:border-slate-800 dark:bg-slate-950/90 dark:text-slate-300"
          >{trace.thinkingText || 'No thinking stream emitted for this turn.'}</pre>
        </div>
      </div>
    {:else}
      <!-- MERGED MODE: Single chronological interleaved feed -->
      <div class="flex min-h-0 flex-1 flex-col overflow-hidden p-2.5">
        <div class="mb-1.5 flex items-center justify-between gap-2 text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
          <span>Chronological Feed ({timeline.length || trace.tools.length + (trace.thinkingText ? 1 : 0)})</span>
          <span class="font-normal normal-case {mergedAutoScroll ? 'text-emerald-600 dark:text-emerald-400' : 'text-amber-600 dark:text-amber-400'}">
            {mergedAutoScroll ? 'Auto-scroll: ON' : 'Paused (scroll ↓)'}
          </span>
        </div>
        <div
          bind:this={mergedEl}
          onscroll={handleMergedScroll}
          class="thin-scroll flex-1 space-y-1.5 overflow-y-auto pr-1"
        >
          {#if timeline.length > 0}
            {#each timeline as entry (entry.id)}
              {#if entry.kind === 'thinking'}
                <div class="rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 font-mono text-[11px] whitespace-pre-wrap text-slate-700 dark:border-slate-800 dark:bg-slate-950/80 dark:text-slate-300">
                  {entry.text}
                </div>
              {:else}
                <div class="flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 text-xs {toolCardClass(entry.status ?? 'running')}">
                  <code class="truncate font-mono text-[11px] font-semibold">{entry.tool}</code>
                  <div class="flex shrink-0 items-center gap-1.5 text-[10px] font-mono">
                    {#if entry.durationMs !== null && entry.durationMs !== undefined}
                      <span>{formatDurationMs(entry.durationMs)}</span>
                    {/if}
                    <span class="uppercase font-semibold">{entry.status}</span>
                  </div>
                </div>
              {/if}
            {/each}
          {:else}
            {#if trace.thinkingText}
              <div class="rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 font-mono text-[11px] whitespace-pre-wrap text-slate-700 dark:border-slate-800 dark:bg-slate-950/80 dark:text-slate-300">
                {trace.thinkingText}
              </div>
            {/if}
            {#each trace.tools as item (item.id)}
              <div class="flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 text-xs {toolCardClass(item.status)}">
                <code class="truncate font-mono text-[11px] font-semibold">{item.tool}</code>
                <span class="font-mono text-[10px] uppercase">{item.status}</span>
              </div>
            {/each}
          {/if}
        </div>
      </div>
    {/if}
  {/if}
</section>
