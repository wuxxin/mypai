export type RouteView = 'attention' | 'board' | 'chat' | 'pim' | 'activity' | 'mood';

export type DrawerTab = 'sessions' | 'inference' | 'processes' | 'devices' | 'ops';

export type AttentionUrgency = 'low' | 'normal' | 'urgent';
export type AttentionItemKind = 'approval' | 'ask' | 'board_plan' | 'board_review' | 'inform';
export type CallState = 'idle' | 'ringing' | 'talking';

export interface UiSessionResponse {
  ok: boolean;
  username: string;
  csrf_token: string;
  auth_method: string;
  expires_at: string;
}

export interface UiCaptureResponse {
  ok: boolean;
  attachment_id: string;
  filename: string | null;
  mime_type: string;
  size_bytes: number | null;
}

export type DeviceActionKind =
  | 'ping'
  | 'ring'
  | 'share_url'
  | 'share_text'
  | 'share_file'
  | 'media_pause';

export interface DeviceActionRequest {
  action: DeviceActionKind;
  url?: string;
  text?: string;
  file_path?: string;
  attachment_id?: string;
}

export interface DeviceActionResponse {
  ok: boolean;
  device_id: string;
  action: DeviceActionKind;
  detail: string;
}

export interface UiAction {
  id: string;
  label: string;
  style?: 'default' | 'primary' | 'ok' | 'warn' | 'danger';
}

export interface KvRow {
  key: string;
  value: string;
}

export interface ChoiceOption {
  value: string;
  label: string;
}

export type UiComponent =
  | { type: 'card'; title?: string | null; subtitle?: string | null; children: UiComponent[] }
  | { type: 'section'; title?: string | null; children: UiComponent[] }
  | {
      type: 'text';
      text: string;
      tone?: 'default' | 'muted' | 'accent' | 'ok' | 'warn' | 'bad';
      monospace?: boolean;
    }
  | {
      type: 'badge';
      label: string;
      tone?: 'default' | 'accent' | 'ok' | 'warn' | 'bad';
    }
  | { type: 'kv_table'; rows: Array<KvRow | [string, string]> }
  | { type: 'list'; items: string[]; ordered?: boolean }
  | {
      type: 'choice_group';
      id: string;
      label: string;
      options: Array<ChoiceOption | string>;
      multiple?: boolean;
      required?: boolean;
      default?: string | string[] | null;
    }
  | {
      type: 'text_input';
      id: string;
      label: string;
      placeholder?: string | null;
      multiline?: boolean;
      required?: boolean;
      default?: string;
    }
  | {
      type: 'toggle';
      id: string;
      label: string;
      description?: string | null;
      default?: boolean;
    }
  | { type: 'action_bar'; actions: UiAction[] }
  | { type: 'divider' };

export interface UiSurface {
  version: 'a2ui/0.8';
  surface_id: string;
  title?: string | null;
  components: UiComponent[];
  actions: UiAction[];
}

export interface AttentionItem {
  id: string;
  short_id: string;
  kind: AttentionItemKind;
  urgency: AttentionUrgency;
  title: string;
  summary: string;
  source: string;
  status: string;
  risk: 'normal' | 'high' | null;
  created_at: string | null;
  expires_at: string | null;
  tool_call_id: string | null;
  parent_tool_call_id: string | null;
  plan_file_path: string | null;
  options: string[];
  allow_multiple: boolean;
  free_text: boolean;
  metadata: Record<string, unknown>;
}

export interface AttentionQueueResponse {
  count: number;
  urgent_count: number;
  normal_count: number;
  low_count: number;
  items: AttentionItem[];
}

export interface ApprovalPlanResponse {
  id: string;
  short_id: string;
  plan_file_path: string;
  content: string;
  truncated: boolean;
  content_type: string;
}

