<script lang="ts">
  import { appStore } from '../lib/store.svelte';
  import type { RouteView } from '../lib/types';

  const navItems: Array<{ key: RouteView; label: string }> = [
    { key: 'attention', label: 'Attention' },
    { key: 'board', label: 'Board' },
    { key: 'chat', label: 'Chat' },
    { key: 'pim', label: 'PIM' },
    { key: 'activity', label: 'Activity' },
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
    return { count: appStore.unreadInformsCount, urgent: false };
  }

  function dotColor(ok: boolean, warn = false): string {
    if (warn) return 'bg-amber-400 shadow-[0_0_8px_rgba(251,191,36,0.6)]';
    return ok
      ? 'bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.55)]'
      : 'bg-rose-500 shadow-[0_0_8px_rgba(244,63,94,0.55)]';
  }
</script>

<header
  class="sticky top-0 z-30 border-b border-slate-800/90 bg-slate-950/90 backdrop-blur-md"
>
  <div class="mx-auto flex max-w-[1600px] flex-wrap items-center justify-between gap-2 px-3 py-2 sm:px-4">
    <!-- Left: Brand + SSE live dot -->
    <div class="flex items-center gap-2.5">
      <a
        href="#/attention"
        onclick={(e) => {
          e.preventDefault();
          appStore.navigate('attention');
        }}
        class="flex items-center gap-2 rounded-lg px-1.5 py-1 text-slate-100 transition hover:bg-slate-800/70"
      >
        <span
          class="flex h-7 w-7 items-center justify-center rounded-lg bg-gradient-to-br from-sky-500 to-indigo-600 text-xs font-bold tracking-tight text-white shadow-sm"
        >
          MP
        </span>
        <span class="hidden text-sm font-semibold tracking-tight sm:inline">MyPAI</span>
      </a>

      <span
        class="inline-flex items-center gap-1.5 rounded-full border border-slate-800 bg-slate-900/90 px-2 py-0.5 text-[11px] font-medium text-slate-300"
        title={appStore.lastEventTs ? `Last SSE event: ${appStore.lastEventTs}` : 'SSE event stream'}
      >
        <span
          class="h-1.5 w-1.5 rounded-full {appStore.sseStatus === 'live'
            ? 'bg-emerald-400'
            : appStore.sseStatus === 'reconnecting'
              ? 'bg-amber-400 animate-pulse'
              : 'bg-slate-500'}"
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

    <!-- Center: 5-view switcher -->
    <nav
      aria-label="Primary views"
      class="order-3 flex w-full items-center gap-1 overflow-x-auto pb-0.5 sm:order-2 sm:w-auto sm:pb-0"
    >
    {#each navItems as item (item.key)}
      <a
        href={`#/${item.key}`}
        aria-current={appStore.activeView === item.key ? 'page' : undefined}
        onclick={(e) => {
          e.preventDefault();
          appStore.navigate(item.key);
        }}
        class="inline-flex shrink-0 items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium transition {appStore.activeView ===
        item.key
          ? 'bg-sky-500/20 text-sky-200 ring-1 ring-inset ring-sky-400/40'
          : 'text-slate-400 hover:bg-slate-800/70 hover:text-slate-200'}"
      >
        <span>{item.label}</span>
        {#if badgeForView(item.key).count > 0}
          <span
            class="rounded-full px-1.5 py-0.2 text-[10px] font-semibold {badgeForView(item.key).urgent
              ? 'bg-rose-500/25 text-rose-200 ring-1 ring-rose-500/40'
              : appStore.activeView === item.key
                ? 'bg-sky-400/25 text-sky-100'
                : 'bg-slate-800 text-slate-300'}"
          >
            {badgeForView(item.key).count}
          </span>
        {/if}
      </a>
    {/each}
    </nav>

    <!-- Right: Presence/DND, Health dots, System Drawer -->
    <div class="order-2 flex items-center gap-1.5 sm:order-3">
      <!-- Presence / DND / Meeting / Call pills -->
      {#if appStore.isInCall}
        <span
          class="inline-flex items-center gap-1 rounded-full border border-rose-500/40 bg-rose-500/15 px-2 py-1 text-[11px] font-medium text-rose-200"
          title="Active phone call detected via GSConnect"
        >
          <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-rose-400"></span>
          <span>In Call</span>
        </span>
      {/if}

      {#if appStore.isInMeeting}
        <span
          class="inline-flex items-center gap-1 rounded-full border border-amber-500/40 bg-amber-500/15 px-2 py-1 text-[11px] font-medium text-amber-200"
          title="Active calendar meeting (soft quiet presence)"
        >
          <span class="h-1.5 w-1.5 rounded-full bg-amber-400"></span>
          <span>In Meeting</span>
        </span>
      {/if}

      <button
        type="button"
        onclick={() => void appStore.toggleManualDnd()}
        aria-pressed={appStore.isManualDnd}
        title={appStore.isManualDnd ? 'Disable Do Not Disturb' : 'Enable Do Not Disturb'}
        class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-medium transition {appStore.isManualDnd
          ? 'border-amber-500/50 bg-amber-500/20 text-amber-100 hover:bg-amber-500/30'
          : 'border-slate-700/80 bg-slate-900 text-slate-300 hover:border-slate-600 hover:text-white'}"
      >
        <span
          class="h-1.5 w-1.5 rounded-full {appStore.isManualDnd
            ? 'bg-amber-400'
            : appStore.overview?.presence?.desktop_available
              ? 'bg-emerald-400'
              : 'bg-sky-400'}"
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
        class="hidden items-center gap-1 rounded-full border border-slate-800 bg-slate-900/80 px-2 py-1 lg:flex"
      >
        <button
          type="button"
          onclick={() => appStore.openDrawer('ops')}
          class="inline-flex items-center gap-1 rounded px-1 text-[11px] text-slate-300 hover:text-white"
          title="Principal Gateway status"
        >
          <span class="h-2 w-2 rounded-full {dotColor(gatewayOk)}"></span>
          <span>GW</span>
        </button>
        <button
          type="button"
          onclick={() => appStore.openDrawer('inference')}
          class="inline-flex items-center gap-1 rounded px-1 text-[11px] text-slate-300 hover:text-white"
          title="Local Inference Router (:21080)"
        >
          <span class="h-2 w-2 rounded-full {dotColor(routerOk, routerOk && routerDegraded)}"></span>
          <span>LLM</span>
        </button>
        <button
          type="button"
          onclick={() => appStore.openDrawer('ops')}
          class="inline-flex items-center gap-1 rounded px-1 text-[11px] text-slate-300 hover:text-white"
          title="Signal messenger channel"
        >
          <span class="h-2 w-2 rounded-full {dotColor(signalOk)}"></span>
          <span>Sig</span>
        </button>
        <button
          type="button"
          onclick={() => appStore.openDrawer('devices')}
          class="inline-flex items-center gap-1 rounded px-1 text-[11px] text-slate-300 hover:text-white"
          title={mobileAvail
            ? `GSConnect: ${mobileConnected} connected${mobileBattery !== null ? ` · ${mobileBattery}%` : ''}`
            : 'GSConnect unavailable'}
        >
          <span class="h-2 w-2 rounded-full {dotColor(mobileAvail && mobileConnected > 0, mobileAvail && mobileConnected === 0)}"></span>
          <span>Mob</span>
        </button>
      </div>

      <!-- System Drawer Toggle -->
      <button
        type="button"
        onclick={() => (appStore.drawerOpen ? appStore.closeDrawer() : appStore.openDrawer())}
        aria-expanded={appStore.drawerOpen}
        aria-controls="system-drawer"
        class="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-medium transition {appStore.drawerOpen
          ? 'border-sky-500/60 bg-sky-500/20 text-sky-100'
          : 'border-slate-700/90 bg-slate-900 text-slate-200 hover:border-slate-600 hover:bg-slate-800'}"
      >
        <svg
          class="h-3.5 w-3.5"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="2"
          stroke-linecap="round"
          stroke-linejoin="round"
        >
          <rect width="18" height="18" x="3" y="3" rx="2" />
          <path d="M15 3v18" />
        </svg>
        <span class="hidden sm:inline">System</span>
      </button>
    </div>
  </div>
</header>
