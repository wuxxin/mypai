import type { SseTopic } from './sse';
import type { StorageLike } from './theme';
import type {
  ChatLiveTraceState,
  ChatSseEvent,
  ChatTraceMode,
  ChatTurn,
  LiveTraceTimelineEntry,
  LiveTraceToolEntry,
  LiveTraceToolStatus,
  OverviewResponse,
  PresenceSnapshot,
  SessionLiveRpcEvent,
  SessionLiveRpcResponse,
  SessionLiveRpcTool,
} from './types';

export interface SseRefreshPlan {
  refreshOverview: boolean;
  refreshAttention: boolean;
  refreshCalibration: boolean;
  refreshPim: boolean;
  includeHost: boolean;
}

/**
 * Determine which stores should reconcile when an SSE event arrives on a given topic.
 * Pure function for deterministic unit testing and minimal network traffic.
 */
export function planRefreshForTopic(
  topic: SseTopic,
  opts: { activeView: string; drawerOpen: boolean; includeInformsInAttention: boolean },
): SseRefreshPlan {
  const plan: SseRefreshPlan = {
    refreshOverview: false,
    refreshAttention: false,
    refreshCalibration: false,
    refreshPim: false,
    includeHost: opts.drawerOpen,
  };

  switch (topic) {
    case 'approvals':
    case 'asks':
      plan.refreshAttention = true;
      plan.refreshOverview = true;
      break;
    case 'board':
      plan.refreshAttention = true;
      plan.refreshOverview = true;
      plan.refreshCalibration = opts.activeView === 'board';
      break;
    case 'informs':
      plan.refreshOverview = true;
      plan.refreshAttention = opts.includeInformsInAttention;
      break;
    case 'presence':
      plan.refreshOverview = true;
      break;
    case 'pim':
      plan.refreshPim = true;
      plan.refreshOverview = true;
      break;
    case 'inference':
      plan.refreshOverview = true;
      plan.includeHost = true;
      break;
    case 'telemetry':
    case 'sessions':
    case 'events':
      plan.refreshOverview = true;
      break;
    case 'session_live':
    case 'live_calls':
    case 'preferences':
      // Live session traces, gateway calls, and preference updates patch in-place.
      break;
    case 'connected':
      plan.refreshOverview = true;
      plan.refreshAttention = true;
      plan.refreshPim = opts.activeView === 'pim';
      plan.refreshCalibration = opts.activeView === 'board';
      break;
    case 'chat':
      // Chat events are applied incrementally via applyChatSseEvent
      break;
  }

  return plan;
}

/**
 * Optimistically patch overview presence snapshot in-place when a `presence` SSE event arrives.
 */
export function patchPresenceFromSse(
  overview: OverviewResponse | null,
  payload: Record<string, unknown>,
): OverviewResponse | null {
  if (!overview || !payload || typeof payload !== 'object') return overview;
  const presenceKeys: Array<keyof PresenceSnapshot> = [
    'preferred_channel',
    'last_interaction_channel',
    'last_interaction_at',
    'last_interaction_surface',
    'desktop_bridge_connected',
    'desktop_active',
    'desktop_available',
    'desktop_idle_ms',
    'desktop_locked',
    'desktop_dnd',
    'manual_dnd',
    'manual_dnd_until',
    'burst_dnd',
    'burst_dnd_until',
    'in_silent_hours',
    'in_meeting',
    'messenger_silent',
    'messenger_silent_hours',
    'high_risk_bypass_silent_hours',
    'mobile_available',
    'mobile_connected_count',
    'lan_reachable',
    'device_id',
    'device_name',
    'battery_level',
    'battery_charging',
    'phone_call_active',
    'call_state',
    'call_id',
    'desktop_music',
    'mic_recording',
    'inform_target',
    'inform_reason',
    'interactive_target',
    'interactive_reason',
    'routing_mode',
  ];
  let changed = false;
  const nextPresence: PresenceSnapshot = { ...overview.presence };
  for (const k of presenceKeys) {
    if (k in payload) {
      (nextPresence as Record<string, unknown>)[k] = payload[k];
      changed = true;
    }
  }
  if (!changed) return overview;
  return {
    ...overview,
    presence: nextPresence,
    mobile_presence: {
      ...overview.mobile_presence,
      ...(typeof payload.phone_call_active === 'boolean'
        ? { phone_call_active: payload.phone_call_active }
        : {}),
      ...(typeof payload.call_state === 'string'
        ? { call_state: payload.call_state as PresenceSnapshot['call_state'] }
        : {}),
      ...(typeof payload.battery_level === 'number'
        ? { battery_level: payload.battery_level }
        : {}),
    },
  };
}

