import type {
  ApprovalPlanResponse,
  AttentionQueueResponse,
  BioFeedbackCheckinResponse,
  BioFeedbackLogRequest,
  BioFeedbackLogResponse,
  BioFeedbackUiSnapshotResponse,
  BoardArtifactContentResponse,
  BoardArtifactsResponse,
  BoardCard,
  BoardCardDetailResponse,
  BoardCardPatchRequest,
  BoardMergeResponse,
  BoardParkReason,
  BoardPlanResponse,
  BoardPrivacyScope,
  BoardReplanMode,
  BoardRevisionKind,
  BoardRiskLevel,
  BoardRunResponse,
  BoardStageRoutes,
  BoardVerifyAllResponse,
  BoardVerifyApplicableResponse,
  CallTreeApiResponse,
  ChatCommandsResponse,
  ChatSettingsResponse,
  ChatSourceChannel,
  ChatTurnPostResponse,
  ChatTurnsResponse,
  DeviceActionRequest,
  DeviceActionResponse,
  GatewayLiveRosterResponse,
  HostMediaAction,
  HostMediaControlResponse,
  LiveCallSnapshot,
  OverviewResponse,
  PimUiSnapshotResponse,
  RoutingMode,
  SessionAbortResponse,
  SessionLiveDaguResponse,
  SessionLiveRpcResponse,
  SessionSteerRequest,
  SessionSteerResponse,
  TelemetryRoiResponse,
  TelemetrySummaryRange,
  TelemetrySummaryResponse,
  TurnRouterRequestsResponse,
  UiCaptureResponse,
  UiPreferencesPatch,
  UiPreferencesResponse,
  UiSessionResponse,
  ValidityCalibrationResponse,
  WeeklyRollupsResponse,
} from './types';
import { buildLoginRedirectUrl } from './router';

export class ApiError extends Error {
  readonly status: number;
  readonly body: unknown;

  constructor(message: string, status: number, body?: unknown) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.body = body;
  }
}

export class AuthRequiredError extends ApiError {
  constructor(message = 'UI authentication required') {
    super(message, 401);
    this.name = 'AuthRequiredError';
  }
}

const MUTATING_METHODS = new Set(['POST', 'PATCH', 'PUT', 'DELETE']);

let inMemoryCsrfToken = '';

export function setCsrfToken(token: string): void {
  inMemoryCsrfToken = token.trim();
}

export function getCsrfToken(): string {
  return inMemoryCsrfToken;
}

export function clearCsrfToken(): void {
  inMemoryCsrfToken = '';
}

export function redirectToLogin(): void {
  if (typeof window !== 'undefined' && window.location) {
    const url = buildLoginRedirectUrl(window.location.pathname, window.location.hash);
    window.location.assign(url);
  }
}

export interface ApiFetchOptions {
  method?: 'GET' | 'POST' | 'PATCH' | 'PUT' | 'DELETE';
  body?: unknown;
  formData?: FormData;
  redirectOn401?: boolean;
  fetchImpl?: typeof fetch;
  signal?: AbortSignal;
}

export async function apiFetch<T>(path: string, opts: ApiFetchOptions = {}): Promise<T> {
  const method = (opts.method ?? 'GET').toUpperCase();
  const headers: Record<string, string> = {};
  const isMutating = MUTATING_METHODS.has(method);

  if (isMutating) {
    if (inMemoryCsrfToken) {
      headers['X-CSRF-Token'] = inMemoryCsrfToken;
    }
  }

  let bodyPayload: BodyInit | undefined;
  if (opts.formData) {
    bodyPayload = opts.formData;
  } else if (opts.body !== undefined) {
    headers['Content-Type'] = 'application/json';
    bodyPayload = JSON.stringify(opts.body);
  }

  const doFetch = opts.fetchImpl ?? fetch;
  const resp = await doFetch(path, {
    method,
    credentials: 'include',
    cache: 'no-store',
    headers,
    body: bodyPayload,
    signal: opts.signal,
  });

  if (resp.status === 401) {
    clearCsrfToken();
    if (opts.redirectOn401 !== false) {
      redirectToLogin();
    }
    throw new AuthRequiredError();
  }

  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const msg =
      typeof (data as { error?: unknown })?.error === 'string'
        ? (data as { error: string }).error
        : `Request failed (HTTP ${resp.status})`;
    throw new ApiError(msg, resp.status, data);
  }

  return data as T;
}

