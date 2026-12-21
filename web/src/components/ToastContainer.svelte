<script lang="ts">
  import { appStore } from '../lib/store.svelte';

  function toneClasses(tone: 'info' | 'ok' | 'warn' | 'bad'): string {
    if (tone === 'ok') {
      return 'border-emerald-500/40 bg-emerald-50/95 text-emerald-900 dark:bg-emerald-950/90 dark:text-emerald-100';
    }
    if (tone === 'warn') {
      return 'border-amber-500/40 bg-amber-50/95 text-amber-900 dark:bg-amber-950/90 dark:text-amber-100';
    }
    if (tone === 'bad') {
      return 'border-rose-500/50 bg-rose-50/95 text-rose-900 dark:bg-rose-950/95 dark:text-rose-100';
    }
    return 'border-sky-500/40 bg-white/95 text-slate-900 dark:bg-slate-900/95 dark:text-slate-100';
  }
</script>

{#if appStore.toasts.length > 0}
  <div
    aria-live="polite"
    class="pointer-events-none fixed right-4 bottom-4 z-50 flex max-w-sm flex-col gap-2"
  >
    {#each appStore.toasts as toast (toast.id)}
      <div
        class="pointer-events-auto flex items-center justify-between gap-3 rounded-lg border px-3.5 py-2.5 text-xs font-medium shadow-lg backdrop-blur {toneClasses(
          toast.tone,
        )}"
      >
        <span>{toast.message}</span>
        <button
          type="button"
          onclick={() => appStore.dismissToast(toast.id)}
          aria-label="Dismiss notification"
          class="rounded px-1 text-slate-500 hover:bg-slate-900/10 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-white/10 dark:hover:text-white"
        >
          ✕
        </button>
      </div>
    {/each}
  </div>
{/if}