export type BoardLane = 'LOCAL' | 'CLOUD';
export type BoardRunner = 'lifeos-local' | 'omp-cloud' | 'agy';
export type BoardPrivacyScope = 'non_private' | 'private_required';
export type BoardRevisionKind = 'adjust' | 'extend' | 'replan';
export type ValidityVerdict = 'approve' | 'needs_principal' | 'revise';
export type ValidityConfidence = 'high' | 'medium' | 'low';
export type BoardPrincipalOutcome = 'shipped' | 'adjusted' | 'extended' | 'replanned' | 'parked';
export type BoardRiskLevel = 'low' | 'high';
export type BoardParkReason = 'someday' | 'blocked' | 'paused-in-review';
export type BoardStage = 'intake' | 'plan' | 'build' | 'verify' | 'ship';
export type BoardErrorClass =
  | 'infra_unavailable'
  | 'timeout'
  | 'build_error'
  | 'verify_error'
  | 'policy_violation'
  | 'unknown';
export type BoardMergeLane = 'ideas' | 'blocked' | 'someday';

export interface StageRouteSpec {
  lane: BoardLane;
  runner: BoardRunner;
}

export interface BoardStageRoutes {
  intake: StageRouteSpec;
  plan: StageRouteSpec;
  build: StageRouteSpec;
  verify: StageRouteSpec;
  ship: StageRouteSpec;
}

export interface BoardRevisionEntry {
  revision_no: number;
  kind: BoardRevisionKind;
  feedback: string;
  target_stage: 'plan' | 'build';
  requested_by: string;
  base_commit_sha: string | null;
  created_at: string;
}

export interface ValidityGateResult {
  verdict: ValidityVerdict;
  confidence: ValidityConfidence;
  reasoning: string;
  checks: string[];
  model: string;
  duration_ms: number;
  shadow_mode: boolean;
  auto_approved: boolean;
}

export interface BoardCard {
  id: string;
  short_id: string;
  idempotency_key: string | null;
  title: string;
  description: string;
  source: string;
  privacy_scope: BoardPrivacyScope;
  stage_routes: BoardStageRoutes;
  status: string;
  park_reason: BoardParkReason | null;
  resume_status: string | null;
  priority: number;
  risk_level: BoardRiskLevel;
  repo_path: string | null;
  plan_id: string | null;
  plan_short_id: string | null;
  plan_approved: boolean;
  needs_plan_approval: boolean;
  worktree_path: string | null;
  branch_name: string | null;
  base_commit_sha: string | null;
  build_commit_sha: string | null;
  latest_evidence_id: string | null;
  latest_evidence_short_id: string | null;
  approval_id: string | null;
  approval_short_id: string | null;
  active_dagu_run_id: string | null;
  active_dagu_dag: string | null;
  attempt_count: number;
  infra_retry_count?: number;
  backoff_until?: string | null;
  stage_started_at?: string | null;
  dagu_pipeline_run_id?: string | null;
  dagu_hitl_step?: string | null;
  dagu_hitl_attempt_id?: string | null;
  merged_from_ids?: string[];
  revision_count: number;
  revisions_json: BoardRevisionEntry[];
  last_error: string | null;
  error_class?: BoardErrorClass | null;
  error_detail?: string;
  metadata: Record<string, unknown>;
  created_at: string | null;
  updated_at: string | null;
}

export interface BoardEvidencePack {
  id: string;
  short_id: string;
  card_id: string;
  card_short_id: string;
  attempt_no: number;
  dagu_run_id: string;
  plan_id: string;
  plan_short_id: string;
  build_commit_sha: string | null;
  goal_status: 'pass' | 'partial' | 'fail';
  test_status: 'pass' | 'fail' | 'none';
  artifact_dir: string;
  summary_json: Record<string, unknown>;
  ui_surface: UiSurface | null;
  validity_json: ValidityGateResult | null;
  principal_outcome: BoardPrincipalOutcome | null;
  principal_decided_at: string | null;
  created_at: string | null;
}

export interface BoardEvent {
  id: number;
  card_id: string;
  actor: string;
  event_type: string;
  stage?: string | null;
  error_class?: BoardErrorClass | null;
  payload: Record<string, unknown>;
  created_at: string | null;
}

