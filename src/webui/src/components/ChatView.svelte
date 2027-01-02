<script lang="ts">
  import { tick, untrack } from 'svelte';
  import { fmtClockTime, renderSafeMarkdown, shortHandle } from '../lib/format';
  import { resolveChatScrollTarget } from '../lib/reconcile';
  import { appStore } from '../lib/store.svelte';
  import type {
    AttachmentRecord,
    AttentionItem,
    ChatHalfSlot,
    ChatRightTab,
    ChatTurn,
    InformItem,
    LiveTraceToolStatus,
    SlashCommandSpec,
    UiSurface,
  } from '../lib/types';
  import AttachmentGallery from './AttachmentGallery.svelte';
  import ChatAudioDock from './ChatAudioDock.svelte';
  import ChatOverlays from './ChatOverlays.svelte';
  import ChatRightPane from './ChatRightPane.svelte';

  interface Props {
    wide?: boolean;
    initialCommands?: SlashCommandSpec[];
    initialDraft?: string;
    initialTurns?: ChatTurn[];
    initialRightOpen?: boolean;
    initialRightTab?: ChatRightTab;
    initialHalfSlot?: ChatHalfSlot;
    initialTraceOpen?: boolean;
    onSubmitCommand?: (text: string, mode: 'prompt' | 'steer' | 'follow_up') => Promise<boolean> | boolean;
  }

  let {
    wide,
    initialCommands,
    initialDraft,
    initialTurns,
    initialRightOpen,
    initialRightTab,
    initialHalfSlot,
    initialTraceOpen,
    onSubmitCommand,
  }: Props = $props();

  let draft = $state<string>(untrack(() => initialDraft ?? ''));
  let mode = $state<'steer' | 'follow_up' | 'prompt'>('steer');
  let settingsOpen = $state<boolean>(false);
  let settingsWrapEl = $state<HTMLDivElement | null>(null);
  let messagesContainer = $state<HTMLDivElement | null>(null);
  let messagesContentEl = $state<HTMLDivElement | null>(null);
  let toolsEl = $state<HTMLDivElement | null>(null);
  let thinkingEl = $state<HTMLPreElement | null>(null);
  let fileInputEl = $state<HTMLInputElement | null>(null);
  let composerEl = $state<HTMLTextAreaElement | null>(null);
  let rightPaneRef = $state<{ handleFocusedBoxKey: (ev: KeyboardEvent) => boolean } | null>(null);
  let restoredInitialScroll = false;
  let suppressScrollUntil = 0;
  let lastContainerHeight = 0;
  let lastKeydownShift = false;
  let enterHandledAtMs = 0;

  let toolsAutoScroll = $state<boolean>(true);
  let thinkingAutoScroll = $state<boolean>(true);
  let manualTraceOpen = $state<boolean | null>(untrack(() => initialTraceOpen ?? null));
  let autocompleteDismissed = $state<boolean>(false);
  let selectedCmdIndex = $state<number>(0);
  let expandedFoldedIds = $state<Record<string, boolean>>({});
  let focusedInboxBox = $state<'approvals' | 'questions' | 'notices' | null>(null);

  // Zero-nav overlays state
  let reviewOverlayItem = $state<AttentionItem | null>(null);
  let formOverlayItem = $state<AttentionItem | null>(null);
  let formOverlaySurface = $state<UiSurface | null>(null);

  const isWide = $derived<boolean>(wide ?? appStore.isWide);
  const turns = $derived<ChatTurn[]>(initialTurns ?? appStore.chatTurns);
  const availableCommands = $derived<SlashCommandSpec[]>(initialCommands ?? appStore.chatCommands);
  const rightOpen = $derived<boolean>(initialRightOpen ?? appStore.chatRightOpen);
  const rightTab = $derived<ChatRightTab>(initialRightTab ?? appStore.chatRightTab);
  const halfSlot = $derived<ChatHalfSlot>(initialHalfSlot ?? appStore.chatHalfSlot);
  const trace = $derived(appStore.chatLiveTrace);

  const isChatRunning = $derived(
    appStore.chatStreamTone === 'active' || appStore.liveTraceStreaming,
  );
  const hasTraceContent = $derived(
    trace.tools.length > 0 || trace.thinkingText.length > 0 || Boolean(trace.lastError),
  );
  // Auto-collapses cleanly to 0px when idle unless explicitly toggled while trace has content
  const showTracePane = $derived.by(() => {
    if (manualTraceOpen === false) return false;
    if (manualTraceOpen === true) return hasTraceContent || isChatRunning;
    return isChatRunning;
  });

  // FB-01a2aad5: Match leading `/prefix` with leading/trailing whitespace tolerance
  const slashQuery = $derived.by<string | null>(() => {
    const match = /^\s*\/([^\s]*)\s*$/.exec(draft);
    if (!match) return null;
    // If the user already typed a trailing space after a complete command name (e.g. "/steer "), close popover
    if (/\s$/.test(draft) && match[1].length > 0) return null;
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
    slashQuery !== null &&
      !autocompleteDismissed &&
      (availableCommands.length > 0 || appStore.chatCommandsLoading),
  );

  const effectiveSelectedCmdIndex = $derived.by(() => {
    if (filteredCommands.length === 0) return -1;
    if (selectedCmdIndex < 0) return 0;
    if (selectedCmdIndex >= filteredCommands.length) return filteredCommands.length - 1;
    return selectedCmdIndex;
  });

  const activeSlashOptionId = $derived(
    showSlashPopover && effectiveSelectedCmdIndex >= 0
      ? `slash-opt-${effectiveSelectedCmdIndex}`
      : undefined,
  );

  $effect(() => {
    if (slashQuery !== null) {
      selectedCmdIndex = 0;
      if (
        initialCommands === undefined &&
        !appStore.chatCommandsLoaded &&
        !appStore.chatCommandsLoading
      ) {
        void appStore.loadChatCommands();
      }
    } else {
      autocompleteDismissed = false;
    }
  });

  $effect(() => {
    const optId = activeSlashOptionId;
    if (!optId || typeof document === 'undefined') return;
    void tick().then(() => {
      const el = document.getElementById(optId);
      if (el && typeof el.scrollIntoView === 'function') {
        el.scrollIntoView({ block: 'nearest' });
      }
    });
  });

  // Reset manual trace override when a brand-new turn starts streaming
  $effect(() => {
    if (isChatRunning && manualTraceOpen === false) {
      manualTraceOpen = null;
    }
  });

  // Sync external focus triggers from BottomDock or App shortcuts
  $effect(() => {
    const seq = appStore.chatFocusSeq;
    const box = appStore.chatFocusBox;
    if (seq > 0 && box) {
      focusedInboxBox = box;
    }
  });

  $effect(() => {
    const seq = appStore.chatComposerFocusSeq;
    if (seq > 0) {
      focusedInboxBox = null;
      void tick().then(() => composerEl?.focus());
    }
  });

  // Auto-grow composer textarea upward up to 30vh and shrink cleanly to 1 row on clear
  $effect(() => {
    const _val = draft;
    const el = composerEl;
    if (!el || typeof window === 'undefined') return;
    el.style.height = 'auto';
    if (!_val) {
      el.style.height = '';
      return;
    }
    const maxPx = Math.max(88, Math.round(window.innerHeight * 0.3));
    el.style.height = `${Math.min(el.scrollHeight, maxPx)}px`;
  });

  interface SlashCardMeta {
    isSlash: boolean;
    command: string | null;
    fields: Array<{ label: string; value: string; tone?: string }>;
    footer: string | null;
  }

  /**
   * Strictly classify slash response cards so Principal `/command` prompts are NEVER
   * misclassified as system slash response cards (Phase 21 §2 defect #4).
   */
  function detectSlashTurn(turn: ChatTurn, prevTurn: ChatTurn | null): SlashCardMeta {
    const roleLower = String(turn.role ?? '').toLowerCase();
    // Principal's own prompt bubble is NEVER rendered as a slash response card
    if (roleLower === 'principal') {
      return { isSlash: false, command: null, fields: [], footer: null };
    }

    const meta = (
      turn.metadata && typeof turn.metadata === 'object' ? turn.metadata : null
    ) as Record<string, unknown> | null;
    const explicitKind = String(turn.kind ?? meta?.kind ?? '').toLowerCase();
    const rawSlash = turn.slash_command ?? meta?.slash_command;
    const explicitCmd =
      typeof rawSlash === 'string' && rawSlash.trim()
        ? rawSlash.trim()
        : rawSlash && typeof rawSlash === 'object' && typeof (rawSlash as { command?: unknown }).command === 'string'
          ? String((rawSlash as { command: string }).command).trim()
          : null;

    const prevWasSlash =
      prevTurn !== null &&
      String(prevTurn.role ?? '').toLowerCase() === 'principal' &&
      /^\/[a-z]/i.test(String(prevTurn.content ?? '').trim());
    const contentTrim = String(turn.content ?? '').trim();

    const looksStructuredSlash =
      explicitKind === 'slash_command' ||
      (roleLower === 'system' &&
        (Boolean(explicitCmd) ||
          prevWasSlash ||
          turn.source_channel.toLowerCase() === 'slash' ||
          /^SLASH\s*·\s*\//i.test(contentTrim)));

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

    const footer =
      typeof meta?.footer === 'string' && meta.footer.trim() ? meta.footer.trim() : null;
    return {
      isSlash: true,
      command: command || '/command',
      fields,
      footer,
    };
  }

  function isFoldedTurn(turn: ChatTurn): boolean {
    const k = String(turn.kind ?? '').toLowerCase();
    return k === 'action_resolution' || k === 'inform_ack';
  }

  function starterTopic(turn: ChatTurn): string | null {
    if (String(turn.kind ?? '').toLowerCase() !== 'starter') return null;
    const meta = (turn.metadata ?? {}) as Record<string, unknown>;
    const topic = typeof meta.topic === 'string' ? meta.topic.trim() : '';
    return topic || 'Conversation Starter';
  }

  const turnRows = $derived.by(() => {
    const seenKeys = new Set<string>();
    return turns.map((turn, idx) => {
      const baseKey = String(turn.id ?? `opt-${idx}`);
      const key = seenKeys.has(baseKey) ? `${baseKey}-dup-${idx}` : baseKey;
      seenKeys.add(key);
      return {
        turn,
        idx,
        key,
        slashMeta: detectSlashTurn(turn, idx > 0 ? turns[idx - 1] : null),
        folded: isFoldedTurn(turn),
        starter: starterTopic(turn),
        expanded: Boolean(expandedFoldedIds[key]),
        isPrincipal: turn.role.toLowerCase() === 'principal',
      };
    });
  });

  function renderAssistantContent(raw: string): string {
    const html = renderSafeMarkdown(raw);
    if (html.trim()) return html;
    if (!raw.trim()) return '';
    // Fallback when sanitizer strips raw XML tags (e.g. malformed <tool_call> output)
    const escaped = raw
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
    return `<pre class="whitespace-pre-wrap break-words font-mono text-xs opacity-75">${escaped}</pre>`;
  }

  function channelLabel(ch: string): string {
    const norm = String(ch || 'webui').toLowerCase();
    if (norm === 'messenger' || norm === 'signal') return 'Signal';
    if (norm === 'console') return 'Console';
    if (norm === 'slash') return 'Slash';
    return 'WebUI';
  }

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
    return 'border-sky-500/45 bg-sky-500/15 text-sky-700 dark:text-sky-300';
  }

  function commandRequiresArgs(cmd: SlashCommandSpec): boolean {
    return cmd.usage.includes('<');
  }

  function matchesCommandOrAlias(raw: string, cmd: SlashCommandSpec): boolean {
    const norm = raw.trim().toLowerCase();
    if (!norm) return false;
    if (norm === cmd.name.toLowerCase()) return true;
    return (cmd.aliases ?? []).some((a) => a.toLowerCase() === norm);
  }

  function isEnterKey(ev: KeyboardEvent): boolean {
    return (
      ev.key === 'Enter' ||
      ev.key === 'Return' ||
      ev.code === 'Enter' ||
      ev.code === 'NumpadEnter' ||
      ev.keyCode === 13 ||
      ev.which === 13
    );
  }

  function isImeComposing(ev: KeyboardEvent): boolean {
    if (ev.key === 'Process' || ev.keyCode === 229) return true;
    // WebKitGTK/Wayland IM contexts can leave ev.isComposing stale on Enter (keyCode 13)
    return Boolean(ev.isComposing) && !isEnterKey(ev);
  }

  function selectSlashCommand(cmd: SlashCommandSpec, submitIfRunnable = false): void {
    const requiresArgs = commandRequiresArgs(cmd);
    if (submitIfRunnable && (!requiresArgs || matchesCommandOrAlias(draft, cmd))) {
      draft = cmd.name;
      autocompleteDismissed = true;
      void handleSubmit(undefined, cmd.name);
      return;
    }
    draft = `${cmd.name} `;
    autocompleteDismissed = true;
    void tick().then(() => {
      if (composerEl) {
        composerEl.focus();
        const len = composerEl.value.length;
        composerEl.setSelectionRange(len, len);
      }
    });
  }

  function handleDraftInput(): void {
    autocompleteDismissed = false;
    selectedCmdIndex = 0;
  }

  async function handleSubmit(ev?: Event, overrideText?: string): Promise<void> {
    if (ev) ev.preventDefault();
    const text = overrideText !== undefined ? overrideText : draft || composerEl?.value || '';
    if (!text.trim() && !appStore.pendingAttachments.length && !appStore.replyInform && !appStore.discussContext) {
      return;
    }
    draft = '';
    if (composerEl && composerEl.value) {
      composerEl.value = '';
    }
    autocompleteDismissed = false;
    const ok = onSubmitCommand
      ? await onSubmitCommand(text, mode)
      : await appStore.submitChatMessage(text, mode);
    if (!ok && !draft) {
      draft = text;
    }
  }

  function executeComposerEnter(): void {
    enterHandledAtMs = nowMs();
    if (showSlashPopover && filteredCommands.length > 0) {
      const chosen = filteredCommands[effectiveSelectedCmdIndex];
      if (chosen) {
        selectSlashCommand(chosen, true);
        return;
      }
    }
    void handleSubmit();
  }

  function scrollMessagesByPage(direction: -1 | 1, shiftHeld: boolean): void {
    const el = messagesContainer;
    if (!el) return;
    const stepRatio = shiftHeld ? 0.92 : 0.78;
    const delta = Math.max(120, Math.round(el.clientHeight * stepRatio)) * direction;
    const maxTop = Math.max(0, el.scrollHeight - el.clientHeight);
    const nextTop = Math.max(0, Math.min(maxTop, el.scrollTop + delta));
    suppressScrollUntil = nowMs() + 300;
    if (typeof el.scrollTo === 'function') {
      el.scrollTo({ top: nextTop, behavior: 'smooth' });
    } else {
      el.scrollTop = nextTop;
    }
    appStore.saveChatScroll(nextTop, el.scrollHeight, el.clientHeight);
  }

  /**
   * Capture-phase key handler fixing FB-01a2aad5: intercepts Tab/Enter/ArrowUp/ArrowDown/Escape
   * and PgUp/PgDn (smooth timeline scroll while focused!) BEFORE browser handlers can hijack them.
   */
  function handleComposerKeydownCapture(ev: KeyboardEvent): void {
    lastKeydownShift = ev.shiftKey;
    if (isImeComposing(ev)) return;

    if (
      (ev.key === 'PageUp' || ev.key === 'PageDown' || ev.code === 'PageUp' || ev.code === 'PageDown') &&
      !ev.altKey &&
      !ev.ctrlKey &&
      !ev.metaKey
    ) {
      ev.preventDefault();
      ev.stopPropagation();
      const dir: -1 | 1 = ev.key === 'PageUp' || ev.code === 'PageUp' ? -1 : 1;
      scrollMessagesByPage(dir, ev.shiftKey);
      return;
    }

    if (showSlashPopover && filteredCommands.length > 0) {
      if (ev.key === 'ArrowDown') {
        ev.preventDefault();
        ev.stopPropagation();
        selectedCmdIndex = (effectiveSelectedCmdIndex + 1) % filteredCommands.length;
        return;
      }
      if (ev.key === 'ArrowUp') {
        ev.preventDefault();
        ev.stopPropagation();
        selectedCmdIndex =
          (effectiveSelectedCmdIndex - 1 + filteredCommands.length) % filteredCommands.length;
        return;
      }
      if (ev.key === 'Tab') {
        ev.preventDefault();
        ev.stopPropagation();
        const chosen = filteredCommands[effectiveSelectedCmdIndex];
        if (chosen) selectSlashCommand(chosen, false);
        return;
      }
      if (isEnterKey(ev) && !ev.shiftKey && !ev.altKey) {
        ev.preventDefault();
        ev.stopPropagation();
        if (ev.repeat) return;
        executeComposerEnter();
        return;
      }
      if (ev.key === 'Escape') {
        ev.preventDefault();
        ev.stopPropagation();
        autocompleteDismissed = true;
        return;
      }
    }

    if (isEnterKey(ev) && !ev.shiftKey && !ev.altKey) {
      ev.preventDefault();
      ev.stopPropagation();
      if (ev.repeat) return;
      executeComposerEnter();
    }
  }

  /**
   * WebKitGTK 6.0 / Wayland IM fallback: if Enter commits an `insertLineBreak` / `insertParagraph`
   * InputEvent without triggering our keydown branch, intercept it and submit cleanly.
   */
  function handleComposerBeforeInput(ev: InputEvent): void {
    if (ev.inputType !== 'insertLineBreak' && ev.inputType !== 'insertParagraph') return;
    if (lastKeydownShift) return;
    ev.preventDefault();
    if (nowMs() - enterHandledAtMs < 80) return;
    executeComposerEnter();
  }

  function handlePaste(ev: ClipboardEvent): void {
    const items = ev.clipboardData?.items;
    if (!items) return;
    const files: File[] = [];
    for (const item of Array.from(items)) {
      if (item.kind === 'file' && item.type.startsWith('image/')) {
        const f = item.getAsFile();
        if (f) files.push(f);
      }
    }
    if (files.length > 0) {
      void appStore.uploadChatFiles(files);
    }
  }

  function isEditableTarget(target: EventTarget | null): boolean {
    if (!(target instanceof HTMLElement)) return false;
    const tag = target.tagName.toLowerCase();
    return tag === 'input' || tag === 'textarea' || tag === 'select' || target.isContentEditable;
  }

  function handleWindowKeydown(ev: KeyboardEvent): void {
    if (ev.isComposing) return;
    // Never steal chords when Host Panel is open
    if (appStore.drawerOpen) return;

    // Left-hand German QWERTZ Alt+<key> chords (§4.2)
    if (ev.altKey && !ev.ctrlKey && !ev.metaKey && !ev.shiftKey) {
      const k = ev.key.toLowerCase();
      if (k === 'y') {
        ev.preventDefault();
        focusedInboxBox = null;
        composerEl?.focus();
        return;
      }
      // In standalone Console (?surface=console), Alt+1..5 switches primary views cleanly.
      if (!appStore.isDropdownSurface) {
        if (k === '1') {
          ev.preventDefault();
          appStore.focusChatInboxBox('approvals');
          focusedInboxBox = 'approvals';
          return;
        }
        if (k === '2') {
          ev.preventDefault();
          appStore.focusChatInboxBox('questions');
          focusedInboxBox = 'questions';
          return;
        }
        if (k === '3') {
          ev.preventDefault();
          appStore.focusChatInboxBox('notices');
          focusedInboxBox = 'notices';
          return;
        }
        if (k === '4') {
          ev.preventDefault();
          appStore.setChatRightTab('decisions');
          focusedInboxBox = null;
          return;
        }
      }
      if (k === 'w') {
        ev.preventDefault();
        appStore.toggleChatRightPane();
        return;
      }
      if (k === 'a') {
        ev.preventDefault();
        manualTraceOpen = !showTracePane;
        return;
      }
      if (k === 'e') {
        ev.preventDefault();
        appStore.chatAudioDockOpen = !appStore.chatAudioDockOpen;
        return;
      }
      if (k === 'c') {
        ev.preventDefault();
        void appStore.triggerCaptureScreen();
        return;
      }
      if (k === 'x') {
        ev.preventDefault();
        void appStore.abortActiveSession('session:principal-chat');
        return;
      }
      if (k === 'd') {
        ev.preventDefault();
        if (focusedInboxBox) {
          rightPaneRef?.handleFocusedBoxKey(new KeyboardEvent('keydown', { key: 'd' }));
        }
        return;
      }
    }

    // Layered Esc (§4.2): Overlay -> Popover -> Focus Composer -> Console retract
    if (ev.key === 'Escape') {
      if (reviewOverlayItem || formOverlayItem || appStore.chatWishModalOpen) {
        return; // Modal.svelte handles topmost overlay
      }
      if (settingsOpen) {
        ev.preventDefault();
        settingsOpen = false;
        return;
      }
      if (showSlashPopover) {
        ev.preventDefault();
        autocompleteDismissed = true;
        return;
      }
      if (appStore.chatAudioDockOpen) {
        ev.preventDefault();
        appStore.chatAudioDockOpen = false;
        return;
      }
      if (document.activeElement !== composerEl) {
        ev.preventDefault();
        focusedInboxBox = null;
        composerEl?.focus();
        return;
      }
      if (appStore.isDropdownSurface && !draft.trim()) {
        // Notify host Console WebView via WebKitGTK messageHandler (and CustomEvent for tests)
        const webkitHandlers = (
          window as Window & {
            webkit?: {
              messageHandlers?: {
                mypaiConsole?: { postMessage: (payload: Record<string, string>) => void };
              };
            };
          }
        ).webkit?.messageHandlers;
        webkitHandlers?.mypaiConsole?.postMessage({ action: 'hide' });
        window.dispatchEvent(new CustomEvent('mypai:dropdown-retract'));
      }
      return;
    }

    // Focused Box single-key actions (w/s, 1-4, a/x/e/d/c) when NOT typing in an input
    if (!ev.altKey && !ev.ctrlKey && !ev.metaKey && !isEditableTarget(ev.target) && focusedInboxBox) {
      const handled = rightPaneRef?.handleFocusedBoxKey(ev) ?? false;
      if (handled) {
        ev.preventDefault();
      }
    }
  }

  function handleWindowClick(ev: MouseEvent): void {
    if (settingsOpen && settingsWrapEl && !settingsWrapEl.contains(ev.target as Node)) {
      settingsOpen = false;
    }
  }

  function nowMs(): number {
    return typeof performance !== 'undefined' ? performance.now() : Date.now();
  }

  function setProgrammaticScrollTop(el: HTMLDivElement, targetTop: number): void {
    // Ignore the async browser `scroll` event fired by our own programmatic scroll so
    // late markdown/image layout growth never falsely flips `pinnedToBottom` to false.
    suppressScrollUntil = nowMs() + 150;
    el.scrollTop = targetTop;
  }

  function applySavedOrLatestScroll(): void {
    const el = messagesContainer;
    if (!el || el.clientHeight <= 0) return;
    const target = resolveChatScrollTarget(
      appStore.chatScrollMemory,
      el.scrollHeight,
      el.clientHeight,
    );
    setProgrammaticScrollTop(el, target);
  }

  function scrollMessagesToLatest(): void {
    const el = messagesContainer;
    if (!el || el.clientHeight <= 0) return;
    lastContainerHeight = el.clientHeight;
    setProgrammaticScrollTop(el, el.scrollHeight);
  }

  function scheduleAfterPaint(fn: () => void): void {
    if (typeof requestAnimationFrame === 'function') {
      requestAnimationFrame(() => {
        requestAnimationFrame(fn);
      });
    } else {
      fn();
    }
  }

  function handleMessagesScroll(): void {
    const el = messagesContainer;
    if (!el || !restoredInitialScroll) return;
    if (el.clientHeight <= 0 || el.scrollHeight <= el.clientHeight) return;
    // Opening the slash popover (192px) or Tools|Thinking trace (166px) shrinks clientHeight
    // and fires a layout scroll event; re-pin to latest instead of unpinning the user.
    if (lastContainerHeight > 0 && el.clientHeight !== lastContainerHeight) {
      lastContainerHeight = el.clientHeight;
      if (appStore.chatScrollMemory.pinnedToBottom) {
        scrollMessagesToLatest();
      }
      return;
    }
    lastContainerHeight = el.clientHeight;
    if (nowMs() < suppressScrollUntil) return;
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
        setProgrammaticScrollTop(messagesContainer, prevTop + delta);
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
    void appStore.chatScrollPinSeq;
    void showTracePane;
    void showSlashPopover;
    const el = messagesContainer;
    if (!el) return;

    if (!restoredInitialScroll) {
      if (!loaded && len === 0 && streamLen === 0) return;
      void tick().then(() => {
        if (!messagesContainer) return;
        applySavedOrLatestScroll();
        scheduleAfterPaint(() => {
          if (!messagesContainer) return;
          applySavedOrLatestScroll();
          if (messagesContainer.clientHeight > 0) {
            restoredInitialScroll = true;
          }
        });
      });
      return;
    }

    if (len >= 0 && streamLen >= 0 && appStore.chatScrollMemory.pinnedToBottom) {
      void tick().then(() => {
        scrollMessagesToLatest();
        scheduleAfterPaint(() => {
          if (appStore.chatScrollMemory.pinnedToBottom) {
            scrollMessagesToLatest();
          }
        });
      });
    }
  });

  // Keep bottom-pinned timeline locked to the latest message across late markdown/image
  // reflows, font loads, window resizes, and hidden-to-visible Console toggles.
  $effect(() => {
    const container = messagesContainer;
    const content = messagesContentEl;
    if (!container || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(() => {
      if (!messagesContainer || messagesContainer.clientHeight <= 0) return;
      if (!restoredInitialScroll) {
        if (appStore.chatLoaded || turns.length > 0 || appStore.chatStreamingText.length > 0) {
          applySavedOrLatestScroll();
          restoredInitialScroll = true;
        }
        return;
      }
      if (appStore.chatScrollMemory.pinnedToBottom) {
        scrollMessagesToLatest();
      }
    });
    ro.observe(container);
    if (content) ro.observe(content);
    return () => ro.disconnect();
  });

  // Independent autoscroll for Tools and Thinking dual panes
  $effect(() => {
    const _count = trace.tools.length;
    if (showTracePane && toolsAutoScroll && _count > 0 && toolsEl) {
      void tick().then(() => {
        if (toolsEl && toolsAutoScroll) toolsEl.scrollTop = toolsEl.scrollHeight;
      });
    }
  });

  $effect(() => {
    const _len = trace.thinkingText.length;
    if (showTracePane && thinkingAutoScroll && _len > 0 && thinkingEl) {
      void tick().then(() => {
        if (thinkingEl && thinkingAutoScroll) thinkingEl.scrollTop = thinkingEl.scrollHeight;
      });
    }
  });

  function handleToolsScroll(): void {
    if (!toolsEl) return;
    toolsAutoScroll = toolsEl.scrollHeight - toolsEl.scrollTop - toolsEl.clientHeight <= 24;
  }

  function handleThinkingScroll(): void {
    if (!thinkingEl) return;
    thinkingAutoScroll =
      thinkingEl.scrollHeight - thinkingEl.scrollTop - thinkingEl.clientHeight <= 24;
  }

  function toolStatusDot(status: LiveTraceToolStatus): string {
    if (status === 'running') return 'animate-pulse bg-sky-400';
    if (status === 'error') return 'bg-rose-500';
    return 'bg-emerald-400';
  }

  async function handleFileChange(ev: Event): Promise<void> {
    const input = ev.currentTarget as HTMLInputElement;
    if (input.files && input.files.length > 0) {
      await appStore.uploadChatFiles(input.files);
      input.value = '';
    }
  }

  function handleDiscussAttention(item: AttentionItem): void {
    appStore.discussItem({
      kind: item.kind,
      id: item.short_id || item.id,
      title: item.title,
      summary: item.summary,
    });
    void tick().then(() => composerEl?.focus());
  }

  function handleDiscussInform(inf: InformItem): void {
    void appStore.markInformRead(inf.id, { silent: false });
    appStore.setReplyInform({
      inform_id: inf.id,
      title: inf.title || inf.source || shortHandle(inf.id),
      body: inf.body,
    });
    void tick().then(() => composerEl?.focus());
  }

  function handleDiscussFolded(turn: ChatTurn): void {
    const refId = turn.ref_entity_id || `turn-${turn.id ?? 'x'}`;
    appStore.discussItem({
      kind: String(turn.kind ?? 'resolution'),
      id: shortHandle(refId) || refId,
      title: turn.content.slice(0, 80),
    });
    void tick().then(() => composerEl?.focus());
  }

  function handleInsertAttachment(att: AttachmentRecord): void {
    if (!appStore.pendingAttachments.some((a) => a.id === att.id)) {
      appStore.pendingAttachments = [...appStore.pendingAttachments, att];
    }
    void tick().then(() => composerEl?.focus());
  }
</script>

<svelte:window onkeydown={handleWindowKeydown} onclick={handleWindowClick} />

<section
  data-unified-chat="true"
  data-layout={isWide ? 'wide-5050' : 'half-screen'}
  class="grid h-full min-h-0 w-full gap-2.5 overflow-hidden {isWide && rightOpen
    ? 'grid-cols-2'
    : 'grid-cols-1'}"
>
  <!-- Left 50% (or Full-Width on Half-Screen / Right-Closed): Stream + Tools|Thinking + Audio Dock + Fused Deck -->
  <div class="flex h-full min-h-0 flex-col gap-2 overflow-hidden">
    <!-- Conversation Stream (Zero Top Header Chrome!) -->
    <div
      bind:this={messagesContainer}
      onscroll={handleMessagesScroll}
      data-testid="chat-messages-scroll"
      class="thin-scroll ui-panel flex-1 overflow-y-auto px-3 pt-2.5 pb-3"
    >
      <div bind:this={messagesContentEl} class="min-h-full space-y-2.5">
      {#if appStore.chatHasMore}
        <div class="flex justify-center pb-1">
          <button
            type="button"
            disabled={appStore.chatLoading}
            onclick={() => void handleLoadEarlier()}
            class="rounded-full border border-slate-300 bg-slate-50 px-3 py-0.5 text-[11px] text-slate-600 hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
          >
            {appStore.chatLoading ? 'Loading…' : 'Load earlier messages'}
          </button>
        </div>
      {/if}

      {#if turns.length === 0 && !appStore.chatStreamingText}
        <div class="flex h-full flex-col items-center justify-center text-center text-slate-500 dark:text-slate-400">
          <p class="text-sm font-medium text-slate-700 dark:text-slate-300">Unified Chat</p>
          <p class="mt-1 text-xs">
            Message <code>principal-chat</code> or type <code>/</code> for commands.
          </p>
        </div>
      {:else}
        {#each turnRows as { turn, key, slashMeta, folded, starter, expanded, isPrincipal } (key)}
          {#if folded}
            <!-- Compact 1-line folded action_resolution / inform_ack pill (0 LLM) -->
            <article data-folded-turn={turn.kind} class="flex flex-col items-center">
              <div class="flex max-w-[92%] flex-wrap items-center gap-2 rounded-full border border-slate-200 bg-slate-100/90 px-3 py-1 text-[11px] text-slate-700 dark:border-slate-800 dark:bg-slate-900/90 dark:text-slate-300">
                <span class="font-semibold text-emerald-700 dark:text-emerald-300">
                  {turn.kind === 'inform_ack' ? '✓ READ' : '✓ RESOLVED'}
                </span>
                {#if turn.ref_entity_id}
                  <code class="font-mono text-[10px] text-sky-700 dark:text-sky-300">
                    {shortHandle(turn.ref_entity_id)}
                  </code>
                {/if}
                <span class="max-w-[340px] truncate">{turn.content}</span>
                <span class="font-mono text-[10px] text-slate-400">0 LLM</span>
                <span class="text-[10px] text-slate-400">{fmtClockTime(turn.created_at)}</span>
                {#if turn.content.length > 80}
                  <button
                    type="button"
                    onclick={() =>
                      (expandedFoldedIds = { ...expandedFoldedIds, [key]: !expanded })}
                    class="text-[10px] font-medium text-slate-500 hover:text-slate-900 dark:hover:text-slate-200"
                  >
                    {expanded ? 'Collapse' : 'Expand'}
                  </button>
                {/if}
                <button
                  type="button"
                  onclick={() => handleDiscussFolded(turn)}
                  class="rounded bg-sky-500/15 px-1.5 py-0.2 text-[10px] font-semibold text-sky-700 hover:bg-sky-500/25 dark:text-sky-200"
                >
                  Discuss
                </button>
              </div>
              {#if expanded}
                <div class="mt-1 max-w-[85%] rounded-lg border border-slate-200 bg-white p-2 text-xs text-slate-700 dark:border-slate-800 dark:bg-slate-950 dark:text-slate-300">
                  <div class="md-prose">{@html renderSafeMarkdown(turn.content)}</div>
                </div>
              {/if}
            </article>
          {:else if slashMeta.isSlash}
            <!-- Deterministic Slash-Command Response Card (never principal prompts) -->
            <article class="flex flex-col items-start" data-slash-card="true">
              <div class="w-full max-w-[78%] rounded-xl border border-violet-500/40 bg-violet-50/60 px-3 py-2 text-slate-900 dark:border-violet-400/35 dark:bg-violet-950/25 dark:text-slate-100">
                <div class="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-[10px]">
                  <div class="flex items-center gap-1.5">
                    <span class="rounded-full border border-violet-500/45 bg-violet-500/15 px-2 py-0.2 font-mono font-semibold text-violet-800 dark:text-violet-200">
                      SLASH · {slashMeta.command}
                    </span>
                    <span class="rounded-full border border-emerald-500/45 bg-emerald-500/15 px-1.5 py-0.2 font-semibold text-emerald-800 dark:text-emerald-200">
                      0 LLM
                    </span>
                  </div>
                  <span class="text-slate-500 dark:text-slate-400">
                    {turn.optimistic ? 'running…' : fmtClockTime(turn.created_at)}
                  </span>
                </div>

                {#if slashMeta.fields.length > 0}
                  <div class="mb-1.5 grid grid-cols-2 gap-1.5 sm:grid-cols-4">
                    {#each slashMeta.fields as field (`${field.label}-${field.value}`)}
                      <div class="rounded-md border border-slate-200/90 bg-white/85 px-2 py-1 dark:border-slate-700/80 dark:bg-slate-950/70">
                        <div class="text-[9px] font-semibold tracking-wider text-slate-500 uppercase">
                          {field.label}
                        </div>
                        <div
                          class="truncate font-mono text-[11px] font-semibold {field.tone === 'ok'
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
                  <div class="md-prose text-xs">{@html renderSafeMarkdown(turn.content)}</div>
                {/if}

                {#if slashMeta.footer}
                  <p class="mt-1.5 border-t border-violet-500/20 pt-1 text-[10px] text-slate-500">
                    {slashMeta.footer}
                  </p>
                {/if}

                <AttachmentGallery attachments={turn.attachments} />
              </div>
            </article>
          {:else}
            <!-- Messenger-Style Asymmetric Bubbles (max-w-[78%], inline bottom-right metadata) -->
            <article
              data-bubble-role={isPrincipal ? 'principal' : 'assistant'}
              class="flex flex-col {isPrincipal ? 'items-end' : 'items-start'}"
            >
              <div
                class="max-w-[78%] rounded-2xl border px-3 py-2 {isPrincipal
                  ? 'rounded-br-sm border-[var(--accent-border)] bg-[var(--accent)] text-white dark:text-[oklch(0.14_0.015_245)]'
                  : 'rounded-bl-sm border-[var(--border-hairline)] bg-[var(--surface-elevated)] text-[var(--text-primary)]'}"
              >
                {#if starter}
                  <div class="mb-1 inline-flex items-center gap-1 rounded-full border border-indigo-500/40 bg-indigo-500/15 px-2 py-0.2 text-[9px] font-bold tracking-wide text-indigo-700 uppercase dark:text-indigo-200">
                    <span>STARTER</span>
                    <span>·</span>
                    <span>{starter}</span>
                  </div>
                {/if}

                {#if turn.content}
                  {#if isPrincipal}
                    <div class="whitespace-pre-wrap break-words text-sm leading-snug">
                      {turn.content}
                    </div>
                  {:else}
                    <div class="md-prose text-sm">{@html renderAssistantContent(turn.content)}</div>
                  {/if}
                {/if}

                <AttachmentGallery attachments={turn.attachments} />

                <div
                  class="mt-1 flex items-center justify-end gap-1.5 text-[10px] tabular-nums {isPrincipal
                    ? 'text-white/85 dark:text-[oklch(0.14_0.015_245)]/75'
                    : 'text-[var(--text-muted)]'}"
                >
                  <span>{channelLabel(turn.source_channel)}</span>
                  <span>·</span>
                  <span>{turn.optimistic ? 'sending…' : fmtClockTime(turn.created_at)}</span>
                  {#if isPrincipal && !turn.optimistic}
                    <span aria-hidden="true">✓✓</span>
                  {/if}
                </div>
              </div>
            </article>
          {/if}
        {/each}

        {#if appStore.chatStreamingText && isChatRunning}
          <article class="flex flex-col items-start">
            <div class="max-w-[78%] rounded-2xl rounded-bl-sm border border-emerald-500/55 bg-white px-3 py-2 ring-1 ring-emerald-400/30 dark:bg-slate-900/95">
              <div class="md-prose text-sm">
                {@html renderAssistantContent(appStore.chatStreamingText)}
              </div>
              <div class="mt-1 flex items-center justify-end gap-1.5 text-[10px] text-emerald-700 dark:text-emerald-300">
                <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-400"></span>
                <span>streaming…</span>
              </div>
            </div>
          </article>
        {/if}
      {/if}
      <div
        data-chat-scroll-end="true"
        style="scroll-initial-target: nearest; overflow-anchor: auto;"
        class="h-px w-full shrink-0"
        aria-hidden="true"
      ></div>
      </div>
    </div>

    <!-- Lower Swappable Dual-Slot (Half-Screen) OR Auto-Collapsing Tools (4) | Thinking Dual Pane (Wide) -->
    {#if !isWide && halfSlot === 'actionable'}
      <div class="h-[240px] shrink-0 overflow-hidden" data-half-slot="actionable">
        <ChatRightPane
          bind:this={rightPaneRef}
          compact={true}
          activeTab={rightTab}
          focusedBox={focusedInboxBox}
          onFocusBoxChange={(b) => (focusedInboxBox = b)}
          onOpenReviewOverlay={(item) => (reviewOverlayItem = item)}
          onOpenFormOverlay={(item, surf) => {
            formOverlayItem = item;
            formOverlaySurface = surf;
          }}
          onDiscussAttention={handleDiscussAttention}
          onDiscussInform={handleDiscussInform}
          onInsertAttachment={handleInsertAttachment}
        />
      </div>
    {:else if (isWide || halfSlot === 'trace') && showTracePane}
      <!-- Equal-size Tools (4 visible rows) | Thinking dual pane (~166px), 0px when idle -->
      <div
        data-live-trace-pane="true"
        class="grid h-[166px] shrink-0 grid-cols-2 gap-2 overflow-hidden rounded-xl border border-slate-200 bg-slate-50/90 p-2 dark:border-slate-800 dark:bg-slate-950/75"
      >
        <!-- Left 50%: Tools (4 rows comfortably visible) -->
        <div class="flex min-h-0 flex-col overflow-hidden rounded-lg border border-slate-200/80 bg-white dark:border-slate-800 dark:bg-slate-900/70">
          <div class="flex shrink-0 items-center justify-between border-b border-slate-200/80 px-2 py-1 text-[10px] font-semibold text-slate-600 dark:border-slate-800 dark:text-slate-300">
            <span>Tools ({trace.tools.length})</span>
            {#if !toolsAutoScroll}
              <button
                type="button"
                onclick={() => {
                  toolsAutoScroll = true;
                  if (toolsEl) toolsEl.scrollTop = toolsEl.scrollHeight;
                }}
                class="text-sky-600 hover:underline dark:text-sky-400"
              >
                ↓ Latest
              </button>
            {/if}
          </div>
          <div
            bind:this={toolsEl}
            onscroll={handleToolsScroll}
            class="thin-scroll flex-1 space-y-1 overflow-y-auto p-1.5"
          >
            {#if trace.tools.length === 0}
              <p class="py-4 text-center text-[10px] text-slate-400">Waiting for tool calls…</p>
            {:else}
              {#each trace.tools as tool (tool.id)}
                <div class="flex items-center justify-between gap-1.5 rounded border border-slate-200/80 bg-slate-50/80 px-2 py-1 text-[11px] dark:border-slate-800 dark:bg-slate-950/60">
                  <div class="flex min-w-0 items-center gap-1.5">
                    <span class="h-1.5 w-1.5 shrink-0 rounded-full {toolStatusDot(tool.status)}"></span>
                    <span class="truncate font-mono font-semibold text-slate-800 dark:text-slate-200">
                      {tool.tool}
                    </span>
                    {#if tool.argsPreview || tool.resultPreview}
                      <span class="truncate text-[10px] text-slate-500 dark:text-slate-400">
                        {tool.resultPreview || tool.argsPreview}
                      </span>
                    {/if}
                  </div>
                  {#if tool.durationMs !== null}
                    <span class="shrink-0 font-mono text-[10px] text-slate-400">
                      {tool.durationMs < 1000
                        ? `${tool.durationMs}ms`
                        : `${(tool.durationMs / 1000).toFixed(1)}s`}
                    </span>
                  {/if}
                </div>
              {/each}
            {/if}
          </div>
        </div>

        <!-- Right 50%: Equal-height Thinking stream -->
        <div class="flex min-h-0 flex-col overflow-hidden rounded-lg border border-slate-200/80 bg-white dark:border-slate-800 dark:bg-slate-900/70">
          <div class="flex shrink-0 items-center justify-between border-b border-slate-200/80 px-2 py-1 text-[10px] font-semibold text-slate-600 dark:border-slate-800 dark:text-slate-300">
            <span>Thinking</span>
            <button
              type="button"
              onclick={() => (manualTraceOpen = false)}
              class="text-slate-400 hover:text-slate-700 dark:hover:text-slate-200"
              title="Collapse trace (Alt+A)"
            >
              ×
            </button>
          </div>
          <pre
            bind:this={thinkingEl}
            onscroll={handleThinkingScroll}
            class="thin-scroll flex-1 overflow-y-auto p-2 font-mono text-[11px] leading-snug whitespace-pre-wrap text-slate-700 dark:text-slate-300"
          >{trace.thinkingText || (isChatRunning ? 'Reasoning…' : 'Idle')}</pre>
        </div>
      </div>
    {/if}

    <!-- Slim Inline Audio Dock (Alt+E / 🎙) -->
    {#if appStore.chatAudioDockOpen}
      <ChatAudioDock
        onContinueInChat={async (txt) => {
          await appStore.submitChatMessage(txt, mode);
        }}
        onClose={() => (appStore.chatAudioDockOpen = false)}
      />
    {/if}

    <!-- Naturally Fused Bottom Command Deck (One Rounded Surface) -->
    <div
      data-command-deck="true"
      class="relative shrink-0 overflow-visible rounded-xl border border-[var(--border-subtle)] bg-[var(--surface-elevated)] focus-within:border-[var(--accent-border)] {focusedInboxBox === null
        ? 'mypai-focus-halo'
        : ''}"
    >
      <!-- Seamless Conditional `/` Slash Command Top Shelf (FB-01a2aad5) -->
      {#if showSlashPopover}
        <div
          id="slash-command-listbox"
          role="listbox"
          aria-label="Slash commands"
          class="border-b border-sky-500/40 bg-slate-50/95 dark:bg-slate-950/90"
        >
          <div class="flex items-center justify-between border-b border-slate-200/80 px-2.5 py-1 text-[10px] dark:border-slate-800">
            <span class="font-semibold tracking-wider text-sky-700 uppercase dark:text-sky-300">
              Commands · {filteredCommands.length}
            </span>
            <span class="text-slate-500 dark:text-slate-400">
              ↑/↓ · Tab/Enter · Esc
            </span>
          </div>

          {#if appStore.chatCommandsLoading && filteredCommands.length === 0}
            <p class="px-3 py-2 text-xs text-slate-500">Loading commands…</p>
          {:else if filteredCommands.length === 0}
            <p class="px-3 py-2 text-xs text-slate-500">
              No commands match <code>{draft.trim()}</code>.
            </p>
          {:else}
            <div class="thin-scroll max-h-48 divide-y divide-slate-200/70 overflow-y-auto dark:divide-slate-800/70">
              {#each filteredCommands as cmd, i (cmd.name)}
                <button
                  id={`slash-opt-${i}`}
                  type="button"
                  role="option"
                  tabindex="-1"
                  aria-selected={i === effectiveSelectedCmdIndex}
                  onmousedown={(e) => e.preventDefault()}
                  onclick={() => selectSlashCommand(cmd, true)}
                  onmouseenter={() => (selectedCmdIndex = i)}
                  class="flex w-full items-center justify-between gap-2 px-2.5 py-1.5 text-left text-xs transition {i ===
                  effectiveSelectedCmdIndex
                    ? 'bg-sky-500/15 text-slate-950 dark:bg-sky-500/20 dark:text-white'
                    : 'text-slate-800 hover:bg-slate-100 dark:text-slate-200 dark:hover:bg-slate-800/60'}"
                >
                  <div class="flex min-w-0 flex-1 items-center gap-2">
                    <span class="shrink-0 font-mono font-semibold text-sky-700 dark:text-sky-300">
                      {cmd.usage || cmd.name}
                    </span>
                    <span class="truncate text-[11px] text-slate-500 dark:text-slate-400">
                      {cmd.summary}
                    </span>
                  </div>
                  <span
                    class="shrink-0 rounded-full border px-1.5 py-0.2 text-[9px] font-semibold {categoryBadgeClass(cmd)}"
                  >
                    {cmd.name === '/system' ? 'HIGH-RISK' : cmd.category || 'Cmd'}
                  </span>
                </button>
              {/each}
            </div>
          {/if}
        </div>
      {/if}

      <!-- Conditional Context Banner (Reply-to-Inform / Discuss Item / Pending Attachments) -->
      {#if appStore.replyInform || appStore.discussContext || appStore.pendingAttachments.length > 0}
        <div class="flex flex-wrap items-center gap-1.5 border-b border-slate-200/80 px-2.5 py-1.5 text-[11px] dark:border-slate-800">
          {#if appStore.replyInform}
            <span class="inline-flex items-center gap-1 rounded-full border border-sky-500/40 bg-sky-500/12 px-2 py-0.5 text-sky-800 dark:text-sky-200">
              <code class="font-mono text-[10px]">{shortHandle(appStore.replyInform.inform_id)}</code>
              <span class="max-w-[180px] truncate font-medium">{appStore.replyInform.title}</span>
              <button
                type="button"
                onclick={() => appStore.setReplyInform(null)}
                aria-label="Clear notice context"
                class="ml-0.5 opacity-70 hover:opacity-100"
              >
                ×
              </button>
            </span>
          {:else if appStore.discussContext}
            <span class="inline-flex items-center gap-1 rounded-full border border-indigo-500/40 bg-indigo-500/12 px-2 py-0.5 text-indigo-800 dark:text-indigo-200">
              <code class="font-mono text-[10px]">{appStore.discussContext.id}</code>
              <span class="max-w-[180px] truncate font-medium">{appStore.discussContext.title}</span>
              <button
                type="button"
                onclick={() => appStore.discussItem(null)}
                aria-label="Clear discuss context"
                class="ml-0.5 opacity-70 hover:opacity-100"
              >
                ×
              </button>
            </span>
          {/if}

          {#each appStore.pendingAttachments as att (att.id)}
            <span class="inline-flex items-center gap-1 rounded-full border border-slate-300 bg-slate-100 px-2 py-0.5 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200">
              <span class="max-w-[140px] truncate">{att.filename || shortHandle(att.id)}</span>
              <button
                type="button"
                onclick={() => appStore.removePendingAttachment(att.id)}
                aria-label={`Remove ${att.id}`}
                class="opacity-70 hover:opacity-100"
              >
                ×
              </button>
            </span>
          {/each}
        </div>
      {/if}

      <!-- Single-Row Upward-Growing Composer Row (`steer` Default) -->
      <form onsubmit={handleSubmit} class="flex items-end gap-1.5 px-2 py-1.5">
        <input
          bind:this={fileInputEl}
          type="file"
          multiple
          onchange={handleFileChange}
          class="hidden"
        />

        <!-- Left inline action icons -->
        <div class="flex shrink-0 items-center gap-0.5 pb-0.5">
          <button
            type="button"
            onclick={() => fileInputEl?.click()}
            title="Attach file"
            aria-label="Attach file"
            class="inline-flex h-7 w-7 items-center justify-center rounded-lg text-sm text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-slate-100"
          >
            📎
          </button>
          <button
            type="button"
            disabled={appStore.capturingScreen}
            onclick={() => void appStore.triggerCaptureScreen()}
            title="Capture screen (Alt+C)"
            aria-label="Capture screen"
            class="inline-flex h-7 w-7 items-center justify-center rounded-lg text-sm text-slate-600 hover:bg-slate-100 hover:text-slate-900 disabled:opacity-40 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-slate-100"
          >
            📷
          </button>
          <button
            type="button"
            onclick={() => (appStore.chatAudioDockOpen = !appStore.chatAudioDockOpen)}
            aria-pressed={appStore.chatAudioDockOpen}
            title="Voice & Live Coach Dock (Alt+E)"
            aria-label="Toggle Audio Dock"
            class="inline-flex h-7 w-7 items-center justify-center rounded-lg text-sm transition {appStore.chatAudioDockOpen
              ? 'bg-indigo-500/20 text-indigo-700 dark:text-indigo-200'
              : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-slate-100'}"
          >
            🎙
          </button>
        </div>

        <!-- Upward-growing 1-row textarea with capture-phase FB-01a2aad5 + WebKitGTK beforeinput handler -->
        <textarea
          bind:this={composerEl}
          rows="1"
          bind:value={draft}
          oninput={handleDraftInput}
          onbeforeinput={handleComposerBeforeInput}
          onkeydowncapture={handleComposerKeydownCapture}
          onpaste={handlePaste}
          role="combobox"
          aria-autocomplete="list"
          aria-controls="slash-command-listbox"
          aria-expanded={showSlashPopover}
          aria-activedescendant={activeSlashOptionId}
          placeholder="Message principal-chat or type / for commands…"
          class="thin-scroll max-h-[30vh] min-h-[28px] flex-1 resize-none bg-transparent py-1 text-sm leading-snug text-slate-900 placeholder-slate-400 focus:outline-none dark:text-slate-100 dark:placeholder-slate-500"
        ></textarea>

        <!-- Right: ⚙ Settings Popover + Send / Abort -->
        <div class="flex shrink-0 items-center gap-1 pb-0.5">
          <div class="relative" bind:this={settingsWrapEl}>
            <button
              type="button"
              onclick={() => (settingsOpen = !settingsOpen)}
              aria-expanded={settingsOpen}
              aria-haspopup="menu"
              title="Composer settings (mode, friction capture, UI wish)"
              aria-label="Composer settings"
              class="inline-flex h-7 w-7 items-center justify-center rounded-lg text-sm transition {settingsOpen
                ? 'bg-sky-500/15 text-sky-700 dark:text-sky-200'
                : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'}"
            >
              ⚙
            </button>

            {#if settingsOpen}
              <div
                role="menu"
                aria-label="Composer settings"
                class="absolute right-0 bottom-full z-50 mb-2 w-64 space-y-2.5 rounded-xl border border-slate-200 bg-white p-3 text-xs shadow-xl dark:border-slate-700 dark:bg-slate-900"
              >
                <div>
                  <div class="mb-1 text-[10px] font-semibold tracking-wider text-slate-500 uppercase">
                    Dispatch Mode
                  </div>
                  <div class="grid grid-cols-3 gap-1">
                    {#each [
                      { key: 'steer', label: 'Steer' },
                      { key: 'follow_up', label: 'Follow-up' },
                      { key: 'prompt', label: 'Prompt' },
                    ] as const as dm (dm.key)}
                      <button
                        type="button"
                        onclick={() => (mode = dm.key)}
                        aria-pressed={mode === dm.key}
                        class="rounded border px-1.5 py-1 text-[11px] font-medium {mode === dm.key
                          ? 'border-sky-500 bg-sky-500/15 text-sky-700 dark:text-sky-200'
                          : 'border-slate-200 text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300'}"
                      >
                        {dm.label}
                      </button>
                    {/each}
                  </div>
                </div>

                <div class="border-t border-[var(--border-hairline)] pt-2">
                  <button
                    type="button"
                    onclick={() => {
                      settingsOpen = false;
                      appStore.navigate('host');
                    }}
                    class="flex w-full items-center justify-between rounded-lg border border-[var(--border-subtle)] bg-[var(--surface-canvas)] px-2.5 py-1.5 text-left font-medium text-[var(--text-primary)] hover:border-[var(--accent-border)]"
                  >
                    <span>Preferences &amp; Friction Capture</span>
                    <span class="font-mono text-[10px] text-[var(--text-muted)]">Host →</span>
                  </button>
                </div>

                <div class="border-t border-[var(--border-hairline)] pt-2">
                  <button
                    type="button"
                    onclick={() => {
                      settingsOpen = false;
                      appStore.chatWishModalOpen = true;
                    }}
                    class="flex w-full items-center justify-between rounded-lg border border-violet-500/30 bg-violet-500/10 px-2.5 py-1.5 text-left font-semibold text-violet-700 hover:bg-violet-500/20 dark:text-violet-200"
                  >
                    <span>Capture UI Wish</span>
                    <span class="font-mono text-[10px]">/wish</span>
                  </button>
                </div>
              </div>
            {/if}
          </div>

          {#if isChatRunning}
            <button
              type="button"
              onclick={() => void appStore.abortActiveSession('session:principal-chat')}
              title="Abort active turn (Alt+X)"
              aria-label="Abort active turn"
              class="inline-flex h-7 items-center justify-center rounded-lg bg-rose-600 px-2.5 text-xs font-bold text-white hover:bg-rose-500"
            >
              ■
            </button>
          {:else}
            <button
              type="submit"
              title={`Send (${mode})`}
              aria-label="Send message"
              class="inline-flex h-7 items-center justify-center rounded-lg bg-sky-600 px-2.5 text-xs font-bold text-white hover:bg-sky-500"
            >
              ↵
            </button>
          {/if}
        </div>
      </form>
    </div>
  </div>

  <!-- Right 50% Pane on Wide (toggleable via Alt+W) -->
  {#if isWide && rightOpen}
    <ChatRightPane
      bind:this={rightPaneRef}
      activeTab={rightTab}
      focusedBox={focusedInboxBox}
      onFocusBoxChange={(b) => (focusedInboxBox = b)}
      onOpenReviewOverlay={(item) => (reviewOverlayItem = item)}
      onOpenFormOverlay={(item, surf) => {
        formOverlayItem = item;
        formOverlaySurface = surf;
      }}
      onDiscussAttention={handleDiscussAttention}
      onDiscussInform={handleDiscussInform}
      onInsertAttachment={handleInsertAttachment}
    />
  {/if}
</section>

<!-- Zero-Nav Centered Overlays (Plan/Diff & Proofs, A2UI Form, Capture UI Wish) -->
<ChatOverlays
  reviewItem={reviewOverlayItem}
  formItem={formOverlayItem}
  formSurface={formOverlaySurface}
  wishOpen={appStore.chatWishModalOpen}
  onCloseReview={() => (reviewOverlayItem = null)}
  onCloseForm={() => {
    formOverlayItem = null;
    formOverlaySurface = null;
  }}
  onCloseWish={() => (appStore.chatWishModalOpen = false)}
  onDiscussItem={handleDiscussAttention}
/>
