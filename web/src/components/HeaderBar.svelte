<script lang="ts">
  import { appStore } from '../lib/store.svelte';
  import { themeStore, type ColorSchemePreference } from '../lib/theme.svelte';
  import type { RouteView } from '../lib/types';

  const navItems: Array<{ key: RouteView; label: string }> = [
    { key: 'attention', label: 'Attention' },
    { key: 'board', label: 'Board' },
    { key: 'chat', label: 'Chat' },
    { key: 'pim', label: 'PIM' },
    { key: 'activity', label: 'Activity' },
    { key: 'mood', label: 'Mood' },
  ];

  const themeOptions: Array<{ key: ColorSchemePreference; label: string }> = [
    { key: 'system', label: 'Auto' },
    { key: 'light', label: 'Light' },
    { key: 'dark', label: 'Dark' },
  ];

  const gatewayOk = $derived(Boolean(appStore.overview?.daemons?.gateway?.ok));
  const routerOk = $derived(
    Boolean(
      appStore.overview?.daemons?.local_router?.ok ||
        appStore.overview?.inference?.ok ||
        appStore.overview?.host?.inference_router?.ok,
    ),
  );
  const routerDegraded = $derived(Boolean(appStore.overview?.host?.inference_router?.degraded));
  const signalOk = $derived(Boolean(appStore.overview?.daemons?.gateway?.sse_connected));
  const mobileAvail = $derived(
    Boolean(
      appStore.overview?.mobile_presence?.available ||
        appStore.overview?.presence?.mobile_available ||
        appStore.overview?.host?.mobile_devices?.available,
    ),
  );
  const mobileConnected = $derived(
    Number(
      appStore.overview?.host?.mobile_devices?.connected_count ??
        appStore.overview?.mobile_presence?.connected_count ??
        appStore.overview?.mobile_presence?.mobile_connected_count ??
        appStore.overview?.presence?.mobile_connected_count ??
        0,
    ),
  );
  const mobileBattery = $derived(
    appStore.overview?.mobile_presence?.battery_level ??
      appStore.overview?.presence?.battery_level ??
      null,
  );
  const activeRuns = $derived(appStore.activeRuns);
  const hasRunningTelemetry = $derived(activeRuns.total_running > 0);

  function badgeForView(view: RouteView): { count: number; urgent: boolean } {
    if (view === 'attention') {
      return { count: appStore.attentionCount, urgent: appStore.urgentAttentionCount > 0 };
    }
    if (view === 'board') {
      return { count: appStore.boardAttentionCount, urgent: false };
    }
    if (view === 'chat') {
      return { count: appStore.chatUnreadCount, urgent: false };
    }
    if (view === 'pim') {
      return { count: appStore.pimUnreadCount, urgent: false };
    }
    if (view === 'mood') {
      return { count: appStore.moodActiveCount, urgent: false };
    }
    return { count: appStore.unreadInformsCount, urgent: false };
  }

  function dotColor(ok: boolean, warn = false): string {
    if (warn) return 'bg-amber-400 shadow-[0_0_8px_rgba(251,191,36,0.6)]';
    return ok
      ? 'bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.55)]'
      : 'bg-rose-500 shadow-[0_0_8px_rgba(244,63,94,0.55)]';
  }

  function themeTooltip(key: ColorSchemePreference): string {
    if (key === 'system') {
      return `System theme (Auto — currently ${themeStore.systemDark ? 'dark' : 'light'})`;
    }
    return key === 'light' ? 'Light theme' : 'Dark theme';
  }
</script>

<header
  class="sticky top-0 z-30 border-b border-slate-200/90 bg-white/90 backdrop-blur-md dark:border-slate-800/90 dark:bg-slate-950/90"