export interface BoardCardDetailResponse {
  card: BoardCard;
  evidence_packs: BoardEvidencePack[];
  events: BoardEvent[];
}

export interface BoardCardPatchRequest {
  title?: string;
  description?: string;
  priority?: number;
  risk_level?: BoardRiskLevel;
  repo_path?: string | null;
}

export interface BoardPlanResponse {
  card_id?: string;
  short_id?: string;
  plan_id: string | null;
  plan_short_id?: string | null;
  plan_path: string | null;
  plan_summary?: string | null;
  plan: Record<string, unknown> | null;
  truncated?: boolean;
}

export interface BoardArtifactItem {
  name: string;
  kind?: string | null;
  size_bytes?: number | null;
  content_type?: string | null;
  modified_at?: string | null;
  path?: string | null;
}

export interface BoardArtifactsResponse {
  artifacts: BoardArtifactItem[];
  count?: number;
}

export interface BoardArtifactContentResponse {
  name: string;
  kind?: string | null;
  content: string;
  content_type?: string | null;
  size_bytes?: number | null;
  truncated?: boolean;
  download_url?: string | null;
}

export interface BoardRunStep {
  name: string;
  status: string;
  started_at?: string | null;
  finished_at?: string | null;
  stdout_tail?: string | null;
  stderr_tail?: string | null;
  exit_code?: number | null;
}

export interface BoardRunResponse {
  card_id?: string;
  dag_name: string | null;
  run_id: string | null;
  status: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  steps: BoardRunStep[];
  dagu_url?: string | null;
  error?: string | null;
}

export interface BoardMergeResponse {
  ok: boolean;
  card: BoardCard;
  merged_source_id?: string;
}

export interface ValidityCalibrationTotals {
  evaluated: number;
  decided: number;
  undecided: number;
  auto_approved: number;
}

export interface ValidityCalibrationLowRiskStats {
  total: number;
  shipped: number;
  overridden: number;
  precision: number | null;
}

export interface ValidityCalibrationEntry {
  pack_id: string;
  pack_short_id: string;
  card_id: string;
  card_short_id: string;
  title: string;
  risk_level: BoardRiskLevel;
  verdict: ValidityVerdict;
  confidence: ValidityConfidence;
  shadow_mode: boolean;
  auto_approved: boolean;
  principal_outcome: BoardPrincipalOutcome | null;
  created_at: string | null;
  decided_at: string | null;
}

export interface ValidityCalibrationResponse {
  auto_approve_low_risk: boolean;
  totals: ValidityCalibrationTotals;
  matrix: Record<string, Record<string, number>>;
  low_risk_approve: ValidityCalibrationLowRiskStats;
  recent: ValidityCalibrationEntry[];
}

export interface AttachmentRecord {
  id: string;
  filename?: string | null;
  mime_type?: string | null;
  size_bytes?: number | null;
  is_image?: boolean;
  file_path?: string | null;
}

export interface ChatTurn {
  id: number | null;
  role: 'principal' | 'assistant' | 'system' | string;
  source_channel: string;
  content: string;
  created_at: string | null;
  attachments: Array<AttachmentRecord | string>;
  optimistic?: boolean;
  streaming?: boolean;
}

export interface ChatTurnsResponse {
  turns: ChatTurn[];
  has_more: boolean;
  next_before_id: number | null;
}

export interface ChatTurnPostResponse {
  ok: boolean;
  turn_id?: number | null;
  assistant_turn_id?: number | null;
  reply?: string;
  session_id?: string | null;
  source_channel?: string;
  attachments?: Array<AttachmentRecord | string>;
}

export interface PimCalendarEvent {
  title?: string;
  summary?: string;
  start?: string | null;
  end?: string | null;
  all_day?: boolean;
  calendar?: string | null;
  location?: string | null;
  status?: string | null;
}

export interface PimMailEnvelope {
  id?: string | number;
  subject?: string;
  from?: string;
  sender?: string;
  date?: string | null;
  received_at?: string | null;
  unread?: boolean;
  seen?: boolean;
  folder?: string | null;
  mailbox?: string | null;
}

