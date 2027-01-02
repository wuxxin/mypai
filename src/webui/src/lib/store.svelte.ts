import { notifyDropdownPrefs } from './theme';
import {
  ApiError,
  AuthRequiredError,
  abortGatewayCall,
  abortSession,
  approveBoardPlan,
  captureScreen,
  createBoardCard,
  deleteBoardCard,
  fetchApprovalPlan,
  fetchAttention,
  fetchBioFeedback,
  fetchBoardCardDetail,
  fetchChatCommands,
  fetchChatSettings,
  fetchChatTurns,
  fetchOverview,
  fetchPim,
  fetchSession,
  fetchSessionLiveGateway,
  fetchTelemetryRoi,
  fetchTelemetrySummary,
  fetchUiPreferences,
  fetchValidityCalibration,
  hostMediaControl,
  logBioFeedback,
  mergeBoardCard,
  parkBoardCard,
  patchBoardCard,
  patchUiPreferences,
  postLogout,
  postUiAction,
  promoteBoardCard,
  redirectToLogin,
  reorderBoardCards,
  replanBoardCard,
  requestBoardChanges,
  resumeBoardCard,
  sendChatTurn,
  sendDeviceAction,
  setRoutingMode,
  shipBoardCard,
  steerSession,
  triggerBioFeedbackCheckin,
  updateBoardPrivacyScope,
  updateChatSettings,
  uploadChatAttachment,
  verifyAllBoardCards,
  verifyBoardCardApplicable,
} from './api';
import {
  DEFAULT_CHAT_SCROLL_MEMORY,
  applyChatSseEvent,
  applyLiveTraceSseEvent,
  applySessionLiveSseEvent,
  captureChatScroll,
  createInitialLiveTraceState,
  isLiveTraceStreaming,
  patchPresenceFromSse,
  planRefreshForTopic,
  readChatTraceModePreference,
  readChatTracePreference,
  writeChatTraceModePreference,
  writeChatTracePreference,
  type ChatScrollMemory,
} from './reconcile';
import {
  buildHashRoute,
  buildPimTabHash,
  detectDropdownSurface,
  parseHashRoute,
} from './router';
import {
  createDefaultRowDepths,
  readConsoleModePref,
  readFocusHaloPref,
  readRememberedBoardTab,
  stepSpatialDepth as computeNextDepth,
  stepSpatialRow as computeNextRow,
  writeConsoleModePref,
  writeFocusHaloPref,
  writeRememberedBoardTab,
  type ConsoleMode,
  type SpatialDepth,
} from './spatial';
import type { BoardInspectorTab } from './board';
import { createSseClient, type EventSourceLike, type SseClientHandle, type SseStatus } from './sse';
import {
  computeHostHealth,
  deriveActiveRunsSummary,
  type HostHealthSummary,
} from './telemetry';
import type {
  ActiveRunsSummary,
  ApprovalPlanResponse,
  AttachmentRecord,
  AttentionQueueResponse,
  BioFeedbackLogRequest,
  BioFeedbackUiSnapshotResponse,
  BoardCardDetailResponse,
  BoardParkReason,
  BoardPrivacyScope,
  BoardReplanMode,
  BoardRevisionKind,
  BoardRiskLevel,
  BoardStageRoutes,
  ChatHalfSlot,
  ChatLiveTraceState,
  ChatRightTab,
  ChatSseEvent,
  ChatTraceMode,
  ChatTurn,
  DeviceActionRequest,
  DiscussItemContext,
  GatewayLiveRosterResponse,
  HostMediaAction,
  HostPanelTab,
  LiveCallSnapshot,
  OverviewResponse,
  PimSubTab,
  PimUiSnapshotResponse,
  ReplyInformContext,
  RouteView,
  RoutingMode,
  SessionLiveRpcResponse,
  SessionSteerMode,
  SlashCommandSpec,
  TelemetryRoiResponse,
  TelemetrySummaryRange,
  TelemetrySummaryResponse,
  ToastItem,
  UiPreferencesPatch,
  UiPreferencesPayload,
  UiSessionResponse,
  ValidityCalibrationResponse,
} from './types';
import { themeStore } from './theme.svelte';

class AppStore {
  // Auth bootstrap state
  session = $state<UiSessionResponse | null>(null);
  bootstrapping = $state<boolean>(true);
  bootError = $state<string | null>(null);

  // Navigation & Global 2D Spatial Console state
  activeView = $state<RouteView>('chat');
  routeParams = $state<URLSearchParams>(new URLSearchParams());
  viewportWide = $state<boolean>(true);
  consoleMode = $state<ConsoleMode>(readConsoleModePref('full'));
  consoleModeExplicit = $state<boolean>(false);
  isWide = $derived<boolean>(this.consoleMode === 'full');
  halfPane = $state<'left' | 'right'>('left');
  inspectorFullscreen = $state<boolean>(false);
  isDropdownSurface = $state<boolean>(false);
  shortcutsHelpOpen = $state<boolean>(false);
  hotkeysModalOpen = $state<boolean>(false);
  focusHaloEnabled = $state<boolean>(readFocusHaloPref(true));
  rowDepths = $state<Record<RouteView, SpatialDepth>>(createDefaultRowDepths());
  activeDepth = $derived<SpatialDepth>(this.rowDepths[this.activeView] ?? 0);
  rememberedBoardTab = $state<BoardInspectorTab | null>(readRememberedBoardTab(null));
  boardVerifyAllBusy = $state<boolean>(false);
  boardSearchFocusSeq = $state<number>(0);

  // Core data slices
  overview = $state<OverviewResponse | null>(null);
  attention = $state<AttentionQueueResponse | null>(null);
  attentionIncludeInforms = $state<boolean>(false);
  pim = $state<PimUiSnapshotResponse | null>(null);
  pimLoading = $state<boolean>(false);
  pimError = $state<string | null>(null);
  bioFeedback = $state<BioFeedbackUiSnapshotResponse | null>(null);
  bioFeedbackLoading = $state<boolean>(false);
  bioFeedbackError = $state<string | null>(null);
  bioCheckinBusy = $state<boolean>(false);
  bioLogBusy = $state<boolean>(false);
  telemetrySummary = $state<TelemetrySummaryResponse | null>(null);
  telemetrySummaryRange = $state<TelemetrySummaryRange>('7d');
  telemetrySummaryLoading = $state<boolean>(false);
  telemetrySummaryError = $state<string | null>(null);
  telemetryRoi = $state<TelemetryRoiResponse | null>(null);
  telemetryRoiLoading = $state<boolean>(false);
  calibration = $state<ValidityCalibrationResponse | null>(null);
  calibrationLoading = $state<boolean>(false);

  // Chat state
  chatTurns = $state<ChatTurn[]>([]);
  chatHasMore = $state<boolean>(false);
  chatNextBeforeId = $state<number | null>(null);
  chatLoaded = $state<boolean>(false);
  chatLoading = $state<boolean>(false);
  chatStreamingText = $state<string>('');
  chatStreamStatus = $state<string>('Idle');
  chatStreamTone = $state<'idle' | 'active' | 'warn' | 'bad'>('idle');
  chatUnreadCount = $state<number>(0);
  pendingAttachments = $state<AttachmentRecord[]>([]);
  replyInform = $state<ReplyInformContext | null>(null);
  discussContext = $state<DiscussItemContext | null>(null);
  capturingScreen = $state<boolean>(false);
  chatScrollMemory: ChatScrollMemory = { ...DEFAULT_CHAT_SCROLL_MEMORY };
  chatScrollPinSeq = $state<number>(0);
  chatLiveTrace = $state<ChatLiveTraceState>(createInitialLiveTraceState());
  liveTraceOpen = $state<boolean>(readChatTracePreference());
  liveTraceMode = $state<ChatTraceMode>(readChatTraceModePreference());
  chatFullscreen = $state<boolean>(false);
  chatCommands = $state<SlashCommandSpec[]>([]);
  chatCommandsLoaded = $state<boolean>(false);
  chatCommandsLoading = $state<boolean>(false);
  frictionCaptureEnabled = $state<boolean>(false);
  frictionCaptureBusy = $state<boolean>(false);
  chatRightOpen = $state<boolean>(true);
  chatRightTab = $state<ChatRightTab>('inbox');
  chatHalfSlot = $state<ChatHalfSlot>('trace');
  chatAudioDockOpen = $state<boolean>(false);
  chatWishModalOpen = $state<boolean>(false);
  chatFocusBox = $state<'approvals' | 'questions' | 'notices' | null>(null);
  chatFocusSeq = $state<number>(0);
  chatComposerFocusSeq = $state<number>(0);
  hostMediaBusy = $state<boolean>(false);

  // Inbox section scroll focus trigger
  inboxFocusSection = $state<'actionable' | 'news' | null>(null);
  inboxFocusSeq = $state<number>(0);

  // Live RPC trace snapshots pushed via `session_live` SSE
  sessionLiveMap = $state<Record<string, SessionLiveRpcResponse>>({});

  // Unified Gateway live call roster (`mypai-gateway` in #/sessions)
  gatewayLive = $state<GatewayLiveRosterResponse | null>(null);
  gatewayLiveLoading = $state<boolean>(false);

  // Unified UI preferences facade (`GET/PATCH /ui/preferences`)
  uiPreferences = $state<UiPreferencesPayload | null>(null);
  uiPreferencesLoaded = $state<boolean>(false);
  uiPreferencesBusy = $state<boolean>(false);
  uiPreferencesPartial = $state<boolean>(false);
  uiPreferencesHostOnline = $state<boolean>(true);
  uiPreferencesHostError = $state<string | null>(null);

  // SSE status
  sseStatus = $state<SseStatus>('connecting');
  lastEventTs = $state<string | null>(null);

  // Host & Presence Panel, Sessions view & Modals
  drawerOpen = $state<boolean>(false);
  hostPanelTab = $state<HostPanelTab>('presence');
  sessionsTelemetryView = $state<'flat' | 'tree'>('flat');
  highlightCallId = $state<string | null>(null);