export interface ChatStreamState {
  turns: ChatTurn[];
  streamingText: string;
  streamStatus: string;
  streamTone: 'idle' | 'active' | 'warn' | 'bad';
  unreadCount: number;
}

/**
 * Pure state reducer applying a Gateway `chat` SSE event to the chat stream state.
 */
export function applyChatSseEvent(
  state: ChatStreamState,
  payload: ChatSseEvent,
  opts: { isChatActive: boolean },
): ChatStreamState {
  const evType = String(payload.type ?? '');
  const turnId = typeof payload.turn_id === 'number' ? payload.turn_id : null;
  const hasTurn = (id: number | null) =>
    id !== null && state.turns.some((t) => t.id === id);

  if (evType === 'chat_turn_start') {
    if (hasTurn(turnId)) {
      return { ...state, streamStatus: 'Thinking…', streamTone: 'active' };
    }
    const ch = payload.source_channel ?? 'signal';
    // Match an optimistic UI turn if present
    if (ch === 'ui' || ch === 'webui' || ch === 'console') {
      const optIdx = state.turns.findIndex((t) => t.optimistic && t.role === 'principal');
      if (optIdx >= 0) {
        const nextTurns = state.turns.slice();
        nextTurns[optIdx] = {
          ...nextTurns[optIdx],
          id: turnId ?? nextTurns[optIdx].id,
          source_channel: ch,
          created_at: payload.ts ?? nextTurns[optIdx].created_at,
          kind: payload.kind ?? nextTurns[optIdx].kind ?? 'chat',
          ref_entity_id: payload.ref_entity_id ?? nextTurns[optIdx].ref_entity_id ?? null,
          optimistic: false,
        };
        return {
          ...state,
          turns: nextTurns,
          streamStatus: 'Thinking…',
          streamTone: 'active',
        };
      }
    }
    const added: ChatTurn = {
      id: turnId,
      role: payload.role ?? 'principal',
      source_channel: ch,
      content: payload.text ?? '',
      created_at: payload.ts ?? new Date().toISOString(),
      attachments: Array.isArray(payload.attachments) ? payload.attachments : [],
      kind: payload.kind ?? 'chat',
      ref_entity_id: payload.ref_entity_id ?? null,
      slash_command: payload.slash_command ?? null,
      metadata: payload.metadata ?? null,
    };
    return {
      ...state,
      turns: [...state.turns, added],
      streamStatus: 'Thinking…',
      streamTone: 'active',
    };
  }

  if (
    evType === 'chat_turn_added' ||
    evType === 'chat_turn_fold' ||
    evType === 'action_resolution' ||
    evType === 'inform_ack' ||
    evType === 'starter'
  ) {
    if (hasTurn(turnId)) return state;
    const resolvedKind =
      payload.kind ??
      (evType === 'action_resolution' || evType === 'inform_ack' || evType === 'starter'
        ? evType
        : 'chat');
    const added: ChatTurn = {
      id: turnId,
      role:
        payload.role ??
        (resolvedKind === 'action_resolution' || resolvedKind === 'inform_ack'
          ? 'system'
          : 'assistant'),
      source_channel: payload.source_channel ?? 'webui',
      content: String(payload.text ?? payload.reply ?? ''),
      created_at: payload.ts ?? new Date().toISOString(),
      attachments: Array.isArray(payload.attachments) ? payload.attachments : [],
      kind: resolvedKind,
      ref_entity_id: payload.ref_entity_id ?? null,
      slash_command: payload.slash_command ?? null,
      metadata: payload.metadata ?? null,
    };
    return {
      ...state,
      turns: [...state.turns, added],
      unreadCount: opts.isChatActive ? 0 : state.unreadCount + 1,
    };
  }

  if (evType === 'chat_delta') {
    const delta = String(payload.delta ?? '');
    return {
      ...state,
      streamingText: state.streamingText + delta,
      streamStatus: 'Streaming…',
      streamTone: 'active',
    };
  }

  if (evType === 'chat_tool_status') {
    const toolName = String(payload.tool ?? 'tool');
    const st = String(payload.status ?? '');
    return {
      ...state,
      streamStatus: st ? `Tool: ${toolName} (${st})` : `Tool: ${toolName}`,
      streamTone: 'warn',
    };
  }

  if (evType === 'chat_turn_done') {
    const finalText =
      payload.reply !== undefined && payload.reply !== null && payload.reply !== ''
        ? String(payload.reply)
        : state.streamingText;
    const nextTurns = hasTurn(turnId)
      ? state.turns
      : [
          ...state.turns,
          {
            id: turnId,
            role: payload.role ?? 'assistant',
            source_channel: payload.source_channel ?? 'webui',
            content: finalText,
            created_at: payload.ts ?? new Date().toISOString(),
            attachments: Array.isArray(payload.attachments) ? payload.attachments : [],
            kind: payload.kind ?? 'chat',
            ref_entity_id: payload.ref_entity_id ?? null,
            slash_command: payload.slash_command ?? null,
            metadata: payload.metadata ?? null,
          },
        ];
    return {
      ...state,
      turns: nextTurns,
      streamingText: '',
      streamStatus: 'Idle',
      streamTone: 'idle',
      unreadCount: opts.isChatActive ? 0 : state.unreadCount + 1,
    };
  }

  if (evType === 'chat_error') {
    return {
      ...state,
      streamingText: '',
      streamStatus: payload.error ? `Error: ${payload.error}` : 'Error',
      streamTone: 'bad',
    };
  }

  return state;
}