export interface PimUiSnapshotResponse {
  configured: boolean;
  stale: boolean;
  generated_at: string | null;
  in_meeting: boolean;
  active_event: PimCalendarEvent | null;
  next_event: PimCalendarEvent | null;
  next_event_in_minutes: number | null;
  calendar: {
    configured?: boolean;
    today: PimCalendarEvent[];
    upcoming: PimCalendarEvent[];
  };
  mail: {
    configured?: boolean;
    unread_count: number;
    envelopes: PimMailEnvelope[];
  };
  contacts: {
    configured?: boolean;
    count: number;
  };
  errors: Record<string, string>;
}

export interface InformItem {
  id: string;
  title?: string | null;
  body: string;
  fields?: Array<[string, string]> | Record<string, string>;
  tier: 'work_complete' | 'alert' | 'info' | string;
  urgency?: AttentionUrgency;
  source?: string;
  interaction_mode?: 'none' | 'confirm' | 'reactions' | string;
  reaction_actions?: Record<string, unknown>;
  reacted_emoji?: string | null;
  reactions?: Array<{ emoji: string; channel?: string; at?: string }>;
  attachments?: Array<AttachmentRecord | string>;
  attachment_records?: AttachmentRecord[];
  ui_surface?: UiSurface | null;
  delivery_status?: string;
  read_at?: string | null;
  created_at?: string | null;
  metadata?: Record<string, unknown>;
}

export interface GatewayAuditEvent {
  id?: number;
  event_kind?: string;
  source?: string;
  channel?: string;
  summary?: string;
  payload?: Record<string, unknown>;
  created_at?: string | null;
  type?: string | null;
  llm?: string | null;
  session_id?: string | null;
  session_title?: string | null;
}

export interface PresenceSnapshot {
  preferred_channel?: string;
  last_interaction_channel?: string;
  desktop_bridge_connected?: boolean;
  desktop_active?: boolean;
  desktop_available?: boolean;
  desktop_locked?: boolean;
  desktop_dnd?: boolean;
  manual_dnd?: boolean;
  manual_dnd_until?: string | null;
  burst_dnd?: boolean;
  in_silent_hours?: boolean;
  in_meeting?: boolean;
  messenger_silent?: boolean;
  mobile_available?: boolean;
  mobile_connected_count?: number;
  available?: boolean;
  connected_count?: number;
  lan_reachable?: boolean;
  device_id?: string | null;
  device_name?: string | null;
  battery_level?: number | null;
  battery_charging?: boolean | null;
  phone_call_active?: boolean;
  call_state?: CallState;
  call_id?: string | null;
  inform_target?: string;
  interactive_target?: string;
  status_pad_enabled?: boolean;
}

export interface MobileDevice {
  id: string;
  name: string;
  type: string;
  connected: boolean;
  reachable: boolean;
  paired: boolean;
  battery_level?: number | null;
  battery_charging?: boolean | null;
  call_state?: CallState;
  phone_call_active?: boolean;
}

export interface MobileDevicesSnapshot {
  ok: boolean;
  available: boolean;
  collected_at?: string;
  count: number;
  connected_count: number;
  devices: MobileDevice[];
  error?: string | null;
}

export interface AgentSession {
  id: string;
  pid: number | null;
  source: string;
  type: string;
  kind?: string;
  caller_type?: string;
  llm: string | null;
  created_at: string | null;
  title: string;
  session_id: string | null;
  session_title: string | null;
  status: string;
  busy: boolean;
  cwd: string | null;
  owner: string;
  peers_role: string | null;
  approver: string | null;
  turn_count: number | null;
  idle_remaining_s: number | null;
  start: string | null;
}

export interface NormalizedTurn {
  kind: 'rpc' | 'oneoff';
  call_id: string;
  short_id: string;
  parent_call_id: string | null;
  runner: string;
  lane: string | null;
  source: string;
  caller_type: string | null;
  client_id: string | null;
  model: string;
  session_id: string | null;
  session_name: string | null;
  status: string;
  input_tokens: number | null;
  cached_input_tokens: number | null;
  output_tokens: number | null;
  tool_calls: number | null;
  duration_ms: number | null;
  error_summary: string | null;
  started_at: string | null;
}

