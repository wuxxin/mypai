<script lang="ts">
  import { renderSafeMarkdown } from '../lib/format';
  import { appStore } from '../lib/store.svelte';

  const renderedHtml = $derived(
    appStore.planModalData ? renderSafeMarkdown(appStore.planModalData.content) : '',
  );

  function handleKeydown(ev: KeyboardEvent): void {
    if (ev.key === 'Escape' && appStore.planModalOpen) {
      appStore.closePlanPreview();
    }
  }
</script>

<svelte:window onkeydown={handleKeydown} />

{#if appStore.planModalOpen}
  <div
    role="dialog"
    aria-modal="true"
    aria-labelledby="plan-modal-title"
    class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4 backdrop-blur-sm"
  >
    <div
      class="flex max-h-[85vh] w-full max-w-4xl flex-col overflow-hidden rounded-xl border border-slate-700/90 bg-slate-900 shadow-2xl"
    >
      <div class="flex items-center justify-between border-b border-slate-800 px-4 py-3">
        <div class="min-w-0">
          <div class="flex items-center gap-2">
            <h2 id="plan-modal-title" class="text-sm font-semibold text-slate-100">Plan Preview</h2>
            {#if appStore.planModalData?.short_id}
              <code
                class="rounded bg-sky-500/20 px-1.5 py-0.5 text-[11px] font-semibold text-sky-200"
              >
                {appStore.planModalData.short_id}
              </code>
            {/if}
            {#if appStore.planModalData?.truncated}
              <span
                class="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-200"
              >
                Truncated (128 KiB limit)
              </span>
            {/if}
          </div>
          {#if appStore.planModalData?.plan_file_path}
            <p class="mt-0.5 truncate font-mono text-[11px] text-slate-400">
              {appStore.planModalData.plan_file_path}
            </p>
          {/if}
        </div>
        <button
          type="button"
          onclick={() => appStore.closePlanPreview()}
          class="rounded-lg border border-slate-700 px-2.5 py-1 text-xs text-slate-300 hover:bg-slate-800 hover:text-white"
        >
          Close
        </button>
      </div>

      <div class="thin-scroll flex-1 overflow-y-auto p-5">
        {#if appStore.planModalLoading}
          <p class="text-sm text-slate-400">Loading plan file…</p>
        {:else if appStore.planModalError}
          <div class="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-sm text-rose-200">
            {appStore.planModalError}
          </div>
        {:else if appStore.planModalData}
          <div class="md-prose">
            {@html renderedHtml}
          </div>
        {/if}
      </div>
    </div>
  </div>
{/if}
