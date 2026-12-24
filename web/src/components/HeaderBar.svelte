<script lang="ts">
  import { appStore } from '../lib/store.svelte';
  import { deriveSessionsPillState } from '../lib/telemetry';
  import { themeStore, type ColorSchemePreference } from '../lib/theme.svelte';
  import type { RoutingMode } from '../lib/types';

  const themeOptions: Array<{ key: ColorSchemePreference; label: string }> = [
    { key: 'system', label: 'Auto' },
    { key: 'light', label: 'Light' },
    { key: 'dark', label: 'Dark' },
  ];

  const routingOptions: Array<{ key: RoutingMode; label: string; desc: string }> = [
    {
      key: 'auto',
      label: 'Auto',
      desc: 'Sticky desktop/Signal presence & silent hours',
    },
    {
      key: 'desktop',
      label: 'Desktop',
      desc: 'Force GNOME notifications & GTK4 Attention',
    },
    {
      key: 'mobile',
      label: 'Mobile',
      desc: 'Force normal alerts directly to Signal',
    },
    {
      key: 'dnd',
      label: 'DND',
      desc: 'Suppress normal alerts; urgent rules preserved',
    },
  ];

  let routingOpen = $state<boolean>(false);
  let routingWrapEl = $state<HTMLDivElement | null>(null);

  const activeRuns = $derived(appStore.activeRuns);
  const sessionsPill = $derived(deriveSessionsPillState(appStore.overview));
  const hostHealth = $derived(appStore.hostHealth);
  const routingMode = $derived(appStore.routingMode);

  const effectiveAutoChannel = $derived(
    appStore.overview?.presence?.preferred_channel === 'messenger' ? 'Mobile' : 'Desktop',
  );

  const routingPillLabel = $derived.by(() => {
    if (routingMode === 'auto') return `Auto · ${effectiveAutoChannel}`;
    if (routingMode === 'desktop') return 'Desktop';
    if (routingMode === 'mobile') return 'Mobile';
    return 'DND';
  });

  const sessionsBallClass = $derived.by(() => {
    if (sessionsPill.tone === 'green') {
      return 'animate-pulse bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.75)]';
    }
    if (sessionsPill.tone === 'orange') {
      return 'animate-pulse bg-amber-400 shadow-[0_0_8px_rgba(251,191,36,0.75)]';
    }
    if (sessionsPill.tone === 'red') {
      return 'animate-pulse bg-rose-500 shadow-[0_0_8px_rgba(244,63,94,0.75)]';
    }
    return 'bg-slate-400 dark:bg-slate-500';
  });

  const sessionsPillToneClass = $derived.by(() => {
    if (appStore.activeView === 'sessions') {
      return 'border-sky-500/60 bg-sky-500/15 text-sky-700 ring-1 ring-sky-400/40 dark:bg-sky-500/20 dark:text-sky-200';
    }
    if (sessionsPill.tone === 'green') {
      return 'border-emerald-500/60 bg-emerald-500/15 text-emerald-700 ring-1 ring-emerald-400/40 shadow-[0_0_12px_rgba(16,185,129,0.28)] hover:bg-emerald-500/25 dark:bg-emerald-500/20 dark:text-emerald-300';
    }
    if (sessionsPill.tone === 'orange') {
      return 'border-amber-500/60 bg-amber-500/15 text-amber-800 ring-1 ring-amber-400/40 hover:bg-amber-500/25 dark:bg-amber-500/20 dark:text-amber-200';
    }
    if (sessionsPill.tone === 'red') {
      return 'border-rose-500/60 bg-rose-500/15 text-rose-700 ring-1 ring-rose-400/40 hover:bg-rose-500/25 dark:bg-rose-500/20 dark:text-rose-200';
    }
    return 'border-slate-300 bg-white text-slate-700 hover:border-slate-400 hover:bg-slate-100 dark:border-slate-700/80 dark:bg-slate-900 dark:text-slate-300 dark:hover:border-slate-600 dark:hover:text-white';
  });

  const isInboxActive = $derived(appStore.activeView === 'attention');

  function themeTooltip(key: ColorSchemePreference): string {
    if (key === 'system') {
      return `System theme (Auto — currently ${themeStore.systemDark ? 'dark' : 'light'})`;
    }
    return key === 'light' ? 'Light theme' : 'Dark theme';
  }

  function selectRouting(mode: RoutingMode): void {
    routingOpen = false;
    void appStore.updateRoutingMode(mode);
  }

  function handleWindowClick(ev: MouseEvent): void {
    if (!routingOpen || !routingWrapEl) return;
    if (!routingWrapEl.contains(ev.target as Node)) {
      routingOpen = false;
    }
  }

  function handleWindowKeydown(ev: KeyboardEvent): void {
    if (ev.key === 'Escape' && routingOpen) {
      routingOpen = false;
    }
  }