export async function fetchSession(
  opts?: Pick<ApiFetchOptions, 'redirectOn401' | 'fetchImpl'>,
): Promise<UiSessionResponse> {
  const session = await apiFetch<UiSessionResponse>('/ui/session', {
    method: 'GET',
    redirectOn401: opts?.redirectOn401 ?? true,
    fetchImpl: opts?.fetchImpl,
  });
  if (session.csrf_token) {
    setCsrfToken(session.csrf_token);
  }
  return session;
}

export async function postLogout(): Promise<{ ok: boolean }> {
  const res = await apiFetch<{ ok: boolean }>('/ui/logout', { method: 'POST' });
  clearCsrfToken();
  return res;
}

export function fetchOverview(includeHost = true): Promise<OverviewResponse> {
  return apiFetch<OverviewResponse>(`/ui/overview?include_host=${includeHost ? '1' : '0'}`);
}

export function fetchAttention(includeInforms = false): Promise<AttentionQueueResponse> {
  const suffix = includeInforms ? '?include_informs=1' : '';
  return apiFetch<AttentionQueueResponse>(`/ui/attention${suffix}`);
}

export function fetchApprovalPlan(approvalId: string): Promise<ApprovalPlanResponse> {
  return apiFetch<ApprovalPlanResponse>(`/ui/approvals/${encodeURIComponent(approvalId)}/plan`);
}

export function postUiAction(payload: Record<string, unknown>): Promise<Record<string, unknown>> {
  return apiFetch<Record<string, unknown>>('/ui/actions', {
    method: 'POST',
    body: payload,
  });
}