  planModalOpen = $state<boolean>(false);
  planModalLoading = $state<boolean>(false);
  planModalError = $state<string | null>(null);
  planModalData = $state<ApprovalPlanResponse | null>(null);

  selectedBoardCardId = $state<string | null>(null);
  boardCardDetail = $state<BoardCardDetailResponse | null>(null);
  boardCardDetailLoading = $state<boolean>(false);

  // Notifications
  toasts = $state<ToastItem[]>([]);

  // Derived counters for BottomDock & badges
  openApprovalsCount = $derived<number>(
    this.attention
      ? this.attention.items.filter(
          (i) => i.kind === 'approval' || i.kind === 'board_plan' || i.kind === 'board_review',
        ).length
      : (this.overview?.status_summary?.open_approvals ?? 0) +
          (this.overview?.board?.attention_count ?? 0),
  );
  openAsksCount = $derived<number>(
    this.attention
      ? this.attention.items.filter((i) => i.kind === 'ask').length
      : (this.overview?.status_summary?.open_asks ?? 0),
  );
  attentionCount = $derived<number>(
    this.attention?.count ??
      (this.overview?.status_summary.open_approvals ?? 0) +
        (this.overview?.status_summary.open_asks ?? 0) +
        (this.overview?.board?.attention_count ?? 0),
  );
  urgentAttentionCount = $derived<number>(this.attention?.urgent_count ?? 0);
  boardAttentionCount = $derived<number>(this.overview?.board?.attention_count ?? 0);
  boardActiveCount = $derived<number>(this.overview?.board?.active_count ?? 0);
  unreadInformsCount = $derived<number>(this.overview?.status_summary?.unread_informs ?? 0);
  stalledSessionsCount = $derived<number>(
    (this.overview?.agents ?? []).filter(
      (a) =>
        String(a.lifecycle_state ?? a.status ?? '').toLowerCase() === 'stalled' ||
        Boolean(a.stall_reason),
    ).length,
  );
  pimTab = $derived<PimSubTab>(this.routeParams.get('tab') === 'bio' ? 'bio' : 'agenda');
  bioFocused = $derived<boolean>(this.activeView === 'pim' && this.pimTab === 'bio');
  pimUnreadCount = $derived<number>(
    this.pim?.mail?.unread_count ?? this.overview?.pim?.unread_count ?? 0,
  );
  isInMeeting = $derived<boolean>(
    Boolean(this.overview?.presence?.in_meeting || this.overview?.pim?.in_meeting || this.pim?.in_meeting),
  );
  isInCall = $derived<boolean>(
    Boolean(
      this.overview?.presence?.phone_call_active ||
        this.overview?.mobile_presence?.phone_call_active,
    ),
  );
  isManualDnd = $derived<boolean>(
    Boolean(
      this.overview?.presence?.manual_dnd || this.overview?.presence?.routing_mode === 'dnd',
    ),
  );
  routingMode = $derived<RoutingMode>(
    ((): RoutingMode => {
      const m = String(this.overview?.presence?.routing_mode ?? '').toLowerCase();
      if (m === 'auto' || m === 'desktop' || m === 'mobile' || m === 'dnd') return m;
      return this.overview?.presence?.manual_dnd ? 'dnd' : 'auto';
    })(),
  );
  hostHealth = $derived<HostHealthSummary>(computeHostHealth(this.overview));
  activeRuns = $derived<ActiveRunsSummary>(deriveActiveRunsSummary(this.overview));
  liveTraceStreaming = $derived<boolean>(isLiveTraceStreaming(this.chatLiveTrace));

  private sseHandle: SseClientHandle | null = null;
  private refreshTimers = new Map<string, ReturnType<typeof setTimeout>>();
  private completedPrincipalTurnIds = new Set<number>();
  private chatSendInFlight = 0;
  private toastSeq = 0;
  private boardDetailSeq = 0;
  private boardDetailAbort: AbortController | null = null;
  private deletedCardIds = new Set<string>();
  private hashListener: (() => void) | null = null;
  private dropdownFocusListener: ((ev: Event) => void) | null = null;
  private geometryModeListener: ((ev: Event) => void) | null = null;
  private visibilityListener: (() => void) | null = null;

  pushToast(message: string, tone: ToastItem['tone'] = 'info', durationMs = 4500): void {
    this.toastSeq += 1;
    const id = this.toastSeq;
    this.toasts = [...this.toasts.slice(-4), { id, message, tone }];
    setTimeout(() => {
      this.dismissToast(id);
    }, durationMs);
  }

  dismissToast(id: number): void {
    this.toasts = this.toasts.filter((t) => t.id !== id);
  }

  syncRouteFromLocation(): void {
    if (typeof window === 'undefined') return;
    this.isDropdownSurface = detectDropdownSurface(window.location.search, window.location.hash);
    const parsed = parseHashRoute(window.location.hash);
    this.activeView = parsed.view;
    this.routeParams = parsed.params;
    this.inspectorFullscreen = false;

    if (parsed.redirectedFrom) {
      const canonical = buildHashRoute('chat', {
        surface: this.isDropdownSurface ? 'console' : null,
      });
      if (window.history && typeof window.history.replaceState === 'function') {
        window.history.replaceState(null, '', `${window.location.pathname}${window.location.search}${canonical}`);
      } else {
        window.location.hash = canonical;
      }
      this.chatRightOpen = true;
      this.chatRightTab = 'inbox';
      if (parsed.params.get('section') === 'news') {
        this.focusChatInboxBox('notices');
      } else {
        this.focusChatInboxBox('approvals');
      }
    }

    if (parsed.view === 'chat') {
      this.chatUnreadCount = 0;
      const paneParam = parsed.params.get('pane');
      const focusParam = parsed.params.get('focus');
      if (paneParam === 'inbox' || paneParam === 'media' || paneParam === 'decisions') {
        this.chatRightOpen = true;
        this.chatRightTab = paneParam;
      }
      if (focusParam === 'inbox' || focusParam === 'approvals') {
        this.chatRightOpen = true;
        this.chatRightTab = 'inbox';
        this.focusChatInboxBox('approvals');
      } else if (focusParam === 'questions') {
        this.chatRightOpen = true;
        this.chatRightTab = 'inbox';
        this.focusChatInboxBox('questions');
      } else if (focusParam === 'notices') {
        this.chatRightOpen = true;
        this.chatRightTab = 'inbox';
        this.focusChatInboxBox('notices');
      }
      if (parsed.params.get('voice') === '1' || parsed.params.get('audio') === 'live') {
        this.chatAudioDockOpen = true;
      }
      if (parsed.params.get('wish') === '1' || parsed.params.get('modal') === 'wish') {
        this.chatWishModalOpen = true;
      }
    } else if (parsed.view === 'pim') {
      this.halfPane = parsed.params.get('tab') === 'bio' ? 'right' : 'left';
    } else {
      this.halfPane = 'left';
    }

    const cardParam = parsed.params.get('card');
    if (parsed.view === 'board' && cardParam && cardParam !== this.selectedBoardCardId) {
      void this.openBoardCard(cardParam);
    }
    void this.onViewActivated(parsed.view);
  }

  navigate(view: RouteView, params?: Record<string, string | null | undefined>): void {
    const mergedParams: Record<string, string | null | undefined> = { ...(params ?? {}) };
    if (this.isDropdownSurface && !mergedParams.surface) {
      mergedParams.surface = 'console';
    }
    const targetHash = buildHashRoute(view, mergedParams);
    this.activeView = view;
    this.routeParams = parseHashRoute(targetHash).params;
    this.inspectorFullscreen = false;
    if (view === 'chat') {
      this.chatUnreadCount = 0;
    } else if (view === 'pim') {
      this.halfPane = this.routeParams.get('tab') === 'bio' ? 'right' : 'left';
    } else {
      this.halfPane = 'left';
    }
    if (typeof window !== 'undefined' && window.location.hash !== targetHash) {
      window.location.hash = targetHash;
    }
    void this.onViewActivated(view);
  }

  private async onViewActivated(view: RouteView): Promise<void> {
    if (!this.session) return;
    if (view === 'board') {
      await Promise.all([this.refreshOverview(false), this.refreshCalibration()]);
    } else if (view === 'chat') {
      this.chatUnreadCount = 0;
      const tasks: Promise<unknown>[] = [this.refreshAttention(), this.refreshOverview(false)];
      if (!this.chatLoaded) {
        tasks.push(this.loadChatTurns());
      }
      if (!this.chatCommandsLoaded) {
        tasks.push(this.loadChatCommands());
      }
      tasks.push(this.loadChatSettings());
      await Promise.all(tasks);
    } else if (view === 'pim') {
      // Unified 50/50 PIM + Bio-Feedback view loads both halves together
      await Promise.all([this.refreshPim(), this.refreshBioFeedback()]);
    } else if (view === 'sessions') {
      await Promise.all([
        this.refreshOverview(true),
        this.refreshGatewayLive(),
        this.refreshTelemetrySummary(),
        this.refreshTelemetryRoi(),
      ]);
    } else if (view === 'host') {
      await Promise.all([this.refreshOverview(true), this.loadUiPreferences()]);
    }
  }