export const CHAT_TRACE_STORAGE_KEY = 'mypai-chat-trace';
export const CHAT_TRACE_MODE_STORAGE_KEY = 'mypai-chat-trace-mode';
const MAX_THINKING_TRACE_CHARS = 32_768;

export const INITIAL_LIVE_TRACE_STATE: ChatLiveTraceState = {
  active: false,
  sessionId: null,
  turnId: null,
  sourceChannel: null,
  thinkingText: '',
  tools: [],
  timeline: [],
  startedAt: null,
  finishedAt: null,
  lastError: null,
};

export function createInitialLiveTraceState(): ChatLiveTraceState {
  return {
    ...INITIAL_LIVE_TRACE_STATE,
    tools: [],
    timeline: [],
  };
}

export function readChatTraceModePreference(storage?: StorageLike | null): ChatTraceMode {
  const target =
    storage !== undefined
      ? storage
      : typeof window !== 'undefined'
        ? window.localStorage
        : null;
  if (!target) return 'split';
  try {
    return target.getItem(CHAT_TRACE_MODE_STORAGE_KEY) === 'merged' ? 'merged' : 'split';
  } catch {
    return 'split';
  }
}

export function writeChatTraceModePreference(
  mode: ChatTraceMode,
  storage?: StorageLike | null,
): void {
  const target =
    storage !== undefined
      ? storage
      : typeof window !== 'undefined'
        ? window.localStorage
        : null;
  if (!target) return;
  try {
    target.setItem(CHAT_TRACE_MODE_STORAGE_KEY, mode === 'merged' ? 'merged' : 'split');
  } catch {
    // Ignore storage errors in restricted contexts.
  }
}