export interface GpuTelemetry {
  card?: string;
  name?: string;
  role?: string;
  vram_used_mib?: number | null;
  vram_total_mib?: number | null;
  vram_used_bytes?: number | null;
  vram_total_bytes?: number | null;
  gpu_busy_percent?: number | null;
  temp_edge_c?: number | null;
  temp_junction_c?: number | null;
  vendor_id?: string | null;
  device_id?: string | null;
}

export interface InferenceBackendInfo {
  role: string;
  status: string;
  enabled: boolean;
  online: boolean;
  port: number | null;
  alias: string | null;
  active_calls: number;
  calls_24h: number;
  tokens_24h: number;
}

export interface InferenceRouterSnapshot {
  ok: boolean;
  skipped?: boolean;
  status: string;
  degraded: boolean;
  latency_ms: number | null;
  ui_url: string;
  base_url: string;
  backends: InferenceBackendInfo[];
  slots: { available: boolean; active: number; total: number } | null;
  models: Array<{ id: string; owned_by?: string; object?: string }>;
  usage_24h: {
    calls: number;
    calls_active: number;
    input_tokens: number;
    cached_input_tokens: number;
    output_tokens: number;
    total_tokens: number;
    cache_pct: number;
    total_duration_s: number;
    estimated_cost_usd: number;
    errors: number;
  } | null;
}

export interface S3HookInfo {
  installed?: boolean;
  executable?: boolean;
  freeze_dropin_ok?: boolean;
  freeze_dropin_ok_count?: number;
  freeze_dropin_checked?: number;
  script_path?: string;
  marker_dir?: string;
  marker_present?: boolean;
  last_reclaim_ts?: string | null;
}

export interface SystemdUnit {
  id?: string;
  name?: string;
  active_state?: string;
  sub_state?: string;
  main_pid?: number | null;
  memory_mib?: number | null;
  next_elapse?: string | null;
  slice?: string | null;
  _kind?: string;
}

export interface UnitsGroup {
  ok?: boolean;
  error?: string;
  summary?: {
    active_services?: number;
    active?: number;
    total_services?: number;
    total_memory_mib?: number;
  };
  targets?: SystemdUnit[];
  services?: SystemdUnit[];
  timers?: SystemdUnit[];
  slices?: SystemdUnit[];
}

export interface ProcNode {
  pid: number;
  comm?: string;
  cmdline?: string;
  rss_mib?: number;
  unit?: string;
  children?: ProcNode[];
}

export interface ProcsGroup {
  ok?: boolean;
  error?: string;
  slice?: string;
  summary?: {
    total_processes?: number;
    process_count?: number;
    unit_count?: number;
    total_rss_mib?: number;
  };
  by_unit?: Record<string, { count: number; rss_mib: number }>;
  tree?: ProcNode[] | Record<string, ProcNode[]>;
}

export interface OpenRequestItem {
  id: string;
  kind: string;
  status: string;
  risk: 'normal' | 'high';
  urgency: AttentionUrgency;
  source: string;
  title: string;
  summary: string;
  options?: string[];
  allow_multiple?: boolean;
  tool_call_id?: string | null;
  parent_tool_call_id?: string | null;
  plan_file_path?: string | null;
  ui_surface?: UiSurface | null;
  created_at?: string | null;
  expires_at?: string | null;
}

export interface DecisionAuditEntry {
  id: string;
  kind: string;
  origin_type: string;
  source: string;
  risk_level: string;
  policy_mode: string;
  judge_name?: string | null;
  decision: string;
  confidence?: string | null;
  reason: string;
  cited_rule?: string | null;
  checks?: string[];
  auto_resolved: boolean;
  target_entity_id?: string | null;
  duration_ms?: number | null;
  created_at?: string | null;
}