  async bootstrap(): Promise<void> {
    this.bootstrapping = true;
    this.bootError = null;
    try {
      const session = await fetchSession({ redirectOn401: true });
      this.session = session;
      this.syncRouteFromLocation();

      if (typeof window !== 'undefined') {
        if (!window.location.hash) {
          window.location.hash = buildHashRoute(this.activeView);
        }
        this.hashListener = () => this.syncRouteFromLocation();
        window.addEventListener('hashchange', this.hashListener);
        this.dropdownFocusListener = (ev: Event) => {
          const target = String((ev as CustomEvent<{ target?: string }>).detail?.target ?? '').toLowerCase();
          if (target === 'inbox' || target === 'approvals') {
            this.chatRightOpen = true;
            this.chatRightTab = 'inbox';
            this.focusChatInboxBox('approvals');
          } else if (target === 'questions') {
            this.chatRightOpen = true;
            this.chatRightTab = 'inbox';
            this.focusChatInboxBox('questions');
          } else if (target === 'notices') {
            this.chatRightOpen = true;
            this.chatRightTab = 'inbox';
            this.focusChatInboxBox('notices');
          } else if (target === 'wish') {
            this.chatWishModalOpen = true;
          } else if (target === 'voice' || target === 'voice_live') {
            this.chatAudioDockOpen = true;
          } else {
            this.chatComposerFocusSeq += 1;
          }
        };
        window.addEventListener('mypai:console-focus', this.dropdownFocusListener);
        this.geometryModeListener = (ev: Event) => {
          const raw = String((ev as CustomEvent<{ mode?: string }>).detail?.mode ?? '').toLowerCase();
          if (raw === 'half' || raw === 'full') {
            this.setConsoleMode(raw, { notifyHost: false });
          }
        };
        window.addEventListener('mypai:geometry-mode', this.geometryModeListener);
        this.visibilityListener = () => {
          if (document.visibilityState === 'visible') {
            this.sseHandle?.ensureConnected();
          }
        };
        document.addEventListener('visibilitychange', this.visibilityListener);
      }

      await Promise.all([
        this.refreshOverview(true),
        this.refreshAttention(),
        this.loadUiPreferences(),
      ]);
      if (this.activeView === 'pim') {
        void Promise.all([this.refreshPim(), this.refreshBioFeedback()]);
      } else if (this.activeView === 'sessions') {
        void Promise.all([this.refreshGatewayLive(), this.refreshTelemetrySummary()]);
      } else if (this.activeView === 'board') {
        void this.refreshCalibration();
      } else if (this.activeView === 'chat') {
        void this.loadChatTurns();
        void this.loadChatCommands();
        void this.loadChatSettings();
      } else if (this.activeView === 'host') {
        void this.loadUiPreferences();
      }

      this.startSse();
    } catch (err) {
      if (err instanceof AuthRequiredError) {
        return;
      }
      this.bootError = err instanceof Error ? err.message : 'Failed to initialize session';
    } finally {
      this.bootstrapping = false;
    }
  }

  dispose(): void {
    this.sseHandle?.close();
    this.sseHandle = null;
    for (const timer of this.refreshTimers.values()) {
      clearTimeout(timer);
    }
    this.refreshTimers.clear();
    if (typeof window !== 'undefined' && this.hashListener) {
      window.removeEventListener('hashchange', this.hashListener);
      this.hashListener = null;
    }
    if (typeof window !== 'undefined' && this.dropdownFocusListener) {
      window.removeEventListener('mypai:console-focus', this.dropdownFocusListener);
      this.dropdownFocusListener = null;
    }
    if (typeof window !== 'undefined' && this.geometryModeListener) {
      window.removeEventListener('mypai:geometry-mode', this.geometryModeListener);
      this.geometryModeListener = null;
    }
    if (typeof document !== 'undefined' && this.visibilityListener) {
      document.removeEventListener('visibilitychange', this.visibilityListener);
      this.visibilityListener = null;
    }
  }

  private startSse(eventSourceFactoryOverride?: (url: string) => EventSourceLike): void {
    this.sseHandle?.close();
    this.sseHandle = createSseClient({
      eventSourceFactory: (url: string) => {
        return eventSourceFactoryOverride
          ? eventSourceFactoryOverride(url)
          : (new EventSource(url, { withCredentials: true }) as unknown as EventSourceLike);
      },
      onStatusChange: (status) => {
        this.sseStatus = status;
      },
      onConnected: (payload, isReconnect) => {
        if (payload.ts) this.lastEventTs = payload.ts;
        if (isReconnect) {
          this.scheduleReconcile('connected');
        }
      },
      onTopicEvent: (topic, payload) => {
        if (typeof payload.ts === 'string') {
          this.lastEventTs = payload.ts;
        }
        if (topic === 'presence') {
          this.overview = patchPresenceFromSse(this.overview, payload);
        }
        if (topic === 'session_live') {
          this.applySessionLiveEvent(payload);
          return;
        }
        if (topic === 'live_calls') {
          this.applyLiveCallSseEvent(payload);
          return;
        }
        if (topic === 'preferences') {
          this.applyPreferencesPatchLocal(payload as UiPreferencesPatch);
          return;
        }
        this.scheduleReconcile(topic);
      },
      onChatEvent: (payload: ChatSseEvent) => {
        if (typeof payload.ts === 'string') {
          this.lastEventTs = payload.ts;
        }
        const evType = String(payload.type ?? '');
        const evTurnId = typeof payload.turn_id === 'number' ? payload.turn_id : null;
        const evPrincipalId =
          typeof (payload as { principal_turn_id?: unknown }).principal_turn_id === 'number'
            ? (payload as { principal_turn_id: number }).principal_turn_id
            : null;
        // Drop straggler deltas from a turn whose HTTP response already completed
        if (
          (evType === 'chat_delta' || evType === 'chat_thinking_delta') &&
          evTurnId !== null &&
          this.completedPrincipalTurnIds.has(evTurnId)
        ) {
          return;
        }
        if (evType === 'chat_turn_done' && evPrincipalId !== null) {
          this.recordCompletedPrincipalTurnId(evPrincipalId);
        }
        const next = applyChatSseEvent(
          {
            turns: this.chatTurns,
            streamingText: this.chatStreamingText,
            streamStatus: this.chatStreamStatus,
            streamTone: this.chatStreamTone,
            unreadCount: this.chatUnreadCount,
          },
          payload,
          { isChatActive: this.activeView === 'chat' },
        );
        this.chatTurns = next.turns;
        this.chatStreamingText = next.streamingText;
        this.chatStreamStatus = next.streamStatus;
        this.chatStreamTone = next.streamTone;
        this.chatUnreadCount = next.unreadCount;
        this.chatLiveTrace = applyLiveTraceSseEvent(this.chatLiveTrace, payload);
      },
    });
  }

  private scheduleReconcile(topic: Parameters<typeof planRefreshForTopic>[0]): void {
    const plan = planRefreshForTopic(topic, {
      activeView: this.activeView,
      drawerOpen: this.drawerOpen,
      includeInformsInAttention: this.attentionIncludeInforms,
    });

    if (plan.refreshOverview) {
      this.debounceTask('overview', 150, () => this.refreshOverview(plan.includeHost));
    }
    if (plan.refreshAttention) {
      this.debounceTask('attention', 150, () => this.refreshAttention());
    }
    if (plan.refreshCalibration) {
      this.debounceTask('calibration', 250, () => this.refreshCalibration());
    }
    if (plan.refreshPim) {
      this.debounceTask('pim', 250, () => this.refreshPim());
    }
    if (topic === 'board' && this.selectedBoardCardId) {
      const cardId = this.selectedBoardCardId;
      this.debounceTask('board-detail', 200, () => this.refreshBoardCardDetail(cardId));
    }
  }

  private debounceTask(key: string, ms: number, fn: () => Promise<void>): void {
    const existing = this.refreshTimers.get(key);
    if (existing) clearTimeout(existing);
    const timer = setTimeout(() => {
      this.refreshTimers.delete(key);
      void fn();
    }, ms);
    this.refreshTimers.set(key, timer);
  }

  async refreshOverview(includeHost = true): Promise<void> {
    try {
      const next = await fetchOverview(includeHost);
      if (!includeHost && this.overview?.host) {
        next.host = this.overview.host;
      }
      this.overview = next;
      if (typeof next.chat?.friction_capture_enabled === 'boolean') {
        this.frictionCaptureEnabled = next.chat.friction_capture_enabled;
      }
      // Self-heal any stale streaming indicator when Gateway reports principal-chat not busy & no send is in flight
      if (
        this.chatSendInFlight === 0 &&
        (next.chat?.busy === false ||
          String(next.chat?.state ?? '').toLowerCase() === 'idle') &&
        (this.chatStreamingText || this.chatStreamTone === 'active' || this.liveTraceStreaming)
      ) {
        this.chatStreamingText = '';
        this.chatStreamStatus = 'Idle';
        this.chatStreamTone = 'idle';
        this.finalizeLiveTrace();
      }
    } catch (err) {
      if (!(err instanceof AuthRequiredError)) {
        this.pushToast(this.formatError(err, 'Failed to refresh overview'), 'bad');
      }
    }
  }

  async refreshAttention(): Promise<void> {
    try {
      this.attention = await fetchAttention(this.attentionIncludeInforms);
    } catch (err) {
      if (!(err instanceof AuthRequiredError)) {
        this.pushToast(this.formatError(err, 'Failed to load attention queue'), 'bad');
      }
    }
  }

  async setAttentionIncludeInforms(include: boolean): Promise<void> {
    this.attentionIncludeInforms = include;
    await this.refreshAttention();
  }

  async refreshPim(): Promise<void> {
    this.pimLoading = true;
    this.pimError = null;
    try {
      this.pim = await fetchPim();
    } catch (err) {
      if (!(err instanceof AuthRequiredError)) {
        this.pimError = this.formatError(err, 'Failed to load PIM snapshot');
      }
    } finally {
      this.pimLoading = false;
    }
  }

  async refreshBioFeedback(): Promise<void> {
    this.bioFeedbackLoading = true;
    this.bioFeedbackError = null;
    try {
      this.bioFeedback = await fetchBioFeedback();
    } catch (err) {
      if (!(err instanceof AuthRequiredError)) {
        this.bioFeedbackError = this.formatError(err, 'Failed to load Bio-Feedback snapshot');
      }
    } finally {
      this.bioFeedbackLoading = false;
    }
  }

  async startBioFeedbackCheckin(): Promise<boolean> {
    if (this.bioCheckinBusy) return false;
    this.bioCheckinBusy = true;
    try {
      const res = await triggerBioFeedbackCheckin();
      this.pushToast(res.detail || 'Check-in prompt sent to Attention queue', 'ok');
      void this.refreshAttention();
      return true;
    } catch (err) {
      if (!(err instanceof AuthRequiredError)) {
        this.pushToast(this.formatError(err, 'Failed to start Bio-Feedback check-in'), 'bad');
      }
      return false;
    } finally {
      this.bioCheckinBusy = false;
    }
  }