export function readChatTracePreference(storage?: StorageLike | null): boolean {
  const target =
    storage !== undefined
      ? storage
      : typeof window !== 'undefined'
        ? window.localStorage
        : null;
  if (!target) return false;
  try {
    return target.getItem(CHAT_TRACE_STORAGE_KEY) === 'true';
  } catch {
    return false;
  }
}

export function writeChatTracePreference(enabled: boolean, storage?: StorageLike | null): void {
  const target =
    storage !== undefined
      ? storage
      : typeof window !== 'undefined'
        ? window.localStorage
        : null;
  if (!target) return;
  try {
    target.setItem(CHAT_TRACE_STORAGE_KEY, enabled ? 'true' : 'false');
  } catch {
    // Ignore storage errors in restricted contexts.
  }
}

export function isLiveTraceStreaming(state: ChatLiveTraceState): boolean {
  return state.active || state.tools.some((t) => t.status === 'running');
}

function normalizeTraceToolStatus(raw: unknown): LiveTraceToolStatus {
  const norm = String(raw ?? 'running').toLowerCase();
  if (norm === 'error' || norm === 'failed') return 'error';
  if (norm === 'done' || norm === 'completed' || norm === 'ok') return 'done';
  return 'running';
}

function trimTraceThinking(text: string): string {
  if (text.length <= MAX_THINKING_TRACE_CHARS) return text;
  return text.slice(text.length - MAX_THINKING_TRACE_CHARS);
}

/**
 * Pure reducer applying Gateway `chat` SSE events into Principal Chat Live Trace state.
 * Resets thinking and tool trace entries cleanly when a new turn begins.
 */
