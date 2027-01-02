<script lang="ts">
  import { buildHashRoute } from '../lib/router';
  import { appStore } from '../lib/store.svelte';
  import type { RouteView, RoutingMode } from '../lib/types';
  import MypaiLogo from './MypaiLogo.svelte';

  interface Props {
    activeView?: RouteView;
    isConsole?: boolean;
    openApprovalsCount?: number;
    openAsksCount?: number;
    unreadInformsCount?: number;
    boardAttentionCount?: number;
    pimUnreadCount?: number;
    runningSessionsCount?: number;
    stalledSessionsCount?: number;
    urgentCount?: number;
    streamStatus?: string;
    streamTone?: 'idle' | 'active' | 'warn' | 'bad';
    liveToolCount?: number;
    routingMode?: RoutingMode;
    preferredChannel?: string;
    hostHealthy?: boolean;
    hostFailingCount?: number;
    hostOpen?: boolean;
    sseStatus?: string;
    consoleMode?: 'half' | 'full';
    focusHaloEnabled?: boolean;
  }

  let {
    activeView,
    isConsole,
    openApprovalsCount,
    openAsksCount,
    unreadInformsCount,
    boardAttentionCount,
    pimUnreadCount,
    runningSessionsCount,
    stalledSessionsCount,
    urgentCount,
    streamStatus,
    streamTone,
    liveToolCount,
    routingMode,
    preferredChannel,
    hostHealthy,
    hostFailingCount,
    hostOpen,
    sseStatus,
    consoleMode,
    focusHaloEnabled,
  }: Props = $props();

  const routingOptions: Array<{ key: RoutingMode; label: string; desc: string }> = [
    { key: 'auto', label: 'Auto', desc: 'Sticky desktop/Signal presence & silent hours' },
    { key: 'desktop', label: 'Desktop', desc: 'Prefer GNOME notifications & console' },
    { key: 'mobile', label: 'Mobile', desc: 'Route normal alerts directly to Signal' },
    { key: 'dnd', label: 'DND', desc: 'Suppress normal alerts; urgent rules preserved' },
  ];

  let routingOpen = $state<boolean>(false);
  let routingWrapEl = $state<HTMLDivElement | null>(null);

  const curView = $derived<RouteView>(activeView ?? appStore.activeView);
  const consoleSurface = $derived<boolean>(isConsole ?? appStore.isConsoleSurface);
  const apCount = $derived<number>(openApprovalsCount ?? appStore.openApprovalsCount);
  const akCount = $derived<number>(openAsksCount ?? appStore.openAsksCount);
  const inCount = $derived<number>(unreadInformsCount ?? appStore.unreadInformsCount);
  const boardCount = $derived<number>(boardAttentionCount ?? appStore.boardAttentionCount);
  const pimCount = $derived<number>(pimUnreadCount ?? appStore.pimUnreadCount);
  const runningCount = $derived<number>(runningSessionsCount ?? appStore.activeRuns.total_running);
  const stalledCount = $derived<number>(stalledSessionsCount ?? appStore.stalledSessionsCount);
  const urgent = $derived<number>(urgentCount ?? appStore.urgentAttentionCount);
  const curStreamStatus = $derived<string>(streamStatus ?? appStore.chatStreamStatus);
  const curStreamTone = $derived<'idle' | 'active' | 'warn' | 'bad'>(
    streamTone ?? appStore.chatStreamTone,
  );
  const curToolCount = $derived<number>(
    liveToolCount ?? appStore.chatLiveTrace.tools.filter((t) => t.status === 'running').length,
  );
  const curRoutingMode = $derived<RoutingMode>(routingMode ?? appStore.routingMode);
  const curPreferredChannel = $derived<string>(
    preferredChannel ?? appStore.overview?.presence?.preferred_channel ?? 'desktop',
  );
  const isHostHealthy = $derived<boolean>(hostHealthy ?? appStore.hostHealth.healthy);
  const failingDaemons = $derived<number>(hostFailingCount ?? appStore.hostHealth.failingCount);
  const isHostOpen = $derived<boolean>(hostOpen ?? appStore.drawerOpen);
  const curSseStatus = $derived<string>(sseStatus ?? appStore.sseStatus);
  const curConsoleMode = $derived<'half' | 'full'>(consoleMode ?? appStore.consoleMode);
  const _unusedFocusHaloProp = $derived(focusHaloEnabled);
  $effect(() => {
    void _unusedFocusHaloProp;
  });

  const effectiveAutoShort = $derived(curPreferredChannel === 'messenger' ? 'Mob' : 'Desk');

  const routingLabel = $derived.by(() => {
    if (curRoutingMode === 'auto') return `Auto·${effectiveAutoShort}`;
    if (curRoutingMode === 'desktop') return 'Desktop';
    if (curRoutingMode === 'mobile') return 'Mobile';
    return 'DND';
  });

  interface StatusPillModel {
    tone: 'rose' | 'amber' | 'emerald' | 'sky' | 'dim';
    label: string;
    pulse: boolean;
  }

  const centerStatus = $derived.by<StatusPillModel>(() => {
    if (stalledCount > 0) {
      return {
        tone: 'rose',
        label: `${stalledCount} stalled`,
        pulse: true,
      };
    }
    if (urgent > 0) {
      return {
        tone: 'rose',
        label: `${urgent} urgent`,
        pulse: true,
      };
    }
    if (curStreamTone === 'bad') {
      return {
        tone: 'rose',
        label: curStreamStatus || 'Stream error',
        pulse: false,
      };
    }
    const waitingTotal = apCount + akCount;
    if (waitingTotal > 0) {
      return {
        tone: 'amber',
        label: `Waiting on you (${waitingTotal})`,
        pulse: false,
      };
    }
    if (curStreamTone === 'active' || appStore.liveTraceStreaming) {
      if (curToolCount > 0) {
        return {
          tone: 'emerald',
          label: `Thinking · ${curToolCount} tool${curToolCount === 1 ? '' : 's'}`,
          pulse: true,
        };
      }
      return {
        tone: 'emerald',
        label: curStreamStatus && curStreamStatus !== 'Idle' ? curStreamStatus : 'Streaming',
        pulse: true,
      };
    }
    if (runningCount > 0) {
      return {
        tone: 'emerald',
        label: `${runningCount} running`,
        pulse: true,
      };
    }
    if (inCount > 0) {
      return {
        tone: 'sky',
        label: `${inCount} unread`,
        pulse: false,
      };
    }
    return {
      tone: 'dim',
      label: 'Idle',
      pulse: false,
    };
  });

  const pillToneClass = $derived.by(() => {
    switch (centerStatus.tone) {
      case 'rose':
        return 'border-[var(--bad-border)] bg-[var(--bad-surface)] text-[var(--tone-bad)]';
      case 'amber':
        return 'border-[var(--warn-border)] bg-[var(--warn-surface)] text-[var(--tone-warn)]';
      case 'emerald':
        return 'border-[var(--ok-border)] bg-[var(--ok-surface)] text-[var(--tone-ok)]';
      case 'sky':
        return 'border-[var(--accent-border)] bg-[var(--accent-surface)] text-[var(--accent)]';
      default:
        return 'border-[var(--border-hairline)] bg-[var(--surface-elevated)] text-[var(--text-muted)]';
    }
  });

  const pillDotClass = $derived.by(() => {
    switch (centerStatus.tone) {
      case 'rose':
        return 'bg-rose-500';
      case 'amber':
        return 'bg-amber-400';
      case 'emerald':
        return 'bg-emerald-400';
      case 'sky':
        return 'bg-sky-400';
      default:
        return 'bg-slate-400 dark:bg-slate-600';
    }
  });

  function navBtnClass(view: RouteView): string {
    return curView === view
      ? 'border-[var(--accent-border)] bg-[var(--accent-surface)] text-[var(--text-heading)]'
      : 'border-transparent text-[var(--text-muted)] hover:bg-[color-mix(in_oklab,var(--text-primary)_6%,transparent)] hover:text-[var(--text-primary)]';
  }

  function selectRouting(mode: RoutingMode): void {
    routingOpen = false;
    void appStore.updateRoutingMode(mode);
  }

  function openFullBrowser(): void {
    if (typeof window === 'undefined') return;
    const route = `/ui${buildHashRoute(curView)}`;
    const webkitHandlers = (
      window as Window & {
        webkit?: {
          messageHandlers?: {
            mypaiConsole?: { postMessage: (payload: Record<string, string>) => void };
          };
        };
      }
    ).webkit?.messageHandlers;
    if (consoleSurface && webkitHandlers?.mypaiConsole) {
      webkitHandlers.mypaiConsole.postMessage({ action: 'open_full', route });
      return;
    }
    window.open(route, '_blank', 'noopener,noreferrer');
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

<footer
  aria-label="Global navigation dock"
  class="z-30 flex h-[30px] shrink-0 items-center justify-between gap-2 border-t border-[var(--border-hairline)] bg-[var(--surface-panel)] px-2.5 text-[11px] select-none"
>
  <!-- Left: MyPAI small logo + 5 Primary Views (Chat · Board · PIM · Sessions · Host) -->
  <div class="flex min-w-0 items-center gap-1">
    <a
      href="#/chat"
      onclick={(e) => {
        e.preventDefault();
        appStore.navigate('chat');
      }}
      title={appStore.lastEventTs
        ? `MyPAI · SSE ${curSseStatus} · ${appStore.lastEventTs}`
        : `MyPAI · SSE ${curSseStatus}`}
      class="mr-0.5 inline-flex items-center gap-1.5 rounded px-1 py-0.5 font-semibold tracking-tight text-[var(--text-primary)] hover:bg-[color-mix(in_oklab,var(--text-primary)_6%,transparent)]"
    >
      <MypaiLogo size={16} />
      <span
        class="h-1.5 w-1.5 rounded-full {curSseStatus === 'live'
          ? 'bg-emerald-500 dark:bg-emerald-400'
          : curSseStatus === 'reconnecting'
            ? 'animate-pulse bg-amber-500 dark:bg-amber-400'
            : 'bg-slate-400 dark:bg-slate-600'}"
        aria-label={`SSE status: ${curSseStatus}`}
      ></span>
    </a>

    <nav aria-label="Primary spatial rows" class="flex items-center gap-0.5">
      <a
        href="#/chat"
        aria-current={curView === 'chat' ? 'page' : undefined}
        title={consoleSurface ? 'Chat (F1 / Alt+1 / Alt+Shift+1)' : 'Chat (F1 / Alt+Shift+1)'}
        onclick={(e) => {
          e.preventDefault();
          appStore.navigate('chat');
        }}
        class="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-medium transition {navBtnClass('chat')}"
      >
        <span>Chat</span>
      </a>

      <a
        href="#/board"
        aria-current={curView === 'board' ? 'page' : undefined}
        title={consoleSurface ? 'Board (F2 / Alt+2 / Alt+Shift+2)' : 'Board (F2 / Alt+Shift+2)'}
        onclick={(e) => {
          e.preventDefault();
          appStore.navigate('board');
        }}
        class="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-medium transition {navBtnClass('board')}"
      >
        <span>Board</span>
        {#if boardCount > 0}
          <span
            data-badge="board"
            class="rounded-full bg-[var(--warn-surface)] px-1 font-mono text-[9px] font-semibold tabular-nums text-[var(--tone-warn)]"
          >
            {boardCount}
          </span>
        {/if}
      </a>

      <a
        href="#/pim"
        aria-current={curView === 'pim' ? 'page' : undefined}
        title={consoleSurface ? 'PIM + Bio (F3 / Alt+3 / Alt+Shift+3)' : 'PIM + Bio (F3 / Alt+Shift+3)'}
        onclick={(e) => {
          e.preventDefault();
          appStore.navigate('pim');
        }}
        class="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-medium transition {navBtnClass('pim')}"
      >
        <span>PIM</span>
        {#if pimCount > 0}
          <span
            data-badge="pim"
            class="rounded-full bg-[var(--accent-surface)] px-1 font-mono text-[9px] font-semibold tabular-nums text-[var(--accent)]"
          >
            {pimCount}
          </span>
        {/if}
      </a>

      <a
        href="#/sessions"
        aria-current={curView === 'sessions' ? 'page' : undefined}
        title={consoleSurface ? 'Sessions (F4 / Alt+4 / Alt+Shift+4)' : 'Sessions (F4 / Alt+Shift+4)'}
        onclick={(e) => {
          e.preventDefault();
          appStore.navigate('sessions');
        }}
        class="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-medium transition {navBtnClass('sessions')}"
      >
        <span>Sessions</span>
        {#if stalledCount > 0}
          <span
            data-badge="sessions-stalled"
            class="rounded-full bg-[var(--bad-surface)] px-1 font-mono text-[9px] font-semibold tabular-nums text-[var(--tone-bad)]"
          >
            {stalledCount}
          </span>
        {:else if runningCount > 0}
          <span
            data-badge="sessions-running"
            class="rounded-full bg-[var(--ok-surface)] px-1 font-mono text-[9px] font-semibold tabular-nums text-[var(--tone-ok)]"
          >
            {runningCount}
          </span>
        {/if}
      </a>

      <a
        href="#/host"
        aria-current={curView === 'host' ? 'page' : undefined}
        title={consoleSurface ? 'Host & Config (F5 / Alt+5 / Alt+Shift+5)' : 'Host & Config (F5 / Alt+Shift+5)'}
        onclick={(e) => {
          e.preventDefault();
          appStore.navigate('host');
        }}
        class="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-medium transition {navBtnClass('host')}"
      >
        <span>Host</span>
      </a>
    </nav>
  </div>

  <!-- Center: Single Live Status Pill (strictly zero shortcut walls per §2.4) -->
  <div class="hidden min-w-0 items-center justify-center sm:flex">
    <span
      data-status-pill={centerStatus.tone}
      class="inline-flex max-w-[260px] items-center gap-1.5 truncate rounded-full border px-2 py-0.5 text-[10px] font-medium {pillToneClass}"
    >
      <span
        class="h-1.5 w-1.5 shrink-0 rounded-full {pillDotClass} {centerStatus.pulse ? 'animate-pulse' : ''}"
      ></span>
      <span class="truncate">{centerStatus.label}</span>
    </span>
  </div>

  <!-- Right: Clickable AP/AK/IN counters (hidden when 0) + Routing Popover + Host ● + ↗ Full -->
  <div class="flex shrink-0 items-center gap-1">
    {#if apCount > 0}
      <button
        type="button"
        data-counter="ap"
        onclick={() => appStore.focusChatInboxBox('approvals')}
        title="Jump to Approvals & Board Reviews"
        class="inline-flex items-center gap-0.5 rounded border border-amber-500/45 bg-amber-500/15 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-amber-800 hover:bg-amber-500/25 dark:text-amber-200"
      >
        <span>AP</span>
        <span>{apCount}</span>
      </button>
    {/if}

    {#if akCount > 0}
      <button
        type="button"
        data-counter="ak"
        onclick={() => appStore.focusChatInboxBox('questions')}
        title="Jump to Questions"
        class="inline-flex items-center gap-0.5 rounded border border-sky-500/45 bg-sky-500/15 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-sky-800 hover:bg-sky-500/25 dark:text-sky-200"
      >
        <span>AK</span>
        <span>{akCount}</span>
      </button>
    {/if}

    {#if inCount > 0}
      <button
        type="button"
        data-counter="in"
        onclick={() => appStore.focusChatInboxBox('notices')}
        title="Jump to Unread Notices & Media"
        class="inline-flex items-center gap-0.5 rounded border border-slate-300 bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-slate-700 hover:bg-slate-200/80 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
      >
        <span>IN</span>
        <span>{inCount}</span>
      </button>
    {/if}

    <!-- Half (50%) <-> Full (100%) Mode Toggle -->
    <button
      type="button"
      data-testid="dock-mode-toggle"
      onclick={() => appStore.toggleConsoleMode()}
      aria-pressed={curConsoleMode === 'full'}
      title="Toggle Half (50%) / Full (100%) Console (Alt+Shift+F or f)"
      class="inline-flex items-center gap-0.5 rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-1.5 py-0.5 text-[10px] font-medium text-[var(--text-primary)] hover:border-[var(--border-strong)]"
    >
      <span>{curConsoleMode === 'full' ? 'Full' : 'Half'}</span>
    </button>

    <!-- Always-available searchable /hotkeys (?) button -->
    <button
      type="button"
      data-testid="dock-hotkeys-btn"
      onclick={() => appStore.toggleHotkeysModal()}
      title="Searchable Hotkeys Reference (?)"
      class="inline-flex items-center gap-0.5 rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-1.5 py-0.5 text-[10px] font-medium text-[var(--text-primary)] hover:border-[var(--border-strong)]"
    >
      <span>?</span>
    </button>

    <!-- 4-Mode Routing Popover (opens upward) -->
    <div class="relative" bind:this={routingWrapEl}>
      <button
        type="button"
        onclick={() => (routingOpen = !routingOpen)}
        aria-expanded={routingOpen}
        aria-haspopup="menu"
        title="Notification routing mode"
        class="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] font-medium transition {curRoutingMode === 'dnd'
          ? 'border-amber-500/50 bg-amber-500/15 text-amber-900 dark:text-amber-200'
          : curRoutingMode === 'mobile'
            ? 'border-sky-500/50 bg-sky-500/15 text-sky-800 dark:text-sky-200'
            : 'border-slate-300/90 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700/80 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800'}"
      >
        <span
          class="h-1.5 w-1.5 rounded-full {curRoutingMode === 'dnd'
            ? 'bg-amber-500'
            : curRoutingMode === 'mobile'
              ? 'bg-sky-500'
              : 'bg-emerald-400'}"
        ></span>
        <span>{routingLabel}</span>
        <span class="text-[9px] opacity-70" aria-hidden="true">▾</span>
      </button>

      {#if routingOpen}
        <div
          role="menu"
          aria-label="Routing mode options"
          class="absolute right-0 bottom-full z-50 mb-1.5 w-64 overflow-hidden rounded-xl border border-slate-200 bg-white p-1.5 shadow-xl dark:border-slate-700/90 dark:bg-slate-900"
        >
          <div class="px-2 py-1 text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
            Routing Mode
          </div>
          {#each routingOptions as opt (opt.key)}
            <button
              type="button"
              role="menuitemradio"
              aria-checked={curRoutingMode === opt.key}
              onclick={() => selectRouting(opt.key)}
              class="flex w-full items-start justify-between gap-2 rounded-lg px-2 py-1.5 text-left transition {curRoutingMode ===
              opt.key
                ? opt.key === 'dnd'
                  ? 'bg-amber-500/15 ring-1 ring-inset ring-amber-500/40'
                  : 'bg-sky-500/15 ring-1 ring-inset ring-sky-500/40'
                : 'hover:bg-slate-100 dark:hover:bg-slate-800/70'}"
            >
              <div class="min-w-0">
                <div class="text-[11px] font-semibold text-slate-900 dark:text-slate-100">
                  {opt.key === 'auto' ? `Auto (${effectiveAutoShort === 'Mob' ? 'Mobile' : 'Desktop'})` : opt.label}
                </div>
                <div class="text-[10px] text-slate-500 dark:text-slate-400">{opt.desc}</div>
              </div>
              {#if curRoutingMode === opt.key}
                <span class="text-[11px] font-bold text-sky-700 dark:text-sky-300">✓</span>
              {/if}
            </button>
          {/each}
        </div>
      {/if}
    </div>

    <!-- Host & Presence Status Indicator (jumps to Host row or toggles drawer) -->
    <button
      type="button"
      onclick={() => appStore.navigate('host')}
      aria-expanded={curView === 'host' || isHostOpen}
      aria-controls="host-spatial-panel"
      title={appStore.hostHealth.summaryTooltip || 'Host & Presence'}
      class="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] font-semibold transition {curView === 'host' || isHostOpen
        ? 'border-sky-500/60 bg-sky-500/15 text-sky-700 dark:bg-sky-500/20 dark:text-sky-200'
        : isHostHealthy
          ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-800 hover:bg-emerald-500/20 dark:text-emerald-200'
          : 'border-rose-500/60 bg-rose-500/15 text-rose-700 hover:bg-rose-500/25 dark:text-rose-200'}"
    >
      <span class="h-1.5 w-1.5 rounded-full {isHostHealthy ? 'bg-emerald-400' : 'bg-rose-500'}"></span>
      <span>{isHostHealthy ? 'OK' : failingDaemons}</span>
    </button>

    {#if consoleSurface}
      <button
        type="button"
        data-console-full="true"
        onclick={openFullBrowser}
        title="Open full browser WebUI"
        class="inline-flex items-center gap-0.5 rounded border border-slate-300 bg-slate-50 px-1.5 py-0.5 text-[10px] font-medium text-slate-700 hover:bg-slate-200/70 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
      >
        <span>↗ Full</span>
      </button>
    {/if}
  </div>
</footer>
