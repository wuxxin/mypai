<script lang="ts">
  import { onDestroy, onMount, type Component } from 'svelte';
  import BoardView from './components/BoardView.svelte';
  import BottomDock from './components/BottomDock.svelte';
  import ChatView from './components/ChatView.svelte';
  import HostPanel from './components/HostPanel.svelte';
  import HotkeysModal from './components/HotkeysModal.svelte';
  import PimView from './components/PimView.svelte';
  import SessionsView from './components/SessionsView.svelte';
  import ToastContainer from './components/ToastContainer.svelte';
  import { clockStore } from './lib/clock.svelte';
  import {
    isEditableEventTarget,
    resolveAltRowJump,
    resolveAltShiftHorizontalDelta,
    resolveAltShiftRowJump,
    resolveAltShiftVerticalDelta,
    resolveFunctionKeyRowJump,
  } from './lib/hotkeys';
  import { isWideViewport } from './lib/router';
  import { rowTrackTransform, spatialRowIndex } from './lib/spatial';
  import { appStore } from './lib/store.svelte';
  import { themeStore } from './lib/theme.svelte';
  import type { DiscussItemContext } from './lib/types';

  interface ShellViewProps {
    wide?: boolean;
    halfPane?: 'left' | 'right';
    onHalfPaneChange?: (pane: 'left' | 'right') => void;
    inspectorFullscreen?: boolean;
    onInspectorFullscreenChange?: (open: boolean) => void;
    onDiscussItem?: (ctx: DiscussItemContext) => void;
  }

  interface PimShellViewProps extends ShellViewProps {
    bioFocused?: boolean;
  }

  const BoardPane = BoardView as unknown as Component<ShellViewProps>;
  const PimPane = PimView as unknown as Component<PimShellViewProps>;
  const SessionsPane = SessionsView as unknown as Component<ShellViewProps>;

  let stopClock: (() => void) | null = null;
  let resizeListener: (() => void) | null = null;
  let mainViewportEl = $state<HTMLElement | null>(null);

  const trackTransform = $derived(rowTrackTransform(appStore.activeView));
  const activeRowIdx = $derived(spatialRowIndex(appStore.activeView));

  $effect(() => {
    void appStore.activeView;
    if (mainViewportEl && (mainViewportEl.scrollTop !== 0 || mainViewportEl.scrollLeft !== 0)) {
      mainViewportEl.scrollTop = 0;
      mainViewportEl.scrollLeft = 0;
    }
  });

  function syncViewport(): void {
    if (typeof window === 'undefined') return;
    appStore.setIsWide(isWideViewport(window.innerWidth, window.innerHeight));
  }

  function handleDiscussItem(ctx: DiscussItemContext): void {
    appStore.discussItem(ctx);
  }

  function handleGlobalKeydown(ev: KeyboardEvent): void {
    if (ev.isComposing) return;

    const editable = isEditableEventTarget(ev.target);

    // F1–F5 everywhere (Console + WebUI, even inside <input>/<textarea>)
    const fJump = resolveFunctionKeyRowJump(ev);
    if (fJump) {
      ev.preventDefault();
      appStore.navigate(fJump);
      return;
    }

    // Alt+1..5 inside standalone Console (?surface=console, works inside inputs)
    const altJump = resolveAltRowJump(ev, appStore.isDropdownSurface);
    if (altJump) {
      ev.preventDefault();
      appStore.navigate(altJump);
      return;
    }

    // Alt+Shift+1..5: direct row jump (1=Chat, 2=Board, 3=PIM, 4=Sessions, 5=Host)
    const rowJump = resolveAltShiftRowJump(ev);
    if (rowJump) {
      ev.preventDefault();
      appStore.navigate(rowJump);
      return;
    }

    // Alt+Shift+W/S or Alt+Shift+Up/Down: vertical row slide
    const vDelta = resolveAltShiftVerticalDelta(ev);
    if (vDelta !== null) {
      ev.preventDefault();
      appStore.stepSpatialRow(vDelta);
      return;
    }

    // Alt+Shift+A/D or Alt+Shift+Left/Right: horizontal depth / focus slide
    const hDelta = resolveAltShiftHorizontalDelta(ev);
    if (hDelta !== null) {
      ev.preventDefault();
      appStore.stepSpatialDepth(hDelta);
      return;
    }

    // Ctrl + / - / 0: Console font size scaling (works everywhere, including inside inputs)
    if (ev.ctrlKey && !ev.altKey && !ev.metaKey) {
      if (ev.key === '+' || ev.key === '=' || ev.code === 'NumpadAdd') {
        ev.preventDefault();
        themeStore.stepFontScale(1);
        return;
      }
      if (ev.key === '-' || ev.code === 'NumpadSubtract') {
        ev.preventDefault();
        themeStore.stepFontScale(-1);
        return;
      }
      if (ev.key === '0' || ev.code === 'Numpad0') {
        ev.preventDefault();
        themeStore.resetFontScale();
        return;
      }
    }

    // Alt+Shift+F: Half <-> Full toggle (works even inside inputs)
    if (ev.altKey && ev.shiftKey && !ev.ctrlKey && !ev.metaKey) {
      const k = ev.key.toLowerCase();
      if (ev.code === 'KeyF' || k === 'f') {
        ev.preventDefault();
        appStore.toggleConsoleMode();
        return;
      }
      if (ev.code === 'KeyH' || k === 'h') {
        ev.preventDefault();
        appStore.toggleFocusHalo();
        return;
      }
    }

    // Global layered Esc: Hotkeys modal -> Host drawer -> Inspector Fullscreen -> Right half pane
    if (ev.key === 'Escape') {
      if (appStore.hotkeysModalOpen) {
        ev.preventDefault();
        appStore.closeHotkeysModal();
        return;
      }
      if (appStore.drawerOpen) {
        ev.preventDefault();
        appStore.closeHostPanel();
        return;
      }
      if (appStore.inspectorFullscreen) {
        ev.preventDefault();
        appStore.setInspectorFullscreen(false);
        return;
      }
      if (appStore.activeDepth > 0 && appStore.activeView !== 'chat') {
        ev.preventDefault();
        appStore.stepSpatialDepth(-1);
        return;
      }
      return;
    }

    // Single-key conflict-free shortcuts (only outside editable text inputs & modals)
    if (editable || ev.altKey || ev.ctrlKey || ev.metaKey || appStore.hotkeysModalOpen) {
      return;
    }

    if (ev.key === '?') {
      ev.preventDefault();
      appStore.openHotkeysModal();
      return;
    }

    const k = ev.key.toLowerCase();
    if (k === 'f' && !ev.shiftKey) {
      ev.preventDefault();
      appStore.toggleConsoleMode();
      return;
    }

    if (k === 'i' && !ev.shiftKey) {
      ev.preventDefault();
      appStore.focusChatComposer();
      return;
    }

    if (ev.key === 'Tab' && !ev.shiftKey && appStore.isWide && appStore.activeView !== 'host') {
      const tag = (ev.target as HTMLElement | null)?.tagName;
      if (tag === 'BODY' || tag === 'MAIN' || tag === 'DIV' || tag === 'SECTION') {
        ev.preventDefault();
        appStore.setHalfPane(appStore.halfPane === 'left' ? 'right' : 'left');
      }
    }
  }

  function handleDropdownExternalLinkClick(ev: MouseEvent): void {
    if (!appStore.isDropdownSurface || typeof window === 'undefined') return;
    if (ev.defaultPrevented || ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) {
      return;
    }
    const target = ev.target;
    if (!(target instanceof Element)) return;
    const anchor = target.closest('a[href]');
    if (!(anchor instanceof HTMLAnchorElement)) return;
    const hrefAttr = (anchor.getAttribute('href') || '').trim();
    if (!hrefAttr || hrefAttr.startsWith('#')) return;
    const opensNewTab = (anchor.getAttribute('target') || '').trim().toLowerCase() === '_blank';
    const resolved = anchor.href;
    const isExternalOrigin =
      Boolean(resolved) &&
      (resolved.startsWith('http://') || resolved.startsWith('https://')) &&
      new URL(resolved).origin !== window.location.origin;
    if (!opensNewTab && !isExternalOrigin) return;

    const webkitHandlers = (
      window as Window & {
        webkit?: {
          messageHandlers?: {
            mypaiConsole?: { postMessage: (payload: Record<string, string>) => void };
          };
        };
      }
    ).webkit?.messageHandlers;
    if (!webkitHandlers?.mypaiConsole) return;
    ev.preventDefault();
    webkitHandlers.mypaiConsole.postMessage({ action: 'open_external', url: resolved });
  }

  onMount(() => {
    syncViewport();
    resizeListener = () => syncViewport();
    window.addEventListener('resize', resizeListener);
    stopClock = clockStore.start();
    void appStore.bootstrap();
  });

  onDestroy(() => {
    if (typeof window !== 'undefined' && resizeListener) {
      window.removeEventListener('resize', resizeListener);
      resizeListener = null;
    }
    stopClock?.();
    stopClock = null;
    appStore.dispose();
  });