  navigateToPimTab(tab: PimSubTab): void {
    const targetHash = buildPimTabHash(tab);
    this.activeView = 'pim';
    this.routeParams = parseHashRoute(targetHash).params;
    if (typeof window !== 'undefined' && window.location.hash !== targetHash) {
      window.location.hash = targetHash;
    }
    void this.onViewActivated('pim');
  }

  async submitBioFeedbackLog(payload: BioFeedbackLogRequest): Promise<boolean> {
    if (this.bioLogBusy) return false;
    this.bioLogBusy = true;
    try {
      const res = await logBioFeedback(payload);
      if (res.snapshot) {
        this.bioFeedback = res.snapshot;
      } else {
        void this.refreshBioFeedback();
      }
      this.pushToast('Logged to Bio-Feedback (0 LLM)', 'ok', 2800);
      return true;
    } catch (err) {
      if (!(err instanceof AuthRequiredError)) {
        this.pushToast(this.formatError(err, 'Failed to log Bio-Feedback entry'), 'bad');
      }
      return false;
    } finally {
      this.bioLogBusy = false;
    }
  }

  async refreshTelemetryRoi(range?: TelemetrySummaryRange): Promise<void> {
    const targetRange = range ?? this.telemetrySummaryRange;
    this.telemetryRoiLoading = true;
    try {
      this.telemetryRoi = await fetchTelemetryRoi(targetRange);
    } catch {
      // Fail-soft when backend ROI endpoint is unavailable in older snapshots
    } finally {
      this.telemetryRoiLoading = false;
    }
  }

  async refreshTelemetrySummary(range?: TelemetrySummaryRange): Promise<void> {
    const targetRange = range ?? this.telemetrySummaryRange;
    this.telemetrySummaryRange = targetRange;
    this.telemetrySummaryLoading = true;
    this.telemetrySummaryError = null;
    try {
      this.telemetrySummary = await fetchTelemetrySummary(targetRange);
    } catch (err) {
      if (!(err instanceof AuthRequiredError)) {
        this.telemetrySummaryError = this.formatError(
          err,
          'Failed to load MyPAI usage telemetry summary',
        );
      }
    } finally {
      this.telemetrySummaryLoading = false;
    }
  }

  async refreshCalibration(): Promise<void> {
    this.calibrationLoading = true;
    try {
      this.calibration = await fetchValidityCalibration();
    } catch (err) {
      if (!(err instanceof AuthRequiredError)) {
        this.pushToast(this.formatError(err, 'Failed to load validity calibration'), 'warn');
      }
    } finally {
      this.calibrationLoading = false;
    }
  }

  setSessionLiveSnapshot(sessionName: string, snap: SessionLiveRpcResponse): void {
    const name = sessionName.trim();
    if (!name) return;
    this.sessionLiveMap = {
      ...this.sessionLiveMap,
      [name]: { ...snap, session_name: name, read_only: true },
    };
  }

  applySessionLiveEvent(payload: Record<string, unknown>): void {
    const name = typeof payload.session_name === 'string' ? payload.session_name.trim() : '';
    if (!name) return;
    const merged = applySessionLiveSseEvent(this.sessionLiveMap[name], payload);
    if (merged) {
      this.sessionLiveMap = { ...this.sessionLiveMap, [name]: merged };
    }
  }

  async refreshGatewayLive(): Promise<void> {
    this.gatewayLiveLoading = true;
    try {
      this.gatewayLive = await fetchSessionLiveGateway({ redirectOn401: false });
    } catch {
      // Fail-soft if Gateway live endpoint is unavailable in older snapshots
    } finally {
      this.gatewayLiveLoading = false;
    }
  }

  applyLiveCallSseEvent(payload: Record<string, unknown>): void {
    const callId = typeof payload.call_id === 'string' ? payload.call_id.trim() : '';
    if (!callId) return;
    const rootClass = String(payload.root_session_class ?? '').toLowerCase();
    if (rootClass !== 'gateway') return;

    const snap = payload as unknown as LiveCallSnapshot;
    const prev = this.gatewayLive;
    const active = (prev?.active_calls ?? []).filter((c) => c.call_id !== callId);
    const recent = (prev?.recent_calls ?? []).filter((c) => c.call_id !== callId);
    if (String(snap.status ?? '').toLowerCase() === 'running') {
      active.unshift(snap);
    } else {
      recent.unshift(snap);
    }
    const trimmedRecent = recent.slice(0, 20);
    const activeModels = [
      ...new Set(
        active
          .map((c) => c.resolved_model || c.model || '')
          .filter((m): m is string => Boolean(m)),
      ),
    ];
    const activeTokens = active.reduce(
      (acc, c) => ({
        input: acc.input + (c.tokens?.input ?? 0),
        cached_input: acc.cached_input + (c.tokens?.cached_input ?? 0),
        output: acc.output + (c.tokens?.output ?? 0),
        total: acc.total + (c.tokens?.total ?? 0),
      }),
      { input: 0, cached_input: 0, output: 0, total: 0 },
    );
    const busy = active.length > 0;
    this.gatewayLive = {
      id: 'mypai-gateway',
      entity: 'mypai-gateway',
      name: 'mypai-gateway',
      kind: 'gateway',
      root_session_class: 'gateway',
      state: busy ? 'running' : 'idle',
      status: busy ? 'running' : 'idle',
      busy,
      in_flight_count: active.length,
      active_model:
        activeModels[0] ??
        trimmedRecent[0]?.resolved_model ??
        trimmedRecent[0]?.model ??
        prev?.active_model ??
        null,
      active_models: activeModels,
      active_tokens: activeTokens,
      active_calls: active,
      recent_calls: trimmedRecent,
      live_endpoint: '/ui/sessions/live/gateway',
      abort_endpoint_template: '/ui/sessions/gateway/abort/{call_id}',
      read_only: true,
    };
  }

  async abortGatewayLiveCall(callId: string): Promise<boolean> {
    try {
      const res = await abortGatewayCall(callId);
      if (!res.ok) {
        this.pushToast(res.error || `Failed to abort ${callId}`, 'bad');
        return false;
      }
      this.pushToast(`Aborted ${callId}`, 'ok');
      void this.refreshGatewayLive();
      return true;
    } catch (err) {
      this.pushToast(this.formatError(err, `Failed to abort ${callId}`), 'bad');
      return false;
    }
  }

  applyPreferencesPatchLocal(patch: UiPreferencesPatch): void {
    const merged: UiPreferencesPayload = {
      theme: 'system',
      font_scale: 100,
      focus_halo: true,
      default_console_mode: this.consoleMode,
      friction_capture_enabled: this.frictionCaptureEnabled,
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
      ...(this.uiPreferences ?? {}),
      ...patch,
    };
    const nextTheme = patch.theme ?? patch.color_scheme;
    if (nextTheme === 'system' || nextTheme === 'light' || nextTheme === 'dark') {
      merged.theme = nextTheme;
      merged.color_scheme = nextTheme;
      themeStore.setPreference(nextTheme);
    }
    if (typeof patch.font_scale === 'number') {
      themeStore.setFontScale(patch.font_scale);
    }
    if (typeof patch.focus_halo === 'boolean') {
      this.focusHaloEnabled = patch.focus_halo;
      writeFocusHaloPref(patch.focus_halo);
    }
    if (typeof patch.friction_capture_enabled === 'boolean') {
      this.frictionCaptureEnabled = patch.friction_capture_enabled;
    }
    this.uiPreferences = merged;
  }

  async loadUiPreferences(): Promise<void> {
    try {
      const res = await fetchUiPreferences({ redirectOn401: false });
      if (res && res.ok && res.preferences) {
        this.uiPreferencesLoaded = true;
        this.uiPreferencesPartial = Boolean(res.partial);
        this.uiPreferencesHostOnline = res.host_bridge_online !== false;
        this.uiPreferencesHostError = res.host_error ?? null;
        this.applyPreferencesPatchLocal(res.preferences);
      }
    } catch {
      // Fail-soft when /ui/preferences is unavailable in older backend snapshots
    }
  }

  async updateUiPreferences(patch: UiPreferencesPatch): Promise<boolean> {
    if (this.uiPreferencesBusy) return false;
    this.uiPreferencesBusy = true;
    const prev = this.uiPreferences ? { ...this.uiPreferences } : null;
    this.applyPreferencesPatchLocal(patch);
    try {
      const res = await patchUiPreferences(patch);
      this.uiPreferencesLoaded = true;
      this.uiPreferencesPartial = Boolean(res.partial);
      this.uiPreferencesHostOnline = res.host_bridge_online !== false;
      this.uiPreferencesHostError = res.host_error ?? null;
      if (res.preferences) {
        this.applyPreferencesPatchLocal(res.preferences);
      }
      if (res.partial && res.host_error) {
        this.pushToast(`Saved locally (host bridge offline: ${res.host_error})`, 'warn');
      }
      return true;
    } catch (err) {
      if (prev) {
        this.applyPreferencesPatchLocal(prev);
      }
      this.pushToast(this.formatError(err, 'Failed to save preferences'), 'bad');
      return false;
    } finally {
      this.uiPreferencesBusy = false;
    }
  }

  // Host & Presence Panel, 2D Spatial Console & Sessions navigation controls
  setIsWide(wide: boolean): void {
    this.viewportWide = wide;
    if (!this.consoleModeExplicit) {
      const saved = readConsoleModePref(wide ? 'full' : 'half');
      // Respect explicit localStorage choice unless running in dropdown surface without explicit override
      this.consoleMode = this.isDropdownSurface && !wide ? 'half' : saved;
    }
  }

  setConsoleMode(mode: ConsoleMode, opts?: { notifyHost?: boolean }): void {
    this.consoleModeExplicit = true;
    this.consoleMode = mode;
    writeConsoleModePref(mode);
    if (mode === 'full' && this.activeDepth === 1) {
      this.halfPane = 'right';
    }
    if (opts?.notifyHost !== false && this.isDropdownSurface && typeof window !== 'undefined') {
      const webkitHandlers = (
        window as Window & {
          webkit?: {
            messageHandlers?: {
              mypaiConsole?: { postMessage: (payload: Record<string, string>) => void };
            };
          };
        }
      ).webkit?.messageHandlers;
      webkitHandlers?.mypaiConsole?.postMessage({ action: 'set_geometry_mode', mode });
    }
  }