export function setRoutingMode(
  mode: RoutingMode,
  durationSeconds?: number | null,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<Record<string, unknown>> {
  const body: Record<string, unknown> = { mode };
  if (durationSeconds !== undefined) {
    body.duration_seconds = durationSeconds;
  }
  return apiFetch<Record<string, unknown>>('/ui/presence/routing', {
    method: 'POST',
    body,
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function setManualDnd(
  enabled: boolean,
  durationSeconds?: number,
): Promise<Record<string, unknown>> {
  return setRoutingMode(enabled ? 'dnd' : 'auto', durationSeconds);
}

export function fetchTurnRouterRequests(
  callId: string,
  limit = 50,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<TurnRouterRequestsResponse> {
  return apiFetch<TurnRouterRequestsResponse>(
    `/ui/telemetry/turns/${encodeURIComponent(callId)}/requests?limit=${encodeURIComponent(String(limit))}`,
    {
      method: 'GET',
      fetchImpl: opts?.fetchImpl,
      redirectOn401: opts?.redirectOn401,
    },
  );
}

export function fetchSessionLiveDagu(
  dagName: string,
  runId: string,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<SessionLiveDaguResponse> {
  return apiFetch<SessionLiveDaguResponse>(
    `/ui/sessions/live/dagu/${encodeURIComponent(dagName)}/${encodeURIComponent(runId)}`,
    {
      method: 'GET',
      fetchImpl: opts?.fetchImpl,
      redirectOn401: opts?.redirectOn401,
    },
  );
}

export function fetchSessionLiveRpc(
  sessionName: string,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<SessionLiveRpcResponse> {
  return apiFetch<SessionLiveRpcResponse>(
    `/ui/sessions/live/rpc/${encodeURIComponent(sessionName)}`,
    {
      method: 'GET',
      fetchImpl: opts?.fetchImpl,
      redirectOn401: opts?.redirectOn401,
    },
  );
}

export function fetchSessionLiveGateway(
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401' | 'signal'>,
): Promise<GatewayLiveRosterResponse> {
  return apiFetch<GatewayLiveRosterResponse>('/ui/sessions/live/gateway', {
    method: 'GET',
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
    signal: opts?.signal,
  });
}

export function fetchSessionLiveCall(
  callId: string,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401' | 'signal'>,
): Promise<{
  call_id: string;
  live: LiveCallSnapshot | null;
  call_tree: CallTreeApiResponse | null;
  router_requests: TurnRouterRequestsResponse['requests'];
  router_available: boolean;
  router_error?: string | null;
  read_only: boolean;
}> {
  return apiFetch(`/ui/sessions/live/call/${encodeURIComponent(callId)}`, {
    method: 'GET',
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
    signal: opts?.signal,
  });
}

export function abortGatewayCall(
  callId: string,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<{ ok: boolean; call_id: string; aborted?: boolean; status?: string; error?: string }> {
  return apiFetch(`/ui/sessions/gateway/abort/${encodeURIComponent(callId)}`, {
    method: 'POST',
    body: {},
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function fetchUiPreferences(
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401' | 'signal'>,
): Promise<UiPreferencesResponse> {
  return apiFetch<UiPreferencesResponse>('/ui/preferences', {
    method: 'GET',
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
    signal: opts?.signal,
  });
}

export function patchUiPreferences(
  patch: UiPreferencesPatch,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<UiPreferencesResponse> {
  return apiFetch<UiPreferencesResponse>('/ui/preferences', {
    method: 'PATCH',
    body: patch,
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function fetchBoardCards(): Promise<{ cards: BoardCard[] }> {
  return apiFetch<{ cards: BoardCard[] }>('/ui/board/cards');
}

export function fetchBoardCardDetail(
  cardId: string,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401' | 'signal'>,
): Promise<BoardCardDetailResponse> {
  return apiFetch<BoardCardDetailResponse>(`/ui/board/cards/${encodeURIComponent(cardId)}`, {
    method: 'GET',
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
    signal: opts?.signal,
  });
}

export function createBoardCard(req: {
  title: string;
  description: string;
  privacy_scope: BoardPrivacyScope;
  status: 'ideas' | 'backlog';
  risk_level: BoardRiskLevel;
  priority?: number;
  repo_path?: string | null;
  stage_routes?: BoardStageRoutes;
}): Promise<{ ok: boolean; card: BoardCard }> {
  return apiFetch<{ ok: boolean; card: BoardCard }>('/ui/board/cards', {
    method: 'POST',
    body: req,
  });
}

export function patchBoardCard(
  cardId: string,
  req: BoardCardPatchRequest,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<{ ok: boolean; card: BoardCard }> {
  return apiFetch<{ ok: boolean; card: BoardCard }>(
    `/ui/board/cards/${encodeURIComponent(cardId)}`,
    { method: 'PATCH', body: req, fetchImpl: opts?.fetchImpl, redirectOn401: opts?.redirectOn401 },
  );
}

export function deleteBoardCard(cardId: string): Promise<{ ok: boolean; deleted: boolean }> {
  return apiFetch<{ ok: boolean; deleted: boolean }>(
    `/ui/board/cards/${encodeURIComponent(cardId)}`,
    { method: 'DELETE' },
  );
}

export function promoteBoardCard(
  cardId: string,
  req: {
    privacy_scope?: BoardPrivacyScope;
    stage_routes?: BoardStageRoutes;
    priority?: number;
    confirm_downgrade?: boolean;
  } = {},
): Promise<{ ok: boolean; card: BoardCard }> {
  return apiFetch<{ ok: boolean; card: BoardCard }>(
    `/ui/board/cards/${encodeURIComponent(cardId)}/promote`,
    { method: 'POST', body: req },
  );
}

export function approveBoardPlan(cardId: string): Promise<{ ok: boolean; card: BoardCard }> {
  return apiFetch<{ ok: boolean; card: BoardCard }>(
    `/ui/board/cards/${encodeURIComponent(cardId)}/approve-plan`,
    { method: 'POST', body: {} },
  );
}

export function shipBoardCard(cardId: string): Promise<{ ok: boolean; card: BoardCard }> {
  return apiFetch<{ ok: boolean; card: BoardCard }>(
    `/ui/board/cards/${encodeURIComponent(cardId)}/ship`,
    { method: 'POST', body: {} },
  );
}

export function requestBoardChanges(
  cardId: string,
  req: { kind: BoardRevisionKind; feedback: string; skip_replan?: boolean },
): Promise<{ ok: boolean; card: BoardCard }> {
  return apiFetch<{ ok: boolean; card: BoardCard }>(
    `/ui/board/cards/${encodeURIComponent(cardId)}/request-changes`,
    { method: 'POST', body: req },
  );
}

export function replanBoardCard(
  cardId: string,
  req: { mode?: BoardReplanMode; note?: string | null } = {},
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<{ ok: boolean; card: BoardCard }> {
  const body: Record<string, unknown> = { mode: req.mode ?? 'fresh' };
  const cleanedNote = typeof req.note === 'string' ? req.note.trim() : '';
  if (cleanedNote) {
    body.note = cleanedNote;
  }
  return apiFetch<{ ok: boolean; card: BoardCard }>(
    `/ui/board/cards/${encodeURIComponent(cardId)}/replan`,
    {
      method: 'POST',
      body,
      fetchImpl: opts?.fetchImpl,
      redirectOn401: opts?.redirectOn401,
    },
  );
}

export function verifyBoardCardApplicable(
  cardId: string,
  req: { force_llm?: boolean; dry_run?: boolean } = {},
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<BoardVerifyApplicableResponse> {
  return apiFetch<BoardVerifyApplicableResponse>(
    `/ui/board/cards/${encodeURIComponent(cardId)}/verify-applicable`,
    {
      method: 'POST',
      body: {
        force_llm: Boolean(req.force_llm),
        dry_run: Boolean(req.dry_run),
      },
      fetchImpl: opts?.fetchImpl,
      redirectOn401: opts?.redirectOn401,
    },
  );
}

export function verifyAllBoardCards(
  req: {
    statuses?: Array<'ideas' | 'backlog' | 'planned'>;
    privacy_scope?: BoardPrivacyScope | null;
    limit?: number;
    force_llm?: boolean;
    dry_run?: boolean;
  } = {},
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<BoardVerifyAllResponse> {
  const body: Record<string, unknown> = {
    statuses: req.statuses ?? ['ideas', 'backlog'],
    limit: req.limit ?? 100,
    force_llm: Boolean(req.force_llm),
    dry_run: Boolean(req.dry_run),
  };
  if (req.privacy_scope) {
    body.privacy_scope = req.privacy_scope;
  }
  return apiFetch<BoardVerifyAllResponse>('/ui/board/verify-all', {
    method: 'POST',
    body,
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function parkBoardCard(
  cardId: string,
  req: { reason: BoardParkReason; note?: string },
): Promise<{ ok: boolean; card: BoardCard }> {
  return apiFetch<{ ok: boolean; card: BoardCard }>(
    `/ui/board/cards/${encodeURIComponent(cardId)}/park`,
    { method: 'POST', body: req },
  );
}

export function resumeBoardCard(cardId: string): Promise<{ ok: boolean; card: BoardCard }> {
  return apiFetch<{ ok: boolean; card: BoardCard }>(
    `/ui/board/cards/${encodeURIComponent(cardId)}/resume`,
    { method: 'POST', body: {} },
  );
}

export function updateBoardPrivacyScope(
  cardId: string,
  req: {
    privacy_scope: BoardPrivacyScope;
    stage_routes?: BoardStageRoutes;
    confirm_downgrade?: boolean;
  },
): Promise<{ ok: boolean; card: BoardCard }> {
  return apiFetch<{ ok: boolean; card: BoardCard }>(
    `/ui/board/cards/${encodeURIComponent(cardId)}/privacy-scope`,
    { method: 'POST', body: req },
  );
}

export function reorderBoardCards(
  orderedIds: string[],
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<{ ok: boolean; cards: BoardCard[] }> {
  return apiFetch<{ ok: boolean; cards: BoardCard[] }>('/ui/board/reorder', {
    method: 'POST',
    body: { ordered_ids: orderedIds },
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function fetchValidityCalibration(): Promise<ValidityCalibrationResponse> {
  return apiFetch<ValidityCalibrationResponse>('/ui/board/validity-calibration');
}

export function boardEvidenceDiffUrl(cardId: string, packId: string): string {
  return `/ui/board/cards/${encodeURIComponent(cardId)}/evidence/${encodeURIComponent(packId)}/diff.html`;
}

export function fetchBoardCardPlan(
  cardId: string,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<BoardPlanResponse> {
  return apiFetch<BoardPlanResponse>(`/ui/board/cards/${encodeURIComponent(cardId)}/plan`, {
    method: 'GET',
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function fetchBoardCardArtifacts(
  cardId: string,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<BoardArtifactsResponse> {
  return apiFetch<BoardArtifactsResponse>(
    `/ui/board/cards/${encodeURIComponent(cardId)}/artifacts`,
    {
      method: 'GET',
      fetchImpl: opts?.fetchImpl,
      redirectOn401: opts?.redirectOn401,
    },
  );
}

export function fetchBoardCardArtifact(
  cardId: string,
  name: string,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<BoardArtifactContentResponse> {
  return apiFetch<BoardArtifactContentResponse>(
    `/ui/board/cards/${encodeURIComponent(cardId)}/artifacts/${encodeURIComponent(name)}`,
    {
      method: 'GET',
      fetchImpl: opts?.fetchImpl,
      redirectOn401: opts?.redirectOn401,
    },
  );
}

export function boardCardArtifactUrl(cardId: string, name: string): string {
  return `/ui/board/cards/${encodeURIComponent(cardId)}/artifacts/${encodeURIComponent(name)}`;
}

export function fetchBoardCardRun(
  cardId: string,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<BoardRunResponse> {
  return apiFetch<BoardRunResponse>(`/ui/board/cards/${encodeURIComponent(cardId)}/run`, {
    method: 'GET',
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function mergeBoardCard(
  targetId: string,
  sourceId: string,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'> & { swap?: boolean },
): Promise<BoardMergeResponse> {
  const body: Record<string, unknown> = { source_id: sourceId };
  if (opts?.swap) {
    body.swap = true;
  }
  return apiFetch<BoardMergeResponse>(
    `/ui/board/cards/${encodeURIComponent(targetId)}/merge`,
    {
      method: 'POST',
      body,
      fetchImpl: opts?.fetchImpl,
      redirectOn401: opts?.redirectOn401,
    },
  );
}

export function fetchChatCommands(
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<ChatCommandsResponse> {
  return apiFetch<ChatCommandsResponse>('/ui/chat/commands', {
    method: 'GET',
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function steerSession(
  req: SessionSteerRequest,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<SessionSteerResponse> {
  return apiFetch<SessionSteerResponse>('/ui/sessions/steer', {
    method: 'POST',
    body: {
      target: req.target,
      message: req.message,
      mode: req.mode,
    },
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function fetchChatTurns(opts?: {
  limit?: number;
  beforeId?: number | null;
}): Promise<ChatTurnsResponse> {
  const qs = new URLSearchParams();
  qs.set('limit', String(opts?.limit ?? 50));
  if (opts?.beforeId !== null && opts?.beforeId !== undefined) {
    qs.set('before_id', String(opts.beforeId));
  }
  return apiFetch<ChatTurnsResponse>(`/ui/chat/turns?${qs.toString()}`);
}

export function sendChatTurn(req: {
  text: string;
  attachment_ids?: string[];
  inform_id?: string | null;
  mode?: 'prompt' | 'steer' | 'follow_up';
  source_channel?: ChatSourceChannel;
}): Promise<ChatTurnPostResponse> {
  return apiFetch<ChatTurnPostResponse>('/ui/chat/turns', {
    method: 'POST',
    body: {
      text: req.text,
      attachment_ids: req.attachment_ids ?? [],
      source_channel: req.source_channel ?? 'webui',
      inform_id: req.inform_id ?? null,
      mode: req.mode ?? 'steer',
    },
  });
}

export function fetchChatSettings(
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<ChatSettingsResponse> {
  return apiFetch<ChatSettingsResponse>('/ui/chat/settings', {
    method: 'GET',
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function updateChatSettings(
  req: { friction_capture_enabled: boolean },
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<ChatSettingsResponse> {
  return apiFetch<ChatSettingsResponse>('/ui/chat/settings', {
    method: 'POST',
    body: req,
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function hostMediaControl(
  action: HostMediaAction,
  player?: string | null,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<HostMediaControlResponse> {
  const body: Record<string, unknown> = { action };
  if (player && player.trim()) {
    body.player = player.trim();
  }
  return apiFetch<HostMediaControlResponse>('/ui/host/media', {
    method: 'POST',
    body,
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function abortSession(
  target: string,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<SessionAbortResponse> {
  return apiFetch<SessionAbortResponse>('/ui/sessions/abort', {
    method: 'POST',
    body: { target },
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function fetchWeeklyRollups(
  weeks = 12,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<WeeklyRollupsResponse> {
  return apiFetch<WeeklyRollupsResponse>(
    `/ui/telemetry/weekly?weeks=${encodeURIComponent(String(weeks))}`,
    {
      method: 'GET',
      fetchImpl: opts?.fetchImpl,
      redirectOn401: opts?.redirectOn401,
    },
  );
}

export function uploadChatAttachment(
  file: File,
): Promise<{ ok: boolean; attachment: { id: string; filename?: string; mime_type?: string } }> {
  const fd = new FormData();
  fd.append('file', file);
  return apiFetch('/ui/chat/attachments', {
    method: 'POST',
    formData: fd,
  });
}

export function captureScreen(): Promise<UiCaptureResponse> {
  return apiFetch<UiCaptureResponse>('/ui/capture', {
    method: 'POST',
    body: {},
  });
}

export function fetchPim(): Promise<PimUiSnapshotResponse> {
  return apiFetch<PimUiSnapshotResponse>('/ui/pim');
}

export function fetchBioFeedback(
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<BioFeedbackUiSnapshotResponse> {
  return apiFetch<BioFeedbackUiSnapshotResponse>('/ui/biofeedback', {
    method: 'GET',
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function triggerBioFeedbackCheckin(
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<BioFeedbackCheckinResponse> {
  return apiFetch<BioFeedbackCheckinResponse>('/ui/biofeedback/checkin', {
    method: 'POST',
    body: {},
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function logBioFeedback(
  req: BioFeedbackLogRequest,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<BioFeedbackLogResponse> {
  return apiFetch<BioFeedbackLogResponse>('/ui/biofeedback/log', {
    method: 'POST',
    body: req,
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function fetchCallTree(
  callId: string,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'> & {
    maxDepth?: number;
    requestsLimit?: number;
  },
): Promise<CallTreeApiResponse> {
  const qs = new URLSearchParams();
  if (opts?.maxDepth !== undefined) qs.set('max_depth', String(opts.maxDepth));
  if (opts?.requestsLimit !== undefined) qs.set('requests_limit', String(opts.requestsLimit));
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return apiFetch<CallTreeApiResponse>(
    `/ui/telemetry/tree/${encodeURIComponent(callId)}${suffix}`,
    {
      method: 'GET',
      fetchImpl: opts?.fetchImpl,
      redirectOn401: opts?.redirectOn401,
    },
  );
}

export function fetchTelemetryRoi(
  range: TelemetrySummaryRange = '7d',
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<TelemetryRoiResponse> {
  return apiFetch<TelemetryRoiResponse>(
    `/ui/telemetry/roi?range=${encodeURIComponent(range)}`,
    {
      method: 'GET',
      fetchImpl: opts?.fetchImpl,
      redirectOn401: opts?.redirectOn401,
    },
  );
}

export function fetchTelemetrySummary(
  range: TelemetrySummaryRange = '7d',
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<TelemetrySummaryResponse> {
  return apiFetch<TelemetrySummaryResponse>(
    `/ui/telemetry/summary?range=${encodeURIComponent(range)}`,
    {
      method: 'GET',
      fetchImpl: opts?.fetchImpl,
      redirectOn401: opts?.redirectOn401,
    },
  );
}

export function sendDeviceAction(
  deviceId: string,
  req: DeviceActionRequest,
): Promise<DeviceActionResponse> {
  return apiFetch<DeviceActionResponse>(`/ui/devices/${encodeURIComponent(deviceId)}/action`, {
    method: 'POST',
    body: req,
  });
}
