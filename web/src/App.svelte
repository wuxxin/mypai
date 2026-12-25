<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import AttentionView from './components/AttentionView.svelte';
  import BoardView from './components/BoardView.svelte';
  import ChatView from './components/ChatView.svelte';
  import HeaderBar from './components/HeaderBar.svelte';
  import HostDrawer from './components/HostDrawer.svelte';
  import PimView from './components/PimView.svelte';
  import PlanPreviewModal from './components/PlanPreviewModal.svelte';
  import SessionsView from './components/SessionsView.svelte';
  import ToastContainer from './components/ToastContainer.svelte';
  import { clockStore } from './lib/clock.svelte';
  import { appStore } from './lib/store.svelte';

  let stopClock: (() => void) | null = null;
  const isChatFullscreen = $derived(appStore.activeView === 'chat' && appStore.chatFullscreen);

  onMount(() => {
    stopClock = clockStore.start();
    void appStore.bootstrap();
  });

  onDestroy(() => {
    stopClock?.();
    stopClock = null;
    appStore.dispose();
  });
</script>

{#if appStore.bootstrapping}
  <main class="flex min-h-screen items-center justify-center bg-slate-50 p-6 text-slate-900 dark:bg-slate-950 dark:text-slate-100">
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
  <main class="flex min-h-screen items-center justify-center bg-slate-50 p-6 text-slate-900 dark:bg-slate-950 dark:text-slate-100">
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
  <div
    class="bg-slate-50 text-slate-900 dark:bg-slate-950 dark:text-slate-100 {isChatFullscreen
      ? 'h-[100dvh] overflow-hidden'
      : 'min-h-screen'}"
  >
    {#if !isChatFullscreen}
      <HeaderBar />
    {/if}

    <main
      class={isChatFullscreen
        ? 'h-[100dvh] w-full overflow-hidden p-0'
        : 'mx-auto max-w-[1600px] px-3 py-4 sm:px-5 sm:py-5'}
    >
      {#if appStore.activeView === 'attention'}
        <AttentionView />
      {:else if appStore.activeView === 'board'}
        <BoardView />
      {:else if appStore.activeView === 'chat'}
        <ChatView />
      {:else if appStore.activeView === 'pim'}
        <PimView />
      {:else if appStore.activeView === 'sessions'}
        <SessionsView />
      {/if}
    </main>

    {#if !isChatFullscreen}
      <HostDrawer />
      <PlanPreviewModal />
    {/if}
    <ToastContainer />
  </div>
{/if}
