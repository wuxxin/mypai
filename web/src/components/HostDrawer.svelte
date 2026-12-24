<script lang="ts">
  import { clockStore } from '../lib/clock.svelte';
  import {
    fmtCompactNumber,
    fmtMiB,
    fmtRelativeTime,
    fmtTempC,
  } from '../lib/format';
  import { appStore } from '../lib/store.svelte';
  import { extractRouterHierarchy } from '../lib/telemetry';
  import type {
    DrawerTab,
    GpuTelemetry,
    ProcNode,
    ProcsGroup,
    SystemdUnit,
    UnitsGroup,
  } from '../lib/types';
  import Modal from './Modal.svelte';
  import ProcTreeBranch from './ProcTreeBranch.svelte';

  const tabs: Array<{ key: DrawerTab; label: string }> = [
    { key: 'inference', label: 'Inference' },
    { key: 'processes', label: 'Processes' },
    { key: 'devices', label: 'Devices' },
    { key: 'ops', label: 'System Ops' },
  ];

  // Processes filter
  let procsFilter = $state<'all' | 'mypai' | 'inference'>('all');

  // Device quick-action drafts keyed by device id
  let shareUrlDrafts = $state<Record<string, string>>({});
  let shareTextDrafts = $state<Record<string, string>>({});
  let busyDeviceAction = $state<string | null>(null);

  const infRouter = $derived(appStore.overview?.host?.inference_router ?? null);
  const infHost = $derived(appStore.overview?.host?.inference_host ?? null);
  const gpus = $derived(infHost?.gpus ?? []);
  const modelsHierarchy = $derived(extractRouterHierarchy(appStore.overview));
  const hierarchyRows = $derived(
    modelsHierarchy.map((grp) => ({
      ...grp,
      totalTokens:
        (grp.input_tokens ?? 0) + (grp.cached_tokens ?? 0) + (grp.output_tokens ?? 0),
      agentRows: grp.agents.map((ag) => ({
        ...ag,
        totalTokens: (ag.input_tokens ?? 0) + (ag.cached_tokens ?? 0) + (ag.output_tokens ?? 0),
      })),
    })),
  );
  const devicesSnap = $derived(appStore.overview?.host?.mobile_devices ?? null);
  const devices = $derived(devicesSnap?.devices ?? []);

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

<Modal
  open={appStore.drawerOpen}
  onClose={() => appStore.closeDrawer()}
  variant="drawer"
  maxWidthClass="max-w-3xl"
  zIndexClass="z-40"
  ariaLabel="HostDrawer"
  bodyClass="space-y-5 p-4"
