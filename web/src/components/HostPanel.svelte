<script lang="ts">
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
    GpuTelemetry,
    HostPanelTab,
    OverviewResponse,
    ProcNode,
    ProcsGroup,
    RoutingMode,
    SystemdUnit,
    UnitsGroup,
  } from '../lib/types';
  import ProcTreeBranch from './ProcTreeBranch.svelte';

  interface Props {
    initialOpen?: boolean;
    initialTab?: HostPanelTab;
    initialOverview?: OverviewResponse | null;
    wide?: boolean;
    inline?: boolean;
    onClose?: () => void;
  }

  let { initialOpen, initialTab, initialOverview, wide, inline = false, onClose }: Props = $props();

  const tabs: Array<{ key: HostPanelTab; num: number; label: string }> = [
    { key: 'presence', num: 1, label: 'Presence' },
    { key: 'inference', num: 2, label: 'Inference' },
    { key: 'system', num: 3, label: 'System' },
    { key: 'devices', num: 4, label: 'Devices' },
  ];

  const themeOptions: Array<{ key: ColorSchemePreference; label: string; title: string }> = [
    { key: 'system', label: 'A', title: 'Auto (system theme)' },
    { key: 'light', label: '☀', title: 'Light theme' },
    { key: 'dark', label: '☾', title: 'Dark theme' },
  ];

  const routingModes: Array<{ key: RoutingMode; label: string }> = [
    { key: 'auto', label: 'Auto' },
    { key: 'desktop', label: 'Desktop' },
    { key: 'mobile', label: 'Mobile' },
    { key: 'dnd', label: 'DND' },
  ];

  let localTab = $state<HostPanelTab | null>(null);
  let procsFilter = $state<'all' | 'mypai' | 'inference'>('all');
  let shareUrlDrafts = $state<Record<string, string>>({});
  let shareTextDrafts = $state<Record<string, string>>({});
  let busyDeviceAction = $state<string | null>(null);

  const isOpen = $derived<boolean>(inline || (initialOpen ?? appStore.drawerOpen));
  const isWideMode = $derived<boolean>(wide ?? appStore.isWide);
  const activeTab = $derived<HostPanelTab>(localTab ?? initialTab ?? appStore.hostPanelTab);
  const overview = $derived<OverviewResponse | null>(
    initialOverview !== undefined ? initialOverview : appStore.overview,
  );
  const health = $derived(computeHostHealth(overview));
  const presence = $derived(overview?.presence ?? null);
  const mobilePresence = $derived(overview?.mobile_presence ?? null);
  const daemons = $derived(overview?.daemons ?? null);

  const curRoutingMode = $derived<RoutingMode>(
    ((): RoutingMode => {
      const m = String(presence?.routing_mode ?? '').toLowerCase();
      if (m === 'auto' || m === 'desktop' || m === 'mobile' || m === 'dnd') return m;
      return presence?.manual_dnd ? 'dnd' : 'auto';
    })(),
  );

  // Domain 1: Last Chat Interaction + 2h Starter Continuity Countdown
  const lastSurfaceLabel = $derived.by(() => {
    const raw = String(
      presence?.last_interaction_surface ?? presence?.last_interaction_channel ?? 'webui',
    ).toLowerCase();
    if (raw === 'gnome-webview') return 'Console';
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

  // Domain 2: Desktop & Mobile Call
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

  // Domain 3: MPRIS Music & Mic Recording
  const music = $derived(
    presence?.desktop_music ?? { status: 'stopped' as const, player: '', title: '', artist: '' },
  );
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
      {
        label: 'Gateway',
        sub: ':22085',
        ok: Boolean(daemons.gateway?.ok),
        href: null as string | null,
      },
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

  function selectTab(tab: HostPanelTab): void {
    localTab = null;
    appStore.hostPanelTab = tab;
  }

  function handleClose(): void {
    if (onClose) {
      onClose();
    } else {
      appStore.closeHostPanel();
    }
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
      const idx = ['1', '2', '3', '4'].indexOf(ev.key);
      if (idx >= 0 && tabs[idx]) {
        ev.preventDefault();
        ev.stopPropagation();
        selectTab(tabs[idx].key);
        return;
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
</script>

<svelte:window onkeydown={handleKeydown} />

{#if isOpen}
  <aside
    id={inline ? 'host-spatial-panel' : 'host-panel'}
    aria-label="Host and Presence"
    class="{inline
      ? 'flex h-full min-h-0 w-full flex-col overflow-hidden rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/90'
      : `fixed top-2 right-2 bottom-[36px] z-40 flex flex-col overflow-hidden rounded-xl border border-slate-300/90 bg-white/98 shadow-2xl backdrop-blur-md dark:border-slate-700/90 dark:bg-slate-900/98 ${isWideMode ? 'w-[calc(50%-12px)]' : 'left-2'}`}"
  >
    <!-- Header: Title + Daemon Health Pill + 3-state Theme Switcher + Refresh + Esc Close -->
    <div class="shrink-0 border-b border-slate-200 px-3 py-2 dark:border-slate-800">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <h2 class="text-xs font-semibold tracking-tight text-slate-900 dark:text-slate-100">
            Host &amp; Presence
          </h2>
          <span
            data-daemon-health={health.healthy ? 'ok' : 'degraded'}
            class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold {health.healthy
              ? 'border-emerald-500/45 bg-emerald-500/12 text-emerald-700 dark:text-emerald-300'
              : 'border-rose-500/50 bg-rose-500/15 text-rose-700 dark:text-rose-200'}"
          >
            <span
              class="h-1.5 w-1.5 rounded-full {health.healthy ? 'bg-emerald-400' : 'bg-rose-500'}"
            ></span>
            <span>
              {health.healthy
                ? `${healthyDaemonCount || 5}/${daemonChips.length || 5} Daemons OK`
                : `${health.failingCount} failing`}
            </span>
          </span>
        </div>

        <div class="flex items-center gap-1.5">
          <!-- Console Font Size Stepper (A- | 100% | A+) -->
          <div
            role="group"
            aria-label="Console font size"
            data-font-scale-controls="true"
            class="inline-flex items-center rounded-md border border-slate-300 bg-slate-100 p-0.5 dark:border-slate-700 dark:bg-slate-950"
          >
            <button
              type="button"
              onclick={() => themeStore.stepFontScale(-1)}
              disabled={themeStore.fontScale <= MIN_FONT_SCALE}
              aria-label="Decrease font size"
              title="Decrease font size (Ctrl+-)"
              class="inline-flex h-5 items-center justify-center rounded px-1 text-[10px] font-semibold text-slate-600 transition hover:bg-white hover:text-slate-900 disabled:opacity-35 dark:text-slate-300 dark:hover:bg-slate-800 dark:hover:text-white"
            >
              A−
            </button>
            <button
              type="button"
              onclick={() => themeStore.resetFontScale()}
              aria-label={`Reset font size (currently ${themeStore.fontScale}%)`}
              title="Reset font size to 100% (Ctrl+0)"
              class="inline-flex h-5 min-w-[34px] items-center justify-center rounded px-1 font-mono text-[10px] font-semibold tabular-nums transition {themeStore.fontScale ===
              100
                ? 'text-slate-600 hover:bg-white hover:text-slate-900 dark:text-slate-300 dark:hover:bg-slate-800'
                : 'bg-white text-sky-700 shadow-xs ring-1 ring-slate-200 dark:bg-slate-800 dark:text-sky-200 dark:ring-slate-700'}"
            >
              {themeStore.fontScale}%
            </button>
            <button
              type="button"
              onclick={() => themeStore.stepFontScale(1)}
              disabled={themeStore.fontScale >= MAX_FONT_SCALE}
              aria-label="Increase font size"
              title="Increase font size (Ctrl++)"
              class="inline-flex h-5 items-center justify-center rounded px-1 text-[10px] font-semibold text-slate-600 transition hover:bg-white hover:text-slate-900 disabled:opacity-35 dark:text-slate-300 dark:hover:bg-slate-800 dark:hover:text-white"
            >
              A+
            </button>
          </div>

          <!-- 3-state Theme Switcher (Auto | Light | Dark) -->
          <div
            role="group"
            aria-label="Color scheme"
            class="inline-flex items-center rounded-md border border-slate-300 bg-slate-100 p-0.5 dark:border-slate-700 dark:bg-slate-950"
          >
            {#each themeOptions as opt (opt.key)}
              <button
                type="button"
                onclick={() => themeStore.setPreference(opt.key)}
                aria-pressed={themeStore.preference === opt.key}
                aria-label={opt.title}
                title={opt.title}
                class="inline-flex h-5 w-5 items-center justify-center rounded text-[10px] font-semibold transition {themeStore.preference ===
                opt.key
                  ? 'bg-white text-sky-700 shadow-xs ring-1 ring-slate-200 dark:bg-slate-800 dark:text-sky-200 dark:ring-slate-700'
                  : 'text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
              >
                {opt.label}
              </button>
            {/each}
          </div>

          <button
            type="button"
            onclick={() => void appStore.refreshOverview(true)}
            title="Refresh Host & Presence"
            aria-label="Refresh Host"
            class="rounded-md border border-slate-300 bg-slate-50 px-2 py-0.5 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300 dark:hover:bg-slate-800"
          >
            ↻
          </button>

          {#if !inline}
            <button
              type="button"
              onclick={handleClose}
              aria-label="Close Host Panel"
              class="rounded-md border border-slate-300 px-2 py-0.5 text-[10px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
            >
              Esc ×
            </button>
          {/if}
        </div>
      </div>

      <!-- 4 Sub-Tabs (1..4 when Host row is focused) -->
      <div class="mt-2 flex gap-1 overflow-x-auto" role="tablist" aria-label="Host panel sections">
        {#each tabs as tab (tab.key)}
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === tab.key}
            onclick={() => selectTab(tab.key)}
            class="inline-flex shrink-0 items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-medium transition {activeTab ===
            tab.key
              ? 'bg-sky-500/15 text-sky-700 ring-1 ring-sky-500/40 dark:bg-sky-500/20 dark:text-sky-200'
              : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-slate-100'}"
          >
            <span class="font-mono text-[9px] opacity-60">{tab.num}</span>
            <span>{tab.label}</span>
          </button>
        {/each}
      </div>
    </div>

    <!-- Scrollable Body -->
    <div class="thin-scroll flex-1 overflow-y-auto p-3">
      <!-- TAB 1: PRESENCE (4 Contextually Ordered Domains per §3.4 & §2.4 — NO GPU VRAM duplication!) -->
      {#if activeTab === 'presence'}
        <div class="space-y-3" data-host-tab="presence">
          <!-- Domain 1: Routing & Quiet Policy + Last Chat Interaction + Silent Hours -->
          <section class="rounded-xl border border-slate-200 bg-slate-50/80 p-3 dark:border-slate-800 dark:bg-slate-950/60">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
                Routing &amp; Quiet Policy
              </span>
              <span class="rounded-full border border-sky-500/35 bg-sky-500/10 px-2 py-0.5 text-[10px] font-medium text-sky-700 dark:text-sky-300">
                {effectiveDeliveryLabel}
              </span>
            </div>

            <div class="mt-2 grid grid-cols-4 gap-1.5" role="radiogroup" aria-label="Routing mode">
              {#each routingModes as rm (rm.key)}
                <button
                  type="button"
                  role="radio"
                  aria-checked={curRoutingMode === rm.key}
                  onclick={() => void appStore.updateRoutingMode(rm.key)}
                  class="rounded-lg border px-2 py-1 text-[11px] font-semibold transition {curRoutingMode ===
                  rm.key
                    ? rm.key === 'dnd'
                      ? 'border-amber-500/60 bg-amber-500/20 text-amber-900 dark:text-amber-100'
                      : 'border-sky-500/60 bg-sky-500/20 text-sky-800 dark:text-sky-100'
                    : 'border-slate-200 bg-white text-slate-600 hover:bg-slate-100 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800'}"
                >
                  {rm.label}
                </button>
              {/each}
            </div>

            <div class="mt-2.5 grid grid-cols-1 gap-2 sm:grid-cols-2">
              <div class="rounded-lg border border-slate-200/90 bg-white px-2.5 py-2 dark:border-slate-800 dark:bg-slate-900/80">
                <div class="text-[10px] font-medium text-slate-500 dark:text-slate-400">
                  Last Chat Interaction
                </div>
                <div class="mt-0.5 flex items-center justify-between gap-1 text-xs font-semibold text-slate-900 dark:text-slate-100">
                  <span>{lastSurfaceLabel}</span>
                  <span class="font-mono text-[10px] font-normal text-slate-500 dark:text-slate-400">
                    {presence?.last_interaction_at
                      ? fmtRelativeTime(presence.last_interaction_at, clockStore.nowMs)
                      : '—'}
                  </span>
                </div>
                <div class="mt-0.5 text-[10px] text-slate-500 dark:text-slate-400">
                  {starterContinuityLabel}
                </div>
              </div>

              <div class="rounded-lg border border-slate-200/90 bg-white px-2.5 py-2 dark:border-slate-800 dark:bg-slate-900/80">
                <div class="flex items-center justify-between gap-1 text-[10px] font-medium text-slate-500 dark:text-slate-400">
                  <span>Silent Hours ({silentHours?.timezone || 'Europe/Berlin'})</span>
                  <span
                    class="rounded-full px-1.5 py-0.2 text-[9px] font-semibold {silentActive
                      ? 'bg-amber-500/20 text-amber-800 dark:text-amber-200'
                      : 'bg-slate-200/80 text-slate-600 dark:bg-slate-800 dark:text-slate-400'}"
                  >
                    {silentActive ? 'Active' : 'Inactive'}
                  </span>
                </div>
                <div class="mt-0.5 font-mono text-xs font-semibold text-slate-900 dark:text-slate-100">
                  {silentHours ? `${silentHours.start}–${silentHours.end}` : '23:00–07:30'}
                  {#if silentHours?.next_change_at}
                    <span class="ml-1 font-sans text-[10px] font-normal text-slate-500 dark:text-slate-400">
                      ({fmtRelativeTime(silentHours.next_change_at, clockStore.nowMs)})
                    </span>
                  {/if}
                </div>
                <div class="mt-0.5 text-[10px] text-slate-500 dark:text-slate-400">
                  High-risk bypass: {presence?.high_risk_bypass_silent_hours === false ? 'OFF' : 'ON'}
                </div>
              </div>
            </div>
          </section>

          <!-- Domain 2: Live Presence Sensors (Desktop & Mobile) -->
          <section class="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            <!-- Desktop DND & Session -->
            <div class="rounded-xl border border-slate-200 bg-slate-50/80 p-3 dark:border-slate-800 dark:bg-slate-950/60">
              <div class="flex items-center justify-between gap-1">
                <span class="text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
                  Desktop Session &amp; DND
                </span>
                <span
                  class="rounded-full px-1.5 py-0.2 text-[9px] font-semibold {presence?.desktop_bridge_connected
                    ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                    : 'bg-rose-500/15 text-rose-700 dark:text-rose-200'}"
                >
                  {presence?.desktop_bridge_connected ? 'Bridge OK' : 'Bridge Offline'}
                </span>
              </div>

              <div class="mt-2 space-y-1 text-[11px]">
                <div class="flex items-center justify-between">
                  <span class="text-slate-500 dark:text-slate-400">Session</span>
                  <span class="font-medium text-slate-900 dark:text-slate-100">
                    {presence?.desktop_locked
                      ? 'Locked'
                      : presence?.desktop_active
                        ? 'Active (Unlocked)'
                        : 'Idle'}
                  </span>
                </div>
                <div class="flex items-center justify-between">
                  <span class="text-slate-500 dark:text-slate-400">GNOME DND</span>
                  <span class={presence?.desktop_dnd ? 'font-semibold text-amber-700 dark:text-amber-300' : 'text-slate-700 dark:text-slate-300'}>
                    {presence?.desktop_dnd ? 'ON' : 'OFF'}
                  </span>
                </div>
                <div class="flex items-center justify-between">
                  <span class="text-slate-500 dark:text-slate-400">Manual / Burst DND</span>
                  <span class={presence?.manual_dnd || presence?.burst_dnd ? 'font-semibold text-amber-700 dark:text-amber-300' : 'text-slate-700 dark:text-slate-300'}>
                    {presence?.manual_dnd ? 'Manual' : presence?.burst_dnd ? 'Burst' : 'OFF'}
                  </span>
                </div>
                {#if presence?.in_meeting}
                  <div class="flex items-center justify-between">
                    <span class="text-slate-500 dark:text-slate-400">Calendar</span>
                    <span class="rounded bg-amber-500/15 px-1.5 py-0.2 text-[10px] font-semibold text-amber-800 dark:text-amber-200">
                      In Meeting
                    </span>
                  </div>
                {/if}
              </div>
            </div>

            <!-- Mobile & Call (GSConnect) -->
            <div class="rounded-xl border border-slate-200 bg-slate-50/80 p-3 dark:border-slate-800 dark:bg-slate-950/60">
              <div class="flex items-center justify-between gap-1">
                <span class="text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
                  Mobile &amp; Call
                </span>
                <span
                  class="rounded-full px-1.5 py-0.2 text-[9px] font-semibold {mobileConnected
                    ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                    : presence?.lan_reachable
                      ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                      : 'bg-slate-200 text-slate-600 dark:bg-slate-800 dark:text-slate-400'}"
                >
                  {mobileConnected ? 'Connected' : presence?.lan_reachable ? 'Reachable' : 'Offline'}
                </span>
              </div>

              <div class="mt-2 space-y-1 text-[11px]">
                <div class="flex items-center justify-between gap-2">
                  <span class="truncate font-medium text-slate-900 dark:text-slate-100">
                    {mobileDeviceName}
                  </span>
                  {#if batteryLevel !== null}
                    <span class="shrink-0 font-mono text-[10px] text-slate-700 dark:text-slate-300">
                      {batteryLevel}%{batteryCharging ? ' ⚡' : ''}
                    </span>
                  {/if}
                </div>
                <div class="flex items-center justify-between pt-0.5">
                  <span class="text-slate-500 dark:text-slate-400">Call State</span>
                  {#if phoneCallActive}
                    <span
                      data-call-active="true"
                      class="inline-flex items-center gap-1 rounded-full border border-rose-500/50 bg-rose-500/20 px-2 py-0.2 text-[10px] font-semibold text-rose-700 dark:text-rose-200"
                    >
                      <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-rose-500"></span>
                      <span>{callState === 'ringing' ? 'Ringing' : `IN CALL · ${callState}`}</span>
                    </span>
                  {:else}
                    <span class="text-slate-700 dark:text-slate-300">Call: Idle</span>
                  {/if}
                </div>
              </div>
            </div>
          </section>

          <!-- Domain 3: Audio & Media Devices (MPRIS Desktop Music + Mic Recording) -->
          <section class="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            <!-- Desktop Music (MPRIS) -->
            <div class="rounded-xl border border-slate-200 bg-slate-50/80 p-3 dark:border-slate-800 dark:bg-slate-950/60">
              <div class="flex items-center justify-between gap-1">
                <span class="text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
                  Desktop Music (MPRIS)
                </span>
                <span
                  data-music-status={music.status}
                  class="rounded-full px-1.5 py-0.2 text-[9px] font-semibold {music.status === 'playing'
                    ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                    : music.status === 'paused'
                      ? 'bg-amber-500/15 text-amber-800 dark:text-amber-200'
                      : 'bg-slate-200 text-slate-600 dark:bg-slate-800 dark:text-slate-400'}"
                >
                  {music.status === 'playing'
                    ? '▶ Playing'
                    : music.status === 'paused'
                      ? '⏸ Paused'
                      : '⏹ Stopped'}
                </span>
              </div>

              <div class="mt-2 min-h-[28px] text-[11px]">
                {#if music.title || music.artist || music.player}
                  <div class="truncate font-medium text-slate-900 dark:text-slate-100">
                    {music.title || music.player}
                  </div>
                  <div class="truncate text-[10px] text-slate-500 dark:text-slate-400">
                    {[music.artist, music.player].filter(Boolean).join(' · ')}
                  </div>
                {:else}
                  <div class="text-slate-500 dark:text-slate-400">No active media player</div>
                {/if}
              </div>

              <div class="mt-2 flex items-center gap-1.5">
                <button
                  type="button"
                  data-mpris-action="play_pause"
                  disabled={appStore.hostMediaBusy}
                  onclick={() =>
                    void appStore.controlHostMedia(
                      'play_pause',
                      music.status !== 'stopped' ? music.player : undefined,
                    )}
                  class="rounded-md border border-slate-300 bg-white px-2 py-1 text-[10px] font-semibold text-slate-800 hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100 dark:hover:bg-slate-800"
                >
                  {music.status === 'playing' ? '⏸ Pause' : '▶ Play'}
                </button>
                <button
                  type="button"
                  data-mpris-action="next"
                  disabled={appStore.hostMediaBusy}
                  onclick={() =>
                    void appStore.controlHostMedia(
                      'next',
                      music.status !== 'stopped' ? music.player : undefined,
                    )}
                  class="rounded-md border border-slate-300 bg-white px-2 py-1 text-[10px] font-semibold text-slate-800 hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100 dark:hover:bg-slate-800"
                >
                  ⏭ Next
                </button>
              </div>
            </div>

            <!-- Microphone Recording -->
            <div class="rounded-xl border border-slate-200 bg-slate-50/80 p-3 dark:border-slate-800 dark:bg-slate-950/60">
              <div class="flex items-center justify-between gap-1">
                <span class="text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
                  Microphone Recording
                </span>
                <span
                  data-mic-recording={mic.active ? 'active' : 'idle'}
                  class="inline-flex items-center gap-1 rounded-full px-2 py-0.2 text-[9px] font-semibold {mic.active
                    ? 'border border-indigo-500/50 bg-indigo-500/20 text-indigo-700 dark:text-indigo-200'
                    : 'bg-slate-200 text-slate-600 dark:bg-slate-800 dark:text-slate-400'}"
                >
                  <span
                    class="h-1.5 w-1.5 rounded-full {mic.active
                      ? 'animate-pulse bg-indigo-500'
                      : 'bg-slate-400 dark:bg-slate-500'}"
                  ></span>
                  <span>{mic.active ? `Recording: ${micModeLabel}` : 'Idle'}</span>
                </span>
              </div>

              <div class="mt-2 space-y-1 text-[11px] text-slate-600 dark:text-slate-400">
                <div>
                  Audio stack: <span class="font-medium text-slate-800 dark:text-slate-200">PipeWire</span>
                </div>
                <div class="text-[10px]">
                  Dictate: <kbd class="rounded border border-slate-300 px-1 dark:border-slate-700">Ctrl+Alt+Space</kbd>
                  · Note: <kbd class="rounded border border-slate-300 px-1 dark:border-slate-700">Super+Shift+E</kbd>
                </div>
              </div>
            </div>
          </section>

          <!-- Domain 4: Infrastructure & 5 Daemon LEDs + Session / Sign Out (NO GPU VRAM duplication!) -->
          <section class="rounded-xl border border-slate-200 bg-slate-50/80 p-3 dark:border-slate-800 dark:bg-slate-950/60">
            <div class="text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
              Control Plane Daemons
            </div>

            <div class="mt-2 flex flex-wrap gap-1.5">
              {#each daemonChips as d (d.label)}
                {#if d.href}
                  <a
                    href={d.href}
                    target="_blank"
                    rel="noopener noreferrer"
                    class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-800 hover:border-sky-500/50 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200"
                  >
                    <span class="h-1.5 w-1.5 rounded-full {d.ok ? 'bg-emerald-400' : 'bg-rose-500'}"></span>
                    <span>{d.label}</span>
                    <span class="font-mono text-[10px] text-slate-500 dark:text-slate-400">{d.sub}</span>
                  </a>
                {:else}
                  <span
                    class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-800 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200"
                  >
                    <span class="h-1.5 w-1.5 rounded-full {d.ok ? 'bg-emerald-400' : 'bg-rose-500'}"></span>
                    <span>{d.label}</span>
                    <span class="font-mono text-[10px] text-slate-500 dark:text-slate-400">{d.sub}</span>
                  </span>
                {/if}
              {/each}
            </div>

            <div class="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-slate-200 pt-2.5 text-[11px] dark:border-slate-800">
              <div class="text-slate-600 dark:text-slate-400">
                <span class="font-semibold text-slate-800 dark:text-slate-200">
                  {appStore.session?.username ?? 'principal'}
                </span>
                · Cookie expires {fmtRelativeTime(appStore.session?.expires_at, clockStore.nowMs)}
              </div>
              <button
                type="button"
                onclick={() => void appStore.logout()}
                class="rounded-md border border-rose-500/45 bg-rose-500/12 px-2.5 py-1 text-[10px] font-semibold text-rose-700 hover:bg-rose-500/20 dark:text-rose-200"
              >
                Sign Out
              </button>
            </div>
          </section>
        </div>

      <!-- TAB 2: INFERENCE (GPU VRAM strictly here per §2.4) -->
      {:else if activeTab === 'inference'}
        <div class="space-y-3" data-host-tab="inference">
          <div class="grid grid-cols-1 gap-2.5">
            {#if gpus.length === 0}
              <div class="rounded-xl border border-dashed border-slate-300 p-4 text-center text-xs text-slate-500 dark:border-slate-800">
                No GPU telemetry reported by host bridge.
              </div>
            {:else}
              {#each gpus.map((g) => ({ g, vram: gpuVramStats(g) })) as { g, vram }, idx (g.card ?? idx)}
                <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-950/70">
                  <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
                    <span class="font-semibold text-slate-900 dark:text-slate-100">
                      {g.name || g.card || 'GPU'} · {fmtMiB(vram.usedMib)} / {fmtMiB(vram.totalMib)} VRAM
                    </span>
                    <span class="font-mono text-[11px] text-emerald-700 dark:text-emerald-300">
                      {fmtTempC(g.temp_edge_c)}
                    </span>
                  </div>
                  <div class="mt-2 h-2 w-full overflow-hidden rounded-full bg-slate-200 dark:bg-slate-800">
                    <div
                      class="h-full rounded-full {vram.pct >= 90
                        ? 'bg-rose-500'
                        : vram.pct >= 75
                          ? 'bg-amber-400'
                          : 'bg-sky-500 dark:bg-sky-400'}"
                      style={`width: ${vram.pct}%`}
                    ></div>
                  </div>
                  <div class="mt-2 flex flex-wrap gap-1.5 text-[10px]">
                    <span class="rounded bg-slate-200/80 px-2 py-0.5 text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                      Busy: {g.gpu_busy_percent !== null && g.gpu_busy_percent !== undefined ? `${g.gpu_busy_percent}%` : '—'}
                    </span>
                    <span class="rounded bg-slate-200/80 px-2 py-0.5 text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                      Junction: {fmtTempC(g.temp_junction_c)}
                    </span>
                    {#if infRouter?.slots}
                      <span class="rounded bg-slate-200/80 px-2 py-0.5 text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                        Strata Slots: {infRouter.slots.active}/{infRouter.slots.total}
                      </span>
                    {/if}
                    {#if infHost?.s3_hook}
                      <span class="rounded bg-slate-200/80 px-2 py-0.5 text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                        S3 Hook: {infHost.s3_hook.installed ? 'ok' : 'missing'}
                      </span>
                    {/if}
                  </div>
                </div>
              {/each}
            {/if}
          </div>

          <!-- 24h Model -> Agent Hierarchy -->
          <div class="overflow-hidden rounded-xl border border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/60">
            <div class="flex items-center justify-between border-b border-slate-200 px-3 py-2 text-xs dark:border-slate-800">
              <span class="font-semibold text-slate-800 dark:text-slate-200">
                24h Model → Agent Summary
              </span>
              <a
                href={infRouter?.ui_url || 'http://127.0.0.1:21080/ui'}
                target="_blank"
                rel="noopener noreferrer"
                class="font-medium text-sky-700 hover:underline dark:text-sky-300"
              >
                Open :21080/ui ↗
              </a>
            </div>

            {#if modelsHierarchy.length === 0}
              <p class="p-3 text-center text-xs text-slate-500">No hierarchical model usage reported yet.</p>
            {:else}
              <div class="divide-y divide-slate-200/70 dark:divide-slate-800/60">
                {#each hierarchyRows as grp (grp.model)}
                  <div class="grid grid-cols-[minmax(120px,1.5fr)_52px_64px_64px] items-center gap-2 bg-slate-100/70 px-3 py-1.5 text-xs dark:bg-slate-900/80">
                    <span class="truncate font-mono font-semibold text-sky-700 dark:text-sky-300" title={grp.model}>
                      {grp.model}
                    </span>
                    <span class="text-right font-mono tabular-nums">{fmtCompactNumber(grp.calls)}</span>
                    <span class="text-right font-mono tabular-nums">
                      {grp.totalTokens > 0 ? fmtCompactNumber(grp.totalTokens) : '—'}
                    </span>
                    <span class="text-right font-mono tabular-nums text-emerald-700 dark:text-emerald-300">
                      {typeof grp.avg_tok_per_sec === 'number' ? `${grp.avg_tok_per_sec.toFixed(1)} t/s` : '—'}
                    </span>
                  </div>
                  {#each grp.agentRows as ag (`${grp.model}:${ag.agent}`)}
                    <div class="grid grid-cols-[minmax(120px,1.5fr)_52px_64px_64px] items-center gap-2 px-3 py-1 text-[11px]">
                      <span class="truncate pl-2 font-mono text-slate-700 dark:text-slate-300" title={ag.agent}>
                        |_ {ag.agent}
                      </span>
                      <span class="text-right font-mono tabular-nums text-slate-500">{fmtCompactNumber(ag.calls)}</span>
                      <span class="text-right font-mono tabular-nums text-slate-500">
                        {ag.totalTokens > 0 ? fmtCompactNumber(ag.totalTokens) : '—'}
                      </span>
                      <span class="text-right font-mono tabular-nums text-emerald-700/90 dark:text-emerald-300/90">
                        {typeof ag.avg_tok_per_sec === 'number' ? `${ag.avg_tok_per_sec.toFixed(1)} t/s` : '—'}
                      </span>
                    </div>
                  {/each}
                {/each}
              </div>
            {/if}
          </div>

          {#if infRouter?.backends && infRouter.backends.length > 0}
            <div class="overflow-hidden rounded-xl border border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/60">
              <div class="border-b border-slate-200 px-3 py-1.5 text-xs font-semibold text-slate-800 dark:border-slate-800 dark:text-slate-200">
                Inference Backends
              </div>
              <table class="w-full text-left text-xs">
                <thead class="border-b border-slate-200 text-[10px] text-slate-500 dark:border-slate-800 dark:text-slate-400">
                  <tr>
                    <th class="px-2.5 py-1">Role</th>
                    <th class="px-2.5 py-1">Status</th>
                    <th class="px-2.5 py-1">Port</th>
                    <th class="px-2.5 py-1">Alias</th>
                    <th class="px-2.5 py-1">24h</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-slate-200 dark:divide-slate-800/60">
                  {#each infRouter.backends as b (b.role)}
                    <tr>
                      <td class="px-2.5 py-1 font-mono text-sky-700 dark:text-sky-300">{b.role}</td>
                      <td class="px-2.5 py-1">
                        <span
                          class="rounded-full border px-1.5 py-0.2 text-[10px] {b.online
                            ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-200'
                            : 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-400'}"
                        >
                          {b.status}
                        </span>
                      </td>
                      <td class="px-2.5 py-1 font-mono text-slate-600 dark:text-slate-400">{b.port ?? '—'}</td>
                      <td class="px-2.5 py-1 font-mono text-[10px] text-slate-700 dark:text-slate-300">{b.alias ?? '—'}</td>
                      <td class="px-2.5 py-1 text-slate-700 dark:text-slate-300">
                        {fmtCompactNumber(b.calls_24h)}
                      </td>
                    </tr>
                  {/each}
                </tbody>
              </table>
            </div>
          {/if}
        </div>

      <!-- TAB 3: SYSTEM (Control Plane + Systemd Units & Process Trees fused) -->
      {:else if activeTab === 'system'}
        <div class="space-y-3" data-host-tab="system">
          <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            {#if daemons}
              <a
                href={daemons.dagu.proxy_url || '/dagu/'}
                target="_blank"
                rel="noopener noreferrer"
                class="flex items-center justify-between rounded-xl border border-slate-200 bg-slate-50/70 p-3 hover:border-sky-500/50 dark:border-slate-800 dark:bg-slate-950/70"
              >
                <div>
                  <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">Dagu Workflows</div>
                  <div class="text-[10px] text-slate-500">
                    {daemons.dagu.active_runs ?? 0} active · /dagu/ ↗
                  </div>
                </div>
                <span class="h-2 w-2 rounded-full {daemons.dagu.ok ? 'bg-emerald-400' : 'bg-rose-500'}"></span>
              </a>

              <a
                href={daemons.local_router.url}
                target="_blank"
                rel="noopener noreferrer"
                class="flex items-center justify-between rounded-xl border border-slate-200 bg-slate-50/70 p-3 hover:border-sky-500/50 dark:border-slate-800 dark:bg-slate-950/70"
              >
                <div>
                  <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">Local Inference Router</div>
                  <div class="text-[10px] text-slate-500">
                    {daemons.local_router.models ?? 0} models · :21080 ↗
                  </div>
                </div>
                <span class="h-2 w-2 rounded-full {daemons.local_router.ok ? 'bg-emerald-400' : 'bg-rose-500'}"></span>
              </a>

              <a
                href={daemons.pulse.url || '/pulse/'}
                target="_blank"
                rel="noopener noreferrer"
                class="flex items-center justify-between rounded-xl border border-slate-200 bg-slate-50/70 p-3 hover:border-sky-500/50 dark:border-slate-800 dark:bg-slate-950/70"
              >
                <div>
                  <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">Pulse Scheduler</div>
                  <div class="text-[10px] text-slate-500">/pulse/ ↗</div>
                </div>
                <span class="h-2 w-2 rounded-full {daemons.pulse.ok ? 'bg-emerald-400' : 'bg-rose-500'}"></span>
              </a>

              <a
                href={daemons.syncthing.url}
                target="_blank"
                rel="noopener noreferrer"
                class="flex items-center justify-between rounded-xl border border-slate-200 bg-slate-50/70 p-3 hover:border-sky-500/50 dark:border-slate-800 dark:bg-slate-950/70"
              >
                <div>
                  <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">Syncthing</div>
                  <div class="text-[10px] text-slate-500">{daemons.syncthing.url} ↗</div>
                </div>
                <span class="h-2 w-2 rounded-full {daemons.syncthing.ok ? 'bg-emerald-400' : 'bg-rose-500'}"></span>
              </a>
            {/if}
          </div>

          <!-- Extended Systemd Units & Process Trees (fused from Procs) -->
          <div class="flex flex-wrap items-center justify-between gap-2 pt-1">
            <span class="text-[10px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
              Systemd Units &amp; Processes
            </span>
            <div class="flex items-center gap-1.5 text-xs">
              {#each ['all', 'mypai', 'inference'] as const as f (f)}
                <button
                  type="button"
                  onclick={() => (procsFilter = f)}
                  class="rounded-md border px-2 py-0.5 text-[11px] font-medium capitalize {procsFilter === f
                    ? 'border-sky-500/60 bg-sky-500/15 text-sky-700 dark:text-sky-200'
                    : 'border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300 dark:hover:bg-slate-800'}"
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
            <div class="overflow-hidden rounded-xl border border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/60">
              <div class="flex items-center justify-between border-b border-slate-200 px-3 py-1.5 text-xs dark:border-slate-800">
                <span class="font-semibold text-slate-800 dark:text-slate-200">{grp.label}</span>
                <span class="text-[10px] text-slate-500">
                  {grp.data?.summary?.active_services ?? grp.data?.summary?.active ?? 0}/{grp.data?.summary?.total_services ?? grp.rows.length} active · {Math.round(Number(grp.data?.summary?.total_memory_mib ?? 0))} MiB
                </span>
              </div>
              {#if grp.rows.length === 0}
                <div class="p-3 text-center text-xs text-slate-500">
                  {grp.data?.error || 'No systemd units loaded.'}
                </div>
              {:else}
                <table class="w-full text-left text-xs">
                  <thead class="border-b border-slate-200 text-[10px] text-slate-500 dark:border-slate-800">
                    <tr>
                      <th class="px-2.5 py-1">Unit</th>
                      <th class="px-2.5 py-1">State</th>
                      <th class="px-2.5 py-1">PID</th>
                      <th class="px-2.5 py-1">RAM</th>
                    </tr>
                  </thead>
                  <tbody class="divide-y divide-slate-200 dark:divide-slate-800/60">
                    {#each grp.rows as u, idx (u.id ?? u.name ?? idx)}
                      <tr>
                        <td class="px-2.5 py-1 font-mono text-[11px]">{u.id || u.name}</td>
                        <td class="px-2.5 py-1">
                          <span
                            class="rounded-full border px-1.5 py-0.2 text-[10px] {u.active_state === 'active'
                              ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-200'
                              : u.active_state === 'failed'
                                ? 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200'
                                : 'border-amber-500/40 bg-amber-500/15 text-amber-800 dark:text-amber-200'}"
                          >
                            {u.active_state}{u.sub_state ? ` (${u.sub_state})` : ''}
                          </span>
                        </td>
                        <td class="px-2.5 py-1 font-mono text-slate-500">{u.main_pid ?? '—'}</td>
                        <td class="px-2.5 py-1 font-mono text-slate-500">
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
            <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-950/60">
              <div class="mb-2 flex items-center justify-between text-xs">
                <span class="font-semibold text-slate-800 dark:text-slate-200">{pgrp.label}</span>
                <span class="text-[10px] text-slate-500">
                  {pgrp.data?.summary?.total_processes ?? pgrp.data?.summary?.process_count ?? 0} procs · {Math.round(Number(pgrp.data?.summary?.total_rss_mib ?? 0))} MiB RSS
                </span>
              </div>
              {#if pgrp.unitEntries.length === 0}
                <p class="text-xs text-slate-500">{pgrp.data?.error || 'No processes in slice.'}</p>
              {:else}
                <div class="space-y-2">
                  {#each pgrp.unitEntries as [unitName, nodes] (unitName)}
                    <div>
                      <div class="mb-0.5 text-[10px] font-semibold text-sky-700 dark:text-sky-300">{unitName}</div>
                      <ProcTreeBranch {nodes} />
                    </div>
                  {/each}
                </div>
              {/if}
            </div>
          {/each}

          <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-950/70">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="text-xs">
                <div class="font-semibold text-slate-800 dark:text-slate-200">
                  Signed in as <code class="text-sky-700 dark:text-sky-300">{appStore.session?.username ?? 'principal'}</code>
                </div>
                <div class="mt-0.5 text-[10px] text-slate-500">
                  Auth: {appStore.session?.auth_method ?? 'cookie'} · Expires {fmtRelativeTime(
                    appStore.session?.expires_at,
                    clockStore.nowMs,
                  )}
                </div>
              </div>
              <button
                type="button"
                onclick={() => void appStore.logout()}
                class="rounded-md border border-rose-500/50 bg-rose-500/15 px-3 py-1 text-xs font-semibold text-rose-700 hover:bg-rose-500/25 dark:text-rose-200"
              >
                Sign Out
              </button>
            </div>
          </div>
        </div>

      <!-- TAB 4: DEVICES (GSConnect Quick Actions) -->
      {:else if activeTab === 'devices'}
        <div class="space-y-3" data-host-tab="devices">
          <div class="flex items-center justify-between text-xs">
            <span class="font-medium text-slate-700 dark:text-slate-300">
              GSConnect Paired Devices ({devices.length})
            </span>
            <span class="text-[10px] text-slate-500">
              {devicesSnap?.available ? `${devicesSnap.connected_count} connected` : 'GSConnect unavailable'}
            </span>
          </div>

          {#if devices.length === 0}
            <div class="rounded-xl border border-dashed border-slate-300 p-6 text-center text-xs text-slate-500 dark:border-slate-800">
              {devicesSnap?.error || 'No paired GSConnect devices discovered.'}
            </div>
          {:else}
            {#each devices as dev (dev.id)}
              <div class="space-y-2.5 rounded-xl border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-950/70">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <div class="flex items-center gap-1.5">
                      <span class="text-xs font-semibold text-slate-900 dark:text-slate-100">{dev.name}</span>
                      <span
                        class="rounded-full border px-1.5 py-0.2 text-[10px] font-semibold {dev.connected
                          ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
                          : 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-400'}"
                      >
                        {dev.connected ? 'Connected' : dev.reachable ? 'Reachable' : 'Offline'}
                      </span>
                      {#if dev.phone_call_active}
                        <span class="rounded-full border border-rose-500/50 bg-rose-500/20 px-1.5 py-0.2 text-[10px] font-semibold text-rose-700 dark:text-rose-200">
                          {dev.call_state || 'in_call'}
                        </span>
                      {/if}
                    </div>
                    <div class="mt-0.5 font-mono text-[10px] text-slate-500">{dev.id} · {dev.type}</div>
                  </div>
                  {#if dev.battery_level !== null && dev.battery_level !== undefined}
                    <span class="rounded border border-slate-200 bg-white px-2 py-0.5 font-mono text-[11px] dark:border-slate-800 dark:bg-slate-900">
                      {dev.battery_level}%{dev.battery_charging ? ' ⚡' : ''}
                    </span>
                  {/if}
                </div>

                <div class="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    disabled={!dev.connected || busyDeviceAction !== null}
                    onclick={() => void runDeviceAction(dev.id, 'ping')}
                    class="rounded-md border border-slate-300 bg-white px-2 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
                  >
                    Ping
                  </button>
                  <button
                    type="button"
                    disabled={!dev.connected || busyDeviceAction !== null}
                    onclick={() => void runDeviceAction(dev.id, 'ring')}
                    class="rounded-md border border-amber-500/40 bg-amber-500/15 px-2 py-1 text-[11px] font-medium text-amber-800 hover:bg-amber-500/25 disabled:opacity-40 dark:text-amber-200"
                  >
                    Ring Phone
                  </button>
                  <button
                    type="button"
                    disabled={!dev.connected || busyDeviceAction !== null}
                    onclick={() => void runDeviceAction(dev.id, 'media_pause')}
                    class="rounded-md border border-sky-500/40 bg-sky-500/10 px-2 py-1 text-[11px] font-medium text-sky-700 hover:bg-sky-500/20 disabled:opacity-40 dark:text-sky-200"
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
                        shareUrlDrafts = {
                          ...shareUrlDrafts,
                          [dev.id]: (e.currentTarget as HTMLInputElement).value,
                        };
                      }}
                      class="min-w-0 flex-1 rounded-md border border-slate-300 bg-white px-2 py-1 text-[11px] dark:border-slate-700 dark:bg-slate-900"
                    />
                    <button
                      type="button"
                      disabled={!dev.connected || busyDeviceAction !== null}
                      onclick={() => void runDeviceAction(dev.id, 'share_url')}
                      class="shrink-0 rounded-md border border-slate-300 bg-white px-2 py-1 text-[11px] disabled:opacity-40 dark:border-slate-700 dark:bg-slate-800"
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
                        shareTextDrafts = {
                          ...shareTextDrafts,
                          [dev.id]: (e.currentTarget as HTMLInputElement).value,
                        };
                      }}
                      class="min-w-0 flex-1 rounded-md border border-slate-300 bg-white px-2 py-1 text-[11px] dark:border-slate-700 dark:bg-slate-900"
                    />
                    <button
                      type="button"
                      disabled={!dev.connected || busyDeviceAction !== null}
                      onclick={() => void runDeviceAction(dev.id, 'share_text')}
                      class="shrink-0 rounded-md border border-slate-300 bg-white px-2 py-1 text-[11px] disabled:opacity-40 dark:border-slate-700 dark:bg-slate-800"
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
    </div>
  </aside>
{/if}
