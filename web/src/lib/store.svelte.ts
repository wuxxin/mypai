import {
  ApiError,
  AuthRequiredError,
  approveBoardPlan,
  cancelMoodReview,
  captureScreen,
  createBoardCard,
  deleteBoardCard,
  fetchApprovalPlan,
  fetchAttention,
  fetchBoardCardDetail,
  fetchChatTurns,
  fetchMoodState,
  fetchOverview,
  fetchPim,
  fetchSession,
  fetchValidityCalibration,
  parkBoardCard,
  patchBoardCard,
  patchMoodReview,
  postLogout,
  postUiAction,
  promoteBoardCard,
  redirectToLogin,
  replanBoardCard,
  requestBoardChanges,
  resumeBoardCard,
  sendChatTurn,
  sendDeviceAction,
  setManualDnd,
  shipBoardCard,
  startMoodReview,
  submitMoodReview,
  updateBoardPrivacyScope,
  uploadChatAttachment,
} from './api';
import {
  DEFAULT_CHAT_SCROLL_MEMORY,
  applyChatSseEvent,
  applyLiveTraceSseEvent,
  captureChatScroll,
  createInitialLiveTraceState,
  isLiveTraceStreaming,
  patchPresenceFromSse,
  planRefreshForTopic,
  readChatTracePreference,
  writeChatTracePreference,
  type ChatScrollMemory,
} from './reconcile';
import { buildHashRoute, parseHashRoute } from './router';
import { createSseClient, type EventSourceLike, type SseClientHandle, type SseStatus } from './sse';
import { deriveActiveRunsSummary } from './telemetry';
import type {
  ActiveRunsSummary,
  ApprovalPlanResponse,
  AttachmentRecord,
  AttentionQueueResponse,
  BoardCardDetailResponse,
  BoardParkReason,
  BoardPrivacyScope,
  BoardRevisionKind,
  BoardRiskLevel,
  BoardStageRoutes,
  ChatLiveTraceState,
  ChatSseEvent,
  ChatTurn,
  DeviceActionRequest,
  DrawerTab,
  MoodAnswerValue,
  MoodHabitCode,
  MoodPatchRequest,
  MoodReviewKind,
  MoodReviewResponse,
  MoodStateResponse,
  MoodSubmitResponse,
  OverviewResponse,
  PimUiSnapshotResponse,
  ReplyInformContext,
  RouteView,
  ToastItem,
  UiSessionResponse,
  ValidityCalibrationResponse,
} from './types';

function defaultMoodKindForHour(hour = new Date().getHours()): MoodReviewKind {
  return hour >= 16 || hour < 6 ? 'evening' : 'morning';
}

function parseMoodKindParam(raw: string | null): MoodReviewKind | null {
  if (raw === 'evening' || raw === 'morning') return raw;
  return null;
}

class AppStore {
  // Auth bootstrap state
  session = $state<UiSessionResponse | null>(null);
  bootstrapping = $state<boolean>(true);
  bootError = $state<string | null>(null);

  // Navigation
  activeView = $state<RouteView>('attention');
  routeParams = $state<URLSearchParams>(new URLSearchParams());

  // Core data slices
  overview = $state<OverviewResponse | null>(null);
  attention = $state<AttentionQueueResponse | null>(null);
  attentionIncludeInforms = $state<boolean>(false);
  pim = $state<PimUiSnapshotResponse | null>(null);
  pimLoading = $state<boolean>(false);
  pimError = $state<string | null>(null);
  calibration = $state<ValidityCalibrationResponse | null>(null);
  calibrationLoading = $state<boolean>(false);

  // Mood Review state
  moodState = $state<MoodStateResponse | null>(null);
  moodLoading = $state<boolean>(false);
  moodError = $state<string | null>(null);
  moodSaving = $state<boolean>(false);
  moodSubmitting = $state<boolean>(false);
  moodSelectedKind = $state<MoodReviewKind>(defaultMoodKindForHour());
  moodLastSubmit = $state<MoodSubmitResponse | null>(null);
  moodLastSyncedAt = $state<string | null>(null);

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
  capturingScreen = $state<boolean>(false);
  chatScrollMemory: ChatScrollMemory = { ...DEFAULT_CHAT_SCROLL_MEMORY };
  chatLiveTrace = $state<ChatLiveTraceState>(createInitialLiveTraceState());
  liveTraceOpen = $state<boolean>(readChatTracePreference());

