<script lang="ts">
  import { onMount } from 'svelte';
  import { clockStore } from '../lib/clock.svelte';
  import {
    fmtCompactNumber,
    fmtDuration,
    fmtMiB,
    fmtRelativeTime,
    fmtTempC,
  } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import { computeHostHealth, extractRouterHierarchy } from '../lib/telemetry';
  import {
    MAX_FONT_SCALE,
    MIN_FONT_SCALE,
    themeStore,
    type ColorSchemePreference,
  } from '../lib/theme.svelte';
  import type {
    ConsoleDockPosition,
    GpuTelemetry,
    HostPanelTab,
    MprisPlayerInfo,
    OverviewResponse,
    ProcNode,
    ProcsGroup,
    RoutingMode,
    SystemdUnit,
    UiConsoleModePref,
    UiPreferencesPatch,
    UiPreferencesPayload,
    UnitsGroup,
  } from '../lib/types';
  import ProcTreeBranch from './ProcTreeBranch.svelte';

  interface Props {
    initialOpen?: boolean;
    initialTab?: HostPanelTab;
    initialOverview?: OverviewResponse | null;
    initialPreferences?: UiPreferencesPayload | null;
    wide?: boolean;
    inline?: boolean;
    halfPane?: 'left' | 'right';
    onHalfPaneChange?: (pane: 'left' | 'right') => void;
    onClose?: () => void;
  }

  let {
    initialOpen,
    initialTab,
    initialOverview,
    initialPreferences = null,
    wide,
    inline = false,
    halfPane: halfPaneProp,
    onHalfPaneChange,
    onClose,
  }: Props = $props();

  const hostTabs: Array<{ key: Exclude<HostPanelTab, 'presence'>; num: number; label: string }> = [
    { key: 'inference', num: 1, label: 'Inference' },
    { key: 'system', num: 2, label: 'System' },
    { key: 'devices', num: 3, label: 'Devices' },
  ];

  const themeOptions: Array<{ key: ColorSchemePreference; label: string }> = [
    { key: 'system', label: 'System' },
    { key: 'light', label: 'Light' },
    { key: 'dark', label: 'Dark' },
  ];

  const dockPositions: Array<{ key: ConsoleDockPosition; label: string }> = [
    { key: 'left', label: 'Left' },
    { key: 'center', label: 'Center' },
    { key: 'right', label: 'Right' },
  ];

  const routingModes: Array<{ key: RoutingMode; label: string }> = [
    { key: 'auto', label: 'Auto' },
    { key: 'desktop', label: 'Desktop' },
    { key: 'mobile', label: 'Mobile' },
    { key: 'dnd', label: 'DND' },
  ];

  let localHostTab = $state<Exclude<HostPanelTab, 'presence'> | null>(null);
  let internalHalfPane = $state<'left' | 'right'>('left');
  let procsFilter = $state<'all' | 'mypai' | 'inference'>('all');
  let selectedMprisPlayer = $state<string>('');
  let shareUrlDrafts = $state<Record<string, string>>({});
  let shareTextDrafts = $state<Record<string, string>>({});
  let busyDeviceAction = $state<string | null>(null);
  let bauchbindeSourceDraft = $state<string>('');
  let defaultPlayerDraft = $state<string>('');

  const isOpen = $derived<boolean>(inline || (initialOpen ?? appStore.drawerOpen));
  const isWideMode = $derived<boolean>(wide ?? appStore.isWide);
  const activeHalfPane = $derived<'left' | 'right'>(
    halfPaneProp ?? (initialTab === 'presence' ? 'right' : internalHalfPane),
  );
  const activeHostTab = $derived<Exclude<HostPanelTab, 'presence'>>(
    localHostTab ??
      (initialTab && initialTab !== 'presence'
        ? initialTab
        : appStore.hostPanelTab !== 'presence'
          ? appStore.hostPanelTab
          : 'inference'),
  );
  const overview = $derived<OverviewResponse | null>(
    initialOverview !== undefined ? initialOverview : appStore.overview,
  );
  const prefs = $derived<UiPreferencesPayload>(
    initialPreferences ??
      appStore.uiPreferences ?? {
        theme: themeStore.preference,
        font_scale: themeStore.fontScale,
        focus_halo: appStore.focusHaloEnabled,
        default_console_mode: appStore.consoleMode,
        friction_capture_enabled: appStore.frictionCaptureEnabled,
        bauchbinde_enabled: true,
        bauchbinde_source: '',
        bauchbinde_interval_seconds: 30,
        bauchbinde_duration_ms: 6000,
        default_audio_player: '',
        half_console_position: 'right',
        show_myinfo: true,
        show_net_disk: true,
        hide_activities_button: true,
        myinfo_position: 'left',
        mypai_position: 'right',
        myinfo_refresh_seconds: 2,
      },
  );
  const health = $derived(computeHostHealth(overview));
  const presence = $derived(overview?.presence ?? null);
  const mobilePresence = $derived(overview?.mobile_presence ?? null);
  const daemons = $derived(overview?.daemons ?? null);

  $effect(() => {
    bauchbindeSourceDraft = prefs.bauchbinde_source ?? '';
  });

  $effect(() => {
    defaultPlayerDraft = prefs.default_audio_player ?? '';
  });

  onMount(() => {
    if (!initialPreferences && !appStore.uiPreferencesLoaded && isOpen) {
      void appStore.loadUiPreferences();
    }
  });

  const curRoutingMode = $derived<RoutingMode>(
    ((): RoutingMode => {
      const m = String(presence?.routing_mode ?? '').toLowerCase();
      if (m === 'auto' || m === 'desktop' || m === 'mobile' || m === 'dnd') return m;
      return presence?.manual_dnd ? 'dnd' : 'auto';
    })(),
  );

  // Last Chat Interaction + 2h Starter Continuity Countdown
  const lastSurfaceLabel = $derived.by(() => {
    const raw = String(
      presence?.last_interaction_surface ?? presence?.last_interaction_channel ?? 'webui',
    ).toLowerCase();
    if (raw === 'console') return 'Console';
    if (raw === 'signal' || raw === 'messenger') return 'Signal';
    return 'WebUI';
  });

  const starterContinuityLabel = $derived.by(() => {
    const at = presence?.last_interaction_at;
    if (!at) return 'Uncertain (uses fallback)';
    const ts = Date.parse(at);
    if (Number.isNaN(ts)) return 'Uncertain';
    const elapsedSec = Math.max(0, Math.round((clockStore.nowMs - ts) / 1000));
    const remaining = 7200 - elapsedSec;
    if (remaining <= 0) return '2h expired → fallback active';
    return `${fmtDuration(remaining)} left on ${lastSurfaceLabel}`;
  });

  const silentHours = $derived(presence?.messenger_silent_hours ?? null);
  const silentActive = $derived(Boolean(silentHours?.active ?? presence?.in_silent_hours));

  const effectiveDeliveryLabel = $derived.by(() => {
    const norm = presence?.interactive_target ?? presence?.preferred_channel ?? 'desktop';
    const normLabel =
      norm === 'messenger'
        ? 'Signal'
        : norm === 'cc_both'
          ? 'Both'
          : norm === 'attention_queue'
            ? 'Queue (Quiet)'
            : 'Desktop';
    return `Normal → ${normLabel} · Urgent → Both`;
  });

  // Desktop & Mobile Call
  const callState = $derived(
    String(presence?.call_state ?? mobilePresence?.call_state ?? 'idle').toLowerCase(),
  );
  const phoneCallActive = $derived(
    Boolean(presence?.phone_call_active || mobilePresence?.phone_call_active || callState !== 'idle'),
  );
  const mobileConnected = $derived(
    Boolean(
      presence?.mobile_available ||
        (presence?.mobile_connected_count ?? 0) > 0 ||
        (mobilePresence?.connected_count ?? 0) > 0,
    ),
  );
  const mobileDeviceName = $derived(
    presence?.device_name || mobilePresence?.device_name || 'Paired Phone',
  );
  const batteryLevel = $derived(presence?.battery_level ?? mobilePresence?.battery_level ?? null);
  const batteryCharging = $derived(
    Boolean(presence?.battery_charging ?? mobilePresence?.battery_charging),
  );

  // MPRIS Music & Mic Recording
  const music = $derived(
    presence?.desktop_music ?? { status: 'stopped' as const, player: '', title: '', artist: '' },
  );
  const mprisPlayers = $derived<MprisPlayerInfo[]>(
    Array.isArray(music.players) && music.players.length > 0
      ? music.players
      : music.player
        ? [{ name: music.player, identity: music.player, status: music.status, title: music.title }]
        : [],
  );
  const activeMprisPlayer = $derived(selectedMprisPlayer || music.player || '');
  const mic = $derived(presence?.mic_recording ?? { active: false, mode: 'idle' as const });

  const micModeLabel = $derived.by(() => {
    switch (mic.mode) {
      case 'dictation':
        return 'Dictation';
      case 'voice_note':
        return 'Voice Note';
      case 'live_voice':
        return 'Live Voice';
      case 'passive_coach':
        return 'Live Coach';
      default:
        return 'Idle';
    }
  });

  // Inference / Procs / Devices slices
  const infRouter = $derived(overview?.host?.inference_router ?? null);
  const infHost = $derived(overview?.host?.inference_host ?? null);
  const gpus = $derived(infHost?.gpus ?? []);
  const modelsHierarchy = $derived(extractRouterHierarchy(overview));
  const hierarchyRows = $derived(
    modelsHierarchy.map((grp) => ({
      ...grp,
      totalTokens: (grp.input_tokens ?? 0) + (grp.cached_tokens ?? 0) + (grp.output_tokens ?? 0),
      agentRows: grp.agents.map((ag) => ({
        ...ag,
        totalTokens: (ag.input_tokens ?? 0) + (ag.cached_tokens ?? 0) + (ag.output_tokens ?? 0),
      })),
    })),
  );
  const devicesSnap = $derived(overview?.host?.mobile_devices ?? null);
  const devices = $derived(devicesSnap?.devices ?? []);

  const daemonChips = $derived.by(() => {
    if (!daemons) return [];
    return [
      { label: 'Gateway', sub: ':22085', ok: Boolean(daemons.gateway?.ok), href: null as string | null },
      {
        label: 'Router',
        sub: ':21080 ↗',
        ok: Boolean(daemons.local_router?.ok),
        href: daemons.local_router?.url || 'http://127.0.0.1:21080/ui',
      },
      {
        label: 'Dagu',
        sub: '/dagu/ ↗',
        ok: Boolean(daemons.dagu?.ok),
        href: daemons.dagu?.proxy_url || '/dagu/',
      },
      {
        label: 'Pulse',
        sub: '/pulse/ ↗',
        ok: Boolean(daemons.pulse?.ok),
        href: daemons.pulse?.url || '/pulse/',
      },
      {
        label: 'Syncthing',
        sub: '↗',
        ok: Boolean(daemons.syncthing?.ok),
        href: daemons.syncthing?.url || 'http://127.0.0.1:8384',
      },
    ];
  });

  const healthyDaemonCount = $derived(daemonChips.filter((d) => d.ok).length);

  function setHalfPane(next: 'left' | 'right'): void {
    internalHalfPane = next;
    onHalfPaneChange?.(next);
  }

  function selectHostTab(tab: Exclude<HostPanelTab, 'presence'>): void {
    localHostTab = tab;
    appStore.hostPanelTab = tab;
  }

  function handleClose(): void {
    if (onClose) onClose();
    else appStore.closeHostPanel();
  }

  async function savePref(patch: UiPreferencesPatch): Promise<void> {
    await appStore.updateUiPreferences(patch);
  }

  function handleKeydown(ev: KeyboardEvent): void {
    if (!isOpen) return;
    if (inline && appStore.activeView !== 'host') return;
    const target = ev.target as HTMLElement | null;
    const editable =
      target &&
      (target.tagName === 'INPUT' ||
        target.tagName === 'TEXTAREA' ||
        target.tagName === 'SELECT' ||
        target.isContentEditable);
    if (!editable && !ev.altKey && !ev.ctrlKey && !ev.metaKey && !ev.shiftKey) {
      const idx = ['1', '2', '3'].indexOf(ev.key);
      if (idx >= 0 && hostTabs[idx]) {
        ev.preventDefault();
        ev.stopPropagation();
        selectHostTab(hostTabs[idx].key);
      }
    }
  }

  function gpuVramStats(g: GpuTelemetry): { usedMib: number; totalMib: number; pct: number } {
    const usedMib =
      g.vram_used_mib !== null && g.vram_used_mib !== undefined
        ? Number(g.vram_used_mib)
        : g.vram_used_bytes
          ? Number(g.vram_used_bytes) / (1024 * 1024)
          : 0;
    const totalMib =
      g.vram_total_mib !== null && g.vram_total_mib !== undefined
        ? Number(g.vram_total_mib)
        : g.vram_total_bytes
          ? Number(g.vram_total_bytes) / (1024 * 1024)
          : 0;
    const pct = totalMib > 0 ? Math.min(100, Math.round((usedMib / totalMib) * 100)) : 0;
    return { usedMib, totalMib, pct };
  }

  function collectUnits(grp: UnitsGroup | null | undefined): Array<SystemdUnit & { kind: string }> {
    if (!grp) return [];
    return [
      ...(grp.targets ?? []).map((u) => ({ ...u, kind: 'target' })),
      ...(grp.services ?? []).map((u) => ({ ...u, kind: 'service' })),
      ...(grp.timers ?? []).map((u) => ({ ...u, kind: 'timer' })),
      ...(grp.slices ?? []).map((u) => ({ ...u, kind: 'slice' })),
    ];
  }

  function groupProcsByUnit(
    procs: ProcsGroup | null | undefined,
    fallbackSlice: string,
  ): Array<[string, ProcNode[]]> {
    if (!procs || !procs.tree) return [];
    const map = new Map<string, ProcNode[]>();
    if (Array.isArray(procs.tree)) {
      for (const n of procs.tree) {
        const unit = n.unit || procs.slice || fallbackSlice;
        const arr = map.get(unit) ?? [];
        arr.push(n);
        map.set(unit, arr);
      }
    } else if (typeof procs.tree === 'object') {
      for (const [unit, nodes] of Object.entries(procs.tree)) {
        map.set(unit, Array.isArray(nodes) ? nodes : [nodes]);
      }
    }
    return [...map.entries()].sort((a, b) => a[0].localeCompare(b[0]));
  }

  async function runDeviceAction(
    deviceId: string,
    action: 'ping' | 'ring' | 'media_pause' | 'share_url' | 'share_text',
  ): Promise<void> {
    const key = `${deviceId}:${action}`;
    busyDeviceAction = key;
    try {
      if (action === 'share_url') {
        const url = (shareUrlDrafts[deviceId] ?? '').trim();
        if (!url) {
          appStore.pushToast('Enter an http:// or https:// URL first', 'warn');
          return;
        }
        const ok = await appStore.triggerDeviceAction(deviceId, { action: 'share_url', url });
        if (ok) shareUrlDrafts = { ...shareUrlDrafts, [deviceId]: '' };
      } else if (action === 'share_text') {
        const text = (shareTextDrafts[deviceId] ?? '').trim();
        if (!text) {
          appStore.pushToast('Enter text to share first', 'warn');
          return;
        }
        const ok = await appStore.triggerDeviceAction(deviceId, { action: 'share_text', text });
        if (ok) shareTextDrafts = { ...shareTextDrafts, [deviceId]: '' };
      } else {
        await appStore.triggerDeviceAction(deviceId, { action });
      }
    } finally {
      busyDeviceAction = null;
    }
  }

  const showLeftPane = $derived(isWideMode || activeHalfPane === 'left');
  const showRightPane = $derived(isWideMode || activeHalfPane === 'right');