  toggleConsoleMode(): void {
    this.setConsoleMode(this.consoleMode === 'full' ? 'half' : 'full');
  }

  toggleFocusHalo(): void {
    this.focusHaloEnabled = !this.focusHaloEnabled;
    writeFocusHaloPref(this.focusHaloEnabled);
    if (this.isDropdownSurface) {
      notifyDropdownPrefs({ focus_halo: this.focusHaloEnabled });
    }
    this.pushToast(`Focus Halo ${this.focusHaloEnabled ? 'ON' : 'OFF'} (Alt+Shift+H)`, 'info');
  }

  setFocusHaloEnabled(enabled: boolean): void {
    this.focusHaloEnabled = enabled;
    writeFocusHaloPref(enabled);
    if (this.isDropdownSurface) {
      notifyDropdownPrefs({ focus_halo: enabled });
    }
  }

  setRememberedBoardTab(tab: BoardInspectorTab): void {
    this.rememberedBoardTab = tab;
    writeRememberedBoardTab(tab);
  }

  openHotkeysModal(): void {
    this.hotkeysModalOpen = true;
    this.shortcutsHelpOpen = true;
  }

  closeHotkeysModal(): void {
    this.hotkeysModalOpen = false;
    this.shortcutsHelpOpen = false;
  }

  toggleHotkeysModal(): void {
    if (this.hotkeysModalOpen) this.closeHotkeysModal();
    else this.openHotkeysModal();
  }

  setRowDepth(view: RouteView, depth: SpatialDepth): void {
    this.rowDepths = { ...this.rowDepths, [view]: depth };
    if (view === this.activeView) {
      this.inspectorFullscreen = depth >= 2;
      if (depth === 0) this.halfPane = 'left';
      else if (depth === 1) this.halfPane = 'right';
    }
  }

  stepSpatialRow(delta: -1 | 1): void {
    const nextView = computeNextRow(this.activeView, delta);
    if (nextView === this.activeView) return;
    this.navigate(nextView);
    // Restore remembered right-half depth when switching rows
    const memDepth = this.rowDepths[nextView] ?? 0;
    this.inspectorFullscreen = memDepth >= 2;
    this.halfPane = memDepth >= 1 ? 'right' : 'left';
  }

  stepSpatialDepth(delta: -1 | 1): void {
    const nextDepth = computeNextDepth(this.activeDepth, delta);
    this.setRowDepth(this.activeView, nextDepth);
    if (this.activeView === 'chat') {
      if (nextDepth === 0) {
        this.chatHalfSlot = 'trace';
      } else {
        this.chatRightOpen = true;
        this.chatHalfSlot = 'actionable';
      }
    } else if (this.activeView === 'pim') {
      this.navigateToPimTab(nextDepth >= 1 ? 'bio' : 'agenda');
    }
  }

  requestBoardSearchFocus(): void {
    this.boardSearchFocusSeq += 1;
  }

  setHalfPane(pane: 'left' | 'right'): void {
    this.halfPane = pane;
    const targetDepth: SpatialDepth = this.inspectorFullscreen ? 2 : pane === 'right' ? 1 : 0;
    this.rowDepths = { ...this.rowDepths, [this.activeView]: targetDepth };
  }

  toggleHalfPane(): void {
    if (this.activeView === 'chat') {
      this.rotateChatHalfSlot();
      return;
    }
    this.setHalfPane(this.halfPane === 'left' ? 'right' : 'left');
  }

  setInspectorFullscreen(open: boolean): void {
    this.inspectorFullscreen = open;
    this.rowDepths = {
      ...this.rowDepths,
      [this.activeView]: open ? 2 : this.halfPane === 'right' ? 1 : 0,
    };
  }

  toggleInspectorFullscreen(): void {
    this.setInspectorFullscreen(!this.inspectorFullscreen);
  }

  rotateChatHalfSlot(): void {
    const order: ChatHalfSlot[] = ['trace', 'actionable', 'zen'];
    const idx = order.indexOf(this.chatHalfSlot);
    this.chatHalfSlot = order[(idx + 1) % order.length];
  }

  toggleChatRightPane(): void {
    this.chatRightOpen = !this.chatRightOpen;
  }

  setChatRightTab(tab: ChatRightTab): void {
    this.chatRightTab = tab;
    this.chatRightOpen = true;
    if (!this.isWide && this.activeView === 'chat') {
      this.chatHalfSlot = 'actionable';
    }
  }

  focusChatInboxBox(box: 'approvals' | 'questions' | 'notices'): void {
    this.chatFocusBox = box;
    this.chatFocusSeq += 1;
    this.chatRightTab = 'inbox';
    this.chatRightOpen = true;
    if (this.activeView !== 'chat') {
      this.navigate('chat', { pane: 'inbox' });
    }
    if (!this.isWide) {
      this.chatHalfSlot = 'actionable';
    }
  }

  focusChatComposer(): void {
    this.chatComposerFocusSeq += 1;
    if (this.activeView !== 'chat') {
      this.navigate('chat');
    }
  }

  openHostPanel(tab: HostPanelTab = 'presence'): void {
    this.hostPanelTab = tab;
    this.drawerOpen = true;
    void this.refreshOverview(true);
  }

  closeHostPanel(): void {
    this.drawerOpen = false;
  }

  toggleHostPanel(tab?: HostPanelTab): void {
    if (this.drawerOpen) {
      if (tab && tab !== this.hostPanelTab) {
        this.hostPanelTab = tab;
      } else {
        this.drawerOpen = false;
      }
      return;
    }
    this.openHostPanel(tab ?? 'presence');
  }

  closeDrawer(): void {
    this.drawerOpen = false;
  }

  openCallTreeForId(callId: string): void {
    this.highlightCallId = callId || null;
    this.sessionsTelemetryView = 'tree';
    this.drawerOpen = false;
    this.navigate('sessions', callId ? { call: callId } : undefined);
  }

  navigateToInboxSection(section: 'actionable' | 'news'): void {
    this.inboxFocusSection = section;
    this.inboxFocusSeq += 1;
    this.focusChatInboxBox(section === 'news' ? 'notices' : 'approvals');
  }

  setLiveTraceOpen(open: boolean): void {
    this.liveTraceOpen = open;
    writeChatTracePreference(open);
  }

  setLiveTraceMode(mode: ChatTraceMode): void {
    this.liveTraceMode = mode;
    writeChatTraceModePreference(mode);
  }

  toggleLiveTrace(): void {
    this.setLiveTraceOpen(!this.liveTraceOpen);
  }

  clearLiveTrace(): void {
    this.chatLiveTrace = createInitialLiveTraceState();
  }

  setChatFullscreen(open: boolean): void {
    this.chatFullscreen = open;
    if (open) {
      // Tuck live trace drawer away when entering focus mode
      this.liveTraceOpen = false;
    }
  }

  toggleChatFullscreen(): void {
    this.setChatFullscreen(!this.chatFullscreen);
  }

  async loadChatCommands(force = false): Promise<SlashCommandSpec[]> {
    if (this.chatCommandsLoading) return this.chatCommands;
    if (this.chatCommandsLoaded && !force) return this.chatCommands;
    this.chatCommandsLoading = true;
    try {
      const res = await fetchChatCommands();
      this.chatCommands = Array.isArray(res.commands) ? res.commands : [];
      this.chatCommandsLoaded = true;
      return this.chatCommands;
    } catch {
      this.chatCommandsLoaded = false;
      return this.chatCommands;
    } finally {
      this.chatCommandsLoading = false;
    }
  }

  async steerLiveSession(
    target: string,
    message: string,
    mode: SessionSteerMode = 'steer',
  ): Promise<{ ok: boolean; detail?: string; error?: string }> {
    const cleanTarget = target.trim();
    const cleanMessage = message.trim();
    if (!cleanTarget || !cleanMessage) {
      return { ok: false, error: 'Target and message are required.' };
    }
    try {
      const res = await steerSession({
        target: cleanTarget,
        message: cleanMessage,
        mode,
      });
      if (!res.ok) {
        const msg = res.detail || `Failed to steer ${cleanTarget}`;
        this.pushToast(msg, 'bad');
        return { ok: false, error: msg };
      }
      const detail = res.detail || `Delivered ${mode} to ${cleanTarget}`;
      this.pushToast(detail, 'ok');
      void this.refreshOverview(false);
      return { ok: true, detail };
    } catch (err) {
      const msg = this.formatError(err, `Failed to steer ${cleanTarget}`);
      this.pushToast(msg, 'bad');
      return { ok: false, error: msg };
    }
  }

  // Plan preview modal
  async openPlanPreview(approvalId: string): Promise<void> {
    this.planModalOpen = true;
    this.planModalLoading = true;
    this.planModalError = null;
    this.planModalData = null;
    try {
      this.planModalData = await fetchApprovalPlan(approvalId);
    } catch (err) {
      this.planModalError = this.formatError(err, 'Unable to load plan preview');
    } finally {
      this.planModalLoading = false;
    }
  }

  closePlanPreview(): void {
    this.planModalOpen = false;
  }

  // Presence & 4-mode routing switcher
  async updateRoutingMode(mode: RoutingMode, durationSeconds?: number | null): Promise<void> {
    try {
      await setRoutingMode(mode, durationSeconds);
      if (this.overview) {
        const nextPreferred =
          mode === 'desktop'
            ? 'desktop'
            : mode === 'mobile'
              ? 'messenger'
              : this.overview.presence.preferred_channel;
        this.overview = {
          ...this.overview,
          presence: {
            ...this.overview.presence,
            routing_mode: mode,
            manual_dnd: mode === 'dnd',
            preferred_channel: nextPreferred,
          },
        };
      }
      const label =
        mode === 'auto'
          ? 'Auto'
          : mode === 'desktop'
            ? 'Desktop'
            : mode === 'mobile'
              ? 'Mobile'
              : 'DND';
      this.pushToast(`Routing mode set to ${label}`, 'ok');
      void this.refreshOverview(false);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to update routing mode'), 'bad');
    }
  }