  // SSE status
  sseStatus = $state<SseStatus>('connecting');
  lastEventTs = $state<string | null>(null);

  // System Drawer & Modals
  drawerOpen = $state<boolean>(false);
  drawerTab = $state<DrawerTab>('sessions');
  drawerTelemetryView = $state<'flat' | 'tree'>('flat');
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

  // Derived counters for compact header badges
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
  isManualDnd = $derived<boolean>(Boolean(this.overview?.presence?.manual_dnd));
  activeRuns = $derived<ActiveRunsSummary>(deriveActiveRunsSummary(this.overview));
  liveTraceStreaming = $derived<boolean>(isLiveTraceStreaming(this.chatLiveTrace));
  moodActiveReviews = $derived<Record<string, MoodReviewResponse>>(
    this.moodState?.active_reviews ?? {},
  );
  moodActiveCount = $derived<number>(
    this.moodState
      ? Object.keys(this.moodState.active_reviews ?? {}).length
      : (this.overview?.mood?.active_count ?? 0),
  );

  private sseHandle: SseClientHandle | null = null;
  private refreshTimers = new Map<string, ReturnType<typeof setTimeout>>();
  private toastSeq = 0;
  private hashListener: (() => void) | null = null;
  private visibilityListener: (() => void) | null = null;
  private moodKindExplicit = false;
  private moodStartInflight = new Map<MoodReviewKind, Promise<MoodReviewResponse | null>>();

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
    const parsed = parseHashRoute(window.location.hash);
    this.activeView = parsed.view;
    this.routeParams = parsed.params;
    if (parsed.view === 'chat') {
      this.chatUnreadCount = 0;
    }
    const cardParam = parsed.params.get('card');
    if (parsed.view === 'board' && cardParam && cardParam !== this.selectedBoardCardId) {
      void this.openBoardCard(cardParam);
    }
    if (parsed.view === 'mood') {
      const kindParam = parseMoodKindParam(parsed.params.get('kind'));
      if (kindParam) {
        this.selectMoodKind(kindParam);
      }
    }
    void this.onViewActivated(parsed.view);
  }

  navigate(view: RouteView, params?: Record<string, string | null | undefined>): void {
    const targetHash = buildHashRoute(view, params);
    this.activeView = view;
    this.routeParams = parseHashRoute(targetHash).params;
    if (view === 'chat') {
      this.chatUnreadCount = 0;
    }
    if (view === 'mood') {
      const kindParam = parseMoodKindParam(this.routeParams.get('kind'));
      if (kindParam) {
        this.selectMoodKind(kindParam);
      }
    }
    if (typeof window !== 'undefined' && window.location.hash !== targetHash) {
      window.location.hash = targetHash;
    }
    void this.onViewActivated(view);
  }

  private async onViewActivated(view: RouteView): Promise<void> {
    if (!this.session) return;
    if (view === 'attention') {
      await Promise.all([this.refreshAttention(), this.refreshMood({ silent: true })]);
    } else if (view === 'board') {
      await Promise.all([this.refreshOverview(false), this.refreshCalibration()]);
    } else if (view === 'chat') {
      this.chatUnreadCount = 0;
      if (!this.chatLoaded) {
        await this.loadChatTurns();
      }
    } else if (view === 'pim') {
      await this.refreshPim();
    } else if (view === 'activity') {
      await this.refreshOverview(false);
    } else if (view === 'mood') {
      await this.refreshMood();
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
        this.visibilityListener = () => {
          if (document.visibilityState === 'visible') {
            this.sseHandle?.ensureConnected();
          }
        };
        document.addEventListener('visibilitychange', this.visibilityListener);
      }

      await Promise.all([this.refreshOverview(true), this.refreshAttention()]);
      if (this.activeView === 'pim') {
        void this.refreshPim();
      } else if (this.activeView === 'board') {
        void this.refreshCalibration();
      } else if (this.activeView === 'chat') {
        void this.loadChatTurns();
      } else if (this.activeView === 'mood') {
        void this.refreshMood();
      } else if (
        this.activeView === 'attention' ||
        (this.overview?.mood?.active_count ?? 0) > 0
      ) {
        void this.refreshMood({ silent: true });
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
    if (typeof document !== 'undefined' && this.visibilityListener) {
      document.removeEventListener('visibilitychange', this.visibilityListener);
      this.visibilityListener = null;
    }
  }

  private startSse(eventSourceFactoryOverride?: (url: string) => EventSourceLike): void {
    this.sseHandle?.close();
    this.sseHandle = createSseClient({
      eventSourceFactory: (url: string) => {
        const es = eventSourceFactoryOverride
          ? eventSourceFactoryOverride(url)
          : (new EventSource(url, { withCredentials: true }) as unknown as EventSourceLike);
        es.addEventListener('mood', (ev: MessageEvent) => {
          this.handleMoodSseRaw(ev.data);
        });
        return es;
      },
      onStatusChange: (status) => {
        this.sseStatus = status;
      },
      onConnected: (payload, isReconnect) => {
        if (payload.ts) this.lastEventTs = payload.ts;
        if (isReconnect) {
          this.scheduleReconcile('connected');
          if (
            this.moodState !== null ||
            this.activeView === 'mood' ||
            this.activeView === 'attention'
          ) {
            this.debounceTask('mood', 150, () => this.refreshMood({ silent: true }));
          }
        }
      },
      onTopicEvent: (topic, payload) => {
        if (typeof payload.ts === 'string') {
          this.lastEventTs = payload.ts;
        }
        if (topic === 'presence') {
          this.overview = patchPresenceFromSse(this.overview, payload);
        }
        this.scheduleReconcile(topic);
      },
      onChatEvent: (payload: ChatSseEvent) => {
        if (typeof payload.ts === 'string') {
          this.lastEventTs = payload.ts;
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

  // System Drawer controls
  openDrawer(tab?: DrawerTab, highlightCallId?: string | null): void {
    if (tab) this.drawerTab = tab;
    if (highlightCallId !== undefined) {
      this.highlightCallId = highlightCallId;
    }
    this.drawerOpen = true;
    void this.refreshOverview(true);
  }

  closeDrawer(): void {
    this.drawerOpen = false;
  }

  openCallTreeForId(callId: string): void {
    this.highlightCallId = callId || null;
    this.drawerTab = 'sessions';
    this.drawerTelemetryView = 'tree';
    this.drawerOpen = true;
    void this.refreshOverview(true);
  }

  setLiveTraceOpen(open: boolean): void {
    this.liveTraceOpen = open;
    writeChatTracePreference(open);
  }

  toggleLiveTrace(): void {
    this.setLiveTraceOpen(!this.liveTraceOpen);
  }

  clearLiveTrace(): void {
    this.chatLiveTrace = createInitialLiveTraceState();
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

  // Presence & DND
  async toggleManualDnd(): Promise<void> {
    const desired = !this.isManualDnd;
    try {
      await setManualDnd(desired);
      if (this.overview) {
        this.overview = {
          ...this.overview,
          presence: { ...this.overview.presence, manual_dnd: desired },
        };
      }
      this.pushToast(desired ? 'Do Not Disturb enabled' : 'Do Not Disturb disabled', 'ok');
      void this.refreshOverview(false);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to update DND state'), 'bad');
    }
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

  async markInformRead(informId: string): Promise<void> {
    try {
      await postUiAction({ action: 'mark_inform_read', inform_id: informId });
      await Promise.all([this.refreshOverview(false), this.refreshAttention()]);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to mark inform read'), 'bad');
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
    this.selectedBoardCardId = cardId;
    await this.refreshBoardCardDetail(cardId);
  }

  closeBoardCard(): void {
    this.selectedBoardCardId = null;
    this.boardCardDetail = null;
  }

  async refreshBoardCardDetail(cardId: string): Promise<void> {
    this.boardCardDetailLoading = true;
    try {
      this.boardCardDetail = await fetchBoardCardDetail(cardId);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to load card details'), 'bad');
    } finally {
      this.boardCardDetailLoading = false;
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

  async deleteCard(cardId: string): Promise<void> {
    try {
      await deleteBoardCard(cardId);
      if (this.selectedBoardCardId === cardId) {
        this.closeBoardCard();
      }
      this.pushToast('Card deleted', 'info');
      await Promise.all([this.refreshOverview(false), this.refreshAttention()]);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to delete card'), 'bad');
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

  async replanCard(cardId: string): Promise<void> {
    try {
      await replanBoardCard(cardId);
      this.pushToast('Sent back for replan', 'info');
      await this.afterBoardAction(cardId);
    } catch (err) {
      this.pushToast(this.formatError(err, 'Failed to replan card'), 'bad');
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
        this.chatTurns = data.turns;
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
      this.pinChatToLatest();
      this.navigate('chat');
    }
  }

  saveChatScroll(scrollTop: number, scrollHeight: number, clientHeight: number): void {
    this.chatScrollMemory = captureChatScroll(scrollTop, scrollHeight, clientHeight);
  }

  pinChatToLatest(): void {
    this.chatScrollMemory = { ...DEFAULT_CHAT_SCROLL_MEMORY };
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

  async submitChatMessage(
    text: string,
    mode: 'prompt' | 'steer' | 'follow_up' = 'prompt',
  ): Promise<boolean> {
    this.pinChatToLatest();
    const trimmed = text.trim();
    const attachments = this.pendingAttachments.slice();
    const attachmentIds = attachments.map((a) => a.id);
    const informId = this.replyInform?.inform_id ?? null;

    if (!trimmed && !attachmentIds.length && !informId) return false;

    this.pendingAttachments = [];
    const savedInform = this.replyInform;
    this.replyInform = null;

    const optimisticTurn: ChatTurn = {
      id: null,
      role: 'principal',
      source_channel: 'ui',
      content: trimmed || (informId ? `[Reply to ${informId}]` : ''),
      created_at: new Date().toISOString(),
      attachments,
      optimistic: true,
    };
    this.chatTurns = [...this.chatTurns, optimisticTurn];
    this.chatStreamStatus = 'Sending…';
    this.chatStreamTone = 'active';

    try {
      const res = await sendChatTurn({
        text: trimmed,
        attachment_ids: attachmentIds,
        inform_id: informId,
        mode,
      });

      // Reconcile optimistic principal turn ID
      if (typeof res.turn_id === 'number') {
        const idx = this.chatTurns.indexOf(optimisticTurn);
        if (idx >= 0) {
          const next = this.chatTurns.slice();
          next[idx] = { ...optimisticTurn, id: res.turn_id, optimistic: false };
          this.chatTurns = next;
        }
      }

      // If SSE didn't already append assistant turn, append it now
      if (
        typeof res.assistant_turn_id === 'number' &&
        !this.chatTurns.some((t) => t.id === res.assistant_turn_id)
      ) {
        this.chatTurns = [
          ...this.chatTurns,
          {
            id: res.assistant_turn_id,
            role: 'assistant',
            source_channel: res.source_channel ?? 'ui',
            content: res.reply ?? this.chatStreamingText,
            created_at: new Date().toISOString(),
            attachments: res.attachments ?? [],
          },
        ];
        this.chatStreamingText = '';
      }

      if (!this.chatStreamingText) {
        this.chatStreamStatus = 'Idle';
        this.chatStreamTone = 'idle';
      }
      return true;
    } catch (err) {
      this.chatTurns = this.chatTurns.filter((t) => t !== optimisticTurn);
      this.pendingAttachments = attachments;
      this.replyInform = savedInform;
      this.chatStreamStatus = 'Idle';
      this.chatStreamTone = 'idle';
      this.pushToast(this.formatError(err, 'Failed to send chat message'), 'bad');
      return false;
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

  // Mood Review actions & live sync
  private handleMoodSseRaw(raw: unknown): void {
    let payload: Record<string, unknown> = {};
    if (typeof raw === 'string' && raw.trim()) {
      try {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === 'object') {
          payload = parsed as Record<string, unknown>;
        }
      } catch {
        payload = {};
      }
    }
    this.handleMoodSsePayload(payload);
  }

  handleMoodSsePayload(payload: Record<string, unknown>): void {
    if (typeof payload.ts === 'string') {
      this.lastEventTs = payload.ts;
    }
    this.sseStatus = 'live';
    this.debounceTask('overview', 150, () => this.refreshOverview(false));
    if (
      this.moodState !== null ||
      this.activeView === 'mood' ||
      this.activeView === 'attention'
    ) {
      this.debounceTask('mood', 120, () => this.refreshMood({ silent: true }));
    }
  }

  selectMoodKind(kind: MoodReviewKind): void {
    this.moodSelectedKind = kind;
    this.moodKindExplicit = true;
  }

  openMoodForm(kind?: MoodReviewKind): void {
    if (kind) {
      this.selectMoodKind(kind);
    }
    this.navigate('mood', kind ? { kind } : undefined);
  }

  dismissMoodLastSubmit(): void {
    this.moodLastSubmit = null;
  }

  private syncOverviewMoodCounts(): void {
    if (!this.overview || !this.moodState) return;
    const activeEntries = Object.values(this.moodState.active_reviews ?? {}).filter(
      (r) => r.status === 'active',
    );
    const activeKinds = activeEntries.map((r) => r.kind);
    this.overview = {
      ...this.overview,
      mood: {
        enabled: this.moodState.enabled,
        active_count: activeEntries.length,
        active_kinds: activeKinds,
      },
    };
  }

  private applyMoodReviewSnapshot(review: MoodReviewResponse): void {
    if (!this.moodState) return;
    const nextActive = { ...(this.moodState.active_reviews ?? {}) };
    if (review.status === 'active') {
      nextActive[review.kind] = review;
    } else {
      delete nextActive[review.kind];
    }
    this.moodState = {
      ...this.moodState,
      active_reviews: nextActive,
    };
    this.moodLastSyncedAt = new Date().toISOString();
    this.syncOverviewMoodCounts();
  }

  async refreshMood(opts?: { silent?: boolean }): Promise<void> {
    if (!opts?.silent) {
      this.moodLoading = true;
    }
    this.moodError = null;
    try {
      const next = await fetchMoodState();
      this.moodState = next;
      this.moodLastSyncedAt = new Date().toISOString();
      this.syncOverviewMoodCounts();
      if (!this.moodKindExplicit) {
        const hasEvening = Boolean(next.active_reviews?.evening);
        const hasMorning = Boolean(next.active_reviews?.morning);
        if (hasEvening && !hasMorning) {
          this.moodSelectedKind = 'evening';
        } else if (hasMorning && !hasEvening) {
          this.moodSelectedKind = 'morning';
        }
      }
    } catch (err) {
      if (!(err instanceof AuthRequiredError)) {
        const msg = this.formatError(err, 'Failed to load Mood Review state');
        this.moodError = msg;
        if (!opts?.silent) {
          this.pushToast(msg, 'bad');
        }
      }
    } finally {
      if (!opts?.silent) {
        this.moodLoading = false;
      }
    }
  }

  async startMood(
    kind: MoodReviewKind,
    opts?: { notifySignal?: boolean; silent?: boolean },
  ): Promise<MoodReviewResponse | null> {
    const existing = this.moodState?.active_reviews?.[kind];
    if (existing && existing.status === 'active') {
      return existing;
    }
    const inflight = this.moodStartInflight.get(kind);
    if (inflight) {
      return inflight;
    }

    const promise = (async (): Promise<MoodReviewResponse | null> => {
      this.moodSaving = true;
      try {
        const review = await startMoodReview({
          kind,
          notify_signal: opts?.notifySignal ?? false,
          source: 'ui',
        });
        if (!this.moodState) {
          await this.refreshMood({ silent: true });
        } else {
          this.applyMoodReviewSnapshot(review);
        }
        return review;
      } catch (err) {
        if (!(err instanceof AuthRequiredError)) {
          this.pushToast(this.formatError(err, `Failed to start ${kind} review`), 'bad');
        }
        return null;
      } finally {
        this.moodSaving = false;
        this.moodStartInflight.delete(kind);
      }
    })();

    this.moodStartInflight.set(kind, promise);
    return promise;
  }

  async patchMood(kind: MoodReviewKind, patch: MoodPatchRequest): Promise<MoodReviewResponse | null> {
    const active = await this.startMood(kind, { notifySignal: false, silent: true });
    if (!active) return null;
    this.moodSaving = true;
    try {
      const updated = await patchMoodReview(active.id, patch);
      this.applyMoodReviewSnapshot(updated);
      return updated;
    } catch (err) {
      if (!(err instanceof AuthRequiredError)) {
        this.pushToast(this.formatError(err, 'Failed to sync mood update'), 'bad');
      }
      return null;
    } finally {
      this.moodSaving = false;
    }
  }

  async toggleMoodRating(
    kind: MoodReviewKind,
    code: string,
    value: MoodAnswerValue,
  ): Promise<void> {
    if ((value as unknown) === 0) return;
    const current = this.moodState?.active_reviews?.[kind]?.answers?.[code] ?? null;
    const next: MoodAnswerValue | null = current === value ? null : value;
    await this.patchMood(kind, { answers: { [code]: next } });
  }

  async toggleMoodHabit(kind: MoodReviewKind, habit: MoodHabitCode): Promise<void> {
    const current = this.moodState?.active_reviews?.[kind]?.habits ?? [];
    const next = current.includes(habit)
      ? current.filter((h) => h !== habit)
      : [...current, habit];
    await this.patchMood(kind, { habits: next });
  }

  async saveMoodNote(kind: MoodReviewKind, code: string, note: string): Promise<void> {
    const trimmed = note.replace(/\0/g, '').trim();
    await this.patchMood(kind, { notes: { [code]: trimmed || null } });
  }

  async saveMoodSessionNote(kind: MoodReviewKind, sessionNote: string): Promise<void> {
    const trimmed = sessionNote.replace(/\0/g, '').trim();
    await this.patchMood(kind, { session_note: trimmed });
  }

  async submitMood(kind: MoodReviewKind): Promise<MoodSubmitResponse | null> {
    const active = this.moodState?.active_reviews?.[kind];
    if (!active) return null;
    this.moodSubmitting = true;
    try {
      const res = await submitMoodReview(active.id);
      this.moodLastSubmit = res;
      this.pushToast(`${kind === 'evening' ? 'Evening' : 'Morning'} review saved`, 'ok');
      await Promise.all([this.refreshMood({ silent: true }), this.refreshOverview(false)]);
      return res;
    } catch (err) {
      if (!(err instanceof AuthRequiredError)) {
        this.pushToast(this.formatError(err, 'Failed to save mood review'), 'bad');
      }
      return null;
    } finally {
      this.moodSubmitting = false;
    }
  }

  async cancelMood(kind: MoodReviewKind): Promise<boolean> {
    const active = this.moodState?.active_reviews?.[kind];
    if (!active) return false;
    this.moodSubmitting = true;
    try {
      await cancelMoodReview(active.id);
      this.pushToast(`${kind === 'evening' ? 'Evening' : 'Morning'} review cancelled`, 'info');
      await Promise.all([this.refreshMood({ silent: true }), this.refreshOverview(false)]);
      return true;
    } catch (err) {
      if (!(err instanceof AuthRequiredError)) {
        this.pushToast(this.formatError(err, 'Failed to cancel mood review'), 'bad');
      }
      return false;
    } finally {
      this.moodSubmitting = false;
    }
  }
}

export const appStore = new AppStore();