</script>

<svelte:window onkeydown={handleKeydown} />

{#if isOpen}
  <aside
    id={inline ? 'host-spatial-panel' : 'host-panel'}
    aria-label="Host and Presence & Config"
    data-testid="host-split-view"
    class={inline
      ? 'flex h-full min-h-0 w-full flex-col gap-2 overflow-hidden'
      : `fixed top-2 right-2 bottom-[36px] z-40 flex flex-col gap-2 overflow-hidden rounded-xl border border-[var(--border-subtle)] bg-[var(--surface-canvas)] p-2 shadow-2xl ${isWideMode ? 'w-[calc(88%-12px)] max-w-[1280px]' : 'left-2'}`}
  >
    {#if !isWideMode}
      <div class="flex shrink-0 items-center justify-between gap-2">
        <div
          role="tablist"
          aria-label="Host and Config panes"
          class="inline-flex rounded-lg border border-[var(--border-hairline)] bg-[var(--surface-panel)] p-0.5 text-xs"
        >
          <button
            type="button"
            role="tab"
            aria-selected={activeHalfPane === 'left'}
            onclick={() => setHalfPane('left')}
            class="rounded-md px-2.5 py-1 font-medium transition {activeHalfPane === 'left'
              ? 'bg-[var(--accent)] text-white dark:text-[oklch(0.14_0.015_245)]'
              : 'text-[var(--text-muted)]'}"
          >
            Host
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeHalfPane === 'right'}
            onclick={() => setHalfPane('right')}
            class="rounded-md px-2.5 py-1 font-medium transition {activeHalfPane === 'right'
              ? 'bg-[var(--accent)] text-white dark:text-[oklch(0.14_0.015_245)]'
              : 'text-[var(--text-muted)]'}"
          >
            Presence &amp; Config
          </button>
        </div>
        {#if !inline}
          <button
            type="button"
            onclick={handleClose}
            class="rounded-md border border-[var(--border-subtle)] bg-[var(--surface-panel)] px-2 py-0.5 text-[10px] font-medium text-[var(--text-primary)]"
          >
            Esc ×
          </button>
        {/if}
      </div>
    {/if}

    <div
      class="grid min-h-0 flex-1 gap-2.5 overflow-hidden {isWideMode ? 'grid-cols-2' : 'grid-cols-1'}"
    >
      <!-- LEFT PANE: HOST (Services/Daemons, Hardware Metrics, MPRIS+, GSConnect Devices, Ops) -->
      {#if showLeftPane}
        <section
          data-testid="host-left-pane"
          aria-label="Host health and hardware"
          class="ui-panel flex min-h-0 flex-col overflow-hidden"
        >
          <div class="shrink-0 border-b border-[var(--border-hairline)] px-3 py-2">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <h2 class="text-xs font-semibold tracking-tight text-[var(--text-heading)]">
                  Host
                </h2>
                <span
                  data-daemon-health={health.healthy ? 'ok' : 'degraded'}
                  class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold tabular-nums {health.healthy
                    ? 'border-[var(--ok-border)] bg-[var(--ok-surface)] text-[var(--tone-ok)]'
                    : 'border-[var(--bad-border)] bg-[var(--bad-surface)] text-[var(--tone-bad)]'}"
                >
                  <span
                    class="h-1.5 w-1.5 rounded-full {health.healthy ? 'bg-emerald-500 dark:bg-emerald-400' : 'bg-rose-500'}"
                  ></span>
                  <span>
                    {health.healthy
                      ? `${healthyDaemonCount || 5}/${daemonChips.length || 5} OK`
                      : `${health.failingCount} failing`}
                  </span>
                </span>
              </div>

              <div class="flex items-center gap-1.5">
                <button
                  type="button"
                  onclick={() => void appStore.refreshOverview(true)}
                  title="Refresh Host metrics"
                  aria-label="Refresh Host"
                  class="rounded-md border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-0.5 text-[11px] font-medium text-[var(--text-primary)] hover:border-[var(--border-strong)]"
                >
                  ↻
                </button>
                {#if !inline}
                  <button
                    type="button"
                    onclick={handleClose}
                    aria-label="Close Host Panel"
                    class="rounded-md border border-[var(--border-subtle)] px-2 py-0.5 text-[10px] font-medium text-[var(--text-primary)]"
                  >
                    Esc ×
                  </button>
                {/if}
              </div>
            </div>

            <!-- 5 Daemon LEDs always visible at top of Host pane -->
            <div class="mt-2 flex flex-wrap gap-1.5">
              {#each daemonChips as d (d.label)}
                {#if d.href}
                  <a
                    href={d.href}
                    target="_blank"
                    rel="noopener noreferrer"
                    class="inline-flex items-center gap-1.5 rounded-md border border-[var(--border-hairline)] bg-[var(--surface-elevated)] px-2 py-0.5 text-[10px] font-medium text-[var(--text-primary)] hover:border-[var(--accent-border)]"
                  >
                    <span class="h-1.5 w-1.5 rounded-full {d.ok ? 'bg-emerald-500 dark:bg-emerald-400' : 'bg-rose-500'}"></span>
                    <span>{d.label}</span>
                    <span class="font-mono text-[9px] text-[var(--text-muted)]">{d.sub}</span>
                  </a>
                {:else}
                  <span class="inline-flex items-center gap-1.5 rounded-md border border-[var(--border-hairline)] bg-[var(--surface-elevated)] px-2 py-0.5 text-[10px] font-medium text-[var(--text-primary)]">
                    <span class="h-1.5 w-1.5 rounded-full {d.ok ? 'bg-emerald-500 dark:bg-emerald-400' : 'bg-rose-500'}"></span>
                    <span>{d.label}</span>
                    <span class="font-mono text-[9px] text-[var(--text-muted)]">{d.sub}</span>
                  </span>
                {/if}
              {/each}
            </div>

            <!-- Host Sub-Tabs: 1 Inference | 2 System | 3 Devices -->
            <div class="mt-2 flex gap-1 overflow-x-auto" role="tablist" aria-label="Host sections">
              {#each hostTabs as tab (tab.key)}
                <button
                  type="button"
                  role="tab"
                  aria-selected={activeHostTab === tab.key}
                  onclick={() => selectHostTab(tab.key)}
                  class="inline-flex shrink-0 items-center gap-1 rounded-md border px-2 py-0.5 text-[11px] font-medium transition {activeHostTab === tab.key
                    ? 'border-[var(--accent-border)] bg-[var(--accent-surface)] text-[var(--text-heading)]'
                    : 'border-transparent text-[var(--text-muted)] hover:bg-[color-mix(in_oklab,var(--text-primary)_6%,transparent)] hover:text-[var(--text-primary)]'}"
                >
                  <span class="font-mono text-[9px] tabular-nums opacity-70">{tab.num}</span>
                  <span>{tab.label}</span>
                </button>
              {/each}
            </div>
          </div>

          <div class="thin-scroll min-h-0 flex-1 space-y-3 overflow-y-auto p-3">
            <!-- MPRIS+ Multi-Player Control Card (visible across Host tabs for instant audio access) -->
            <div class="ui-inset p-2.5" data-testid="host-mpris-card">
              <div class="flex items-center justify-between gap-2">
                <span class="text-[10px] font-semibold tracking-wider text-[var(--text-muted)] uppercase">
                  Desktop Music (MPRIS+)
                </span>
                <span
                  data-music-status={music.status}
                  class="rounded-full border px-1.5 py-0.2 text-[9px] font-semibold {music.status === 'playing'
                    ? 'border-[var(--ok-border)] bg-[var(--ok-surface)] text-[var(--tone-ok)]'
                    : music.status === 'paused'
                      ? 'border-[var(--warn-border)] bg-[var(--warn-surface)] text-[var(--tone-warn)]'
                      : 'border-[var(--border-hairline)] bg-[var(--surface-elevated)] text-[var(--text-muted)]'}"
                >
                  {music.status === 'playing' ? '▶ Playing' : music.status === 'paused' ? '⏸ Paused' : '⏹ Stopped'}
                </span>
              </div>

              <div class="mt-1.5 flex flex-wrap items-center gap-2">
                <div class="min-w-0 flex-1 text-[11px]">
                  {#if music.title || music.artist || music.player}
                    <div class="truncate font-medium text-[var(--text-primary)]">
                      {music.title || music.player}
                    </div>
                    <div class="truncate text-[10px] text-[var(--text-muted)]">
                      {[music.artist, music.player].filter(Boolean).join(' · ')}
                    </div>
                  {:else}
                    <div class="text-[var(--text-muted)]">
                      No active player{prefs.default_audio_player ? ` · Play launches ${prefs.default_audio_player}` : ''}
                    </div>
                  {/if}
                </div>

                {#if mprisPlayers.length > 0}
                  <select
                    aria-label="Select MPRIS player"
                    data-testid="host-mpris-player-select"
                    value={activeMprisPlayer}
                    onchange={(e) => {
                      selectedMprisPlayer = (e.currentTarget as HTMLSelectElement).value;
                    }}
                    class="max-w-[160px] rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-1.5 py-0.5 text-[10px] text-[var(--text-primary)]"
                  >
                    {#each mprisPlayers as pl (pl.name)}
                      <option value={pl.name}>
                        {pl.identity || pl.name.replace('org.mpris.MediaPlayer2.', '')}
                      </option>
                    {/each}
                  </select>
                {/if}
              </div>

              <div class="mt-2 flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  data-mpris-action="previous"
                  disabled={appStore.hostMediaBusy}
                  onclick={() =>
                    void appStore.controlHostMedia('previous', activeMprisPlayer || undefined)}
                  class="rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-0.5 text-[10px] font-medium text-[var(--text-primary)] disabled:opacity-40"
                >
                  ⏮ Prev
                </button>
                <button
                  type="button"
                  data-mpris-action="play_pause"
                  disabled={appStore.hostMediaBusy}
                  onclick={() =>
                    void appStore.controlHostMedia('play_pause', activeMprisPlayer || undefined)}
                  class="rounded border border-[var(--accent-border)] bg-[var(--accent-surface)] px-2 py-0.5 text-[10px] font-semibold text-[var(--accent)] disabled:opacity-40"
                >
                  {music.status === 'playing' ? '⏸ Pause' : '▶ Play'}
                </button>
                <button
                  type="button"
                  data-mpris-action="next"
                  disabled={appStore.hostMediaBusy}
                  onclick={() =>
                    void appStore.controlHostMedia('next', activeMprisPlayer || undefined)}
                  class="rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-0.5 text-[10px] font-medium text-[var(--text-primary)] disabled:opacity-40"
                >
                  ⏭ Next
                </button>
              </div>
            </div>

            {#if activeHostTab === 'inference'}
              <div class="space-y-3" data-host-tab="inference">
                {#if gpus.length === 0}
                  <div class="rounded-lg border border-dashed border-[var(--border-subtle)] p-4 text-center text-xs text-[var(--text-muted)]">
                    No GPU telemetry reported by host bridge.
                  </div>
                {:else}
                  {#each gpus.map((g) => ({ g, vram: gpuVramStats(g) })) as { g, vram }, idx (g.card ?? idx)}
                    <div class="ui-inset p-3">
                      <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
                        <span class="font-semibold tabular-nums text-[var(--text-heading)]">
                          {g.name || g.card || 'GPU'} · {fmtMiB(vram.usedMib)} / {fmtMiB(vram.totalMib)} VRAM
                        </span>
                        <span class="font-mono text-[11px] tabular-nums text-[var(--tone-ok)]">
                          {fmtTempC(g.temp_edge_c)}
                        </span>
                      </div>
                      <div class="mt-2 h-2 w-full overflow-hidden rounded-full bg-[color-mix(in_oklab,var(--text-primary)_10%,transparent)]">
                        <div
                          class="h-full rounded-full {vram.pct >= 90
                            ? 'bg-rose-500'
                            : vram.pct >= 75
                              ? 'bg-amber-500'
                              : 'bg-[var(--accent)]'}"
                          style={`width: ${vram.pct}%`}
                        ></div>
                      </div>
                      <div class="mt-2 flex flex-wrap gap-1.5 text-[10px] tabular-nums">
                        <span class="rounded bg-[var(--surface-elevated)] px-2 py-0.5 text-[var(--text-primary)]">
                          Busy: {g.gpu_busy_percent !== null && g.gpu_busy_percent !== undefined ? `${g.gpu_busy_percent}%` : '—'}
                        </span>
                        <span class="rounded bg-[var(--surface-elevated)] px-2 py-0.5 text-[var(--text-primary)]">
                          Junction: {fmtTempC(g.temp_junction_c)}
                        </span>
                        {#if infRouter?.slots}
                          <span class="rounded bg-[var(--surface-elevated)] px-2 py-0.5 text-[var(--text-primary)]">
                            Strata Slots: {infRouter.slots.active}/{infRouter.slots.total}
                          </span>
                        {/if}
                        {#if infHost?.s3_hook}
                          <span class="rounded bg-[var(--surface-elevated)] px-2 py-0.5 text-[var(--text-primary)]">
                            S3 Hook: {infHost.s3_hook.installed ? 'ok' : 'missing'}
                          </span>
                        {/if}
                      </div>
                    </div>
                  {/each}
                {/if}

                <div class="overflow-hidden rounded-lg border border-[var(--border-hairline)] bg-[var(--surface-canvas)]">
                  <div class="flex items-center justify-between border-b border-[var(--border-hairline)] px-3 py-1.5 text-xs">
                    <span class="font-semibold text-[var(--text-heading)]">24h Model → Agent</span>
                    <a
                      href={infRouter?.ui_url || 'http://127.0.0.1:21080/ui'}
                      target="_blank"
                      rel="noopener noreferrer"
                      class="font-medium text-[var(--accent)] hover:underline"
                    >
                      :21080/ui ↗
                    </a>
                  </div>
                  {#if modelsHierarchy.length === 0}
                    <p class="p-3 text-center text-xs text-[var(--text-muted)]">No hierarchical model usage reported yet.</p>
                  {:else}
                    <div class="divide-y divide-[var(--border-hairline)]">
                      {#each hierarchyRows as grp (grp.model)}
                        <div class="grid grid-cols-[minmax(120px,1.5fr)_52px_64px_64px] items-center gap-2 bg-[var(--surface-elevated)] px-3 py-1.5 text-xs">
                          <span class="truncate font-mono font-semibold text-[var(--accent)]">{grp.model}</span>
                          <span class="text-right font-mono tabular-nums">{fmtCompactNumber(grp.calls)}</span>
                          <span class="text-right font-mono tabular-nums">{grp.totalTokens > 0 ? fmtCompactNumber(grp.totalTokens) : '—'}</span>
                          <span class="text-right font-mono tabular-nums text-[var(--tone-ok)]">
                            {typeof grp.avg_tok_per_sec === 'number' ? `${grp.avg_tok_per_sec.toFixed(1)} t/s` : '—'}
                          </span>
                        </div>
                        {#each grp.agentRows as ag (`${grp.model}:${ag.agent}`)}
                          <div class="grid grid-cols-[minmax(120px,1.5fr)_52px_64px_64px] items-center gap-2 px-3 py-1 text-[11px]">
                            <span class="truncate pl-2 font-mono text-[var(--text-muted)]">|_ {ag.agent}</span>
                            <span class="text-right font-mono tabular-nums text-[var(--text-muted)]">{fmtCompactNumber(ag.calls)}</span>
                            <span class="text-right font-mono tabular-nums text-[var(--text-muted)]">{ag.totalTokens > 0 ? fmtCompactNumber(ag.totalTokens) : '—'}</span>
                            <span class="text-right font-mono tabular-nums text-[var(--tone-ok)]">
                              {typeof ag.avg_tok_per_sec === 'number' ? `${ag.avg_tok_per_sec.toFixed(1)} t/s` : '—'}
                            </span>
                          </div>
                        {/each}
                      {/each}
                    </div>
                  {/if}
                </div>

                {#if infRouter?.backends && infRouter.backends.length > 0}
                  <div class="overflow-hidden rounded-lg border border-[var(--border-hairline)] bg-[var(--surface-canvas)]">
                    <div class="border-b border-[var(--border-hairline)] px-3 py-1.5 text-xs font-semibold text-[var(--text-heading)]">
                      Inference Backends
                    </div>
                    <table class="w-full text-left text-xs">
                      <thead class="border-b border-[var(--border-hairline)] text-[10px] text-[var(--text-muted)]">
                        <tr>
                          <th class="px-2.5 py-1">Role</th>
                          <th class="px-2.5 py-1">Status</th>
                          <th class="px-2.5 py-1">Port</th>
                          <th class="px-2.5 py-1">Alias</th>
                          <th class="px-2.5 py-1 text-right">24h</th>
                        </tr>
                      </thead>
                      <tbody class="divide-y divide-[var(--border-hairline)]">
                        {#each infRouter.backends as b (b.role)}
                          <tr>
                            <td class="px-2.5 py-1 font-mono text-[var(--accent)]">{b.role}</td>
                            <td class="px-2.5 py-1">
                              <span class="rounded-full border px-1.5 py-0.2 text-[10px] {b.online
                                ? 'border-[var(--ok-border)] bg-[var(--ok-surface)] text-[var(--tone-ok)]'
                                : 'border-[var(--border-hairline)] text-[var(--text-muted)]'}">
                                {b.status}
                              </span>
                            </td>
                            <td class="px-2.5 py-1 font-mono tabular-nums text-[var(--text-muted)]">{b.port ?? '—'}</td>
                            <td class="px-2.5 py-1 font-mono text-[10px] text-[var(--text-primary)]">{b.alias ?? '—'}</td>
                            <td class="px-2.5 py-1 text-right font-mono tabular-nums text-[var(--text-primary)]">{fmtCompactNumber(b.calls_24h)}</td>
                          </tr>
                        {/each}
                      </tbody>
                    </table>
                  </div>
                {/if}
              </div>

            {:else if activeHostTab === 'system'}
              <div class="space-y-3" data-host-tab="system">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <span class="text-[10px] font-semibold tracking-wider text-[var(--text-muted)] uppercase">
                    Systemd Units &amp; Processes
                  </span>
                  <div class="flex items-center gap-1 text-xs">
                    {#each ['all', 'mypai', 'inference'] as const as f (f)}
                      <button
                        type="button"
                        onclick={() => (procsFilter = f)}
                        class="rounded border px-2 py-0.5 text-[10px] font-medium capitalize {procsFilter === f
                          ? 'border-[var(--accent-border)] bg-[var(--accent-surface)] text-[var(--text-heading)]'
                          : 'border-[var(--border-hairline)] bg-[var(--surface-elevated)] text-[var(--text-muted)]'}"
                      >
                        {f}
                      </button>
                    {/each}
                  </div>
                </div>

                {#each [
                  ...(procsFilter !== 'inference'
                    ? [{ label: 'MyPAI (mypai.target)', data: overview?.host?.mypai, rows: collectUnits(overview?.host?.mypai) }]
                    : []),
                  ...(procsFilter !== 'mypai'
                    ? [{ label: 'Local Inference (local-inference.target)', data: overview?.host?.local_inference, rows: collectUnits(overview?.host?.local_inference) }]
                    : []),
                ] as grp (grp.label)}
                  <div class="overflow-hidden rounded-lg border border-[var(--border-hairline)] bg-[var(--surface-canvas)]">
                    <div class="flex items-center justify-between border-b border-[var(--border-hairline)] px-3 py-1.5 text-xs">
                      <span class="font-semibold text-[var(--text-heading)]">{grp.label}</span>
                      <span class="font-mono text-[10px] tabular-nums text-[var(--text-muted)]">
                        {grp.data?.summary?.active_services ?? grp.data?.summary?.active ?? 0}/{grp.data?.summary?.total_services ?? grp.rows.length} active · {Math.round(Number(grp.data?.summary?.total_memory_mib ?? 0))} MiB
                      </span>
                    </div>
                    {#if grp.rows.length === 0}
                      <div class="p-3 text-center text-xs text-[var(--text-muted)]">{grp.data?.error || 'No systemd units loaded.'}</div>
                    {:else}
                      <table class="w-full text-left text-xs">
                        <thead class="border-b border-[var(--border-hairline)] text-[10px] text-[var(--text-muted)]">
                          <tr>
                            <th class="px-2.5 py-1">Unit</th>
                            <th class="px-2.5 py-1">State</th>
                            <th class="px-2.5 py-1">PID</th>
                            <th class="px-2.5 py-1 text-right">RAM</th>
                          </tr>
                        </thead>
                        <tbody class="divide-y divide-[var(--border-hairline)]">
                          {#each grp.rows as u, idx (u.id ?? u.name ?? idx)}
                            <tr>
                              <td class="px-2.5 py-1 font-mono text-[11px]">{u.id || u.name}</td>
                              <td class="px-2.5 py-1">
                                <span class="rounded-full border px-1.5 py-0.2 text-[10px] {u.active_state === 'active'
                                  ? 'border-[var(--ok-border)] bg-[var(--ok-surface)] text-[var(--tone-ok)]'
                                  : u.active_state === 'failed'
                                    ? 'border-[var(--bad-border)] bg-[var(--bad-surface)] text-[var(--tone-bad)]'
                                    : 'border-[var(--warn-border)] bg-[var(--warn-surface)] text-[var(--tone-warn)]'}">
                                  {u.active_state}{u.sub_state ? ` (${u.sub_state})` : ''}
                                </span>
                              </td>
                              <td class="px-2.5 py-1 font-mono tabular-nums text-[var(--text-muted)]">{u.main_pid ?? '—'}</td>
                              <td class="px-2.5 py-1 text-right font-mono tabular-nums text-[var(--text-muted)]">
                                {u.memory_mib !== null && u.memory_mib !== undefined ? `${u.memory_mib} MiB` : '—'}
                              </td>
                            </tr>
                          {/each}
                        </tbody>
                      </table>
                    {/if}
                  </div>
                {/each}

                {#each [
                  ...(procsFilter !== 'inference'
                    ? [{ label: 'mypai.slice', data: overview?.host?.procs, unitEntries: groupProcsByUnit(overview?.host?.procs, 'mypai.slice') }]
                    : []),
                  ...(procsFilter !== 'mypai'
                    ? [{ label: 'local-inference.slice', data: overview?.host?.local_inference_procs, unitEntries: groupProcsByUnit(overview?.host?.local_inference_procs, 'local-inference.slice') }]
                    : []),
                ] as pgrp (pgrp.label)}
                  <div class="ui-inset p-3">
                    <div class="mb-2 flex items-center justify-between text-xs">
                      <span class="font-semibold text-[var(--text-heading)]">{pgrp.label}</span>
                      <span class="font-mono text-[10px] tabular-nums text-[var(--text-muted)]">
                        {pgrp.data?.summary?.total_processes ?? pgrp.data?.summary?.process_count ?? 0} procs · {Math.round(Number(pgrp.data?.summary?.total_rss_mib ?? 0))} MiB RSS
                      </span>
                    </div>
                    {#if pgrp.unitEntries.length === 0}
                      <p class="text-xs text-[var(--text-muted)]">{pgrp.data?.error || 'No processes in slice.'}</p>
                    {:else}
                      <div class="space-y-2">
                        {#each pgrp.unitEntries as [unitName, nodes] (unitName)}
                          <div>
                            <div class="mb-0.5 text-[10px] font-semibold text-[var(--accent)]">{unitName}</div>
                            <ProcTreeBranch {nodes} />
                          </div>
                        {/each}
                      </div>
                    {/if}
                  </div>
                {/each}
              </div>

            {:else}
              <div class="space-y-3" data-host-tab="devices">
                <div class="flex items-center justify-between text-xs">
                  <span class="font-medium text-[var(--text-primary)]">GSConnect Devices ({devices.length})</span>
                  <span class="text-[10px] text-[var(--text-muted)]">
                    {devicesSnap?.available ? `${devicesSnap.connected_count} connected` : 'GSConnect unavailable'}
                  </span>
                </div>

                {#if devices.length === 0}
                  <div class="rounded-lg border border-dashed border-[var(--border-subtle)] p-6 text-center text-xs text-[var(--text-muted)]">
                    {devicesSnap?.error || 'No paired GSConnect devices discovered.'}
                  </div>
                {:else}
                  {#each devices as dev (dev.id)}
                    <div class="ui-inset space-y-2 p-3">
                      <div class="flex flex-wrap items-center justify-between gap-2">
                        <div>
                          <div class="flex items-center gap-1.5">
                            <span class="text-xs font-semibold text-[var(--text-heading)]">{dev.name}</span>
                            <span class="rounded-full border px-1.5 py-0.2 text-[10px] font-semibold {dev.connected
                              ? 'border-[var(--ok-border)] bg-[var(--ok-surface)] text-[var(--tone-ok)]'
                              : 'border-[var(--border-hairline)] text-[var(--text-muted)]'}">
                              {dev.connected ? 'Connected' : dev.reachable ? 'Reachable' : 'Offline'}
                            </span>
                          </div>
                          <div class="mt-0.5 font-mono text-[10px] text-[var(--text-muted)]">{dev.id} · {dev.type}</div>
                        </div>
                        {#if dev.battery_level !== null && dev.battery_level !== undefined}
                          <span class="rounded border border-[var(--border-hairline)] bg-[var(--surface-elevated)] px-2 py-0.5 font-mono text-[11px] tabular-nums">
                            {dev.battery_level}%{dev.battery_charging ? ' ⚡' : ''}
                          </span>
                        {/if}
                      </div>

                      <div class="flex flex-wrap items-center gap-1.5">
                        <button
                          type="button"
                          disabled={!dev.connected || busyDeviceAction !== null}
                          onclick={() => void runDeviceAction(dev.id, 'ping')}
                          class="rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-0.5 text-[11px] font-medium disabled:opacity-40"
                        >
                          Ping
                        </button>
                        <button
                          type="button"
                          disabled={!dev.connected || busyDeviceAction !== null}
                          onclick={() => void runDeviceAction(dev.id, 'ring')}
                          class="rounded border border-[var(--warn-border)] bg-[var(--warn-surface)] px-2 py-0.5 text-[11px] font-medium text-[var(--tone-warn)] disabled:opacity-40"
                        >
                          Ring Phone
                        </button>
                        <button
                          type="button"
                          disabled={!dev.connected || busyDeviceAction !== null}
                          onclick={() => void runDeviceAction(dev.id, 'media_pause')}
                          class="rounded border border-[var(--accent-border)] bg-[var(--accent-surface)] px-2 py-0.5 text-[11px] font-medium text-[var(--accent)] disabled:opacity-40"
                        >
                          Pause Media
                        </button>
                      </div>

                      <div class="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                        <div class="flex gap-1">
                          <input
                            type="url"
                            placeholder="https://… to share"
                            value={shareUrlDrafts[dev.id] ?? ''}
                            oninput={(e) => {
                              shareUrlDrafts = { ...shareUrlDrafts, [dev.id]: (e.currentTarget as HTMLInputElement).value };
                            }}
                            class="min-w-0 flex-1 rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-1 text-[11px]"
                          />
                          <button
                            type="button"
                            disabled={!dev.connected || busyDeviceAction !== null}
                            onclick={() => void runDeviceAction(dev.id, 'share_url')}
                            class="shrink-0 rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-1 text-[11px] disabled:opacity-40"
                          >
                            Share URL
                          </button>
                        </div>
                        <div class="flex gap-1">
                          <input
                            type="text"
                            placeholder="Text snippet…"
                            value={shareTextDrafts[dev.id] ?? ''}
                            oninput={(e) => {
                              shareTextDrafts = { ...shareTextDrafts, [dev.id]: (e.currentTarget as HTMLInputElement).value };
                            }}
                            class="min-w-0 flex-1 rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-1 text-[11px]"
                          />
                          <button
                            type="button"
                            disabled={!dev.connected || busyDeviceAction !== null}
                            onclick={() => void runDeviceAction(dev.id, 'share_text')}
                            class="shrink-0 rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-1 text-[11px] disabled:opacity-40"
                          >
                            Share Text
                          </button>
                        </div>
                      </div>
                    </div>
                  {/each}
                {/if}
              </div>
            {/if}

            {#if !appStore.isDropdownSurface}
              <div class="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border-hairline)] pt-2.5 text-[11px]">
                <div class="text-[var(--text-muted)]">
                  <span class="font-semibold text-[var(--text-primary)]">{appStore.session?.username ?? 'principal'}</span>
                  · expires {fmtRelativeTime(appStore.session?.expires_at, clockStore.nowMs)}
                </div>
                <button
                  type="button"
                  onclick={() => void appStore.logout()}
                  class="rounded border border-[var(--bad-border)] bg-[var(--bad-surface)] px-2.5 py-0.5 text-[10px] font-semibold text-[var(--tone-bad)]"
                >
                  Sign Out
                </button>
              </div>
            {/if}
          </div>
        </section>
      {/if}

      <!-- RIGHT PANE: PRESENCE & CONFIG (4-Mode Routing + ALL Consolidated /ui/preferences) -->
      {#if showRightPane}
        <section
          data-testid="host-presence-config-pane"
          aria-label="Presence and Config"
          class="ui-panel flex min-h-0 flex-col overflow-hidden"
        >
          <div class="flex shrink-0 items-center justify-between gap-2 border-b border-[var(--border-hairline)] px-3 py-2">
            <div class="flex items-center gap-2">
              <h2 class="text-xs font-semibold tracking-tight text-[var(--text-heading)]">
                Presence &amp; Config
              </h2>
              {#if appStore.uiPreferencesPartial}
                <span
                  data-testid="preferences-partial-badge"
                  title={appStore.uiPreferencesHostError || 'Host bridge offline — Gateway prefs saved'}
                  class="rounded-full border border-[var(--warn-border)] bg-[var(--warn-surface)] px-2 py-0.2 text-[9px] font-semibold text-[var(--tone-warn)]"
                >
                  Partial (Host Offline)
                </span>
              {/if}
            </div>
            <span class="font-mono text-[10px] text-[var(--text-muted)]">
              {appStore.uiPreferencesBusy ? 'Saving…' : 'Synced'}
            </span>
          </div>

          <div class="thin-scroll min-h-0 flex-1 space-y-3 overflow-y-auto p-3" data-host-tab="presence">
            <!-- 1. Presence & 4-Mode Routing -->
            <div class="ui-inset space-y-2.5 p-3">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="text-[10px] font-semibold tracking-wider text-[var(--text-muted)] uppercase">
                  Presence &amp; Routing
                </span>
                <span class="rounded-full border border-[var(--accent-border)] bg-[var(--accent-surface)] px-2 py-0.5 text-[10px] font-medium text-[var(--accent)]">
                  {effectiveDeliveryLabel}
                </span>
              </div>

              <div class="grid grid-cols-4 gap-1.5" role="radiogroup" aria-label="Routing mode">
                {#each routingModes as rm (rm.key)}
                  <button
                    type="button"
                    role="radio"
                    aria-checked={curRoutingMode === rm.key}
                    onclick={() => void appStore.updateRoutingMode(rm.key)}
                    class="rounded-lg border px-2 py-1 text-[11px] font-semibold transition {curRoutingMode === rm.key
                      ? rm.key === 'dnd'
                        ? 'border-[var(--warn-border)] bg-[var(--warn-surface)] text-[var(--tone-warn)]'
                        : 'border-[var(--accent-border)] bg-[var(--accent-surface)] text-[var(--text-heading)]'
                      : 'border-[var(--border-hairline)] bg-[var(--surface-elevated)] text-[var(--text-muted)] hover:border-[var(--border-subtle)]'}"
                  >
                    {rm.label}
                  </button>
                {/each}
              </div>

              <div class="grid grid-cols-2 gap-2 text-[11px]">
                <div class="rounded border border-[var(--border-hairline)] bg-[var(--surface-elevated)] px-2.5 py-1.5">
                  <div class="text-[10px] text-[var(--text-muted)]">Last Interaction</div>
                  <div class="flex items-center justify-between font-semibold text-[var(--text-primary)]">
                    <span>{lastSurfaceLabel}</span>
                    <span class="font-mono text-[10px] font-normal tabular-nums text-[var(--text-muted)]">
                      {presence?.last_interaction_at
                        ? fmtRelativeTime(presence.last_interaction_at, clockStore.nowMs)
                        : '—'}
                    </span>
                  </div>
                  <div class="text-[10px] text-[var(--text-muted)]">{starterContinuityLabel}</div>
                </div>

                <div class="rounded border border-[var(--border-hairline)] bg-[var(--surface-elevated)] px-2.5 py-1.5">
                  <div class="flex items-center justify-between text-[10px] text-[var(--text-muted)]">
                    <span>Silent Hours</span>
                    <span class={silentActive ? 'font-semibold text-[var(--tone-warn)]' : ''}>
                      {silentActive ? 'Active' : 'Off'}
                    </span>
                  </div>
                  <div class="font-mono font-semibold tabular-nums text-[var(--text-primary)]">
                    {silentHours ? `${silentHours.start}–${silentHours.end}` : '23:00–07:30'}
                  </div>
                  <div class="text-[10px] text-[var(--text-muted)]">
                    {mobileConnected ? `${mobileDeviceName}${batteryLevel !== null ? ` · ${batteryLevel}%${batteryCharging ? '⚡' : ''}` : ''}` : 'Mobile offline'}
                    {phoneCallActive ? ' · IN CALL' : ''}
                    {mic.active ? ` · Mic: ${micModeLabel}` : ''}
                  </div>
                </div>
              </div>
            </div>

            <!-- 2. Appearance & Console Preferences (Single Source via GET/PATCH /ui/preferences) -->
            <div class="ui-inset space-y-2.5 p-3" data-testid="preferences-panel">
              <div class="text-[10px] font-semibold tracking-wider text-[var(--text-muted)] uppercase">
                Appearance &amp; Console
              </div>

              <!-- Theme -->
              <div class="flex items-center justify-between gap-2 text-xs">
                <span class="text-[var(--text-primary)]">Theme</span>
                <div role="group" aria-label="Color scheme" class="inline-flex rounded-md border border-[var(--border-hairline)] bg-[var(--surface-elevated)] p-0.5">
                  {#each themeOptions as opt (opt.key)}
                    <button
                      type="button"
                      data-pref-theme={opt.key}
                      aria-pressed={themeStore.preference === opt.key}
                      onclick={() => void savePref({ theme: opt.key, color_scheme: opt.key })}
                      class="rounded px-2 py-0.5 text-[11px] font-medium transition {themeStore.preference === opt.key
                        ? 'bg-[var(--accent-surface)] font-semibold text-[var(--text-heading)]'
                        : 'text-[var(--text-muted)] hover:text-[var(--text-primary)]'}"
                    >
                      {opt.label}
                    </button>
                  {/each}
                </div>
              </div>

              <!-- Font Zoom -->
              <div class="flex items-center justify-between gap-2 text-xs">
                <span class="text-[var(--text-primary)]">Font Zoom</span>
                <div role="group" aria-label="Console font size" data-font-scale-controls="true" class="inline-flex items-center rounded-md border border-[var(--border-hairline)] bg-[var(--surface-elevated)] p-0.5">
                  <button
                    type="button"
                    disabled={themeStore.fontScale <= MIN_FONT_SCALE}
                    onclick={() => void savePref({ font_scale: Math.max(MIN_FONT_SCALE, themeStore.fontScale - 5) })}
                    class="rounded px-2 py-0.5 text-[11px] font-semibold disabled:opacity-35"
                    aria-label="Decrease font size"
                  >
                    A−
                  </button>
                  <button
                    type="button"
                    onclick={() => void savePref({ font_scale: 100 })}
                    class="min-w-[44px] px-1.5 py-0.5 text-center font-mono text-[11px] font-semibold tabular-nums text-[var(--accent)]"
                    aria-label={`Reset font size (currently ${themeStore.fontScale}%)`}
                  >
                    {themeStore.fontScale}%
                  </button>
                  <button
                    type="button"
                    disabled={themeStore.fontScale >= MAX_FONT_SCALE}
                    onclick={() => void savePref({ font_scale: Math.min(MAX_FONT_SCALE, themeStore.fontScale + 5) })}
                    class="rounded px-2 py-0.5 text-[11px] font-semibold disabled:opacity-35"
                    aria-label="Increase font size"
                  >
                    A+
                  </button>
                </div>
              </div>

              <!-- Focus Halo -->
              <div class="flex items-center justify-between gap-2 text-xs">
                <div>
                  <div class="text-[var(--text-primary)]">Focus Halo</div>
                  <div class="text-[10px] text-[var(--text-muted)]">Inset keyboard selection ring (Alt+Shift+H)</div>
                </div>
                <button
                  type="button"
                  role="switch"
                  data-pref-focus-halo="true"
                  aria-checked={appStore.focusHaloEnabled}
                  onclick={() => void savePref({ focus_halo: !appStore.focusHaloEnabled })}
                  class="rounded-full border px-2.5 py-0.5 font-mono text-[10px] font-semibold {appStore.focusHaloEnabled
                    ? 'border-[var(--accent-border)] bg-[var(--accent-surface)] text-[var(--accent)]'
                    : 'border-[var(--border-hairline)] bg-[var(--surface-elevated)] text-[var(--text-muted)]'}"
                >
                  {appStore.focusHaloEnabled ? 'ON' : 'OFF'}
                </button>
              </div>

              <!-- Half / Full Default -->
              <div class="flex items-center justify-between gap-2 text-xs">
                <span class="text-[var(--text-primary)]">Default Console Width</span>
                <div role="group" aria-label="Default console mode" class="inline-flex rounded-md border border-[var(--border-hairline)] bg-[var(--surface-elevated)] p-0.5">
                  {#each (['half', 'full'] as const satisfies readonly UiConsoleModePref[]) as mode (mode)}
                    <button
                      type="button"
                      data-pref-console-mode={mode}
                      aria-pressed={prefs.default_console_mode === mode}
                      onclick={() => void savePref({ default_console_mode: mode })}
                      class="rounded px-2.5 py-0.5 text-[11px] font-medium capitalize {prefs.default_console_mode === mode
                        ? 'bg-[var(--accent-surface)] font-semibold text-[var(--text-heading)]'
                        : 'text-[var(--text-muted)]'}"
                    >
                      {mode}
                    </button>
                  {/each}
                </div>
              </div>

              <!-- 3-Way Half-Console Dock Position -->
              <div class="flex items-center justify-between gap-2 text-xs">
                <span class="text-[var(--text-primary)]">Half-Console Dock</span>
                <div role="group" aria-label="Half-console dock position" class="inline-flex rounded-md border border-[var(--border-hairline)] bg-[var(--surface-elevated)] p-0.5">
                  {#each dockPositions as pos (pos.key)}
                    <button
                      type="button"
                      data-pref-dock-position={pos.key}
                      aria-pressed={prefs.half_console_position === pos.key}
                      onclick={() => void savePref({ half_console_position: pos.key })}
                      class="rounded px-2 py-0.5 text-[11px] font-medium {prefs.half_console_position === pos.key
                        ? 'bg-[var(--accent-surface)] font-semibold text-[var(--text-heading)]'
                        : 'text-[var(--text-muted)]'}"
                    >
                      {pos.label}
                    </button>
                  {/each}
                </div>
              </div>

              <!-- GNOME Top-Bar Toggles (show-myinfo, hide-activities-button) -->
              <div class="flex items-center justify-between gap-2 text-xs">
                <span class="text-[var(--text-primary)]">Show myinfo RAM/GPU</span>
                <button
                  type="button"
                  role="switch"
                  data-pref-show-myinfo="true"
                  aria-checked={prefs.show_myinfo}
                  onclick={() => void savePref({ show_myinfo: !prefs.show_myinfo })}
                  class="rounded-full border px-2.5 py-0.5 font-mono text-[10px] font-semibold {prefs.show_myinfo
                    ? 'border-[var(--ok-border)] bg-[var(--ok-surface)] text-[var(--tone-ok)]'
                    : 'border-[var(--border-hairline)] bg-[var(--surface-elevated)] text-[var(--text-muted)]'}"
                >
                  {prefs.show_myinfo ? 'ON' : 'OFF'}
                </button>
              </div>

              <!-- Friction Capture -->
              <div class="flex items-center justify-between gap-2 border-t border-[var(--border-hairline)] pt-2 text-xs">
                <div>
                  <div class="text-[var(--text-primary)]">Friction Capture</div>
                  <div class="text-[10px] text-[var(--text-muted)]">File session friction automatically to Ideas</div>
                </div>
                <button
                  type="button"
                  role="switch"
                  data-pref-friction-capture="true"
                  aria-checked={prefs.friction_capture_enabled}
                  onclick={() => void savePref({ friction_capture_enabled: !prefs.friction_capture_enabled })}
                  class="rounded-full border px-2.5 py-0.5 font-mono text-[10px] font-semibold {prefs.friction_capture_enabled
                    ? 'border-[var(--ok-border)] bg-[var(--ok-surface)] text-[var(--tone-ok)]'
                    : 'border-[var(--border-hairline)] bg-[var(--surface-elevated)] text-[var(--text-muted)]'}"
                >
                  {prefs.friction_capture_enabled ? 'ON' : 'OFF'}
                </button>
              </div>
            </div>

            <!-- 3. Bauchbinde (Lower-Third Insert) & Default Audio Player -->
            <div class="ui-inset space-y-2.5 p-3">
              <div class="text-[10px] font-semibold tracking-wider text-[var(--text-muted)] uppercase">
                Bauchbinde &amp; Audio
              </div>

              <div class="flex items-center justify-between gap-2 text-xs">
                <div>
                  <div class="text-[var(--text-primary)]">Bauchbinde Banner</div>
                  <div class="text-[10px] text-[var(--text-muted)]">Click-through lower-third cue (auto-pauses in DND/calls)</div>
                </div>
                <button
                  type="button"
                  role="switch"
                  data-pref-bauchbinde="true"
                  aria-checked={prefs.bauchbinde_enabled}
                  onclick={() => void savePref({ bauchbinde_enabled: !prefs.bauchbinde_enabled })}
                  class="rounded-full border px-2.5 py-0.5 font-mono text-[10px] font-semibold {prefs.bauchbinde_enabled
                    ? 'border-[var(--ok-border)] bg-[var(--ok-surface)] text-[var(--tone-ok)]'
                    : 'border-[var(--border-hairline)] bg-[var(--surface-elevated)] text-[var(--text-muted)]'}"
                >
                  {prefs.bauchbinde_enabled ? 'ON' : 'OFF'}
                </button>
              </div>

              <div class="grid grid-cols-2 gap-2 text-[11px]">
                <label class="space-y-0.5">
                  <span class="text-[var(--text-muted)]">Interval (s)</span>
                  <input
                    type="number"
                    min="5"
                    max="3600"
                    value={prefs.bauchbinde_interval_seconds}
                    onchange={(e) => {
                      const val = Number((e.currentTarget as HTMLInputElement).value);
                      if (Number.isFinite(val)) {
                        void savePref({ bauchbinde_interval_seconds: Math.max(5, Math.min(3600, Math.round(val))) });
                      }
                    }}
                    class="w-full rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-1 font-mono tabular-nums"
                  />
                </label>
                <label class="space-y-0.5">
                  <span class="text-[var(--text-muted)]">Duration (ms)</span>
                  <input
                    type="number"
                    min="1000"
                    max="60000"
                    step="500"
                    value={prefs.bauchbinde_duration_ms}
                    onchange={(e) => {
                      const val = Number((e.currentTarget as HTMLInputElement).value);
                      if (Number.isFinite(val)) {
                        void savePref({ bauchbinde_duration_ms: Math.max(1000, Math.min(60000, Math.round(val))) });
                      }
                    }}
                    class="w-full rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-1 font-mono tabular-nums"
                  />
                </label>
              </div>

              <div class="flex gap-1.5 text-[11px]">
                <input
                  type="text"
                  aria-label="Bauchbinde source file"
                  bind:value={bauchbindeSourceDraft}
                  placeholder="Optional lines file (e.g. stichworte-sammlung.txt)"
                  class="min-w-0 flex-1 rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-1 font-mono text-[10px]"
                />
                <button
                  type="button"
                  onclick={() => void savePref({ bauchbinde_source: bauchbindeSourceDraft.trim() })}
                  class="shrink-0 rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-1 text-[10px] font-medium"
                >
                  Save
                </button>
              </div>

              <div class="flex gap-1.5 text-[11px]">
                <input
                  type="text"
                  aria-label="Default audio player"
                  bind:value={defaultPlayerDraft}
                  placeholder="Default audio player command (e.g. strawberry)"
                  class="min-w-0 flex-1 rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-1 font-mono text-[10px]"
                />
                <button
                  type="button"
                  onclick={() => void savePref({ default_audio_player: defaultPlayerDraft.trim() })}
                  class="shrink-0 rounded border border-[var(--border-subtle)] bg-[var(--surface-elevated)] px-2 py-1 text-[10px] font-medium"
                >
                  Save
                </button>
              </div>
            </div>
          </div>
        </section>
      {/if}
    </div>
  </aside>
{/if}