</script>

<svelte:window onclick={handleWindowClick} onkeydown={handleWindowKeydown} />

<header
  class="sticky top-0 z-30 border-b border-slate-200/90 bg-white/90 backdrop-blur-md dark:border-slate-800/90 dark:bg-slate-950/90"
>
  <div class="mx-auto flex max-w-[1600px] flex-wrap items-center justify-between gap-2 px-3 py-2 sm:px-4 lg:flex-nowrap">
    <!-- Left: Logo + MyPAI + SSE dot + 1-click Sessions pill -->
    <div class="flex shrink-0 items-center gap-2">
      <a
        href="#/attention"
        onclick={(e) => {
          e.preventDefault();
          appStore.navigate('attention');
        }}
        class="flex items-center gap-2 rounded-lg px-1.5 py-1 text-slate-900 transition hover:bg-slate-100 dark:text-slate-100 dark:hover:bg-slate-800/70"
      >
        <span
          class="flex h-7 w-7 items-center justify-center rounded-lg bg-gradient-to-br from-sky-500 to-indigo-600 text-xs font-bold tracking-tight text-white shadow-sm"
        >
          MP
        </span>
        <span class="hidden text-sm font-semibold tracking-tight sm:inline">MyPAI</span>
      </a>

      <span
        class="inline-flex h-2 w-2 rounded-full {appStore.sseStatus === 'live'
          ? 'bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.75)]'
          : appStore.sseStatus === 'reconnecting'
            ? 'animate-pulse bg-amber-400'
            : 'bg-slate-400 dark:bg-slate-500'}"
        title={appStore.lastEventTs
          ? `SSE ${appStore.sseStatus} · last event: ${appStore.lastEventTs}`
          : `SSE ${appStore.sseStatus}`}
        aria-label={`SSE status: ${appStore.sseStatus}`}
      ></span>

      <a
        href="#/sessions"
        aria-current={appStore.activeView === 'sessions' ? 'page' : undefined}
        onclick={(e) => {
          e.preventDefault();
          appStore.navigate('sessions');
        }}
        title={`Sessions: ${sessionsPill.total} · Running: ${sessionsPill.running} · Waiting on input: ${sessionsPill.waiting} · Board in-flight: ${activeRuns.active_board_cards}`}
        class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-semibold transition {sessionsPillToneClass}"
      >
        <span>Sessions: {sessionsPill.total}</span>
        <span class="opacity-45" aria-hidden="true">|</span>
        <span class="h-2 w-2 shrink-0 rounded-full {sessionsBallClass}"></span>
        <span class="font-medium opacity-90">{sessionsPill.detail}</span>
      </a>
    </div>

    <!-- Center: 4 core views with split Inbox counters -->
    <nav
      aria-label="Primary views"
      class="order-3 flex w-full items-center justify-center gap-1 overflow-x-auto pb-0.5 lg:order-2 lg:w-auto lg:pb-0"
    >
      <!-- Unified Inbox split counters: Attention [N] · News [M] -->
      <div
        class="inline-flex shrink-0 items-center rounded-lg border px-1 py-0.5 transition {isInboxActive
          ? 'border-sky-500/50 bg-sky-500/10 ring-1 ring-inset ring-sky-500/30 dark:border-sky-400/50 dark:bg-sky-500/15 dark:ring-sky-400/30'
          : 'border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-900/70'}"
      >
        <button
          type="button"
          onclick={() => appStore.navigateToInboxSection('actionable')}
          aria-current={isInboxActive ? 'page' : undefined}
          class="inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-xs font-medium transition {isInboxActive
            ? 'text-sky-700 hover:bg-sky-500/10 dark:text-sky-200 dark:hover:bg-sky-400/10'
            : 'text-slate-600 hover:bg-slate-200/60 hover:text-slate-900 dark:text-slate-300 dark:hover:bg-slate-800 dark:hover:text-white'}"
        >
          <span>Attention</span>
          {#if appStore.attentionCount > 0}
            <span
              class="rounded-full px-1.5 py-0.2 text-[10px] font-semibold {appStore.urgentAttentionCount >
              0
                ? 'bg-rose-500/20 text-rose-700 ring-1 ring-rose-500/40 dark:bg-rose-500/25 dark:text-rose-200'
                : 'bg-sky-500/15 text-sky-700 dark:bg-sky-500/25 dark:text-sky-200'}"
            >
              {appStore.attentionCount}
            </span>
          {/if}
        </button>

        <span class="px-0.5 text-[10px] text-slate-300 dark:text-slate-700" aria-hidden="true">·</span>

        <button
          type="button"
          onclick={() => appStore.navigateToInboxSection('news')}
          class="inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-xs font-medium transition {isInboxActive
            ? 'text-sky-700 hover:bg-sky-500/10 dark:text-sky-200 dark:hover:bg-sky-400/10'
            : 'text-slate-600 hover:bg-slate-200/60 hover:text-slate-900 dark:text-slate-300 dark:hover:bg-slate-800 dark:hover:text-white'}"
        >
          <span>News</span>
          {#if appStore.unreadInformsCount > 0}
            <span
              class="rounded-full bg-sky-500/15 px-1.5 py-0.2 text-[10px] font-semibold text-sky-700 dark:bg-sky-500/25 dark:text-sky-200"
            >
              {appStore.unreadInformsCount}
            </span>
          {/if}
        </button>
      </div>

      <a
        href="#/board"
        aria-current={appStore.activeView === 'board' ? 'page' : undefined}
        onclick={(e) => {
          e.preventDefault();
          appStore.navigate('board');
        }}
        class="inline-flex shrink-0 items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium transition {appStore.activeView ===
        'board'
          ? 'bg-sky-500/15 text-sky-700 ring-1 ring-inset ring-sky-500/40 dark:bg-sky-500/20 dark:text-sky-200 dark:ring-sky-400/40'
          : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800/70 dark:hover:text-slate-200'}"
      >
        <span>Work Board</span>
        {#if appStore.boardAttentionCount > 0}
          <span
            class="rounded-full px-1.5 py-0.2 text-[10px] font-semibold {appStore.activeView ===
            'board'
              ? 'bg-sky-500/20 text-sky-800 dark:bg-sky-400/25 dark:text-sky-100'
              : 'bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
          >
            {appStore.boardAttentionCount}
          </span>
        {/if}
      </a>

      <a
        href="#/chat"
        aria-current={appStore.activeView === 'chat' ? 'page' : undefined}
        onclick={(e) => {
          e.preventDefault();
          appStore.navigate('chat');
        }}
        class="inline-flex shrink-0 items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium transition {appStore.activeView ===
        'chat'
          ? 'bg-sky-500/15 text-sky-700 ring-1 ring-inset ring-sky-500/40 dark:bg-sky-500/20 dark:text-sky-200 dark:ring-sky-400/40'
          : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800/70 dark:hover:text-slate-200'}"
      >
        <span>Chat</span>
        {#if appStore.chatUnreadCount > 0}
          <span
            class="rounded-full px-1.5 py-0.2 text-[10px] font-semibold {appStore.activeView ===
            'chat'
              ? 'bg-sky-500/20 text-sky-800 dark:bg-sky-400/25 dark:text-sky-100'
              : 'bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
          >
            {appStore.chatUnreadCount}
          </span>
        {/if}
      </a>

      <a
        href="#/pim"
        aria-current={appStore.activeView === 'pim' ? 'page' : undefined}
        onclick={(e) => {
          e.preventDefault();
          appStore.navigate('pim');
        }}
        class="inline-flex shrink-0 items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium transition {appStore.activeView ===
        'pim'
          ? 'bg-sky-500/15 text-sky-700 ring-1 ring-inset ring-sky-500/40 dark:bg-sky-500/20 dark:text-sky-200 dark:ring-sky-400/40'
          : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800/70 dark:hover:text-slate-200'}"
      >
        <span>PIM</span>
        {#if appStore.pimUnreadCount > 0}
          <span
            class="rounded-full px-1.5 py-0.2 text-[10px] font-semibold {appStore.activeView ===
            'pim'
              ? 'bg-sky-500/20 text-sky-800 dark:bg-sky-400/25 dark:text-sky-100'
              : 'bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
          >
            {appStore.pimUnreadCount}
          </span>
        {/if}
      </a>
    </nav>

    <!-- Right: Conditional Call/Meeting pills, 4-mode routing popover, theme icons, single Host pill -->
    <div class="order-2 flex shrink-0 items-center gap-1.5 lg:order-3">
      {#if appStore.isInCall}
        <span
          class="inline-flex items-center gap-1 rounded-full border border-rose-500/45 bg-rose-500/15 px-2.5 py-1 text-[11px] font-semibold text-rose-700 dark:text-rose-200"
          title="Active phone call detected via GSConnect"
        >
          <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-rose-500 dark:bg-rose-400"></span>
          <span>In Call</span>
        </span>
      {/if}

      {#if appStore.isInMeeting}
        <span
          class="inline-flex items-center gap-1 rounded-full border border-amber-500/45 bg-amber-500/15 px-2.5 py-1 text-[11px] font-semibold text-amber-800 dark:text-amber-200"
          title="Active calendar meeting (soft quiet presence)"
        >
          <span class="h-1.5 w-1.5 rounded-full bg-amber-500 dark:bg-amber-400"></span>
          <span>In Meeting</span>
        </span>
      {/if}

      <!-- 4-Mode Routing Switcher Pill + Popover -->
      <div class="relative" bind:this={routingWrapEl}>
        <button
          type="button"
          onclick={() => (routingOpen = !routingOpen)}
          aria-expanded={routingOpen}
          aria-haspopup="menu"
          title="Notification routing mode (Auto / Desktop / Mobile / DND)"
          class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-medium transition {routingMode ===
          'dnd'
            ? 'border-amber-500/50 bg-amber-500/15 text-amber-900 hover:bg-amber-500/25 dark:text-amber-200'
            : routingMode === 'mobile'
              ? 'border-sky-500/50 bg-sky-500/15 text-sky-800 hover:bg-sky-500/25 dark:text-sky-200'
              : 'border-slate-300 bg-white text-slate-700 hover:border-slate-400 hover:text-slate-950 dark:border-slate-700/80 dark:bg-slate-900 dark:text-slate-200 dark:hover:border-slate-600 dark:hover:text-white'}"
        >
          <span
            class="h-1.5 w-1.5 rounded-full {routingMode === 'dnd'
              ? 'bg-amber-500 dark:bg-amber-400'
              : routingMode === 'mobile'
                ? 'bg-sky-500 dark:bg-sky-400'
                : 'bg-emerald-400'}"
          ></span>
          <span>{routingPillLabel}</span>
          <span class="text-[9px] opacity-70" aria-hidden="true">▾</span>
        </button>

        {#if routingOpen}
          <div
            role="menu"
            aria-label="Routing mode options"
            class="absolute right-0 z-50 mt-1.5 w-72 overflow-hidden rounded-xl border border-slate-200 bg-white p-1.5 shadow-xl dark:border-slate-700/90 dark:bg-slate-900"
          >
            <div class="px-2.5 py-1 text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
              Routing Mode
            </div>
            {#each routingOptions as opt (opt.key)}
              <button
                type="button"
                role="menuitemradio"
                aria-checked={routingMode === opt.key}
                onclick={() => selectRouting(opt.key)}
                class="flex w-full items-start justify-between gap-2 rounded-lg px-2.5 py-2 text-left transition {routingMode ===
                opt.key
                  ? opt.key === 'dnd'
                    ? 'bg-amber-500/15 ring-1 ring-inset ring-amber-500/40 dark:bg-amber-500/20'
                    : 'bg-sky-500/15 ring-1 ring-inset ring-sky-500/40 dark:bg-sky-500/20'
                  : 'hover:bg-slate-100 dark:hover:bg-slate-800/70'}"
              >
                <div class="flex min-w-0 items-start gap-2">
                  <span
                    class="mt-1.5 h-2 w-2 shrink-0 rounded-full {routingMode === opt.key
                      ? opt.key === 'dnd'
                        ? 'bg-amber-500 dark:bg-amber-400'
                        : opt.key === 'mobile'
                          ? 'bg-sky-500 dark:bg-sky-400'
                          : 'bg-emerald-400'
                      : 'bg-slate-300 dark:bg-slate-600'}"
                  ></span>
                  <div class="min-w-0">
                    <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">
                      {opt.key === 'auto' ? `Auto (currently ${effectiveAutoChannel})` : opt.label}
                    </div>
                    <div class="text-[11px] text-slate-600 dark:text-slate-400">{opt.desc}</div>
                  </div>
                </div>
                {#if routingMode === opt.key}
                  <span class="mt-0.5 text-xs font-bold text-sky-700 dark:text-sky-300">✓</span>
                {/if}
              </button>
            {/each}
          </div>
        {/if}
      </div>

      <!-- Compact 3-State Color-Scheme Switcher: Auto | Light | Dark -->
      <div
        role="group"
        aria-label="Color scheme"
        class="inline-flex items-center rounded-lg border border-slate-300 bg-slate-100 p-0.5 dark:border-slate-700/90 dark:bg-slate-900"
      >
        {#each themeOptions as opt (opt.key)}
          <button
            type="button"
            onclick={() => themeStore.setPreference(opt.key)}
            aria-pressed={themeStore.preference === opt.key}
            aria-label={themeTooltip(opt.key)}
            title={themeTooltip(opt.key)}
            class="inline-flex h-6 w-6 items-center justify-center rounded-md text-[11px] font-semibold transition {themeStore.preference ===
            opt.key
              ? 'bg-white text-sky-700 shadow-xs ring-1 ring-slate-200 dark:bg-slate-800 dark:text-sky-200 dark:ring-slate-700'
              : 'text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            {#if opt.key === 'system'}
              <span>A</span>
            {:else if opt.key === 'light'}
              <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <circle cx="12" cy="12" r="4" />
                <path d="M12 2v2" />
                <path d="M12 20v2" />
                <path d="m4.93 4.93 1.41 1.41" />
                <path d="m17.66 17.66 1.41 1.41" />
                <path d="M2 12h2" />
                <path d="M20 12h2" />
                <path d="m6.34 17.66-1.41 1.41" />
                <path d="m19.07 4.93-1.41 1.41" />
              </svg>
            {:else}
              <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z" />
              </svg>
            {/if}
          </button>
        {/each}
      </div>

      <!-- Consolidated Host Status Button (retires 4 separate GW / LLM / Sig / Mob pills) -->
      <button
        type="button"
        onclick={() => (appStore.drawerOpen ? appStore.closeDrawer() : appStore.openDrawer('inference'))}
        aria-expanded={appStore.drawerOpen}
        aria-controls="host-drawer"
        title={hostHealth.summaryTooltip}
        class="inline-flex min-h-[28px] items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-semibold transition {hostHealth.healthy
          ? appStore.drawerOpen
            ? 'border-sky-500/60 bg-sky-500/15 text-sky-700 dark:bg-sky-500/20 dark:text-sky-100'
            : 'border-emerald-500/40 bg-emerald-500/10 text-emerald-800 hover:bg-emerald-500/20 dark:border-emerald-500/40 dark:bg-emerald-500/15 dark:text-emerald-200'
          : 'border-rose-500/60 bg-rose-500/15 text-rose-700 ring-1 ring-rose-500/30 hover:bg-rose-500/25 dark:border-rose-400/60 dark:bg-rose-500/20 dark:text-rose-200'}"
      >
        {#if hostHealth.healthy}
          <span class="h-2 w-2 rounded-full bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.65)]"></span>
        {/if}
        <span>Host</span>
        {#if !hostHealth.healthy}
          <span
            class="rounded-full bg-rose-600 px-1.5 py-0.2 text-[10px] font-bold text-white dark:bg-rose-500"
          >
            {hostHealth.failingCount}
          </span>
        {/if}
      </button>
    </div>
  </div>
</header>