  async toggleManualDnd(): Promise<void> {
    await this.updateRoutingMode(this.isManualDnd ? 'auto' : 'dnd');
  }

  // Attention & Inform actions
  async resolveApproval(
    requestId: string,
    action: 'approve' | 'deny' | 'cancel_approval',
    note?: string,
  ): Promise<void> {
    try {
      await postUiAction({ action, request_id: requestId, note: note?.trim() || undefined });
      this.pushToast(`Approval ${action.replace('_', ' ')} sent`, 'ok');
      await Promise.all([this.refreshAttention(), this.refreshOverview(false)]);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to update approval'), 'bad');
    }
  }

  async answerAsk(
    requestId: string,
    opts: { selectedOptions?: string[]; answer?: string; formAnswers?: Record<string, unknown> },
  ): Promise<void> {
    try {
      await postUiAction({
        action: 'answer_ask',
        request_id: requestId,
        selected_options: opts.selectedOptions?.length ? opts.selectedOptions : undefined,
        answer: opts.answer?.trim() || undefined,
        form_answers: opts.formAnswers,
      });
      this.pushToast('Answer submitted', 'ok');
      await Promise.all([this.refreshAttention(), this.refreshOverview(false)]);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to submit answer'), 'bad');
    }
  }

  async cancelAsk(requestId: string): Promise<void> {
    try {
      await postUiAction({ action: 'cancel_ask', request_id: requestId });
      this.pushToast('Question cancelled', 'info');
      await Promise.all([this.refreshAttention(), this.refreshOverview(false)]);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to cancel question'), 'bad');
    }
  }

  async approveDedupMerge(
    askId: string,
    targetId: string,
    sourceId: string,
    swap = false,
  ): Promise<{ ok: boolean; status?: number; error?: string }> {
    try {
      await mergeBoardCard(targetId, sourceId, { swap });
    } catch (err) {
      const status = err instanceof ApiError ? err.status : undefined;
      const msg = this.formatError(
        err,
        status === 409
          ? 'Merge blocked by privacy or lane conflict (HTTP 409)'
          : 'Failed to merge duplicate card',
      );
      this.pushToast(msg, 'bad');
      return { ok: false, status, error: msg };
    }

    const effectiveSource = swap ? targetId : sourceId;
    const effectiveTarget = swap ? sourceId : targetId;

    // Resolve the advisory ask cleanly after the atomic merge succeeds
    try {
      await postUiAction({
        action: 'answer_ask',
        request_id: askId,
        selected_options: [swap ? 'Swap & Merge' : 'Approve Merge'],
        answer: `Merged ${effectiveSource} into ${effectiveTarget}`,
      });
    } catch (err) {
      // If the backend already closed the ask during merge, treat merge as succeeded
      if (!(err instanceof ApiError && (err.status === 404 || err.status === 409))) {
        this.pushToast(
          this.formatError(err, 'Cards merged, but could not close advisory prompt'),
          'warn',
        );
      }
    }

    this.pushToast(`Merged ${effectiveSource} into ${effectiveTarget}`, 'ok');
    await Promise.all([this.refreshAttention(), this.refreshOverview(false)]);
    return { ok: true };
  }

  async submitUiSurface(
    targetKind: 'ask' | 'approval' | 'inform',
    targetId: string,
    actionId: string,
    values: Record<string, unknown>,
  ): Promise<void> {
    try {
      await postUiAction({
        action: 'submit_surface',
        target_kind: targetKind,
        target_id: targetId,
        action_id: actionId,
        values,
      });
      this.pushToast('Form submitted', 'ok');
      await Promise.all([this.refreshAttention(), this.refreshOverview(false)]);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to submit form'), 'bad');
    }
  }

  async loadChatSettings(): Promise<void> {
    try {
      const res = await fetchChatSettings({ redirectOn401: false });
      if (typeof res?.friction_capture_enabled === 'boolean') {
        this.frictionCaptureEnabled = res.friction_capture_enabled;
      }
    } catch {
      // Fail-soft when backend chat settings endpoint is not yet enabled
    }
  }

  async setFrictionCapture(enabled: boolean): Promise<boolean> {
    if (this.frictionCaptureBusy) return false;
    this.frictionCaptureBusy = true;
    const prev = this.frictionCaptureEnabled;
    this.frictionCaptureEnabled = enabled;
    try {
      const res = await updateChatSettings({ friction_capture_enabled: enabled });
      this.frictionCaptureEnabled = Boolean(res.friction_capture_enabled);
      this.pushToast(
        `Friction & Issue Capture ${this.frictionCaptureEnabled ? 'enabled' : 'disabled'}`,
        'ok',
      );
      return true;
    } catch (err) {
      this.frictionCaptureEnabled = prev;
      this.pushToast(this.formatError(err, 'Failed to update Friction Capture setting'), 'bad');
      return false;
    } finally {
      this.frictionCaptureBusy = false;
    }
  }

  async controlHostMedia(action: HostMediaAction, player?: string | null): Promise<boolean> {
    if (this.hostMediaBusy) return false;
    this.hostMediaBusy = true;
    try {
      const res = await hostMediaControl(action, player);
      if (!res.ok) {
        this.pushToast(res.error || `Media action '${action}' failed`, 'bad');
        return false;
      }
      if (this.overview && res.desktop_music) {
        this.overview = {
          ...this.overview,
          presence: {
            ...this.overview.presence,
            desktop_music: res.desktop_music,
          },
        };
      }
      void this.refreshOverview(false);
      return true;
    } catch (err) {
      this.pushToast(this.formatError(err, `Media action '${action}' failed`), 'bad');
      return false;
    } finally {
      this.hostMediaBusy = false;
    }
  }

  async abortActiveSession(target = 'session:principal-chat'): Promise<boolean> {
    try {
      const res = await abortSession(target);
      if (!res.ok) {
        this.pushToast(res.error || `Failed to abort ${target}`, 'bad');
        return false;
      }
      if (target === 'session:principal-chat') {
        this.chatStreamStatus = 'Aborted';
        this.chatStreamTone = 'warn';
      }
      this.pushToast(`Aborted ${target}`, 'info');
      void this.refreshOverview(false);
      return true;
    } catch (err) {
      this.pushToast(this.formatError(err, `Failed to abort ${target}`), 'bad');
      return false;
    }
  }

  async markInformRead(informId: string, opts?: { silent?: boolean }): Promise<void> {
    try {
      await postUiAction({
        action: 'mark_inform_read',
        inform_id: informId,
        silent: opts?.silent ? true : undefined,
      });
      await Promise.all([this.refreshOverview(false), this.refreshAttention()]);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to mark inform read'), 'bad');
    }
  }

  async markAllInformsRead(informIds: string[]): Promise<void> {
    const unique = [...new Set(informIds.filter((id) => Boolean(id)))];
    if (unique.length === 0) return;
    try {
      const results = await Promise.allSettled(
        unique.map((informId) => postUiAction({ action: 'mark_inform_read', inform_id: informId })),
      );
      const okCount = results.filter((r) => r.status === 'fulfilled').length;
      const failCount = results.length - okCount;
      if (failCount > 0) {
        this.pushToast(`Marked ${okCount}/${results.length} informs read (${failCount} failed)`, 'warn');
      } else {
        this.pushToast(`Marked ${okCount} informs read`, 'ok');
      }
      await Promise.all([this.refreshOverview(false), this.refreshAttention()]);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to mark informs read'), 'bad');
    }
  }

  async reactInform(informId: string, emoji: string): Promise<void> {
    try {
      await postUiAction({ action: 'react_inform', inform_id: informId, emoji });
      this.pushToast(`Reacted ${emoji}`, 'ok');
      await this.refreshOverview(false);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to react to inform'), 'bad');
    }
  }

  async toggleWorkComplete(): Promise<void> {
    try {
      await postUiAction({ action: 'toggle_work_complete' });
      await this.refreshOverview(false);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to toggle work-complete informs'), 'bad');
    }
  }

  // Board actions
  async openBoardCard(cardId: string): Promise<void> {
    if (!cardId || this.deletedCardIds.has(cardId)) return;
    this.selectedBoardCardId = cardId;
    await this.refreshBoardCardDetail(cardId);
  }

  closeBoardCard(): void {
    this.boardDetailSeq += 1;
    this.boardDetailAbort?.abort();
    this.boardDetailAbort = null;
    this.selectedBoardCardId = null;
    this.boardCardDetail = null;
    this.boardCardDetailLoading = false;
  }

  async refreshBoardCardDetail(cardId: string): Promise<void> {
    if (!cardId || this.deletedCardIds.has(cardId)) return;
    this.boardDetailAbort?.abort();
    const controller = new AbortController();
    this.boardDetailAbort = controller;
    this.boardDetailSeq += 1;
    const reqSeq = this.boardDetailSeq;
    this.boardCardDetailLoading = true;
    try {
      const detail = await fetchBoardCardDetail(cardId, { signal: controller.signal });
      if (
        reqSeq !== this.boardDetailSeq ||
        this.deletedCardIds.has(cardId) ||
        this.selectedBoardCardId !== cardId
      ) {
        return;
      }
      this.boardCardDetail = detail;
    } catch (err) {
      // Suppress aborted requests, stale responses, and 404 races on just-deleted cards
      if (err instanceof DOMException && err.name === 'AbortError') return;
      if (err instanceof Error && err.name === 'AbortError') return;
      if (reqSeq !== this.boardDetailSeq) return;
      if (this.deletedCardIds.has(cardId)) return;
      if (err instanceof ApiError && err.status === 404 && this.selectedBoardCardId !== cardId) {
        return;
      }
      this.pushToast(this.formatError(err, 'Failed to load card details'), 'bad');
    } finally {
      if (reqSeq === this.boardDetailSeq) {
        this.boardCardDetailLoading = false;
      }
    }
  }

