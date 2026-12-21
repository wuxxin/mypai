<script lang="ts">
  import { tick } from 'svelte';
  import { appStore } from '../lib/store.svelte';
  import type { LiveTraceToolStatus } from '../lib/types';

  let collapsed = $state<boolean>(false);
  let thinkingOpen = $state<boolean>(true);
  let thinkingEl = $state<HTMLPreElement | null>(null);

  const trace = $derived(appStore.chatLiveTrace);
  const runningToolCount = $derived(
    trace.tools.filter((t) => t.status === 'running').length,
  );
  const isStreaming = $derived(appStore.liveTraceStreaming);

  $effect(() => {
    const len = trace.thinkingText.length;
    if (!collapsed && thinkingOpen && len > 0 && thinkingEl) {
      void tick().then(() => {
        if (thinkingEl) {
          thinkingEl.scrollTop = thinkingEl.scrollHeight;
        }
      });
    }
  });

  function formatDurationMs(ms: number | null): string {
    if (ms === null || ms === undefined) return '';
    if (ms < 1000) return `${ms}ms`;
    return `${(ms / 1000).toFixed(1)}s`;
  }

  function toolStatusClass(status: LiveTraceToolStatus): string {
    if (status === 'running') {
      return 'border-emerald-500/60 bg-emerald-500/20 text-emerald-700 dark:text-emerald-300 ring-1 ring-emerald-400/40 shadow-[0_0_12px_rgba(16,185,129,0.28)]';
    }
    if (status === 'error') {
      return 'border-rose-500/50 bg-rose-500/15 text-rose-700 dark:text-rose-200';
    }
    return 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-200';
  }
</script>

<section
  aria-label="Live Trace (Tools & Thinking)"
  class="flex flex-col overflow-hidden rounded-xl border border-slate-200 bg-white/95 shadow-md dark:border-slate-800 dark:bg-slate-900/95 {collapsed
    ? ''
    : 'max-h-[38%]'}"