export function applyLiveTraceSseEvent(
  state: ChatLiveTraceState,
  payload: ChatSseEvent,
): ChatLiveTraceState {
  const evType = String(payload.type ?? '');
  const nowIso = payload.ts ?? new Date().toISOString();

  if (evType === 'chat_turn_start') {
    return {
      active: true,
      sessionId: payload.session_id ?? state.sessionId,
      turnId: typeof payload.turn_id === 'number' ? payload.turn_id : null,
      sourceChannel: payload.source_channel ?? null,
      thinkingText: '',
      tools: [],
      timeline: [],
      startedAt: nowIso,
      finishedAt: null,
      lastError: null,
    };
  }

  if (evType === 'chat_thinking_delta') {
    const delta = typeof payload.delta === 'string' ? payload.delta : '';
    const nextTimeline: LiveTraceTimelineEntry[] = (state.timeline ?? []).slice();
    if (delta) {
      const last = nextTimeline[nextTimeline.length - 1];
      if (last && last.kind === 'thinking') {
        nextTimeline[nextTimeline.length - 1] = {
          ...last,
          text: trimTraceThinking((last.text ?? '') + delta),
          ts: nowIso,
        };
      } else {
        nextTimeline.push({
          id: `think-${nextTimeline.length + 1}`,
          kind: 'thinking',
          ts: nowIso,
          text: delta,
        });
      }
    }
    return {
      ...state,
      active: true,
      sessionId: payload.session_id ?? state.sessionId,
      sourceChannel: payload.source_channel ?? state.sourceChannel,
      thinkingText: delta ? trimTraceThinking(state.thinkingText + delta) : state.thinkingText,
      timeline: nextTimeline,
      finishedAt: null,
      lastError: null,
    };
  }

  if (evType === 'chat_delta') {
    return {
      ...state,
      active: true,
      sessionId: payload.session_id ?? state.sessionId,
      sourceChannel: payload.source_channel ?? state.sourceChannel,
      finishedAt: null,
    };
  }

  if (evType === 'chat_tool_status') {
    const tool = String(payload.tool ?? 'tool').trim() || 'tool';
    const status = normalizeTraceToolStatus(payload.status);
    const toolCallId =
      typeof payload.tool_call_id === 'string' && payload.tool_call_id.trim()
        ? payload.tool_call_id.trim()
        : null;
    const argsPreview =
      typeof payload.args_preview === 'string' && payload.args_preview.length > 0
        ? payload.args_preview
        : null;
    const partialOutput =
      typeof payload.partial_output === 'string' && payload.partial_output.length > 0
        ? payload.partial_output
        : null;
    const resultPreview =
      typeof payload.result_preview === 'string' && payload.result_preview.length > 0
        ? payload.result_preview
        : null;
    const durationMs =
      typeof payload.duration_ms === 'number' && Number.isFinite(payload.duration_ms)
        ? Math.max(0, Math.round(payload.duration_ms))
        : null;

    const nextTools = state.tools.slice();
    let matchIdx = -1;
    if (toolCallId !== null) {
      matchIdx = nextTools.findIndex((t) => t.toolCallId === toolCallId);
    } else {
      for (let i = nextTools.length - 1; i >= 0; i -= 1) {
        if (nextTools[i].toolCallId === null && nextTools[i].tool === tool && nextTools[i].status === 'running') {
          matchIdx = i;
          break;
        }
      }
    }

    const nextTimeline: LiveTraceTimelineEntry[] = (state.timeline ?? []).slice();
    let updatedToolId: string;
    let updatedDurationMs: number | null;
    let updatedPreview: string | null;

    if (matchIdx >= 0) {
      const prev = nextTools[matchIdx];
      updatedToolId = prev.id;
      updatedDurationMs = durationMs ?? prev.durationMs;
      updatedPreview = resultPreview ?? partialOutput ?? prev.resultPreview ?? prev.partialOutput;
      nextTools[matchIdx] = {
        ...prev,
        tool,
        status,
        argsPreview: argsPreview ?? prev.argsPreview,
        partialOutput: partialOutput ?? prev.partialOutput,
        resultPreview: resultPreview ?? prev.resultPreview,
        durationMs: updatedDurationMs,
        updatedAt: nowIso,
      };
    } else {
      updatedToolId = toolCallId ?? `tool-${nextTools.length + 1}-${tool}`;
      updatedDurationMs = durationMs;
      updatedPreview = resultPreview ?? partialOutput;
      const created: LiveTraceToolEntry = {
        id: updatedToolId,
        toolCallId,
        tool,
        status,
        argsPreview,
        partialOutput,
        resultPreview,
        durationMs,
        startedAt: nowIso,
        updatedAt: nowIso,
      };
      nextTools.push(created);
    }

    const timelineIdx = nextTimeline.findIndex(
      (entry) => entry.kind === 'tool' && entry.toolId === updatedToolId,
    );
    if (timelineIdx >= 0) {
      nextTimeline[timelineIdx] = {
        ...nextTimeline[timelineIdx],
        tool,
        status,
        durationMs: updatedDurationMs,
        preview: updatedPreview,
        ts: nowIso,
      };
    } else {
      nextTimeline.push({
        id: `tl-${updatedToolId}`,
        kind: 'tool',
        ts: nowIso,
        toolId: updatedToolId,
        tool,
        status,
        durationMs: updatedDurationMs,
        preview: updatedPreview,
      });
    }

    return {
      ...state,
      active: true,
      sessionId: payload.session_id ?? state.sessionId,
      sourceChannel: payload.source_channel ?? state.sourceChannel,
      tools: nextTools,
      timeline: nextTimeline,
      finishedAt: null,
      lastError: null,
    };
  }

  if (evType === 'chat_turn_done') {
    const finalizedTools = state.tools.map((t) =>
      t.status === 'running' ? { ...t, status: 'done' as const, updatedAt: nowIso } : t,
    );
    const finalizedTimeline = (state.timeline ?? []).map((entry) =>
      entry.kind === 'tool' && entry.status === 'running'
        ? { ...entry, status: 'done' as const, ts: nowIso }
        : entry,
    );
    return {
      ...state,
      active: false,
      sessionId: payload.session_id ?? state.sessionId,
      turnId: typeof payload.turn_id === 'number' ? payload.turn_id : state.turnId,
      sourceChannel: payload.source_channel ?? state.sourceChannel,
      tools: finalizedTools,
      timeline: finalizedTimeline,
      finishedAt: nowIso,
    };
  }

  if (evType === 'chat_error') {
    const finalizedTools = state.tools.map((t) =>
      t.status === 'running' ? { ...t, status: 'error' as const, updatedAt: nowIso } : t,
    );
    const finalizedTimeline = (state.timeline ?? []).map((entry) =>
      entry.kind === 'tool' && entry.status === 'running'
        ? { ...entry, status: 'error' as const, ts: nowIso }
        : entry,
    );
    return {
      ...state,
      active: false,
      tools: finalizedTools,
      timeline: finalizedTimeline,
      finishedAt: nowIso,
      lastError: payload.error ? String(payload.error) : 'Turn error',
    };
  }

  return state;
}