>
  {#snippet header()}
    <div id="host-drawer" class="space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
            HostDrawer
          </h2>
          <span class="font-mono text-[11px] text-slate-500 dark:text-slate-400">(:22085/ui)</span>
        </div>
        <div class="flex items-center gap-2">
          <button
            type="button"
            onclick={() => void appStore.refreshOverview(true)}
            class="rounded-lg border border-slate-300 bg-slate-50 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300 dark:hover:bg-slate-800"
          >
            Refresh Host
          </button>
          <button
            type="button"
            onclick={() => appStore.closeDrawer()}
            class="rounded-lg border border-slate-300 px-2.5 py-1 text-xs text-slate-700 hover:bg-slate-100 hover:text-slate-950 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800 dark:hover:text-white"
          >
            Close
          </button>
        </div>
      </div>

      <!-- 4-Tab Bar (Sessions promoted to full-width #/sessions) -->
      <div class="flex gap-1 overflow-x-auto">
        {#each tabs as tab (tab.key)}
          <button
            type="button"
            onclick={() => (appStore.drawerTab = tab.key)}
            class="inline-flex shrink-0 items-center rounded-lg px-3 py-1.5 text-xs font-medium transition {appStore.drawerTab ===
            tab.key
              ? 'bg-sky-500/15 text-sky-700 ring-1 ring-sky-500/40 dark:bg-sky-500/20 dark:text-sky-100 dark:ring-sky-400/40'
              : 'text-slate-600 hover:bg-slate-200/70 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-slate-200'}"
          >
            {tab.label}
          </button>
        {/each}
      </div>
    </div>
  {/snippet}

  <!-- TAB 1: INFERENCE -->
  {#if appStore.drawerTab === 'inference'}
    <div class="space-y-4">
      <!-- GPU VRAM & Thermal Cards -->
      <div class="grid grid-cols-1 gap-3">
        {#if gpus.length === 0}
          <div class="rounded-xl border border-dashed border-slate-300 p-4 text-center text-xs text-slate-500 dark:border-slate-800">
            No GPU sysfs telemetry reported by host bridge.
          </div>
        {:else}
          {#each gpus.map((g) => ({ g, vram: gpuVramStats(g) })) as { g, vram }, idx (g.card ?? idx)}
            <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 dark:border-slate-800 dark:bg-slate-950/70">
              <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
                <span class="font-semibold text-slate-900 dark:text-slate-100">
                  {g.name || g.card || 'GPU'} · {fmtMiB(vram.usedMib)} / {fmtMiB(vram.totalMib)} VRAM
                </span>
                <span class="font-mono text-[11px] text-emerald-700 dark:text-emerald-300">
                  {fmtTempC(g.temp_edge_c)} · {infRouter?.backends
                    ? `${infRouter.backends.filter((b) => b.online).length}/${infRouter.backends.length} ok`
                    : infRouter?.ok
                      ? 'online'
                      : 'offline'}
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
              <div class="mt-2 flex flex-wrap gap-1.5 text-[11px]">
                <span class="rounded bg-slate-200/80 px-2 py-0.5 text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                  Busy: {g.gpu_busy_percent !== null && g.gpu_busy_percent !== undefined ? `${g.gpu_busy_percent}%` : '—'}
                </span>
                <span class="rounded bg-slate-200/80 px-2 py-0.5 text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                  Junction: {fmtTempC(g.temp_junction_c)}
                </span>
                {#if infRouter?.slots}
                  <span class="rounded bg-slate-200/80 px-2 py-0.5 text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                    Chat Slots: {infRouter.slots.active}/{infRouter.slots.total}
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

      <!-- Compact Read-Only 24h Model -> |_ Agent Mirror (wireframe 05) -->
      <div class="overflow-hidden rounded-xl border border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/60">
        <div class="flex items-center justify-between border-b border-slate-200 px-3.5 py-2 text-xs dark:border-slate-800">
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
          <p class="p-4 text-center text-xs text-slate-500 dark:text-slate-400">
            No hierarchical model usage reported yet.
          </p>
        {:else}
          <div class="divide-y divide-slate-200/70 dark:divide-slate-800/60">
            {#each hierarchyRows as grp (grp.model)}
              <div class="grid grid-cols-[minmax(140px,1.5fr)_58px_72px_72px] items-center gap-2 bg-slate-100/70 px-3.5 py-2 text-xs dark:bg-slate-900/80">
                <span class="truncate font-mono font-semibold text-sky-700 dark:text-sky-300" title={grp.model}>
                  {grp.model}
                </span>
                <span class="text-right font-mono font-semibold tabular-nums text-slate-900 dark:text-slate-100">
                  {fmtCompactNumber(grp.calls)}
                </span>
                <span class="text-right font-mono font-semibold tabular-nums text-slate-900 dark:text-slate-100">
                  {grp.totalTokens > 0 ? fmtCompactNumber(grp.totalTokens) : '—'}
                </span>
                <span class="text-right font-mono tabular-nums text-emerald-700 dark:text-emerald-300">
                  {typeof grp.avg_tok_per_sec === 'number' ? `${grp.avg_tok_per_sec.toFixed(1)} t/s` : '—'}
                </span>
              </div>
              {#each grp.agentRows as ag (`${grp.model}:${ag.agent}`)}
                <div class="grid grid-cols-[minmax(140px,1.5fr)_58px_72px_72px] items-center gap-2 px-3.5 py-1.5 text-[11px]">
                  <span class="truncate pl-3 font-mono text-slate-700 dark:text-slate-300" title={ag.agent}>
                    |_ {ag.agent}
                  </span>
                  <span class="text-right font-mono tabular-nums text-slate-600 dark:text-slate-400">
                    {fmtCompactNumber(ag.calls)}
                  </span>
                  <span class="text-right font-mono tabular-nums text-slate-600 dark:text-slate-400">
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

      <!-- 24h Usage KPIs -->
      {#if infRouter?.usage_24h}
        <div class="grid grid-cols-3 gap-2.5">
          <div class="rounded-lg border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-950/60">
            <div class="text-[11px] text-slate-500 dark:text-slate-400">Calls (24h)</div>
            <div class="mt-0.5 text-base font-semibold text-slate-900 dark:text-slate-100">
              {fmtCompactNumber(infRouter.usage_24h.calls)}
            </div>
            <div class="text-[10px] text-slate-500">{infRouter.usage_24h.calls_active} active</div>
          </div>
          <div class="rounded-lg border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-950/60">
            <div class="text-[11px] text-slate-500 dark:text-slate-400">Tokens (24h)</div>
            <div class="mt-0.5 text-base font-semibold text-slate-900 dark:text-slate-100">
              {fmtCompactNumber(infRouter.usage_24h.total_tokens)}
            </div>
            <div class="text-[10px] text-slate-500">Cache {infRouter.usage_24h.cache_pct.toFixed(1)}%</div>
          </div>
          <div class="rounded-lg border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-950/60">
            <div class="text-[11px] text-slate-500 dark:text-slate-400">Errors</div>
            <div class="mt-0.5 text-base font-semibold text-slate-900 dark:text-slate-100">
              {infRouter.usage_24h.errors}
            </div>
            <div class="text-[10px] text-slate-500">{infRouter.usage_24h.total_duration_s}s total</div>
          </div>
        </div>
      {/if}

      <!-- Backends table -->
      {#if infRouter?.backends && infRouter.backends.length > 0}
        <div class="overflow-hidden rounded-xl border border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/60">
          <div class="border-b border-slate-200 px-3.5 py-2 text-xs font-semibold text-slate-800 dark:border-slate-800 dark:text-slate-200">
            Inference Backends (:21080)
          </div>
          <table class="w-full text-left text-xs">
            <thead class="border-b border-slate-200 text-[11px] text-slate-500 dark:border-slate-800 dark:text-slate-400">
              <tr>
                <th class="px-3 py-1.5">Role</th>
                <th class="px-3 py-1.5">Status</th>
                <th class="px-3 py-1.5">Port</th>
                <th class="px-3 py-1.5">Alias</th>
                <th class="px-3 py-1.5">24h Calls</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-200 dark:divide-slate-800/60">
              {#each infRouter.backends as b (b.role)}
                <tr>
                  <td class="px-3 py-1.5 font-mono text-sky-700 dark:text-sky-300">{b.role}</td>
                  <td class="px-3 py-1.5">
                    <span
                      class="rounded-full border px-1.5 py-0.2 text-[10px] {b.online
                        ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:bg-emerald-500/15 dark:text-emerald-200'
                        : 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-400'}"
                    >
                      {b.status}
                    </span>
                  </td>
                  <td class="px-3 py-1.5 font-mono text-slate-600 dark:text-slate-400">{b.port ?? '—'}</td>
                  <td class="px-3 py-1.5 font-mono text-[11px] text-slate-700 dark:text-slate-300">{b.alias ?? '—'}</td>
                  <td class="px-3 py-1.5 text-slate-700 dark:text-slate-300">
                    {b.active_calls} active / {fmtCompactNumber(b.calls_24h)}
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      {/if}
    </div>

  <!-- TAB 2: PROCESSES & SYSTEMD UNITS -->
  {:else if appStore.drawerTab === 'processes'}
    <div class="space-y-4">
      <div class="flex items-center gap-1.5 text-xs">
        {#each ['all', 'mypai', 'inference'] as const as f (f)}
          <button
            type="button"
            onclick={() => (procsFilter = f)}
            class="rounded-lg border px-2.5 py-1 font-medium capitalize {procsFilter === f
              ? 'border-sky-500/60 bg-sky-500/15 text-sky-700 dark:border-sky-400 dark:bg-sky-500/20 dark:text-sky-100'
              : 'border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300 dark:hover:bg-slate-800'}"
          >
            {f}
          </button>
        {/each}
      </div>

      {#each [
        ...(procsFilter !== 'inference'
          ? [{ label: 'MyPAI (mypai.target)', data: appStore.overview?.host?.mypai, rows: collectUnits(appStore.overview?.host?.mypai) }]
          : []),
        ...(procsFilter !== 'mypai'
          ? [{ label: 'Local Inference (local-inference.target)', data: appStore.overview?.host?.local_inference, rows: collectUnits(appStore.overview?.host?.local_inference) }]
          : []),
      ] as grp (grp.label)}
        <div class="overflow-hidden rounded-xl border border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/60">
          <div class="flex items-center justify-between border-b border-slate-200 px-3.5 py-2 text-xs dark:border-slate-800">
            <span class="font-semibold text-slate-800 dark:text-slate-200">{grp.label}</span>
            <span class="text-[11px] text-slate-500 dark:text-slate-400">
              {grp.data?.summary?.active_services ?? grp.data?.summary?.active ?? 0}/{grp.data?.summary?.total_services ?? grp.rows.length} active · {Math.round(Number(grp.data?.summary?.total_memory_mib ?? 0))} MiB
            </span>
          </div>
          {#if grp.rows.length === 0}
            <div class="p-4 text-center text-xs text-slate-500">
              {grp.data?.error || 'No systemd units loaded.'}
            </div>
          {:else}
            <div class="overflow-x-auto">
              <table class="w-full text-left text-xs">
                <thead class="border-b border-slate-200 text-[11px] text-slate-500 dark:border-slate-800 dark:text-slate-400">
                  <tr>
                    <th class="px-3 py-1.5">Unit</th>
                    <th class="px-3 py-1.5">State</th>
                    <th class="px-3 py-1.5">PID</th>
                    <th class="px-3 py-1.5">RAM</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-slate-200 dark:divide-slate-800/60">
                  {#each grp.rows as u, idx (u.id ?? u.name ?? idx)}
                    <tr>
                      <td class="px-3 py-1.5 font-mono text-[11px] text-slate-800 dark:text-slate-200">
                        {u.id || u.name}
                      </td>
                      <td class="px-3 py-1.5">
                        <span
                          class="rounded-full border px-1.5 py-0.2 text-[10px] {u.active_state === 'active'
                            ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:bg-emerald-500/15 dark:text-emerald-200'
                            : u.active_state === 'failed'
                              ? 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200'
                              : 'border-amber-500/40 bg-amber-500/15 text-amber-800 dark:text-amber-200'}"
                        >
                          {u.active_state}{u.sub_state ? ` (${u.sub_state})` : ''}
                        </span>
                      </td>
                      <td class="px-3 py-1.5 font-mono text-slate-600 dark:text-slate-400">{u.main_pid ?? '—'}</td>
                      <td class="px-3 py-1.5 font-mono text-slate-600 dark:text-slate-400">
                        {u.memory_mib !== null && u.memory_mib !== undefined ? `${u.memory_mib} MiB` : '—'}
                      </td>
                    </tr>
                  {/each}
                </tbody>
              </table>
            </div>
          {/if}
        </div>
      {/each}

      {#each [
        ...(procsFilter !== 'inference'
          ? [{ label: 'mypai.slice', data: appStore.overview?.host?.procs, unitEntries: groupProcsByUnit(appStore.overview?.host?.procs, 'mypai.slice') }]
          : []),
        ...(procsFilter !== 'mypai'
          ? [{ label: 'local-inference.slice', data: appStore.overview?.host?.local_inference_procs, unitEntries: groupProcsByUnit(appStore.overview?.host?.local_inference_procs, 'local-inference.slice') }]
          : []),
      ] as pgrp (pgrp.label)}
        <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 dark:border-slate-800 dark:bg-slate-950/60">
          <div class="mb-2 flex items-center justify-between text-xs">
            <span class="font-semibold text-slate-800 dark:text-slate-200">{pgrp.label}</span>
            <span class="text-[11px] text-slate-500 dark:text-slate-400">
              {pgrp.data?.summary?.total_processes ?? pgrp.data?.summary?.process_count ?? 0} procs · {Math.round(Number(pgrp.data?.summary?.total_rss_mib ?? 0))} MiB RSS
            </span>
          </div>
          {#if pgrp.unitEntries.length === 0}
            <p class="text-xs text-slate-500">{pgrp.data?.error || 'No processes in slice.'}</p>
          {:else}
            <div class="space-y-2.5">
              {#each pgrp.unitEntries as [unitName, nodes] (unitName)}
                <div>
                  <div class="mb-1 text-[11px] font-semibold text-sky-700 dark:text-sky-300">{unitName}</div>
                  <ProcTreeBranch {nodes} />
                </div>
              {/each}
            </div>
          {/if}
        </div>
      {/each}
    </div>

  <!-- TAB 3: DEVICES (GSConnect Quick Actions) -->
  {:else if appStore.drawerTab === 'devices'}
    <div class="space-y-4">
      <div class="flex items-center justify-between text-xs">
        <span class="text-slate-700 dark:text-slate-300">
          GSConnect Paired Devices ({devices.length})
        </span>
        <span class="text-[11px] text-slate-500 dark:text-slate-400">
          {devicesSnap?.available ? `${devicesSnap.connected_count} connected` : 'GSConnect unavailable'}
        </span>
      </div>

      {#if devices.length === 0}
        <div class="rounded-xl border border-dashed border-slate-300 p-8 text-center text-xs text-slate-500 dark:border-slate-800">
          {devicesSnap?.error || 'No paired GSConnect devices discovered.'}
        </div>
      {:else}
        {#each devices as dev (dev.id)}
          <div class="space-y-3 rounded-xl border border-slate-200 bg-slate-50/70 p-4 dark:border-slate-800 dark:bg-slate-950/70">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div>
                <div class="flex items-center gap-2">
                  <span class="text-sm font-semibold text-slate-900 dark:text-slate-100">{dev.name}</span>
                  <span
                    class="rounded-full border px-2 py-0.2 text-[10px] font-semibold {dev.connected
                      ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200'
                      : 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-400'}"
                  >
                    {dev.connected ? 'Connected' : dev.reachable ? 'Reachable' : 'Offline'}
                  </span>
                  {#if dev.phone_call_active}
                    <span class="rounded-full border border-rose-500/50 bg-rose-500/20 px-2 py-0.2 text-[10px] font-semibold text-rose-700 dark:text-rose-200">
                      {dev.call_state || 'in_call'}
                    </span>
                  {/if}
                </div>
                <div class="mt-0.5 font-mono text-[11px] text-slate-500">
                  {dev.id} · {dev.type}
                </div>
              </div>

              {#if dev.battery_level !== null && dev.battery_level !== undefined}
                <span class="rounded-lg border border-slate-200 bg-white px-2.5 py-1 font-mono text-xs text-slate-800 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200">
                  {dev.battery_level}%{dev.battery_charging ? ' ⚡' : ''}
                </span>
              {/if}
            </div>

            <div class="flex flex-wrap items-center gap-2">
              <button
                type="button"
                disabled={!dev.connected || busyDeviceAction !== null}
                onclick={() => void runDeviceAction(dev.id, 'ping')}
                class="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
              >
                Ping
              </button>
              <button
                type="button"
                disabled={!dev.connected || busyDeviceAction !== null}
                onclick={() => void runDeviceAction(dev.id, 'ring')}
                class="rounded-lg border border-amber-500/40 bg-amber-500/15 px-2.5 py-1.5 text-xs font-medium text-amber-800 hover:bg-amber-500/25 disabled:opacity-40 dark:text-amber-200"
              >
                Ring Phone
              </button>
              <button
                type="button"
                disabled={!dev.connected || busyDeviceAction !== null}
                onclick={() => void runDeviceAction(dev.id, 'media_pause')}
                class="rounded-lg border border-sky-500/40 bg-sky-500/10 px-2.5 py-1.5 text-xs font-medium text-sky-700 hover:bg-sky-500/20 disabled:opacity-40 dark:bg-sky-500/15 dark:text-sky-200"
              >
                Pause Media
              </button>
            </div>

            <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <div class="flex gap-1.5">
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
                  class="min-w-0 flex-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs text-slate-900 placeholder-slate-400 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100 dark:placeholder-slate-500"
                />
                <button
                  type="button"
                  disabled={!dev.connected || busyDeviceAction !== null}
                  onclick={() => void runDeviceAction(dev.id, 'share_url')}
                  class="shrink-0 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs text-slate-700 hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
                >
                  Share URL
                </button>
              </div>

              <div class="flex gap-1.5">
                <input
                  type="text"
                  placeholder="Text snippet to share…"
                  value={shareTextDrafts[dev.id] ?? ''}
                  oninput={(e) => {
                    shareTextDrafts = {
                      ...shareTextDrafts,
                      [dev.id]: (e.currentTarget as HTMLInputElement).value,
                    };
                  }}
                  class="min-w-0 flex-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs text-slate-900 placeholder-slate-400 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100 dark:placeholder-slate-500"
                />
                <button
                  type="button"
                  disabled={!dev.connected || busyDeviceAction !== null}
                  onclick={() => void runDeviceAction(dev.id, 'share_text')}
                  class="shrink-0 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs text-slate-700 hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
                >
                  Share Text
                </button>
              </div>
            </div>
          </div>
        {/each}
      {/if}
    </div>

  <!-- TAB 4: SYSTEM OPS -->
  {:else if appStore.drawerTab === 'ops'}
    <div class="space-y-4">
      <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
        {#if appStore.overview?.daemons}
          <a
            href={appStore.overview.daemons.dagu.proxy_url || '/dagu'}
            target="_blank"
            rel="noopener noreferrer"
            class="flex items-center justify-between rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 hover:border-sky-500/50 dark:border-slate-800 dark:bg-slate-950/70"
          >
            <div>
              <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">Dagu Workflows</div>
              <div class="text-[11px] text-slate-600 dark:text-slate-400">
                {appStore.overview.daemons.dagu.active_runs ?? 0} active runs · /dagu
              </div>
            </div>
            <span
              class="h-2.5 w-2.5 rounded-full {appStore.overview.daemons.dagu.ok
                ? 'bg-emerald-400'
                : 'bg-rose-500'}"
            ></span>
          </a>

          <a
            href={appStore.overview.daemons.local_router.url}
            target="_blank"
            rel="noopener noreferrer"
            class="flex items-center justify-between rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 hover:border-sky-500/50 dark:border-slate-800 dark:bg-slate-950/70"
          >
            <div>
              <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">Local Inference Router</div>
              <div class="text-[11px] text-slate-600 dark:text-slate-400">
                {appStore.overview.daemons.local_router.models ?? 0} models · :21080
              </div>
            </div>
            <span
              class="h-2.5 w-2.5 rounded-full {appStore.overview.daemons.local_router.ok
                ? 'bg-emerald-400'
                : 'bg-rose-500'}"
            ></span>
          </a>

          <a
            href={appStore.overview.daemons.pulse.url}
            target="_blank"
            rel="noopener noreferrer"
            class="flex items-center justify-between rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 hover:border-sky-500/50 dark:border-slate-800 dark:bg-slate-950/70"
          >
            <div>
              <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">Pulse Scheduler</div>
              <div class="text-[11px] text-slate-600 dark:text-slate-400">{appStore.overview.daemons.pulse.url}</div>
            </div>
            <span
              class="h-2.5 w-2.5 rounded-full {appStore.overview.daemons.pulse.ok ? 'bg-emerald-400' : 'bg-rose-500'}"
            ></span>
          </a>

          <a
            href={appStore.overview.daemons.syncthing.url}
            target="_blank"
            rel="noopener noreferrer"
            class="flex items-center justify-between rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 hover:border-sky-500/50 dark:border-slate-800 dark:bg-slate-950/70"
          >
            <div>
              <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">Syncthing</div>
              <div class="text-[11px] text-slate-600 dark:text-slate-400">{appStore.overview.daemons.syncthing.url}</div>
            </div>
            <span
              class="h-2.5 w-2.5 rounded-full {appStore.overview.daemons.syncthing.ok
                ? 'bg-emerald-400'
                : 'bg-rose-500'}"
            ></span>
          </a>
        {/if}
      </div>

      <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-4 dark:border-slate-800 dark:bg-slate-950/70">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div class="text-xs">
            <div class="font-semibold text-slate-800 dark:text-slate-200">
              Signed in as <code class="text-sky-700 dark:text-sky-300">{appStore.session?.username ?? 'principal'}</code>
            </div>
            <div class="mt-0.5 text-[11px] text-slate-600 dark:text-slate-400">
              Method: {appStore.session?.auth_method ?? 'session'} · Expires {fmtRelativeTime(
                appStore.session?.expires_at,
                clockStore.nowMs,
              )}
            </div>
          </div>

          <button
            type="button"
            onclick={() => void appStore.logout()}
            class="rounded-lg border border-rose-500/50 bg-rose-500/15 px-3.5 py-1.5 text-xs font-semibold text-rose-700 hover:bg-rose-500/25 dark:text-rose-200"
          >
            Sign Out
          </button>
        </div>
      </div>
    </div>
  {/if}
</Modal>