>
  <div class="mx-auto flex max-w-[1600px] flex-wrap lg:flex-nowrap items-center justify-between gap-1.5 px-3 py-2 sm:px-4">
    <!-- Left: Brand + SSE live dot -->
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
        class="inline-flex items-center gap-1.5 rounded-full border border-slate-200 bg-slate-100/90 px-2 py-0.5 text-[11px] font-medium text-slate-700 dark:border-slate-800 dark:bg-slate-900/90 dark:text-slate-300"
        title={appStore.lastEventTs ? `Last SSE event: ${appStore.lastEventTs}` : 'SSE event stream'}
      >
        <span
          class="h-1.5 w-1.5 rounded-full {appStore.sseStatus === 'live'
            ? 'bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.7)]'
            : appStore.sseStatus === 'reconnecting'
              ? 'bg-amber-400 animate-pulse'
              : 'bg-slate-400 dark:bg-slate-500'}"
        ></span>
        <span>
          {appStore.sseStatus === 'live'
            ? 'Live'
            : appStore.sseStatus === 'reconnecting'
              ? 'Reconnecting'
              : 'Connecting'}
        </span>
      </span>
    </div>

    <!-- Center: 6-view switcher -->
    <nav
      aria-label="Primary views"
      class="order-3 flex w-full items-center gap-0.5 overflow-x-auto pb-0.5 sm:order-2 sm:w-auto sm:pb-0"
    >
      {#each navItems as item (item.key)}
        <a
          href={`#/${item.key}`}
          aria-current={appStore.activeView === item.key ? 'page' : undefined}
          onclick={(e) => {
            e.preventDefault();
            appStore.navigate(item.key);
          }}
          class="inline-flex shrink-0 items-center gap-1 rounded-lg px-2 py-1.5 text-xs font-medium transition {appStore.activeView ===
          item.key
            ? 'bg-sky-500/15 text-sky-700 ring-1 ring-inset ring-sky-500/40 dark:bg-sky-500/20 dark:text-sky-200 dark:ring-sky-400/40'
            : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800/70 dark:hover:text-slate-200'}"
        >
          <span>{item.label}</span>
          {#if badgeForView(item.key).count > 0}
            <span
              class="rounded-full px-1.5 py-0.2 text-[10px] font-semibold {badgeForView(item.key).urgent
                ? 'bg-rose-500/20 text-rose-700 ring-1 ring-rose-500/40 dark:bg-rose-500/25 dark:text-rose-200'
                : appStore.activeView === item.key
                  ? 'bg-sky-500/20 text-sky-800 dark:bg-sky-400/25 dark:text-sky-100'
                  : 'bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300'}"
            >
              {badgeForView(item.key).count}
            </span>
          {/if}
        </a>
      {/each}
    </nav>

    <!-- Right: Sessions Telemetry Pill, Presence/DND, Health dots, Theme Switcher, System Drawer -->
    <div class="order-2 flex shrink-0 items-center gap-1 sm:order-3">
      <!-- 1-click Sessions / Running Telemetry Pill -->
      <button
        type="button"
        onclick={() => appStore.openDrawer('sessions')}
        title={`Active sessions: ${activeRuns.active_sessions} · Busy: ${activeRuns.busy_sessions} · Running turns: ${activeRuns.running_turns} · Board in-flight: ${activeRuns.active_board_cards}`}
        class="inline-flex items-center gap-1.5 rounded-full border px-2 py-1 text-[11px] font-semibold transition {hasRunningTelemetry
          ? 'border-emerald-500/60 bg-emerald-500/20 text-emerald-700 ring-1 ring-emerald-400/40 shadow-[0_0_12px_rgba(16,185,129,0.28)] hover:bg-emerald-500/30 dark:text-emerald-300'
          : 'border-slate-300 bg-white text-slate-700 hover:border-slate-400 hover:bg-slate-100 dark:border-slate-700/80 dark:bg-slate-900 dark:text-slate-300 dark:hover:border-slate-600 dark:hover:text-white'}"
      >
        <span
          class="h-2 w-2 rounded-full {hasRunningTelemetry
            ? 'animate-pulse bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.75)]'
            : activeRuns.active_sessions > 0
              ? 'bg-emerald-400'
              : 'bg-slate-400 dark:bg-slate-500'}"
        ></span>
        <span>
          {#if hasRunningTelemetry}
            Sessions · {activeRuns.total_running} running
          {:else if activeRuns.active_sessions > 0}
            Sessions · {activeRuns.active_sessions}
          {:else}
            Sessions
          {/if}
        </span>
      </button>

      <!-- Presence / DND / Meeting / Call pills -->
      {#if appStore.isInCall}
        <span
          class="inline-flex items-center gap-1 rounded-full border border-rose-500/40 bg-rose-500/15 px-2 py-1 text-[11px] font-medium text-rose-700 dark:text-rose-200"
          title="Active phone call detected via GSConnect"
        >
          <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-rose-500 dark:bg-rose-400"></span>
          <span>In Call</span>
        </span>
      {/if}

      {#if appStore.isInMeeting}
        <span
          class="inline-flex items-center gap-1 rounded-full border border-amber-500/40 bg-amber-500/15 px-2 py-1 text-[11px] font-medium text-amber-800 dark:text-amber-200"
          title="Active calendar meeting (soft quiet presence)"
        >
          <span class="h-1.5 w-1.5 rounded-full bg-amber-500 dark:bg-amber-400"></span>
          <span>In Meeting</span>
        </span>
      {/if}

      <button
        type="button"
        onclick={() => void appStore.toggleManualDnd()}
        aria-pressed={appStore.isManualDnd}
        title={appStore.isManualDnd ? 'Disable Do Not Disturb' : 'Enable Do Not Disturb'}
        class="inline-flex items-center gap-1.5 rounded-full border px-2 py-1 text-[11px] font-medium transition {appStore.isManualDnd
          ? 'border-amber-500/50 bg-amber-500/20 text-amber-900 hover:bg-amber-500/30 dark:text-amber-100'
          : 'border-slate-300 bg-white text-slate-700 hover:border-slate-400 hover:text-slate-950 dark:border-slate-700/80 dark:bg-slate-900 dark:text-slate-300 dark:hover:border-slate-600 dark:hover:text-white'}"
      >
        <span
          class="h-1.5 w-1.5 rounded-full {appStore.isManualDnd
            ? 'bg-amber-500 dark:bg-amber-400'
            : appStore.overview?.presence?.desktop_available
              ? 'bg-emerald-400'
              : 'bg-sky-500 dark:bg-sky-400'}"
        ></span>
        <span>
          {appStore.isManualDnd
            ? 'DND On'
            : appStore.overview?.presence?.preferred_channel === 'messenger'
              ? 'Mobile'
              : 'Desktop'}
        </span>
      </button>

      <!-- Health dot pills (desktop & tablet) -->
      <div
        class="hidden items-center gap-1 rounded-full border border-slate-200 bg-slate-100/90 px-2 py-1 lg:flex dark:border-slate-800 dark:bg-slate-900/80"
      >
        <button
          type="button"
          onclick={() => appStore.openDrawer('ops')}
          class="inline-flex items-center gap-1 rounded px-1 text-[11px] text-slate-700 hover:text-slate-950 dark:text-slate-300 dark:hover:text-white"
          title="Principal Gateway status"
        >
          <span class="h-2 w-2 rounded-full {dotColor(gatewayOk)}"></span>
          <span>GW</span>
        </button>
        <button
          type="button"
          onclick={() => appStore.openDrawer('inference')}
          class="inline-flex items-center gap-1 rounded px-1 text-[11px] text-slate-700 hover:text-slate-950 dark:text-slate-300 dark:hover:text-white"
          title="Local Inference Router (:21080)"
        >
          <span class="h-2 w-2 rounded-full {dotColor(routerOk, routerOk && routerDegraded)}"></span>
          <span>LLM</span>
        </button>
        <button
          type="button"
          onclick={() => appStore.openDrawer('ops')}
          class="inline-flex items-center gap-1 rounded px-1 text-[11px] text-slate-700 hover:text-slate-950 dark:text-slate-300 dark:hover:text-white"
          title="Signal messenger channel"
        >
          <span class="h-2 w-2 rounded-full {dotColor(signalOk)}"></span>
          <span>Sig</span>
        </button>
        <button
          type="button"
          onclick={() => appStore.openDrawer('devices')}
          class="inline-flex items-center gap-1 rounded px-1 text-[11px] text-slate-700 hover:text-slate-950 dark:text-slate-300 dark:hover:text-white"
          title={mobileAvail
            ? `GSConnect: ${mobileConnected} connected${mobileBattery !== null ? ` · ${mobileBattery}%` : ''}`
            : 'GSConnect unavailable'}
        >
          <span class="h-2 w-2 rounded-full {dotColor(mobileAvail && mobileConnected > 0, mobileAvail && mobileConnected === 0)}"></span>
          <span>Mob</span>
        </button>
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
            class="inline-flex h-6 w-6 items-center justify-center rounded-md transition {themeStore.preference ===
            opt.key
              ? 'bg-white text-sky-700 shadow-xs ring-1 ring-slate-200 dark:bg-slate-800 dark:text-sky-200 dark:ring-slate-700'
              : 'text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
          >
            {#if opt.key === 'system'}
              <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <rect width="20" height="14" x="2" y="3" rx="2" />
                <line x1="8" x2="16" y1="21" y2="21" />
                <line x1="12" x2="12" y1="17" y2="21" />
              </svg>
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

      <!-- Host & System Diagnostics Drawer Toggle -->
      <button
        type="button"
        onclick={() => (appStore.drawerOpen ? appStore.closeDrawer() : appStore.openDrawer())}
        aria-expanded={appStore.drawerOpen}
        aria-controls="system-drawer"
        title="Open Host & System Diagnostics Drawer"
        class="inline-flex min-h-[28px] items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-medium transition {appStore.drawerOpen
          ? 'border-sky-500/60 bg-sky-500/15 text-sky-700 dark:bg-sky-500/20 dark:text-sky-100'
          : 'border-slate-300 bg-white text-slate-700 hover:border-slate-400 hover:bg-slate-100 dark:border-slate-700/90 dark:bg-slate-900 dark:text-slate-200 dark:hover:border-slate-600 dark:hover:bg-slate-800'}"
      >
        <svg
          class="h-3.5 w-3.5"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="2"
          stroke-linecap="round"
          stroke-linejoin="round"
          aria-hidden="true"
        >
          <rect width="20" height="8" x="2" y="2" rx="2" ry="2" />
          <rect width="20" height="8" x="2" y="14" rx="2" ry="2" />
          <line x1="6" x2="6.01" y1="6" y2="6" />
          <line x1="6" x2="6.01" y1="18" y2="18" />
        </svg>
        <span class="hidden sm:inline">Host</span>
      </button>
    </div>
  </div>
</header>