export interface HistoryItem {
  id: string;
  kind: string;
  status: string;
  risk?: string;
  source?: string;
  title: string;
  resolved_by?: string | null;
  resolved_at?: string | null;
  note?: string | null;
  delegated_to?: string | null;
  delegation_verdict?: Record<string, unknown> | null;
}

export interface ActiveRunsSummary {
  active_sessions: number;
  busy_sessions: number;
  running_turns: number;
  active_board_cards: number;
  total_running: number;
}

export interface OverviewResponse {
  generated_at: string;
  last_event_ts: string | null;
  include_host: boolean;
  active_runs?: ActiveRunsSummary;
  status_summary: {
    running: number;
    running_workflows: number;
    idle: number;
    unread_informs: number;
    open_approvals: number;
    open_asks: number;
  };
  status_ribbon: string;
  counts: Record<string, number>;
  board: {
    cards: BoardCard[];
    counts: Record<string, number>;
    wip: Record<string, number>;
    attention_count: number;
    in_flight_count: number;
    active_count: number;
  };
  chat: Record<string, unknown>;
  daemons: {
    gateway: { ok: boolean; db: boolean; sse_connected: boolean; uptime_s: number; url: string };
    local_router: {
      ok: boolean;
      skipped?: boolean;
      models?: number | null;
      latency_ms?: number | null;
      url: string;
    };
    dagu: {
      ok: boolean;
      skipped?: boolean;
      active_runs?: number;
      latency_ms?: number | null;
      url: string;
      proxy_url: string;
    };
    pulse: { ok: boolean; skipped?: boolean; latency_ms?: number | null; url: string };
    syncthing: { ok: boolean; skipped?: boolean; latency_ms?: number | null; url: string };
  };
  inference: {
    ok: boolean;
    skipped?: boolean;
    latency_ms: number | null;
    count: number | null;
    models: Array<{ id: string; owned_by?: string; object?: string }>;
    ui_url: string;
    base_url: string;
  };
  host: {
    mypai: UnitsGroup | null;
    local_inference: UnitsGroup | null;
    procs: ProcsGroup | null;
    local_inference_procs: ProcsGroup | null;
    inference_host: { gpus?: GpuTelemetry[]; s3_hook?: S3HookInfo | null } | null;
    inference_router: InferenceRouterSnapshot | null;
    mobile_devices: MobileDevicesSnapshot | null;
    mobile_presence: PresenceSnapshot | null;
  };
  presence: PresenceSnapshot;
  mobile_presence: PresenceSnapshot;
  pim?: {
    configured: boolean;
    stale: boolean;
    generated_at: string | null;
    today_event_count: number;
    upcoming_event_count: number;
    unread_count: number;
    contacts_count: number;
    in_meeting: boolean;
    next_event_in_minutes: number | null;
  };
  mood?: MoodOverviewSummary;
  last_interaction_channel: string;
  work_complete_enabled: boolean;
  agents: AgentSession[];
  informs: InformItem[];
  asks: Array<Record<string, unknown>>;
  approvals: Array<Record<string, unknown>>;
  open_requests: OpenRequestItem[];
  recent_history: HistoryItem[];
  decision_audit?: DecisionAuditEntry[];
  events: GatewayAuditEvent[];
  telemetry: Array<Record<string, unknown>>;
  rpc_turns?: Array<Record<string, unknown>>;
  oneoffs: Array<Record<string, unknown>>;
}

export interface ChatSseEvent {
  type?: string;
  action?: string;
  turn_id?: number | null;
  session_id?: string | null;
  source_channel?: string;
  text?: string;
  delta?: string;
  reply?: string;
  tool_call_id?: string | null;
  tool?: string;
  status?: string;
  args_preview?: string | null;
  partial_output?: string | null;
  result_preview?: string | null;
  duration_ms?: number | null;
  error?: string;
  attachments?: Array<AttachmentRecord | string>;
  ts?: string;
}

export type LiveTraceToolStatus = 'running' | 'done' | 'error';

