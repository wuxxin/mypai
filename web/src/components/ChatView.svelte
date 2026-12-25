<script lang="ts">
  import { tick, untrack } from 'svelte';
  import { fmtClockTime, renderSafeMarkdown, shortHandle } from '../lib/format';
  import { resolveChatScrollTarget } from '../lib/reconcile';
  import { appStore } from '../lib/store.svelte';
  import type { ChatTurn, SlashCommandSpec } from '../lib/types';
  import AttachmentGallery from './AttachmentGallery.svelte';
  import ChatLiveTraceOverlay from './ChatLiveTraceOverlay.svelte';
  import VoiceModePanel from './VoiceModePanel.svelte';

  interface Props {
    initialCommands?: SlashCommandSpec[];
    initialFullscreen?: boolean;
    initialDraft?: string;
    initialTurns?: ChatTurn[];
  }

  let { initialCommands, initialFullscreen, initialDraft, initialTurns }: Props = $props();

  let draft = $state<string>(untrack(() => initialDraft ?? ''));
  let mode = $state<'prompt' | 'steer' | 'follow_up'>('prompt');
  let voiceModeOpen = $state<boolean>(false);
  let messagesContainer = $state<HTMLDivElement | null>(null);
  let fileInputEl = $state<HTMLInputElement | null>(null);
  let composerEl = $state<HTMLTextAreaElement | null>(null);
  let restoredInitialScroll = false;

  let autocompleteDismissed = $state<boolean>(false);
  let selectedCmdIndex = $state<number>(0);

  const isFullscreen = $derived(initialFullscreen ?? appStore.chatFullscreen);
  const turns = $derived(initialTurns ?? appStore.chatTurns);
  const availableCommands = $derived(initialCommands ?? appStore.chatCommands);

  const isChatRunning = $derived(
    appStore.chatStreamTone === 'active' || appStore.liveTraceStreaming,
  );
  const activeToolCount = $derived(
    appStore.chatLiveTrace.tools.filter((t) => t.status === 'running').length,
  );

  // Match leading `/prefix` before any whitespace to trigger slash autocomplete popover
  const slashQuery = $derived.by<string | null>(() => {
    const match = /^\/([^\s]*)$/.exec(draft);
    if (!match) return null;
    return match[1].toLowerCase();
  });

  const filteredCommands = $derived.by<SlashCommandSpec[]>(() => {
    if (slashQuery === null) return [];
    const q = slashQuery;
    if (!q) return availableCommands;
    return availableCommands.filter((cmd) => {
      const cmdBare = cmd.name.replace(/^\//, '').toLowerCase();
      if (cmdBare.startsWith(q)) return true;
      if ((cmd.aliases ?? []).some((a) => a.replace(/^\//, '').toLowerCase().startsWith(q))) {
        return true;
      }
      if (q.length >= 2) {
        if (cmdBare.includes(q)) return true;
        if (cmd.summary.toLowerCase().includes(q)) return true;
        if ((cmd.aliases ?? []).some((a) => a.toLowerCase().includes(q))) return true;
      }
      return false;
    });
  });

  const showSlashPopover = $derived(
    slashQuery !== null && !autocompleteDismissed && (availableCommands.length > 0 || appStore.chatCommandsLoading),
  );

  const effectiveSelectedCmdIndex = $derived.by(() => {
    if (filteredCommands.length === 0) return -1;
    if (selectedCmdIndex < 0) return 0;
    if (selectedCmdIndex >= filteredCommands.length) return filteredCommands.length - 1;
    return selectedCmdIndex;
  });

  $effect(() => {
    // Re-open autocomplete popover when slash query changes
    if (slashQuery !== null) {
      selectedCmdIndex = 0;
      if (initialCommands === undefined && !appStore.chatCommandsLoaded && !appStore.chatCommandsLoading) {
        void appStore.loadChatCommands();
      }
    } else {
      autocompleteDismissed = false;
    }
  });

  interface SlashCardMeta {
    isSlash: boolean;
    command: string | null;
    fields: Array<{ label: string; value: string; tone?: string }>;
    footer: string | null;
  }

  function detectSlashTurn(turn: ChatTurn, prevTurn: ChatTurn | null): SlashCardMeta {
    const meta = (turn.metadata && typeof turn.metadata === 'object' ? turn.metadata : null) as Record<string, unknown> | null;
    const explicitKind = String(turn.kind ?? meta?.kind ?? '').toLowerCase();
    const explicitCmd =
      (typeof turn.slash_command === 'string' && turn.slash_command.trim()) ||
      (typeof meta?.slash_command === 'string' && meta.slash_command.trim()) ||
      null;
    const prevWasSlash =
      prevTurn !== null &&
      prevTurn.role.toLowerCase() === 'principal' &&
      /^\/[a-z]/i.test(prevTurn.content.trim());
    const roleLower = turn.role.toLowerCase();
    const contentTrim = String(turn.content ?? '').trim();
    const looksStructuredSlash =
      explicitKind === 'slash_command' ||
      Boolean(explicitCmd) ||
      turn.source_channel.toLowerCase() === 'slash' ||
      (roleLower === 'system' && (prevWasSlash || /^SLASH\s*·\s*\//i.test(contentTrim)));

    if (!looksStructuredSlash) {
      return { isSlash: false, command: null, fields: [], footer: null };
    }

    let command = explicitCmd;
    if (!command && prevWasSlash && prevTurn) {
      const m = /^(\/[^\s]+)/.exec(prevTurn.content.trim());
      if (m) command = m[1];
    }
    if (!command) {
      const m = /^SLASH\s*·\s*(\/[^\s]+)/i.exec(contentTrim);
      if (m) command = m[1];
    }

    const fields: Array<{ label: string; value: string; tone?: string }> = [];
    if (Array.isArray(meta?.fields)) {
      for (const raw of meta.fields) {
        if (raw && typeof raw === 'object') {
          const obj = raw as Record<string, unknown>;
          const label = String(obj.label ?? obj.key ?? '').trim();
          const value = String(obj.value ?? '').trim();
          if (label && value) {
            fields.push({
              label,
              value,
              tone: typeof obj.tone === 'string' ? obj.tone : undefined,
            });
          }
        }
      }
    }

    const footer = typeof meta?.footer === 'string' && meta.footer.trim() ? meta.footer.trim() : null;
    return {
      isSlash: true,
      command: command || '/command',
      fields,
      footer,
    };
  }

  const turnRows = $derived(
    turns.map((turn, idx) => ({
      turn,
      idx,
      key: turn.id ?? `opt-${idx}`,
      slashMeta: detectSlashTurn(turn, idx > 0 ? turns[idx - 1] : null),
    })),
  );

  function categoryBadgeClass(cmd: SlashCommandSpec): string {
    const cat = cmd.category.toLowerCase();
    if (cmd.name === '/system' || cat.includes('risk') || cat.includes('ops')) {
      return 'border-amber-500/45 bg-amber-500/15 text-amber-800 dark:text-amber-200';
    }
    if (cat.includes('session') || cat.includes('peer') || cat.includes('steer')) {
      return 'border-emerald-500/45 bg-emerald-500/15 text-emerald-700 dark:text-emerald-300';
    }
    if (cat.includes('rout') || cat.includes('mode') || cat.includes('presence')) {
      return 'border-violet-500/45 bg-violet-500/15 text-violet-700 dark:text-violet-300';
    }
    if (cat.includes('board') || cat.includes('work')) {
      return 'border-slate-300 bg-slate-200/80 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300';
    }
    return 'border-sky-500/45 bg-sky-500/15 text-sky-700 dark:text-sky-300';
  }

  function categoryBadgeLabel(cmd: SlashCommandSpec): string {
    if (cmd.name === '/system') return 'HIGH-RISK';
    return cmd.category || 'Command';
  }

  function commandTakesArgs(cmd: SlashCommandSpec): boolean {
    return cmd.usage.includes('<') || cmd.usage.includes('[');
  }

  function selectSlashCommand(cmd: SlashCommandSpec, submitIfNoArgs = false): void {
    const needsArgs = commandTakesArgs(cmd);
    if (submitIfNoArgs && (!needsArgs || draft.trim().toLowerCase() === cmd.name.toLowerCase())) {
      draft = cmd.name;
      autocompleteDismissed = true;
      void handleSubmit();
      return;
    }
    draft = `${cmd.name} `;
    autocompleteDismissed = true;
    void tick().then(() => {
      composerEl?.focus();
    });
  }

  function toggleFullscreen(): void {
    appStore.toggleChatFullscreen();
  }

  function exitFullscreen(): void {
    appStore.setChatFullscreen(false);
  }

  function handleGlobalKeydown(ev: KeyboardEvent): void {
    if ((ev.ctrlKey || ev.metaKey) && ev.shiftKey && ev.key.toLowerCase() === 'f') {
      ev.preventDefault();
      toggleFullscreen();
      return;
    }
    if (ev.key === 'Escape') {
      if (showSlashPopover) {
        ev.preventDefault();
        autocompleteDismissed = true;
        return;
      }
      if (isFullscreen) {
        ev.preventDefault();
        exitFullscreen();
      }
    }
  }

  function applySavedOrLatestScroll(): void {
    const el = messagesContainer;
    if (!el) return;
    el.scrollTop = resolveChatScrollTarget(
      appStore.chatScrollMemory,
      el.scrollHeight,
      el.clientHeight,
    );
  }

  function handleMessagesScroll(): void {
    const el = messagesContainer;
    if (!el || !restoredInitialScroll) return;
    appStore.saveChatScroll(el.scrollTop, el.scrollHeight, el.clientHeight);
  }

  async function handleLoadEarlier(): Promise<void> {
    const el = messagesContainer;
    const prevHeight = el ? el.scrollHeight : 0;
    const prevTop = el ? el.scrollTop : 0;
    await appStore.loadChatTurns({ append: true });
    await tick();
    if (messagesContainer && el === messagesContainer) {
      const delta = messagesContainer.scrollHeight - prevHeight;
      if (delta > 0) {
        messagesContainer.scrollTop = prevTop + delta;
        appStore.saveChatScroll(
          messagesContainer.scrollTop,
          messagesContainer.scrollHeight,
          messagesContainer.clientHeight,
        );
      }
    }
  }

  $effect(() => {
    const loaded = appStore.chatLoaded;
    const len = turns.length;
    const streamLen = appStore.chatStreamingText.length;
    const el = messagesContainer;
    if (!el) return;

    if (!restoredInitialScroll) {
      if (!loaded && len === 0 && streamLen === 0) return;
      void tick().then(() => {
        if (!messagesContainer) return;
        applySavedOrLatestScroll();
        restoredInitialScroll = true;
      });
      return;
    }

    if (len >= 0 && streamLen >= 0 && appStore.chatScrollMemory.pinnedToBottom) {
      void tick().then(() => {
        if (!messagesContainer) return;
        messagesContainer.scrollTop = messagesContainer.scrollHeight;
      });
    }
  });

  function channelBadge(ch: string): string {
    const norm = String(ch || 'ui').toLowerCase();
    if (norm === 'messenger' || norm === 'signal') return 'Signal';
    if (norm === 'terminal') return 'Terminal';
    if (norm === 'slash') return 'Slash';
    return 'WebUI';
  }

  function handleDraftInput(): void {
    autocompleteDismissed = false;
    selectedCmdIndex = 0;
  }

  async function handleSubmit(ev?: Event): Promise<void> {
    if (ev) ev.preventDefault();
    const text = draft;
    draft = '';
    autocompleteDismissed = false;
    const ok = await appStore.submitChatMessage(text, mode);
    if (!ok && !draft) {
      draft = text;
    }
  }

  function handleKeydown(ev: KeyboardEvent): void {
    if (showSlashPopover && filteredCommands.length > 0 && !ev.isComposing) {
      if (ev.key === 'ArrowDown') {
        ev.preventDefault();
        selectedCmdIndex = (effectiveSelectedCmdIndex + 1) % filteredCommands.length;
        return;
      }
      if (ev.key === 'ArrowUp') {
        ev.preventDefault();
        selectedCmdIndex =
          (effectiveSelectedCmdIndex - 1 + filteredCommands.length) % filteredCommands.length;
        return;
      }
      if (ev.key === 'Tab') {
        ev.preventDefault();
        const chosen = filteredCommands[effectiveSelectedCmdIndex];
        if (chosen) selectSlashCommand(chosen, false);
        return;
      }
      if (ev.key === 'Enter' && !ev.shiftKey) {
        ev.preventDefault();
        const chosen = filteredCommands[effectiveSelectedCmdIndex];
        if (chosen) selectSlashCommand(chosen, true);
        return;
      }
      if (ev.key === 'Escape') {
        ev.preventDefault();
        autocompleteDismissed = true;
        return;
      }
    }

    if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) {
      ev.preventDefault();
      void handleSubmit();
    }
  }

  async function handleFileChange(ev: Event): Promise<void> {
    const input = ev.currentTarget as HTMLInputElement;
    if (input.files && input.files.length > 0) {
      await appStore.uploadChatFiles(input.files);
      input.value = '';
    }
  }

  async function handleVoiceContinue(transcriptText: string): Promise<void> {
    await appStore.submitChatMessage(transcriptText, 'prompt');
  }
</script>

<svelte:window onkeydown={handleGlobalKeydown} />

<section
  class={isFullscreen
    ? 'flex h-[100dvh] w-full flex-col gap-2.5 overflow-hidden bg-slate-50 px-3 py-2.5 sm:px-5 dark:bg-slate-950'
    : 'mx-auto flex h-[calc(100vh-92px)] max-w-5xl flex-col gap-3'}
  data-fullscreen={isFullscreen ? 'true' : 'false'}
>
  <!-- Chat Header -->
  <div
    class="flex flex-wrap items-center justify-between gap-2 {isFullscreen
      ? 'rounded-xl border border-slate-200 bg-white/95 px-3 py-2 shadow-xs dark:border-slate-800 dark:bg-slate-900/90'
      : ''}"
  >
    <div class="flex flex-wrap items-center gap-2.5">
      {#if isFullscreen}
        <span
          class="inline-flex h-7 w-7 items-center justify-center rounded-lg bg-gradient-to-br from-sky-500 to-indigo-600 text-[11px] font-bold text-white shadow-xs"
        >
          MP
        </span>
      {/if}
      <h1 class="text-lg font-semibold tracking-tight text-slate-900 dark:text-slate-100">
        Principal Chat
      </h1>
      <span
        class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition {isChatRunning
          ? 'border-emerald-500/60 bg-emerald-500/20 text-emerald-700 ring-1 ring-emerald-400/40 shadow-[0_0_12px_rgba(16,185,129,0.28)] dark:text-emerald-300'
          : appStore.chatStreamTone === 'warn'
            ? 'border-amber-500/40 bg-amber-500/15 text-amber-800 dark:text-amber-200'
            : appStore.chatStreamTone === 'bad'
              ? 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200'
              : isFullscreen
                ? 'border-emerald-500/45 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
                : 'border-slate-300 bg-white text-slate-600 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300'}"
      >
        <span
          class="h-1.5 w-1.5 rounded-full {isChatRunning
            ? 'animate-pulse bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.75)]'
            : appStore.chatStreamTone === 'warn'
              ? 'bg-amber-400'
              : appStore.chatStreamTone === 'bad'
                ? 'bg-rose-500'
                : isFullscreen
                  ? 'bg-emerald-400'
                  : 'bg-slate-400 dark:bg-slate-500'}"
        ></span>
        <span>
          {isFullscreen && !isChatRunning && appStore.chatStreamStatus === 'Idle'
            ? 'Connected · session:principal-chat'
            : appStore.chatStreamStatus}
        </span>
      </span>

      {#if isFullscreen}
        <span
          class="rounded-full border border-sky-500/45 bg-sky-500/10 px-2.5 py-0.5 text-[11px] font-semibold text-sky-700 dark:bg-sky-500/15 dark:text-sky-300"
        >
          100dvh Focus Mode
        </span>
      {/if}
    </div>

    <div class="flex flex-wrap items-center gap-2">
      <button
        type="button"
        disabled={appStore.chatLoading || !appStore.chatHasMore}
        onclick={() => void handleLoadEarlier()}
        class="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-700 hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
      >
        {appStore.chatLoading
          ? 'Loading…'
          : appStore.chatHasMore
            ? 'Load Earlier'
            : 'Start of History'}
      </button>

      <button
        type="button"
        onclick={() => appStore.toggleLiveTrace()}
        aria-pressed={appStore.liveTraceOpen}
        title="Tools & Thinking Live Trace"
        class="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold transition {appStore.liveTraceOpen
          ? 'border-emerald-500/60 bg-emerald-500/20 text-emerald-700 ring-1 ring-emerald-400/40 shadow-[0_0_12px_rgba(16,185,129,0.28)] dark:text-emerald-300'
          : appStore.liveTraceStreaming
            ? 'border-emerald-500/50 bg-emerald-500/10 text-emerald-700 hover:bg-emerald-500/20 dark:text-emerald-300'
            : 'border-slate-300 bg-white text-slate-700 hover:border-sky-500/50 hover:text-slate-950 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:text-white'}"
      >
        {#if appStore.liveTraceStreaming || isFullscreen}
          <span
            class="h-2 w-2 rounded-full {appStore.liveTraceStreaming
              ? 'animate-pulse bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.75)]'
              : 'bg-emerald-400'}"
          ></span>
        {/if}
        <span>Live Trace</span>
      </button>

      <button
        type="button"
        onclick={() => (voiceModeOpen = !voiceModeOpen)}
        aria-pressed={voiceModeOpen}
        class="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold transition {voiceModeOpen
          ? 'border-sky-500/60 bg-sky-500/15 text-sky-700 dark:border-sky-400 dark:bg-sky-500/20 dark:text-sky-100'
          : 'border-slate-300 bg-white text-slate-700 hover:border-sky-500/50 hover:text-slate-950 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:text-white'}"
      >
        <span>🎙</span>
        <span>Voice Mode</span>
      </button>

      <button
        type="button"
        onclick={toggleFullscreen}
        aria-pressed={isFullscreen}
        aria-label={isFullscreen ? 'Exit Fullscreen Focus Mode' : 'Enter Fullscreen Focus Mode'}
        title="Toggle Fullscreen Focus Mode (Ctrl+Shift+F)"
        class="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold transition {isFullscreen
          ? 'border-sky-500/60 bg-sky-500/15 text-sky-700 hover:bg-sky-500/25 dark:border-sky-400/60 dark:bg-sky-500/20 dark:text-sky-100'
          : 'border-slate-300 bg-white text-slate-700 hover:border-sky-500/50 hover:text-slate-950 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:text-white'}"
      >
        {#if isFullscreen}
          <span>Exit Fullscreen · Esc</span>
        {:else}
          <span>Focus Mode</span>
        {/if}
      </button>
    </div>
  </div>

  <!-- Integrated Voice Mode Panel -->
  {#if voiceModeOpen}
    <VoiceModePanel
      onContinueInChat={handleVoiceContinue}
      onClose={() => (voiceModeOpen = false)}
    />
  {/if}

  <!-- Messages Stream -->
  <div
    bind:this={messagesContainer}
    onscroll={handleMessagesScroll}
    class="thin-scroll flex-1 space-y-3 overflow-y-auto rounded-xl border border-slate-200 bg-white/80 p-4 dark:border-slate-800/90 dark:bg-slate-900/50"
  >
    {#if turns.length === 0 && !appStore.chatStreamingText}
      <div class="flex h-full flex-col items-center justify-center text-center text-slate-500 dark:text-slate-400">
        <p class="text-sm font-medium text-slate-700 dark:text-slate-300">No messages yet</p>
        <p class="mt-1 text-xs">
          Send a message, type <code>/</code> to browse commands, capture your screen, or toggle Voice Mode to talk to <code>principal-chat</code>.
        </p>
      </div>
    {:else}
      {#each turnRows as { turn, key, slashMeta } (key)}
        {#if slashMeta.isSlash}
          <!-- Inline deterministic slash-command response card -->
          <article class="flex flex-col items-start" data-slash-card="true">
            <div class="w-full max-w-[92%] rounded-xl border border-violet-500/40 bg-violet-50/60 px-3.5 py-2.5 text-slate-900 sm:max-w-[78%] dark:border-violet-400/35 dark:bg-violet-950/25 dark:text-slate-100">
              <div class="mb-2 flex flex-wrap items-center justify-between gap-2 text-[11px]">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="rounded-full border border-violet-500/45 bg-violet-500/15 px-2 py-0.5 font-mono text-[10px] font-semibold text-violet-800 dark:text-violet-200">
                    SLASH · {slashMeta.command}
                  </span>
                  <span class="rounded-full border border-emerald-500/45 bg-emerald-500/15 px-2 py-0.5 text-[10px] font-semibold text-emerald-800 dark:text-emerald-200">
                    Deterministic · 0 LLM tokens
                  </span>
                </div>
                <span class="text-slate-500 dark:text-slate-400">
                  {turn.optimistic ? 'running…' : fmtClockTime(turn.created_at)}
                </span>
              </div>

              {#if slashMeta.fields.length > 0}
                <div class="mb-2 grid grid-cols-2 gap-2 sm:grid-cols-4">
                  {#each slashMeta.fields as field (`${field.label}-${field.value}`)}
                    <div class="rounded-lg border border-slate-200/90 bg-white/85 px-2.5 py-1.5 dark:border-slate-700/80 dark:bg-slate-950/70">
                      <div class="text-[9px] font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
                        {field.label}
                      </div>
                      <div
                        class="mt-0.5 truncate font-mono text-[11px] font-semibold {field.tone === 'ok'
                          ? 'text-emerald-700 dark:text-emerald-300'
                          : field.tone === 'warn'
                            ? 'text-amber-700 dark:text-amber-300'
                            : field.tone === 'accent'
                              ? 'text-sky-700 dark:text-sky-300'
                              : 'text-slate-800 dark:text-slate-100'}"
                      >
                        {field.value}
                      </div>
                    </div>
                  {/each}
                </div>
              {/if}

              {#if turn.content}
                <div class="md-prose text-xs">
                  {@html renderSafeMarkdown(turn.content)}
                </div>
              {/if}

              {#if slashMeta.footer}
                <p class="mt-2 border-t border-violet-500/20 pt-1.5 text-[10px] text-slate-600 dark:text-slate-400">
                  {slashMeta.footer}
                </p>
              {/if}

              <AttachmentGallery attachments={turn.attachments} />
            </div>
          </article>
        {:else}
          <article
            class="flex flex-col {turn.role.toLowerCase() === 'principal' ? 'items-end' : 'items-start'}"
          >
            <div
              class="max-w-[90%] rounded-xl border px-3.5 py-2.5 sm:max-w-[80%] {turn.role.toLowerCase() === 'principal'
                ? 'border-sky-300 bg-sky-50 text-slate-900 dark:border-sky-500/35 dark:bg-sky-950/50 dark:text-slate-100'
                : 'border-slate-200 bg-slate-50 text-slate-900 dark:border-slate-800 dark:bg-slate-900/95 dark:text-slate-100'}"
            >
              <div class="mb-1 flex items-center gap-2 text-[11px] text-slate-500 dark:text-slate-400">
                <strong class="font-semibold text-slate-800 dark:text-slate-200">
                  {turn.role.toLowerCase() === 'principal' ? 'Principal' : 'Assistant'}
                </strong>
                <span class="rounded bg-slate-200/80 px-1.5 py-0.2 text-[10px] text-slate-700 dark:bg-slate-800/90 dark:text-slate-300">
                  {channelBadge(turn.source_channel)}
                </span>
                <span>{turn.optimistic ? 'sending…' : fmtClockTime(turn.created_at)}</span>
              </div>

              {#if turn.content}
                <div class="md-prose">
                  {@html renderSafeMarkdown(turn.content)}
                </div>
              {/if}

              <AttachmentGallery attachments={turn.attachments} />
            </div>
          </article>
        {/if}
      {/each}

      {#if appStore.chatStreamingText}
        <article class="flex flex-col items-start">
          <div class="max-w-[90%] rounded-xl border border-emerald-500/50 bg-white px-3.5 py-2.5 ring-1 ring-emerald-400/30 sm:max-w-[80%] dark:bg-slate-900/95">
            <div class="mb-1 flex items-center gap-2 text-[11px] text-emerald-700 dark:text-emerald-300">
              <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-400"></span>
              <strong class="font-semibold">Assistant</strong>
              <span>streaming…</span>
            </div>
            <div class="md-prose">
              {@html renderSafeMarkdown(appStore.chatStreamingText)}
            </div>
          </div>
        </article>
      {/if}
    {/if}
  </div>

  <!-- Live Trace: tucked away pill bar in Focus Mode until explicitly toggled -->
  {#if isFullscreen && !appStore.liveTraceOpen}
    <div class="flex shrink-0 items-center justify-between gap-2 rounded-xl border border-slate-200 bg-white/90 px-3 py-1.5 text-[11px] dark:border-slate-800 dark:bg-slate-900/85">
      <div class="flex items-center gap-2 text-slate-600 dark:text-slate-400">
        <span
          class="h-2 w-2 rounded-full {appStore.liveTraceStreaming
            ? 'animate-pulse bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.75)]'
            : 'bg-emerald-500/80'}"
        ></span>
        <span>
          Live Trace tucked away in Focus Mode · {activeToolCount} active tool call{activeToolCount === 1 ? '' : 's'}
        </span>
      </div>
      <button
        type="button"
        onclick={() => appStore.setLiveTraceOpen(true)}
        class="rounded-md border border-slate-300 bg-slate-50 px-2.5 py-0.5 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
      >
        Show Live Trace ▴
      </button>
    </div>
  {:else}
    <ChatLiveTraceOverlay />
  {/if}

  <!-- Reply-to-Inform Banner -->
  {#if appStore.replyInform}
    <div
      class="flex items-center justify-between gap-2 rounded-lg border border-sky-500/40 bg-sky-500/10 px-3 py-2 text-xs"
    >
      <div class="min-w-0 flex-1 truncate text-slate-800 dark:text-slate-200">
        <code class="mr-1.5 rounded bg-sky-500/15 px-1.5 py-0.5 text-[11px] text-sky-700 dark:bg-sky-500/20 dark:text-sky-200">
          {shortHandle(appStore.replyInform.inform_id)}
        </code>
        <span class="font-medium">{appStore.replyInform.title}</span>
        {#if appStore.replyInform.body}
          <span class="ml-1.5 text-slate-500 dark:text-slate-400">— {appStore.replyInform.body.slice(0, 120)}</span>
        {/if}
      </div>
      <button
        type="button"
        onclick={() => appStore.setReplyInform(null)}
        class="text-xs text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-white"
      >
        ✕
      </button>
    </div>
  {/if}

  <!-- Pending Attachments Pills -->
  {#if appStore.pendingAttachments.length > 0}
    <div class="flex flex-wrap items-center gap-1.5">
      {#each appStore.pendingAttachments as att (att.id)}
        <span
          class="inline-flex items-center gap-1.5 rounded-full border border-sky-500/40 bg-sky-500/10 px-2.5 py-1 text-xs text-sky-800 dark:bg-sky-500/15 dark:text-sky-100"
        >
          <span class="max-w-[200px] truncate">{att.filename || att.id}</span>
          <code class="text-[10px] text-sky-700 dark:text-sky-300">{att.id}</code>
          <button
            type="button"
            onclick={() => appStore.removePendingAttachment(att.id)}
            aria-label={`Remove ${att.id}`}
            class="ml-0.5 text-sky-700 hover:text-slate-950 dark:text-sky-300 dark:hover:text-white"
          >
            ✕
          </button>
        </span>
      {/each}
    </div>
  {/if}

  <!-- Floating / Command Autocomplete Popover + Composer -->
  <div class="relative shrink-0">
    {#if showSlashPopover}
      <div
        id="slash-command-listbox"
        role="listbox"
        aria-label="Slash commands"
        class="mb-2 overflow-hidden rounded-xl border border-sky-500/50 bg-white shadow-xl dark:border-sky-500/45 dark:bg-slate-900"
      >
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 bg-slate-50 px-3 py-1.5 text-[10px] dark:border-slate-800 dark:bg-slate-950/80">
          <div class="flex items-center gap-2">
            <span class="font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
              Slash Commands
            </span>
            <code class="rounded bg-slate-200/80 px-1.5 py-0.2 text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-400">
              GET /ui/chat/commands
            </code>
            <span class="text-slate-500 dark:text-slate-400">
              {filteredCommands.length} matching
            </span>
          </div>
          <span class="hidden text-slate-500 sm:inline dark:text-slate-400">
            ↑/↓ Navigate · Tab / Enter Select · Esc Dismiss
          </span>
        </div>

        {#if appStore.chatCommandsLoading && filteredCommands.length === 0}
          <p class="px-3 py-3 text-xs text-slate-500 dark:text-slate-400">Loading commands…</p>
        {:else if filteredCommands.length === 0}
          <p class="px-3 py-3 text-xs text-slate-500 dark:text-slate-400">
            No commands match <code>{draft.trim()}</code>.
          </p>
        {:else}
          <div class="thin-scroll max-h-60 divide-y divide-slate-200/70 overflow-y-auto dark:divide-slate-800/70">
            {#each filteredCommands as cmd, i (cmd.name)}
              <button
                type="button"
                role="option"
                aria-selected={i === effectiveSelectedCmdIndex}
                onclick={() => selectSlashCommand(cmd, true)}
                onmouseenter={() => (selectedCmdIndex = i)}
                class="flex w-full items-center justify-between gap-3 px-3 py-2 text-left text-xs transition {i ===
                effectiveSelectedCmdIndex
                  ? 'bg-sky-500/12 text-slate-950 dark:bg-sky-500/15 dark:text-white'
                  : 'text-slate-800 hover:bg-slate-100 dark:text-slate-200 dark:hover:bg-slate-800/60'}"
              >
                <div class="min-w-0 flex-1 sm:flex sm:items-center sm:gap-3">
                  <div class="shrink-0 font-mono font-semibold text-sky-700 sm:w-56 dark:text-sky-300">
                    {cmd.usage || cmd.name}
                  </div>
                  <div class="truncate text-[11px] text-slate-600 dark:text-slate-400">
                    {cmd.summary}
                    {#if cmd.aliases && cmd.aliases.length > 0}
                      <span class="ml-1 opacity-75">(alias: {cmd.aliases.join(', ')})</span>
                    {/if}
                  </div>
                </div>
                <span
                  class="shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-semibold {categoryBadgeClass(cmd)}"
                >
                  {categoryBadgeLabel(cmd)}
                </span>
              </button>
            {/each}
          </div>
        {/if}
      </div>
    {/if}

    <form
      onsubmit={handleSubmit}
      class="rounded-xl border border-slate-200 bg-white p-2.5 shadow-sm dark:border-slate-800 dark:bg-slate-900/90"
    >
      <textarea
        bind:this={composerEl}
        rows="2"
        bind:value={draft}
        oninput={handleDraftInput}
        onkeydown={handleKeydown}
        role="combobox"
        aria-autocomplete="list"
        aria-controls="slash-command-listbox"
        aria-expanded={showSlashPopover}
        placeholder="Type a slash command (/) or message principal-chat…"
        class="w-full resize-none bg-transparent px-2 py-1 text-sm text-slate-900 placeholder-slate-400 focus:outline-none dark:text-slate-100 dark:placeholder-slate-500"
      ></textarea>

      <div class="mt-2 flex flex-wrap items-center justify-between gap-2 border-t border-slate-200 pt-2 dark:border-slate-800/80">
        <div class="flex flex-wrap items-center gap-1.5">
          <input
            bind:this={fileInputEl}
            type="file"
            multiple
            onchange={handleFileChange}
            class="hidden"
          />
          <button
            type="button"
            onclick={() => fileInputEl?.click()}
            class="rounded-lg border border-slate-300 bg-slate-50 px-2.5 py-1 text-xs text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800/90 dark:text-slate-200 dark:hover:bg-slate-700"
          >
            📎 Attach
          </button>

          <button
            type="button"
            disabled={appStore.capturingScreen}
            onclick={() => void appStore.triggerCaptureScreen()}
            title="Capture interactive GNOME screenshot and attach AT-<id>"
            class="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-slate-50 px-2.5 py-1 text-xs text-slate-700 hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-800/90 dark:text-slate-200 dark:hover:bg-slate-700"
          >
            <span>📷</span>
            <span>{appStore.capturingScreen ? 'Capturing…' : 'Capture Screen'}</span>
          </button>

          <select
            aria-label="Turn dispatch mode"
            bind:value={mode}
            class="rounded-lg border border-slate-300 bg-slate-50 px-2 py-1 text-xs text-slate-700 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300"
          >
            <option value="prompt">prompt</option>
            <option value="steer">steer</option>
            <option value="follow_up">follow_up</option>
          </select>

          <span class="hidden pl-1 text-[11px] text-slate-500 md:inline dark:text-slate-400">
            Shift+Enter newline · Ctrl+Shift+F focus mode · / commands
          </span>
        </div>

        <button
          type="submit"
          class="rounded-lg bg-sky-600 px-4 py-1.5 text-xs font-semibold text-white transition hover:bg-sky-500"
        >
          Send
        </button>
      </div>
    </form>
  </div>
</section>