const MAX_SESSION_LIVE_THINKING_CHARS = 16_384;
const MAX_SESSION_LIVE_TOOLS = 50;
const MAX_SESSION_LIVE_EVENTS = 120;

function trimSessionLiveThinking(text: string): string {
  if (text.length <= MAX_SESSION_LIVE_THINKING_CHARS) return text;
  return text.slice(text.length - MAX_SESSION_LIVE_THINKING_CHARS);
}

/**
 * Pure reducer merging a Gateway `session_live` SSE event (either a full snapshot
 * or an incremental backend delta) into existing `SessionLiveRpcResponse` state.
 */
export function applySessionLiveSseEvent(
  prev: SessionLiveRpcResponse | undefined,
  payload: Record<string, unknown>,
): SessionLiveRpcResponse | null {
  const name = typeof payload.session_name === 'string' ? payload.session_name.trim() : '';
  if (!name) return null;

  const isSnapshotPayload =
    Array.isArray(payload.tools) ||
    Array.isArray(payload.events) ||
    typeof payload.thinking_preview === 'string';

  if (isSnapshotPayload) {
    return {
      session_name: name,
      status:
        typeof payload.status === 'string' && payload.status
          ? payload.status
          : (prev?.status ?? 'running'),
      active_turn_id:
        typeof payload.active_turn_id === 'string' || typeof payload.active_turn_id === 'number'
          ? payload.active_turn_id
          : payload.active_turn_id === null
            ? null
            : (prev?.active_turn_id ?? null),
      started_at:
        typeof payload.started_at === 'string' ? payload.started_at : (prev?.started_at ?? null),
      thinking_preview:
        typeof payload.thinking_preview === 'string'
          ? trimSessionLiveThinking(payload.thinking_preview)
          : (prev?.thinking_preview ?? ''),
      tools: Array.isArray(payload.tools)
        ? (payload.tools as SessionLiveRpcTool[]).slice(-MAX_SESSION_LIVE_TOOLS)
        : (prev?.tools ?? []).slice(),
      events: Array.isArray(payload.events)
        ? (payload.events as SessionLiveRpcEvent[]).slice(-MAX_SESSION_LIVE_EVENTS)
        : (prev?.events ?? []).slice(),
      read_only: true,
      steerable:
        typeof payload.steerable === 'boolean' ? payload.steerable : prev?.steerable,
      steer_target:
        typeof payload.steer_target === 'string' || payload.steer_target === null
          ? (payload.steer_target as string | null)
          : prev?.steer_target,
      lifecycle_state:
        typeof payload.lifecycle_state === 'string'
          ? payload.lifecycle_state
          : prev?.lifecycle_state,
      stall_reason:
        typeof payload.stall_reason === 'string' || payload.stall_reason === null
          ? (payload.stall_reason as string | null)
          : prev?.stall_reason,
      error: typeof payload.error === 'string' ? payload.error : (prev?.error ?? null),
    };
  }

  const kind = typeof payload.kind === 'string' ? payload.kind.trim().toLowerCase() : '';
  const ts = typeof payload.ts === 'string' && payload.ts ? payload.ts : new Date().toISOString();
  const text = typeof payload.text === 'string' ? payload.text : '';
  const toolName =
    typeof payload.tool_name === 'string' && payload.tool_name.trim()
      ? payload.tool_name.trim()
      : null;
  const toolId =
    typeof payload.tool_id === 'string' && payload.tool_id.trim() ? payload.tool_id.trim() : null;
  const statusStr =
    typeof payload.status === 'string' && payload.status.trim() ? payload.status.trim() : null;
  const durationMs =
    typeof payload.duration_ms === 'number' && Number.isFinite(payload.duration_ms)
      ? Math.max(0, Math.round(payload.duration_ms))
      : null;
  const activeTurnId =
    typeof payload.active_turn_id === 'string' || typeof payload.active_turn_id === 'number'
      ? payload.active_turn_id
      : (prev?.active_turn_id ?? null);

  const eventEntry: SessionLiveRpcEvent | null = kind
    ? {
        ts,
        kind,
        text,
        tool_id: toolId,
        tool_name: toolName,
        status: statusStr,
        duration_ms: durationMs,
      }
    : null;

  if (kind === 'turn_start') {
    return {
      session_name: name,
      status: statusStr ?? 'running',
      active_turn_id: activeTurnId,
      started_at: ts,
      thinking_preview: '',
      tools: [],
      events: eventEntry ? [eventEntry] : [],
      read_only: true,
      steerable: prev?.steerable,
      steer_target: prev?.steer_target,
      lifecycle_state: prev?.lifecycle_state,
      stall_reason: prev?.stall_reason,
      error: null,
    };
  }

  let nextThinking = prev?.thinking_preview ?? '';
  let nextTools = (prev?.tools ?? []).slice();
  const nextEvents = (prev?.events ?? []).slice();
  let nextStatus = statusStr ?? prev?.status ?? 'running';
  let nextActiveTurnId: string | number | null = activeTurnId;

  if (kind === 'thinking') {
    if (text) {
      nextThinking = trimSessionLiveThinking(nextThinking + text);
    }
    nextStatus = statusStr ?? 'running';
  } else if (kind === 'tool_start' && toolName) {
    const resolvedId = toolId ?? `tool-${nextTools.length + 1}-${toolName}`;
    const existingIdx = nextTools.findIndex((t) => t.id === resolvedId);
    const entry: SessionLiveRpcTool = {
      id: resolvedId,
      name: toolName,
      status: statusStr ?? 'running',
      duration_ms: durationMs,
      preview: text || null,
    };
    if (existingIdx >= 0) {
      nextTools[existingIdx] = entry;
    } else {
      nextTools.push(entry);
      if (nextTools.length > MAX_SESSION_LIVE_TOOLS) {
        nextTools = nextTools.slice(nextTools.length - MAX_SESSION_LIVE_TOOLS);
      }
    }
    nextStatus = 'running';
  } else if ((kind === 'tool_update' || kind === 'tool_end') && toolName) {
    let matchIdx = -1;
    if (toolId) {
      matchIdx = nextTools.findIndex((t) => t.id === toolId);
    }
    if (matchIdx < 0) {
      for (let i = nextTools.length - 1; i >= 0; i -= 1) {
        if (nextTools[i].name === toolName && nextTools[i].status.toLowerCase() === 'running') {
          matchIdx = i;
          break;
        }
      }
    }
    if (matchIdx < 0 && kind === 'tool_end') {
      for (let i = nextTools.length - 1; i >= 0; i -= 1) {
        if (nextTools[i].name === toolName) {
          matchIdx = i;
          break;
        }
      }
    }
    const toolStatus =
      kind === 'tool_update' ? (statusStr ?? 'running') : (statusStr ?? 'done');
    if (matchIdx >= 0) {
      const existing = nextTools[matchIdx];
      nextTools[matchIdx] = {
        ...existing,
        status: toolStatus,
        duration_ms: durationMs ?? existing.duration_ms ?? null,
        preview: text ? text : (existing.preview ?? null),
      };
    } else {
      nextTools.push({
        id: toolId ?? `tool-${nextTools.length + 1}-${toolName}`,
        name: toolName,
        status: toolStatus,
        duration_ms: durationMs,
        preview: text || null,
      });
      if (nextTools.length > MAX_SESSION_LIVE_TOOLS) {
        nextTools = nextTools.slice(nextTools.length - MAX_SESSION_LIVE_TOOLS);
      }
    }
    nextStatus = 'running';
  } else if (kind === 'turn_end') {
    nextStatus = statusStr ?? 'done';
    if (nextStatus.toLowerCase() !== 'running') {
      nextActiveTurnId = null;
    }
  }

  if (eventEntry) {
    nextEvents.push(eventEntry);
    if (nextEvents.length > MAX_SESSION_LIVE_EVENTS) {
      nextEvents.splice(0, nextEvents.length - MAX_SESSION_LIVE_EVENTS);
    }
  }

  return {
    session_name: name,
    status: nextStatus,
    active_turn_id: nextActiveTurnId,
    started_at: prev?.started_at ?? (typeof payload.started_at === 'string' ? payload.started_at : ts),
    thinking_preview: nextThinking,
    tools: nextTools,
    events: nextEvents,
    read_only: true,
    steerable: prev?.steerable,
    steer_target: prev?.steer_target,
    lifecycle_state: prev?.lifecycle_state,
    stall_reason: prev?.stall_reason,
    error: prev?.error ?? null,
  };
}

