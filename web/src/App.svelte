<script lang="ts">
  import { onDestroy, onMount, type Component } from 'svelte';
  import BoardView from './components/BoardView.svelte';
  import BottomDock from './components/BottomDock.svelte';
  import ChatView from './components/ChatView.svelte';
  import HostPanel from './components/HostPanel.svelte';
  import PimView from './components/PimView.svelte';
  import SessionsView from './components/SessionsView.svelte';
  import ToastContainer from './components/ToastContainer.svelte';
  import { clockStore } from './lib/clock.svelte';
  import { isWideViewport } from './lib/router';
  import { appStore } from './lib/store.svelte';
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

  // Typed shell bindings match the locked Track 3 <-> Track 4 prop contract while keeping
  // independent worktrees 100% svelte-check clean prior to merge.
  const BoardPane = BoardView as unknown as Component<ShellViewProps>;
  const PimPane = PimView as unknown as Component<PimShellViewProps>;
  const SessionsPane = SessionsView as unknown as Component<ShellViewProps>;

  let stopClock: (() => void) | null = null;
  let resizeListener: (() => void) | null = null;

  function syncViewport(): void {
    if (typeof window === 'undefined') return;
    appStore.setIsWide(isWideViewport(window.innerWidth, window.innerHeight));
  }

  function handleDiscussItem(ctx: DiscussItemContext): void {
    appStore.discussItem(ctx);
  }

  function handleGlobalKeydown(ev: KeyboardEvent): void {
    if (ev.isComposing) return;

    // Alt+Shift+1..4: switch primary views (code-based for German QWERTZ + US parity)
    if (ev.altKey && ev.shiftKey && !ev.ctrlKey && !ev.metaKey) {
      if (ev.code === 'Digit1' || ev.key === '1' || ev.key === '!') {
        ev.preventDefault();
        appStore.navigate('chat');
        return;
      }
      if (ev.code === 'Digit2' || ev.key === '2' || ev.key === '"') {
        ev.preventDefault();
        appStore.navigate('board');
        return;
      }
      if (ev.code === 'Digit3' || ev.key === '3' || ev.key === '§') {
        ev.preventDefault();
        appStore.navigate('pim');
        return;
      }
      if (ev.code === 'Digit4' || ev.key === '4' || ev.key === '$') {
        ev.preventDefault();
        appStore.navigate('sessions');
        return;
      }
    }

    // Alt+R / Alt+F / Alt+S global shell chords
    if (ev.altKey && !ev.shiftKey && !ev.ctrlKey && !ev.metaKey) {
      const k = ev.key.toLowerCase();
      if (k === 'r') {
        ev.preventDefault();
        appStore.toggleHostPanel();
        return;
      }
      if (k === 'f' && (appStore.activeView === 'board' || appStore.activeView === 'sessions')) {
        ev.preventDefault();
        appStore.toggleInspectorFullscreen();
        return;
      }
      if (k === 's') {
        ev.preventDefault();
        appStore.toggleHalfPane();
        return;
      }
    }

    // Global layered Esc: HostPanel -> Inspector Fullscreen -> Half-Screen Right Pane
    if (ev.key === 'Escape') {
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
      if (!appStore.isWide && appStore.activeView !== 'chat' && appStore.halfPane === 'right') {
        ev.preventDefault();
        appStore.setHalfPane('left');
      }
    }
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

<svelte:window onkeydown={handleGlobalKeydown} />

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
  <!-- Zero-top-chrome 100dvh Whole-WebUI 50/50 Shell -->
  <div
    data-surface={appStore.isDropdownSurface ? 'dropdown' : 'browser'}
    data-viewport={appStore.isWide ? 'wide' : 'half'}
    class="flex h-[100dvh] w-full flex-col overflow-hidden bg-slate-50 text-slate-900 dark:bg-slate-950 dark:text-slate-100"
  >
    <main class="min-h-0 flex-1 overflow-hidden p-2.5">
      {#if appStore.activeView === 'chat'}
        <ChatView wide={appStore.isWide} />
      {:else if appStore.activeView === 'board'}
        <BoardPane
          wide={appStore.isWide}
          halfPane={appStore.halfPane}
          onHalfPaneChange={(p) => appStore.setHalfPane(p)}
          inspectorFullscreen={appStore.inspectorFullscreen}
          onInspectorFullscreenChange={(o) => appStore.setInspectorFullscreen(o)}
          onDiscussItem={handleDiscussItem}
        />
      {:else if appStore.activeView === 'pim'}
        <PimPane
          wide={appStore.isWide}
          halfPane={appStore.halfPane}
          onHalfPaneChange={(p) => appStore.setHalfPane(p)}
          bioFocused={appStore.bioFocused}
          onDiscussItem={handleDiscussItem}
        />
      {:else if appStore.activeView === 'sessions'}
        <SessionsPane
          wide={appStore.isWide}
          halfPane={appStore.halfPane}
          onHalfPaneChange={(p) => appStore.setHalfPane(p)}
          inspectorFullscreen={appStore.inspectorFullscreen}
          onInspectorFullscreenChange={(o) => appStore.setInspectorFullscreen(o)}
          onDiscussItem={handleDiscussItem}
        />
      {/if}
    </main>

    <BottomDock />
    <HostPanel wide={appStore.isWide} />
    <ToastContainer />
  </div>
{/if}