</script>

<svelte:window onkeydown={handleGlobalKeydown} onclick={handleDropdownExternalLinkClick} />

{#if appStore.bootstrapping}
  <main class="flex h-[100dvh] items-center justify-center bg-slate-50 p-6 text-slate-900 dark:bg-slate-950 dark:text-slate-100">
    <div class="flex flex-col items-center gap-3 text-center">
      <span
        class="flex h-10 w-10 items-center justify-center rounded-xl bg-gradient-to-br from-sky-500 to-indigo-600 text-sm font-bold text-white shadow-lg"
      >
        MP
      </span>
      <p class="text-sm font-medium text-slate-600 dark:text-slate-300">Connecting to MyPAI Control Plane…</p>
    </div>
  </main>
{:else if appStore.bootError}
  <main class="flex h-[100dvh] items-center justify-center bg-slate-50 p-6 text-slate-900 dark:bg-slate-950 dark:text-slate-100">
    <div class="max-w-md rounded-xl border border-rose-500/40 bg-white p-6 text-center shadow-lg dark:bg-slate-900">
      <h1 class="text-base font-semibold text-rose-700 dark:text-rose-200">Session Bootstrap Failed</h1>
      <p class="mt-2 text-xs text-slate-600 dark:text-slate-400">{appStore.bootError}</p>
      <div class="mt-4 flex justify-center gap-2">
        <button
          type="button"
          onclick={() => void appStore.bootstrap()}
          class="rounded-lg bg-sky-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-sky-500"
        >
          Retry
        </button>
        <a
          href="/ui/login"
          class="rounded-lg border border-slate-300 px-3.5 py-1.5 text-xs text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
        >
          Sign In
        </a>
      </div>
    </div>
  </main>
{:else}
  <!-- Zero-top-chrome 100dvh 2D Spatial Slide Console (Half 50% <-> Full 100%) -->
  <div
    data-surface={appStore.isDropdownSurface ? 'dropdown' : 'browser'}
    data-viewport={appStore.isWide ? 'wide' : 'half'}
    data-console-mode={appStore.consoleMode}
    data-focus-halo={appStore.focusHaloEnabled ? 'on' : 'off'}
    data-spatial-row={appStore.activeView}
    data-spatial-row-index={activeRowIdx}
    data-spatial-depth={appStore.activeDepth}
    class="flex h-[100dvh] w-full flex-col overflow-hidden bg-[var(--surface-canvas)] text-[var(--text-primary)]"
  >
    <main
      bind:this={mainViewportEl}
      class="relative min-h-0 flex-1 overflow-clip"
    >
      <!-- Pre-rendered 5-Row Vertical Slide Track (GPU translate3d, <16ms switch) -->
      <div
        data-testid="spatial-row-track"
        class="mypai-spatial-track"
        style={`transform: ${trackTransform};`}
      >
        <!-- Row 1 (index 0, HOME): Chat -->
        <div
          class="mypai-spatial-row p-2"
          data-row-view="chat"
          aria-hidden={appStore.activeView !== 'chat'}
          inert={appStore.activeView !== 'chat'}
        >
          <ChatView wide={appStore.isWide} />
        </div>

        <!-- Row 2 (index 1): Board -->
        <div
          class="mypai-spatial-row p-2"
          data-row-view="board"
          aria-hidden={appStore.activeView !== 'board'}
          inert={appStore.activeView !== 'board'}
        >
          <BoardPane
            wide={appStore.isWide}
            halfPane={appStore.halfPane}
            onHalfPaneChange={(p) => appStore.setHalfPane(p)}
            inspectorFullscreen={appStore.inspectorFullscreen}
            onInspectorFullscreenChange={(o) => appStore.setInspectorFullscreen(o)}
            onDiscussItem={handleDiscussItem}
          />
        </div>

        <!-- Row 3 (index 2): PIM + BioFeedback -->
        <div
          class="mypai-spatial-row p-2"
          data-row-view="pim"
          aria-hidden={appStore.activeView !== 'pim'}
          inert={appStore.activeView !== 'pim'}
        >
          <PimPane
            wide={appStore.isWide}
            halfPane={appStore.halfPane}
            onHalfPaneChange={(p) => appStore.setHalfPane(p)}
            bioFocused={appStore.bioFocused}
            onDiscussItem={handleDiscussItem}
          />
        </div>

        <!-- Row 4 (index 3): Sessions -->
        <div
          class="mypai-spatial-row p-2"
          data-row-view="sessions"
          aria-hidden={appStore.activeView !== 'sessions'}
          inert={appStore.activeView !== 'sessions'}
        >
          <SessionsPane
            wide={appStore.isWide}
            halfPane={appStore.halfPane}
            onHalfPaneChange={(p) => appStore.setHalfPane(p)}
            inspectorFullscreen={appStore.inspectorFullscreen}
            onInspectorFullscreenChange={(o) => appStore.setInspectorFullscreen(o)}
            onDiscussItem={handleDiscussItem}
          />
        </div>

        <!-- Row 5 (index 4): Host | Presence & Config -->
        <div
          class="mypai-spatial-row p-2"
          data-row-view="host"
          aria-hidden={appStore.activeView !== 'host'}
          inert={appStore.activeView !== 'host'}
        >
          <HostPanel
            inline={true}
            wide={appStore.isWide}
            halfPane={appStore.halfPane}
            onHalfPaneChange={(p) => appStore.setHalfPane(p)}
          />
        </div>
      </div>
    </main>

    <BottomDock />
    <HostPanel wide={appStore.isWide} />
    <HotkeysModal
      open={appStore.hotkeysModalOpen}
      onClose={() => appStore.closeHotkeysModal()}
    />
    <ToastContainer />
  </div>
{/if}
