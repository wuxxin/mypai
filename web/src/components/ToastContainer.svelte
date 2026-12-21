<script lang="ts">
  import { appStore } from '../lib/store.svelte';

  function toneClasses(tone: 'info' | 'ok' | 'warn' | 'bad'): string {
    if (tone === 'ok') return 'border-emerald-500/40 bg-emerald-950/90 text-emerald-100';
    if (tone === 'warn') return 'border-amber-500/40 bg-amber-950/90 text-amber-100';
    if (tone === 'bad') return 'border-rose-500/50 bg-rose-950/95 text-rose-100';
    return 'border-sky-500/40 bg-slate-900/95 text-slate-100';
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
          class="rounded px-1 text-slate-400 hover:bg-white/10 hover:text-white"
        >
          ✕
        </button>
      </div>
    {/each}
  </div>
{/if}