export interface LiveTraceToolEntry {
  id: string;
  toolCallId: string | null;
  tool: string;
  status: LiveTraceToolStatus;
  argsPreview: string | null;
  partialOutput: string | null;
  resultPreview: string | null;
  durationMs: number | null;
  startedAt: string | null;
  updatedAt: string | null;
}

export interface ChatLiveTraceState {
  active: boolean;
  sessionId: string | null;
  turnId: number | null;
  sourceChannel: string | null;
  thinkingText: string;
  tools: LiveTraceToolEntry[];
  startedAt: string | null;
  finishedAt: string | null;
  lastError: string | null;
}

export interface ReplyInformContext {
  inform_id: string;
  title: string;
  body: string;
}

export interface ToastItem {
  id: number;
  message: string;
  tone: 'info' | 'ok' | 'warn' | 'bad';
}

export type MoodReviewKind = 'evening' | 'morning';
export type MoodReviewStatus = 'active' | 'completed' | 'cancelled' | 'expired';
export type MoodHabitCode = 'K' | 'W' | 'A';
export type MoodSignedRating = -3 | -2 | -1 | 1 | 2 | 3;
export type MoodAnswerValue = MoodSignedRating | 'skip';

export interface MoodDimensionSpec {
  code: string;
  name: string;
  label: string;
  question: string;
  neg_anchor: string;
  pos_anchor: string;
}

export interface MoodBlockSpec {
  id: string;
  title: string;
  dimensions: MoodDimensionSpec[];
}

export interface MoodHabitSpec {
  code: MoodHabitCode;
  name: string;
  label: string;
}

export interface MoodProtocolKindSpec {
  kind: MoodReviewKind;
  title: string;
  blocks: MoodBlockSpec[];
  habits: MoodHabitSpec[];
}

export interface MoodProtocolSpec {
  source: 'protocol_file' | 'builtin_fallback';
  scale: number[];
  evening: MoodProtocolKindSpec;
  morning: MoodProtocolKindSpec;
}

export interface MoodReviewResponse {
  id: string;
  short_id: string;
  kind: MoodReviewKind;
  status: MoodReviewStatus;
  journal_day: string;
  answers: Record<string, MoodAnswerValue>;
  notes: Record<string, string>;
  session_note: string;
  habits: MoodHabitCode[];
  answered_count: number;
  total_dimensions: number;
  signal_poll_ts: number | null;
  signal_header_ts: number | null;
  signal_step: string | null;
  recap_markdown: string;
  mood_md_row: string;
  source: string;
  created_at: string;
  updated_at: string;
  completed_at: string | null;
  expires_at: string;
}

export interface MoodHistoryEntry {
  day: string;
  markdown_row: string;
  values: Record<string, number>;
}

export interface MoodStateResponse {
  enabled: boolean;
  state_tool_available: boolean;
  protocol_loaded: boolean;
  protocol: MoodProtocolSpec;
  active_reviews: Record<string, MoodReviewResponse>;
  recent_reviews: MoodReviewResponse[];
  mood_md_header: string;
  mood_md_rule: string;
  recent_history: MoodHistoryEntry[];
}

export interface MoodStartRequest {
  kind?: MoodReviewKind;
  notify_signal?: boolean;
  recap_markdown?: string;
  source?: string;
}

export interface MoodPatchRequest {
  answers?: Record<string, MoodAnswerValue | null> | null;
  notes?: Record<string, string | null> | null;
  session_note?: string | null;
  habits?: MoodHabitCode[] | null;
}

export interface MoodSubmitResponse {
  ok: boolean;
  review: MoodReviewResponse;
  mood_md_header: string;
  mood_md_rule: string;
  mood_md_row: string;
  logged_dims: string[];
  skipped_dims: string[];
  reset_habits: MoodHabitCode[];
  signal_cleaned: boolean;
}

export interface MoodCancelResponse {
  ok: boolean;
  id: string;
  kind: MoodReviewKind;
  status: 'cancelled';
  signal_cleaned: boolean;
}

export interface MoodOverviewSummary {
  enabled: boolean;
  active_count: number;
  active_kinds: MoodReviewKind[];
}
