<script lang="ts">
  import { tick } from 'svelte';
  import { fmtClockTime, renderSafeMarkdown, shortHandle } from '../lib/format';
  import { resolveChatScrollTarget } from '../lib/reconcile';
  import { appStore } from '../lib/store.svelte';
  import AttachmentGallery from './AttachmentGallery.svelte';
  import VoiceModePanel from './VoiceModePanel.svelte';

  let draft = $state<string>('');
  let mode = $state<'prompt' | 'steer' | 'follow_up'>('prompt');
  let voiceModeOpen = $state<boolean>(false);
  let messagesContainer = $state<HTMLDivElement | null>(null);
  let fileInputEl = $state<HTMLInputElement | null>(null);
  let restoredInitialScroll = false;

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
    const len = appStore.chatTurns.length;
    const streamLen = appStore.chatStreamingText.length;
    const el = messagesContainer;
    if (!el) return;

    if (!restoredInitialScroll) {
      // Wait for initial chat turns to finish loading before restoring or defaulting to latest.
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
    return 'WebUI';
  }

  async function handleSubmit(ev?: Event): Promise<void> {
    if (ev) ev.preventDefault();
    const text = draft;
    draft = '';
    const ok = await appStore.submitChatMessage(text, mode);
    if (!ok && !draft) {
      draft = text;
    }
  }

  function handleKeydown(ev: KeyboardEvent): void {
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

<section class="mx-auto flex h-[calc(100vh-92px)] max-w-5xl flex-col gap-3">
  <!-- Chat Header -->
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div class="flex items-center gap-2.5">
      <h1 class="text-lg font-semibold tracking-tight text-slate-100">Principal Chat</h1>
      <span
        class="inline-flex items-center gap-1.5 rounded-full border border-slate-800 bg-slate-900 px-2.5 py-0.5 text-[11px] text-slate-300"
      >
        <span
          class="h-1.5 w-1.5 rounded-full {appStore.chatStreamTone === 'active'
            ? 'bg-emerald-400 animate-pulse'
            : appStore.chatStreamTone === 'warn'
              ? 'bg-amber-400'
              : appStore.chatStreamTone === 'bad'
                ? 'bg-rose-500'
                : 'bg-slate-500'}"
        ></span>
        <span>{appStore.chatStreamStatus}</span>
      </span>
    </div>

    <div class="flex items-center gap-2">
      <button
        type="button"
        disabled={appStore.chatLoading || !appStore.chatHasMore}
        onclick={() => void handleLoadEarlier()}
        class="rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-300 hover:bg-slate-800 disabled:opacity-40"
      >
        {appStore.chatLoading
          ? 'Loading…'
          : appStore.chatHasMore
            ? 'Load Earlier'
            : 'Start of History'}
      </button>

      <button
        type="button"
        onclick={() => (voiceModeOpen = !voiceModeOpen)}
        aria-pressed={voiceModeOpen}
        class="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold transition {voiceModeOpen
          ? 'border-sky-400 bg-sky-500/20 text-sky-100'
          : 'border-slate-700 bg-slate-900 text-slate-200 hover:border-sky-500/50 hover:text-white'}"
      >
        <span>🎙</span>
        <span>Voice Mode</span>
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
    class="thin-scroll flex-1 space-y-3 overflow-y-auto rounded-xl border border-slate-800/90 bg-slate-900/50 p-4"
  >
    {#if appStore.chatTurns.length === 0 && !appStore.chatStreamingText}
      <div class="flex h-full flex-col items-center justify-center text-center text-slate-400">
        <p class="text-sm font-medium text-slate-300">No messages yet</p>
        <p class="mt-1 text-xs">
          Send a message, capture your screen, or toggle Voice Mode to talk to `principal-chat`.
        </p>
      </div>
    {:else}
      {#each appStore.chatTurns as turn, idx (turn.id ?? `opt-${idx}`)}
        <article
          class="flex flex-col {turn.role.toLowerCase() === 'principal' ? 'items-end' : 'items-start'}"
        >
          <div
            class="max-w-[90%] rounded-xl border px-3.5 py-2.5 sm:max-w-[80%] {turn.role.toLowerCase() === 'principal'
              ? 'border-sky-500/35 bg-sky-950/50 text-slate-100'
              : 'border-slate-800 bg-slate-900/95 text-slate-100'}"
          >
            <div class="mb-1 flex items-center gap-2 text-[11px] text-slate-400">
              <strong class="font-semibold text-slate-200">
                {turn.role.toLowerCase() === 'principal' ? 'Principal' : 'Assistant'}
              </strong>
              <span class="rounded bg-slate-800/90 px-1.5 py-0.2 text-[10px] text-slate-300">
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
      {/each}

      {#if appStore.chatStreamingText}
        <article class="flex flex-col items-start">
          <div class="max-w-[90%] rounded-xl border border-sky-500/40 bg-slate-900/95 px-3.5 py-2.5 sm:max-w-[80%]">
            <div class="mb-1 flex items-center gap-2 text-[11px] text-sky-300">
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

  <!-- Reply-to-Inform Banner -->
  {#if appStore.replyInform}
    <div
      class="flex items-center justify-between gap-2 rounded-lg border border-sky-500/40 bg-sky-500/10 px-3 py-2 text-xs"
    >
      <div class="min-w-0 flex-1 truncate text-slate-200">
        <code class="mr-1.5 rounded bg-sky-500/20 px-1.5 py-0.5 text-[11px] text-sky-200">
          {shortHandle(appStore.replyInform.inform_id)}
        </code>
        <span class="font-medium">{appStore.replyInform.title}</span>
        {#if appStore.replyInform.body}
          <span class="ml-1.5 text-slate-400">— {appStore.replyInform.body.slice(0, 120)}</span>
        {/if}
      </div>
      <button
        type="button"
        onclick={() => appStore.setReplyInform(null)}
        class="text-xs text-slate-400 hover:text-white"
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
          class="inline-flex items-center gap-1.5 rounded-full border border-sky-500/40 bg-sky-500/15 px-2.5 py-1 text-xs text-sky-100"
        >
          <span class="max-w-[200px] truncate">{att.filename || att.id}</span>
          <code class="text-[10px] text-sky-300">{att.id}</code>
          <button
            type="button"
            onclick={() => appStore.removePendingAttachment(att.id)}
            aria-label={`Remove ${att.id}`}
            class="ml-0.5 text-sky-300 hover:text-white"
          >
            ✕
          </button>
        </span>
      {/each}
    </div>
  {/if}

  <!-- Composer -->
  <form
    onsubmit={handleSubmit}
    class="rounded-xl border border-slate-800 bg-slate-900/90 p-2.5 shadow-sm"
  >
    <textarea
      rows="2"
      bind:value={draft}
      onkeydown={handleKeydown}
      placeholder="Message principal-chat… (Enter to send, Shift+Enter for newline)"
      class="w-full resize-none bg-transparent px-2 py-1 text-sm text-slate-100 placeholder-slate-500 focus:outline-none"
    ></textarea>

    <div class="mt-2 flex flex-wrap items-center justify-between gap-2 border-t border-slate-800/80 pt-2">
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
          class="rounded-lg border border-slate-700 bg-slate-800/90 px-2.5 py-1 text-xs text-slate-200 hover:bg-slate-700"
        >
          📎 Attach
        </button>

        <button
          type="button"
          disabled={appStore.capturingScreen}
          onclick={() => void appStore.triggerCaptureScreen()}
          title="Capture interactive GNOME screenshot and attach AT-<id>"
          class="inline-flex items-center gap-1.5 rounded-lg border border-sky-500/40 bg-sky-500/15 px-2.5 py-1 text-xs font-medium text-sky-100 hover:bg-sky-500/25 disabled:opacity-50"
        >
          <span>📷</span>
          <span>{appStore.capturingScreen ? 'Capturing…' : 'Capture Screen'}</span>
        </button>

        <select
          aria-label="Turn dispatch mode"
          bind:value={mode}
          class="rounded-lg border border-slate-700 bg-slate-950 px-2 py-1 text-xs text-slate-300"
        >
          <option value="prompt">prompt</option>
          <option value="steer">steer</option>
          <option value="follow_up">follow_up</option>
        </select>
      </div>

      <button
        type="submit"
        class="rounded-lg bg-sky-600 px-4 py-1.5 text-xs font-semibold text-white transition hover:bg-sky-500"
      >
        Send
      </button>
    </div>
  </form>
</section>