  async createCard(req: {
    title: string;
    description: string;
    privacy_scope: BoardPrivacyScope;
    status: 'ideas' | 'backlog';
    risk_level: BoardRiskLevel;
    priority?: number;
    repo_path?: string | null;
    stage_routes?: BoardStageRoutes;
  }): Promise<boolean> {
    try {
      const res = await createBoardCard(req);
      this.pushToast(`Created ${res.card.short_id}`, 'ok');
      await this.refreshOverview(false);
      return true;
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to create card'), 'bad');
      return false;
    }
  }

  async patchCard(
    cardId: string,
    req: {
      title?: string;
      description?: string;
      priority?: number;
      risk_level?: BoardRiskLevel;
      repo_path?: string | null;
    },
  ): Promise<void> {
    try {
      await patchBoardCard(cardId, req);
      this.pushToast('Card updated', 'ok');
      await Promise.all([
        this.refreshOverview(false),
        this.selectedBoardCardId === cardId ? this.refreshBoardCardDetail(cardId) : Promise.resolve(),
      ]);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to update card'), 'bad');
    }
  }

  async deleteCard(cardId: string, nextSelectedId?: string | null): Promise<boolean> {
    // Cancel any in-flight inspector fetch immediately to prevent the 3-toast race
    this.boardDetailSeq += 1;
    this.boardDetailAbort?.abort();
    this.boardDetailAbort = null;
    this.deletedCardIds.add(cardId);

    // Clear any pending debounced board-detail refresh targeting the deleted card
    const pendingDetailTimer = this.refreshTimers.get('board-detail');
    if (pendingDetailTimer) {
      clearTimeout(pendingDetailTimer);
      this.refreshTimers.delete('board-detail');
    }

    try {
      await deleteBoardCard(cardId);

      // Compute neighbor card if caller did not explicitly pass one
      let neighborId = nextSelectedId ?? null;
      if (nextSelectedId === undefined && this.overview?.board?.cards) {
        const list = this.overview.board.cards;
        const idx = list.findIndex((c) => c.id === cardId);
        if (idx >= 0) {
          neighborId = list[idx - 1]?.id ?? list[idx + 1]?.id ?? null;
        }
      }

      // Optimistically remove deleted card so effects never re-select it before refreshOverview returns
      if (this.overview?.board?.cards) {
        const remaining = this.overview.board.cards.filter((c) => c.id !== cardId);
        this.overview = {
          ...this.overview,
          board: {
            ...this.overview.board,
            cards: remaining,
          },
        };
      }

      if (this.selectedBoardCardId === cardId) {
        if (neighborId && neighborId !== cardId && !this.deletedCardIds.has(neighborId)) {
          this.selectedBoardCardId = neighborId;
          this.boardCardDetail = null;
        } else {
          this.closeBoardCard();
        }
      }

      this.pushToast('Card deleted', 'info');
      await Promise.all([this.refreshOverview(false), this.refreshAttention()]);
      if (
        this.selectedBoardCardId &&
        this.selectedBoardCardId !== cardId &&
        !this.deletedCardIds.has(this.selectedBoardCardId)
      ) {
        void this.refreshBoardCardDetail(this.selectedBoardCardId);
      }
      return true;
    } catch (err) {
      this.deletedCardIds.delete(cardId);
      this.pushToast(this.formatError(err, 'Failed to delete card'), 'bad');
      return false;
    }
  }

  async promoteCard(cardId: string, privacyScope?: BoardPrivacyScope): Promise<void> {
    try {
      await promoteBoardCard(cardId, privacyScope ? { privacy_scope: privacyScope } : {});
      this.pushToast('Card promoted to backlog', 'ok');
      await this.afterBoardAction(cardId);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to promote card'), 'bad');
    }
  }

  async approveCardPlan(cardId: string): Promise<void> {
    try {
      await approveBoardPlan(cardId);
      this.pushToast('Plan approved', 'ok');
      await this.afterBoardAction(cardId);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to approve plan'), 'bad');
    }
  }

  async shipCard(cardId: string): Promise<void> {
    try {
      await shipBoardCard(cardId);
      this.pushToast('Card approved to ship', 'ok');
      await this.afterBoardAction(cardId);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to ship card'), 'bad');
    }
  }

  async requestCardChanges(
    cardId: string,
    req: { kind: BoardRevisionKind; feedback: string; skip_replan?: boolean },
  ): Promise<boolean> {
    try {
      await requestBoardChanges(cardId, req);
      this.pushToast(`Requested ${req.kind} revision`, 'ok');
      await this.afterBoardAction(cardId);
      return true;
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to request changes'), 'bad');
      return false;
    }
  }

  async replanCard(
    cardId: string,
    mode: BoardReplanMode = 'fresh',
    note?: string,
  ): Promise<boolean> {
    try {
      await replanBoardCard(cardId, { mode, note });
      this.pushToast(
        mode === 'extend' ? 'Queued extend replan on branch' : 'Sent back for fresh replan',
        'info',
      );
      await this.afterBoardAction(cardId);
      return true;
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to replan card'), 'bad');
      return false;
    }
  }

  async verifyCardApplicable(
    cardId: string,
    opts?: { force_llm?: boolean; dry_run?: boolean },
  ): Promise<boolean> {
    try {
      const res = await verifyBoardCardApplicable(cardId, opts);
      const st = res.verdict?.status ?? 'valid';
      const conf = res.verdict?.confidence ?? '';
      const tone = st === 'obsolete' ? 'warn' : st === 'partially_valid' ? 'info' : 'ok';
      this.pushToast(
        `Applicability: ${st}${conf ? ` (${conf})` : ''}${res.outcome ? ` · ${res.outcome}` : ''}`,
        tone,
      );
      await this.afterBoardAction(cardId);
      return true;
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to verify applicability'), 'bad');
      return false;
    }
  }

  async verifyAllCards(opts?: {
    statuses?: Array<'ideas' | 'backlog' | 'planned'>;
    privacy_scope?: BoardPrivacyScope | null;
    force_llm?: boolean;
  }): Promise<boolean> {
    if (this.boardVerifyAllBusy) return false;
    this.boardVerifyAllBusy = true;
    try {
      const res = await verifyAllBoardCards(opts);
      this.pushToast(`Verified ${res.checked} board cards`, 'ok');
      await Promise.all([this.refreshOverview(false), this.refreshAttention()]);
      return true;
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to verify all cards'), 'bad');
      return false;
    } finally {
      this.boardVerifyAllBusy = false;
    }
  }

  async mergeCard(
    targetId: string,
    sourceId: string,
    swap = false,
  ): Promise<{ ok: boolean; targetCardId?: string; error?: string }> {
    try {
      const res = await mergeBoardCard(targetId, sourceId, { swap });
      this.pushToast(`Merged into ${res.card.short_id}`, 'ok');
      await Promise.all([this.refreshOverview(false), this.refreshAttention()]);
      await this.openBoardCard(res.card.id);
      return { ok: true, targetCardId: res.card.id };
    } catch (err) {
      const msg = this.formatError(err, 'Failed to merge cards');
      this.pushToast(msg, 'bad');
      return { ok: false, error: msg };
    }
  }

  async parkCard(cardId: string, reason: BoardParkReason, note?: string): Promise<void> {
    try {
      await parkBoardCard(cardId, { reason, note: note?.trim() || undefined });
      this.pushToast(`Card parked (${reason})`, 'info');
      await this.afterBoardAction(cardId);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to park card'), 'bad');
    }
  }

  async resumeCard(cardId: string): Promise<void> {
    try {
      await resumeBoardCard(cardId);
      this.pushToast('Card resumed', 'ok');
      await this.afterBoardAction(cardId);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to resume card'), 'bad');
    }
  }

  async reorderBacklog(orderedIds: string[]): Promise<boolean> {
    const clean = orderedIds.map((id) => id.trim()).filter(Boolean);
    if (clean.length === 0) return false;
    try {
      await reorderBoardCards(clean);
      this.pushToast('Backlog order saved', 'ok');
      await this.refreshOverview(false);
      return true;
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to reorder backlog'), 'bad');
      return false;
    }
  }

  async updateCardPrivacyAndRoutes(
    cardId: string,
    req: {
      privacy_scope: BoardPrivacyScope;
      stage_routes?: BoardStageRoutes;
      confirm_downgrade?: boolean;
    },
  ): Promise<void> {
    try {
      await updateBoardPrivacyScope(cardId, req);
      this.pushToast('Card routing updated', 'ok');
      await this.afterBoardAction(cardId);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to update routing'), 'bad');
    }
  }

  private async afterBoardAction(cardId: string): Promise<void> {
    await Promise.all([
      this.refreshOverview(false),
      this.refreshAttention(),
      this.activeView === 'board' ? this.refreshCalibration() : Promise.resolve(),
      this.selectedBoardCardId === cardId ? this.refreshBoardCardDetail(cardId) : Promise.resolve(),
    ]);
  }

  // Chat actions
  async loadChatTurns(opts?: { append?: boolean }): Promise<void> {
    if (this.chatLoading) return;
    this.chatLoading = true;
    try {
      const beforeId = opts?.append ? this.chatNextBeforeId : null;
      const data = await fetchChatTurns({ limit: 50, beforeId });
      this.chatHasMore = Boolean(data.has_more);
      this.chatNextBeforeId = data.next_before_id;
      this.chatLoaded = true;
      if (opts?.append) {
        const existingIds = new Set(this.chatTurns.map((t) => t.id).filter((id) => id !== null));
        const older = data.turns.filter((t) => t.id === null || !existingIds.has(t.id));
        this.chatTurns = [...older, ...this.chatTurns];
      } else {
        // Never wipe in-flight optimistic turns when reloading history
        const pendingOptimistic = this.chatTurns.filter((t) => t.optimistic);
        this.chatTurns = pendingOptimistic.length > 0 ? [...data.turns, ...pendingOptimistic] : data.turns;
      }
    } catch (err) {
      if (!(err instanceof AuthRequiredError)) {
        this.pushToast(this.formatError(err, 'Failed to load chat history'), 'bad');
      }
    } finally {
      this.chatLoading = false;
    }
  }