export interface ChatScrollMemory {
  pinnedToBottom: boolean;
  scrollTop: number | null;
}

export const DEFAULT_CHAT_SCROLL_MEMORY: ChatScrollMemory = {
  pinnedToBottom: true,
  scrollTop: null,
};

/**
 * Snapshot the Chat timeline scroll position when the user scrolls.
 * Near the bottom (`<= bottomThreshold`), keep pinned to the latest message so
 * returning to Chat always lands on the newest turn even if new turns arrive.
 */
export function captureChatScroll(
  scrollTop: number,
  scrollHeight: number,
  clientHeight: number,
  bottomThreshold = 80,
): ChatScrollMemory {
  const maxScroll = Math.max(0, scrollHeight - clientHeight);
  const clampedTop = Math.max(0, Math.min(scrollTop, maxScroll));
  const distFromBottom = maxScroll - clampedTop;
  if (distFromBottom <= bottomThreshold) {
    return { pinnedToBottom: true, scrollTop: null };
  }
  return { pinnedToBottom: false, scrollTop: clampedTop };
}

/**
 * Resolve the target `scrollTop` when mounting/entering ChatView:
 * - Default / pinned -> `scrollHeight` (latest message)
 * - Previously scrolled up -> restore saved `scrollTop` (clamped to scrollable range)
 */
export function resolveChatScrollTarget(
  memory: ChatScrollMemory,
  scrollHeight: number,
  clientHeight: number,
): number {
  if (memory.pinnedToBottom || memory.scrollTop === null) {
    return scrollHeight;
  }
  const maxScroll = Math.max(0, scrollHeight - clientHeight);
  return Math.max(0, Math.min(memory.scrollTop, maxScroll));
}
