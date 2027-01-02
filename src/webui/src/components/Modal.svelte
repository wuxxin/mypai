<script lang="ts">
  import type { Snippet } from 'svelte';

  export type ModalBannerTone = 'info' | 'running' | 'success' | 'error';

  export interface ModalBanner {
    tone: ModalBannerTone;
    message: string;
    detail?: string | null;
    dismissible?: boolean;
  }

  interface Props {
    open: boolean;
    onClose: () => void;
    ariaLabel?: string;
    ariaLabelledBy?: string;
    variant?: 'center' | 'drawer';
    maxWidthClass?: string;
    zIndexClass?: string;
    panelClass?: string;
    bodyClass?: string;
    banner?: ModalBanner | null;
    onDismissBanner?: () => void;
    header?: Snippet;
    children?: Snippet;
    footer?: Snippet;
  }

  let {
    open,
    onClose,
    ariaLabel,
    ariaLabelledBy,
    variant = 'center',
    maxWidthClass = 'max-w-4xl',
    zIndexClass = 'z-[60]',
    panelClass = '',
    bodyClass = 'p-5',
    banner = null,
    onDismissBanner,
    header,
    children,
    footer,
  }: Props = $props();

  let dialogEl = $state<HTMLDivElement | null>(null);
  let lastFocusedEl: HTMLElement | null = null;

  const modalId = Symbol('mypai-modal');

  function bannerClasses(tone: ModalBannerTone): string {
    switch (tone) {
      case 'running':
        return 'border-emerald-500/40 bg-emerald-500/10 text-emerald-800 dark:border-emerald-400/35 dark:bg-emerald-500/15 dark:text-emerald-200';
      case 'success':
        return 'border-emerald-500/45 bg-emerald-500/10 text-emerald-800 dark:border-emerald-400/40 dark:bg-emerald-500/15 dark:text-emerald-200';
      case 'error':
        return 'border-rose-500/45 bg-rose-500/10 text-rose-800 dark:border-rose-400/40 dark:bg-rose-500/15 dark:text-rose-200';
      case 'info':
      default:
        return 'border-sky-500/40 bg-sky-500/10 text-sky-800 dark:border-sky-400/35 dark:bg-sky-500/15 dark:text-sky-200';
    }
  }

  function getFocusableElements(root: HTMLElement): HTMLElement[] {
    const selectors = [
      'a[href]',
      'button:not([disabled])',
      'textarea:not([disabled])',
      'input:not([disabled])',
      'select:not([disabled])',
      '[tabindex]:not([tabindex="-1"])',
    ].join(',');
    return Array.from(root.querySelectorAll<HTMLElement>(selectors)).filter(
      (el) => el.offsetParent !== null || el === document.activeElement,
    );
  }

  // Track open modal stack on globalThis so nested modals only dismiss the topmost on Escape.
  function getStack(): symbol[] {
    const g = globalThis as { __mypaiModalStack?: symbol[] };
    if (!g.__mypaiModalStack) {
      g.__mypaiModalStack = [];
    }
    return g.__mypaiModalStack;
  }

  $effect(() => {
    if (!open || typeof document === 'undefined') return;
    const stack = getStack();
    stack.push(modalId);
    lastFocusedEl = document.activeElement instanceof HTMLElement ? document.activeElement : null;

    // Move initial focus inside dialog without scrolling page abruptly
    const focusTimer = setTimeout(() => {
      if (dialogEl && !dialogEl.contains(document.activeElement)) {
        const items = getFocusableElements(dialogEl);
        (items[0] ?? dialogEl).focus({ preventScroll: true });
      }
    }, 0);

    return () => {
      clearTimeout(focusTimer);
      const idx = stack.lastIndexOf(modalId);
      if (idx >= 0) stack.splice(idx, 1);
      if (lastFocusedEl && typeof lastFocusedEl.focus === 'function' && lastFocusedEl.isConnected) {
        lastFocusedEl.focus({ preventScroll: true });
      }
      lastFocusedEl = null;
    };
  });

  function handleKeydown(ev: KeyboardEvent): void {
    if (!open) return;
    const stack = getStack();
    const isTopmost = stack.length === 0 || stack[stack.length - 1] === modalId;
    if (!isTopmost) return;

    if (ev.key === 'Escape') {
      ev.preventDefault();
      ev.stopPropagation();
      onClose();
      return;
    }

    if (ev.key === 'Tab' && dialogEl) {
      const focusable = getFocusableElements(dialogEl);
      if (focusable.length === 0) {
        ev.preventDefault();
        dialogEl.focus();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const active = typeof document !== 'undefined' ? document.activeElement : null;
      if (ev.shiftKey) {
        if (!active || active === first || !dialogEl.contains(active)) {
          ev.preventDefault();
          last.focus();
        }
      } else if (active === last || !dialogEl.contains(active)) {
        ev.preventDefault();
        first.focus();
      }
    }
  }

  function handleBackdropClick(ev: MouseEvent): void {
    if (ev.target === ev.currentTarget) {
      onClose();
    }
  }

  // Portal fixed modal overlay directly to document.body so transformed spatial rows
  // (App.svelte .mypai-spatial-track translate3d + overflow-clip) never trap/clip it.
  function portalToBody(node: HTMLElement): () => void {
    if (typeof document !== 'undefined' && document.body && node.parentNode !== document.body) {
      document.body.appendChild(node);
    }
    return () => {
      node.remove();
    };
  }
</script>

<svelte:window onkeydown={handleKeydown} />

{#if open}
  <div
    {@attach portalToBody}
    role="dialog"
    aria-modal="true"
    aria-label={ariaLabelledBy ? undefined : ariaLabel}
    aria-labelledby={ariaLabelledBy}
    tabindex="-1"
    onclick={handleBackdropClick}
    onkeydown={handleKeydown}
    class="fixed inset-0 {zIndexClass} flex bg-slate-900/45 backdrop-blur-sm dark:bg-slate-950/75 {variant ===
    'drawer'
      ? 'justify-end'
      : 'items-center justify-center p-4'}"
  >
    <div
      bind:this={dialogEl}
      tabindex="-1"
      class="flex flex-col overflow-hidden bg-white shadow-2xl focus:outline-none dark:bg-slate-900 {variant ===
      'drawer'
        ? `h-full w-full ${maxWidthClass} border-l border-slate-200 dark:border-slate-800`
        : `max-h-[88vh] w-full ${maxWidthClass} rounded-xl border border-[var(--border-subtle)] bg-[var(--surface-overlay)]`} {panelClass}"
    >
      {#if header}
        <div class="shrink-0 border-b border-slate-200 bg-white px-5 py-3.5 dark:border-slate-800 dark:bg-slate-900">
          {@render header()}
        </div>
      {/if}

      {#if banner}
        <div
          role={banner.tone === 'error' ? 'alert' : 'status'}
          class="shrink-0 border-b px-5 py-2.5 text-xs {bannerClasses(banner.tone)}"
        >
          <div class="flex items-center justify-between gap-3">
            <div class="flex min-w-0 items-center gap-2">
              {#if banner.tone === 'running'}
                <span class="h-2 w-2 shrink-0 animate-pulse rounded-full bg-emerald-500 dark:bg-emerald-400"></span>
              {:else if banner.tone === 'success'}
                <span class="shrink-0 font-semibold">✓</span>
              {:else if banner.tone === 'error'}
                <span class="shrink-0 font-semibold">!</span>
              {:else}
                <span class="shrink-0 font-semibold">i</span>
              {/if}
              <div class="min-w-0">
                <span class="font-medium">{banner.message}</span>
                {#if banner.detail}
                  <span class="ml-1.5 opacity-85">{banner.detail}</span>
                {/if}
              </div>
            </div>
            {#if banner.dismissible !== false && onDismissBanner}
              <button
                type="button"
                onclick={onDismissBanner}
                class="shrink-0 rounded px-1.5 py-0.5 text-[11px] font-medium opacity-80 transition hover:bg-black/5 hover:opacity-100 dark:hover:bg-white/10"
              >
                Dismiss
              </button>
            {/if}
          </div>
        </div>
      {/if}

      <div class="thin-scroll flex-1 overflow-y-auto {bodyClass}">
        {#if children}
          {@render children()}
        {/if}
      </div>

      {#if footer}
        <div class="shrink-0 border-t border-slate-200 bg-slate-50/90 px-5 py-2.5 dark:border-slate-800 dark:bg-slate-950/80">
          {@render footer()}
        </div>
      {/if}
    </div>
  </div>
{/if}