  setReplyInform(ctx: ReplyInformContext | null): void {
    this.replyInform = ctx;
    if (ctx) {
      this.discussContext = null;
      this.pinChatToLatest();
      this.focusChatComposer();
    }
  }

  discussItem(ctx: DiscussItemContext | null): void {
    this.discussContext = ctx;
    if (ctx) {
      if (ctx.kind === 'inform') {
        this.replyInform = {
          inform_id: ctx.id,
          title: ctx.title,
          body: ctx.summary ?? '',
        };
      } else {
        this.replyInform = null;
      }
      this.pinChatToLatest();
      this.focusChatComposer();
    }
  }

  saveChatScroll(scrollTop: number, scrollHeight: number, clientHeight: number): void {
    this.chatScrollMemory = captureChatScroll(scrollTop, scrollHeight, clientHeight);
  }

  pinChatToLatest(): void {
    this.chatScrollMemory = { ...DEFAULT_CHAT_SCROLL_MEMORY };
    this.chatScrollPinSeq += 1;
  }

  removePendingAttachment(id: string): void {
    this.pendingAttachments = this.pendingAttachments.filter((a) => a.id !== id);
  }

  async uploadChatFiles(files: FileList | File[]): Promise<void> {
    for (const file of Array.from(files)) {
      try {
        const res = await uploadChatAttachment(file);
        const att = res.attachment;
        if (att?.id && !this.pendingAttachments.some((a) => a.id === att.id)) {
          this.pendingAttachments = [...this.pendingAttachments, att];
        }
      } catch (err) {
        this.pushToast(this.formatError(err, `Failed to upload ${file.name}`), 'bad');
      }
    }
  }

  async triggerCaptureScreen(): Promise<void> {
    if (this.capturingScreen) return;
    this.capturingScreen = true;
    try {
      const res = await captureScreen();
      if (res.attachment_id) {
        if (!this.pendingAttachments.some((a) => a.id === res.attachment_id)) {
          this.pendingAttachments = [
            ...this.pendingAttachments,
            {
              id: res.attachment_id,
              filename: res.filename ?? `${res.attachment_id}.png`,
              mime_type: res.mime_type || 'image/png',
              size_bytes: res.size_bytes,
              is_image: true,
            },
          ];
        }
        this.pushToast(`Captured screen (${res.attachment_id})`, 'ok');
      }
    } catch (err) {
      this.pushToast(this.formatError(err, 'Screen capture cancelled or failed'), 'warn');
    } finally {
      this.capturingScreen = false;
    }
  }

  private recordCompletedPrincipalTurnId(id: number): void {
    this.completedPrincipalTurnIds.add(id);
    if (this.completedPrincipalTurnIds.size > 64) {
      const first = this.completedPrincipalTurnIds.values().next().value;
      if (typeof first === 'number') this.completedPrincipalTurnIds.delete(first);
    }
  }

  private finalizeLiveTrace(): void {
    if (!this.chatLiveTrace.active && !this.chatLiveTrace.tools.some((t) => t.status === 'running')) {
      return;
    }
    const nowIso = new Date().toISOString();
    this.chatLiveTrace = {
      ...this.chatLiveTrace,
      active: false,
      tools: this.chatLiveTrace.tools.map((t) =>
        t.status === 'running' ? { ...t, status: 'done' as const, updatedAt: nowIso } : t,
      ),
      timeline: (this.chatLiveTrace.timeline ?? []).map((entry) =>
        entry.kind === 'tool' && entry.status === 'running'
          ? { ...entry, status: 'done' as const, ts: nowIso }
          : entry,
      ),
      finishedAt: this.chatLiveTrace.finishedAt ?? nowIso,
    };
  }

  async submitChatMessage(
    text: string,
    mode: 'prompt' | 'steer' | 'follow_up' = 'steer',
  ): Promise<boolean> {
    this.pinChatToLatest();
    const trimmed = text.trim();
    const attachments = this.pendingAttachments.slice();
    const attachmentIds = attachments.map((a) => a.id);
    const informId = this.replyInform?.inform_id ?? null;
    const savedDiscuss = this.discussContext;
    const sourceChannel = this.isDropdownSurface ? 'console' : 'webui';

    if (!trimmed && !attachmentIds.length && !informId && !savedDiscuss) return false;

    const lowerTrimmed = trimmed.toLowerCase();
    if (lowerTrimmed === '/hotkeys' || lowerTrimmed === '/keys' || trimmed === '?') {
      this.openHotkeysModal();
      return true;
    }

    const composedText =
      savedDiscuss && savedDiscuss.kind !== 'inform' && !trimmed.startsWith('/')
        ? `[Discuss ${savedDiscuss.id}: ${savedDiscuss.title}]${trimmed ? `\n${trimmed}` : ''}`
        : trimmed;

    this.pendingAttachments = [];
    const savedInform = this.replyInform;
    this.replyInform = null;
    this.discussContext = null;

    const optimisticTurn: ChatTurn = {
      id: null,
      role: 'principal',
      source_channel: sourceChannel,
      content: composedText || (informId ? `[Reply to ${informId}]` : ''),
      created_at: new Date().toISOString(),
      attachments,
      kind: 'chat',
      optimistic: true,
    };
    this.chatTurns = [...this.chatTurns, optimisticTurn];
    this.chatStreamStatus = 'Sending…';
    this.chatStreamTone = 'active';
    this.chatSendInFlight += 1;

    try {
      const res = await sendChatTurn({
        text: composedText,
        attachment_ids: attachmentIds,
        inform_id: informId,
        mode,
        source_channel: sourceChannel,
      });

      const isAsyncDispatch =
        res.dispatched === 'steer' || res.dispatched === 'follow_up';

      // Reconcile optimistic principal turn ID (match by optimistic flag since Svelte 5 $state proxies break indexOf)
      if (typeof res.turn_id === 'number') {
        const existingIdIdx = this.chatTurns.findIndex((t) => t.id === res.turn_id);
        const optIdx = this.chatTurns.findIndex(
          (t) =>
            t.optimistic &&
            t.role === 'principal' &&
            t.content === optimisticTurn.content,
        );
        if (existingIdIdx >= 0) {
          // SSE already reconciled this turn ID; drop any leftover duplicate optimistic copy
          if (optIdx >= 0 && optIdx !== existingIdIdx) {
            this.chatTurns = this.chatTurns.filter((_, i) => i !== optIdx);
          }
        } else if (optIdx >= 0) {
          const next = this.chatTurns.slice();
          next[optIdx] = { ...next[optIdx], id: res.turn_id, optimistic: false };
          this.chatTurns = next;
        } else {
          this.chatTurns = [
            ...this.chatTurns,
            { ...optimisticTurn, id: res.turn_id, optimistic: false },
          ];
        }
        if (!isAsyncDispatch) {
          this.recordCompletedPrincipalTurnId(res.turn_id);
        }
      }

      // If SSE didn't already append assistant turn, append it now (never duplicate an already-present assistant_turn_id!)
      const isSlashReply =
        res.kind === 'slash_command' ||
        Boolean(res.slash_command) ||
        res.metadata?.kind === 'slash_command' ||
        Boolean(res.metadata?.slash_command);
      if (typeof res.assistant_turn_id === 'number') {
        if (!this.chatTurns.some((t) => t.id === res.assistant_turn_id)) {
          this.chatTurns = [
            ...this.chatTurns,
            {
              id: res.assistant_turn_id,
              role: isSlashReply ? 'system' : 'assistant',
              source_channel: res.source_channel ?? sourceChannel,
              content: res.reply ?? this.chatStreamingText,
              created_at: new Date().toISOString(),
              attachments: res.attachments ?? [],
              kind: res.kind ?? (isSlashReply ? 'slash_command' : 'chat'),
              slash_command: res.slash_command ?? null,
              metadata: res.metadata ?? null,
            },
          ];
        }
      } else if (isSlashReply && res.reply) {
        this.chatTurns = [
          ...this.chatTurns,
          {
            id: null,
            role: 'system',
            source_channel: res.source_channel ?? sourceChannel,
            content: res.reply,
            created_at: new Date().toISOString(),
            attachments: res.attachments ?? [],
            kind: res.kind ?? 'slash_command',
            slash_command: res.slash_command ?? null,
            metadata: res.metadata ?? null,
          },
        ];
      }

      if (!isAsyncDispatch) {
        this.chatStreamingText = '';
        this.chatStreamStatus = 'Idle';
        this.chatStreamTone = 'idle';
        this.finalizeLiveTrace();
      }
      return true;
    } catch (err) {
      const optIdx = this.chatTurns.findIndex(
        (t) =>
          t.optimistic &&
          t.role === 'principal' &&
          t.content === optimisticTurn.content,
      );
      if (optIdx >= 0) {
        this.chatTurns = this.chatTurns.filter((_, i) => i !== optIdx);
      }
      this.pendingAttachments = attachments;
      this.replyInform = savedInform;
      this.discussContext = savedDiscuss;
      this.chatStreamingText = '';
      this.chatStreamStatus = 'Idle';
      this.chatStreamTone = 'idle';
      this.finalizeLiveTrace();
      this.pushToast(this.formatError(err, 'Failed to send chat message'), 'bad');
      return false;
    } finally {
      this.chatSendInFlight = Math.max(0, this.chatSendInFlight - 1);
    }
  }

  // GSConnect Device Quick Actions
  async triggerDeviceAction(deviceId: string, req: DeviceActionRequest): Promise<boolean> {
    try {
      const res = await sendDeviceAction(deviceId, req);
      this.pushToast(res.detail || `Device action '${req.action}' sent`, 'ok');
      return true;
    } catch (err) {
      this.pushToast(this.formatError(err, `Device action '${req.action}' failed`), 'bad');
      return false;
    }
  }

  // Logout
  async logout(): Promise<void> {
    try {
      await postLogout();
    } catch {
      // Proceed to login even if already expired
    }
    this.dispose();
    redirectToLogin();
  }

  private formatError(err: unknown, fallback: string): string {
    if (err instanceof ApiError) return err.message;
    if (err instanceof Error && err.message) return err.message;
    return fallback;
  }
}

export const appStore = new AppStore();