>
  <!-- Overlay Header -->
  <div
    class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 bg-slate-50/90 px-3 py-2 dark:border-slate-800 dark:bg-slate-950/80"
  >
    <div class="flex flex-wrap items-center gap-2">
      <span class="text-xs font-semibold text-slate-800 dark:text-slate-100">
        Tools &amp; Thinking
      </span>

      {#if isStreaming}
        <span
          class="inline-flex items-center gap-1.5 rounded-full border border-emerald-500/60 bg-emerald-500/20 px-2 py-0.5 text-[11px] font-medium text-emerald-700 ring-1 ring-emerald-400/40 shadow-[0_0_12px_rgba(16,185,129,0.28)] dark:text-emerald-300"
        >
          <span class="h-2 w-2 animate-pulse rounded-full bg-emerald-400"></span>
          <span>
            {runningToolCount > 0
              ? `${runningToolCount} tool${runningToolCount === 1 ? '' : 's'} running`
              : trace.thinkingText
                ? 'Thinking…'
                : 'Streaming…'}
          </span>
        </span>
      {:else}
        <span
          class="inline-flex items-center gap-1.5 rounded-full border border-slate-300 bg-white px-2 py-0.5 text-[11px] text-slate-600 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300"
        >
          <span class="h-1.5 w-1.5 rounded-full bg-slate-400 dark:bg-slate-500"></span>
          <span>
            Idle · {trace.tools.length} tool{trace.tools.length === 1 ? '' : 's'}
            {#if trace.thinkingText.length > 0}
              · {trace.thinkingText.length} chars thinking
            {/if}
          </span>
        </span>
      {/if}

      {#if trace.lastError}
        <span
          class="rounded-full border border-rose-500/40 bg-rose-500/15 px-2 py-0.5 text-[11px] text-rose-700 dark:text-rose-200"
        >
          {trace.lastError}
        </span>
      {/if}
    </div>

    <div class="flex items-center gap-1.5">
      <button
        type="button"
        onclick={() => appStore.openCallTreeForId('')}
        class="rounded-lg border border-sky-500/40 bg-sky-500/10 px-2 py-1 text-[11px] font-medium text-sky-700 transition hover:bg-sky-500/20 dark:bg-sky-500/15 dark:text-sky-200"
      >
        Open Call Tree ↗
      </button>

      {#if trace.tools.length > 0 || trace.thinkingText.length > 0 || trace.lastError}
        <button
          type="button"
          onclick={() => appStore.clearLiveTrace()}
          class="rounded-lg border border-slate-300 bg-white px-2 py-1 text-[11px] text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800 dark:hover:text-white"
        >
          Clear
        </button>
      {/if}

      <button
        type="button"
        onclick={() => (collapsed = !collapsed)}
        aria-expanded={!collapsed}
        class="rounded-lg border border-slate-300 bg-white px-2 py-1 text-[11px] text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800 dark:hover:text-white"
      >
        {collapsed ? 'Expand ▾' : 'Collapse ▴'}
      </button>

      <button
        type="button"
        onclick={() => appStore.setLiveTraceOpen(false)}
        aria-label="Hide Live Trace"
        class="rounded-lg border border-slate-300 bg-white px-2 py-1 text-[11px] text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800 dark:hover:text-white"
      >
        ✕
      </button>
    </div>
  </div>

  {#if !collapsed}
    <div class="thin-scroll flex-1 space-y-2.5 overflow-y-auto p-3">
      {#if trace.tools.length === 0 && !trace.thinkingText}
        <div
          class="rounded-lg border border-dashed border-slate-300 bg-slate-50 px-4 py-4 text-center text-xs text-slate-600 dark:border-slate-700/80 dark:bg-slate-950/60 dark:text-slate-300"
        >
          Waiting for active turn thinking or tool execution events…
        </div>
      {:else}
        <!-- Active & Recent Tools -->
        {#if trace.tools.length > 0}
          <div class="space-y-1.5">
            <div class="text-[11px] font-semibold tracking-wide text-slate-500 uppercase dark:text-slate-400">
              Tools ({trace.tools.length})
            </div>
            <div class="space-y-1.5">
              {#each trace.tools as item (item.id)}
                <div
                  class="rounded-lg border p-2.5 text-xs transition {item.status === 'running'
                    ? 'border-emerald-500/50 bg-emerald-500/5 dark:bg-emerald-500/10'
                    : 'border-slate-200 bg-slate-50/80 dark:border-slate-800 dark:bg-slate-950/70'}"
                >
                  <div class="flex flex-wrap items-center justify-between gap-2">
                    <div class="flex min-w-0 items-center gap-2">
                      <code class="font-mono text-xs font-semibold text-sky-700 dark:text-sky-300">
                        {item.tool}
                      </code>
                      {#if item.toolCallId}
                        <span class="truncate font-mono text-[10px] text-slate-500 dark:text-slate-500">
                          {item.toolCallId}
                        </span>
                      {/if}
                    </div>

                    <div class="flex items-center gap-2">
                      {#if item.durationMs !== null}
                        <span class="font-mono text-[11px] text-slate-500 dark:text-slate-400">
                          {formatDurationMs(item.durationMs)}
                        </span>
                      {/if}
                      <span
                        class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold {toolStatusClass(
                          item.status,
                        )}"
                      >
                        {#if item.status === 'running'}
                          <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-400"></span>
                        {/if}
                        <span>{item.status}</span>
                      </span>
                    </div>
                  </div>

                  {#if item.argsPreview}
                    <details class="mt-1.5">
                      <summary
                        class="cursor-pointer select-none text-[11px] font-medium text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200"
                      >
                        Args preview
                      </summary>
                      <pre
                        class="thin-scroll mt-1 max-h-24 overflow-auto rounded border border-slate-200 bg-white p-2 font-mono text-[11px] whitespace-pre-wrap text-slate-800 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200"
                      >{item.argsPreview}</pre>
                    </details>
                  {/if}

                  {#if item.resultPreview || item.partialOutput}
                    <pre
                      class="thin-scroll mt-1.5 max-h-28 overflow-auto rounded border border-slate-200 bg-white p-2 font-mono text-[11px] whitespace-pre-wrap text-slate-800 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200"
                    >{item.resultPreview ?? item.partialOutput}</pre>
                  {/if}
                </div>
              {/each}
            </div>
          </div>
        {/if}

        <!-- Live Thinking Stream -->
        {#if trace.thinkingText}
          <div class="rounded-lg border border-slate-200 bg-slate-50/80 dark:border-slate-800 dark:bg-slate-950/70">
            <button
              type="button"
              onclick={() => (thinkingOpen = !thinkingOpen)}
              aria-expanded={thinkingOpen}
              class="flex w-full items-center justify-between px-3 py-1.5 text-left text-[11px] font-semibold text-slate-700 hover:text-slate-950 dark:text-slate-300 dark:hover:text-white"
            >
              <span class="flex items-center gap-1.5">
                {#if isStreaming}
                  <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-400"></span>
                {/if}
                <span>Thinking Stream ({trace.thinkingText.length} chars)</span>
              </span>
              <span>{thinkingOpen ? '▾' : '▸'}</span>
            </button>

            {#if thinkingOpen}
              <pre
                bind:this={thinkingEl}
                class="thin-scroll max-h-36 overflow-y-auto border-t border-slate-200 bg-white px-3 py-2 font-mono text-[11px] leading-relaxed whitespace-pre-wrap text-slate-700 dark:border-slate-800 dark:bg-slate-950/90 dark:text-slate-300"
              >{trace.thinkingText}</pre>
            {/if}
          </div>
        {/if}
      {/if}
    </div>
  {/if}
</section>
