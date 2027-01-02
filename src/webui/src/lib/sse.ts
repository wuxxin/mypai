import type { ChatSseEvent } from './types';

export const SSE_TOPICS = [
  'approvals',
  'asks',
  'informs',
  'presence',
  'events',
  'telemetry',
  'sessions',
  'session_live',
  'live_calls',
  'preferences',
  'board',
  'inference',
  'pim',
] as const;

export type SseTopic = (typeof SSE_TOPICS)[number] | 'chat' | 'connected';

export type SseStatus = 'connecting' | 'live' | 'reconnecting' | 'closed';

export interface EventSourceLike {
  readonly readyState: number;
  onerror: ((ev: Event) => void) | null;
  addEventListener(type: string, listener: (ev: MessageEvent) => void): void;
  close(): void;
}

export interface SseClientOptions {
  url?: string;
  eventSourceFactory?: (url: string) => EventSourceLike;
  initialBackoffMs?: number;
  maxBackoffMs?: number;
  onStatusChange?: (status: SseStatus) => void;
  onConnected?: (payload: { seq?: number; ts?: string }, isReconnect: boolean) => void;
  onTopicEvent?: (topic: SseTopic, payload: Record<string, unknown>) => void;
  onChatEvent?: (payload: ChatSseEvent) => void;
}

export interface SseClientHandle {
  close(): void;
  ensureConnected(): void;
  getStatus(): SseStatus;
}

function safeParseJson(raw: unknown): Record<string, unknown> {
  if (typeof raw !== 'string' || !raw.trim()) return {};
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}

export function createSseClient(options: SseClientOptions): SseClientHandle {
  const url = options.url ?? '/ui/events';
  const createEs =
    options.eventSourceFactory ??
    ((u: string) => new EventSource(u, { withCredentials: true }) as unknown as EventSourceLike);
  const initialBackoff = Math.max(100, options.initialBackoffMs ?? 1000);
  const maxBackoff = Math.max(initialBackoff, options.maxBackoffMs ?? 15000);

  let source: EventSourceLike | null = null;
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  let backoffMs = initialBackoff;
  let hasConnectedOnce = false;
  let hadDisconnect = false;
  let manuallyClosed = false;
  let status: SseStatus = 'connecting';

  function setStatus(next: SseStatus): void {
    if (status === next) return;
    status = next;
    options.onStatusChange?.(next);
  }

  function clearTimer(): void {
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
  }

  function scheduleReconnect(): void {
    if (manuallyClosed || reconnectTimer !== null) return;
    setStatus('reconnecting');
    const delay = backoffMs;
    backoffMs = Math.min(maxBackoff, Math.round(backoffMs * 1.8));
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      if (!manuallyClosed) {
        connect();
      }
    }, delay);
  }

  function connect(): void {
    clearTimer();
    if (source) {
      source.close();
      source = null;
    }
    if (manuallyClosed) return;

    setStatus(hasConnectedOnce ? 'reconnecting' : 'connecting');
    const es = createEs(url);
    source = es;

    es.addEventListener('connected', (ev: MessageEvent) => {
      const data = safeParseJson(ev.data);
      const isReconnect = hasConnectedOnce || hadDisconnect;
      hasConnectedOnce = true;
      hadDisconnect = false;
      backoffMs = initialBackoff;
      setStatus('live');
      options.onConnected?.(
        {
          seq: typeof data.seq === 'number' ? data.seq : undefined,
          ts: typeof data.ts === 'string' ? data.ts : undefined,
        },
        isReconnect,
      );
    });

    for (const topic of SSE_TOPICS) {
      es.addEventListener(topic, (ev: MessageEvent) => {
        hasConnectedOnce = true;
        hadDisconnect = false;
        backoffMs = initialBackoff;
        setStatus('live');
        options.onTopicEvent?.(topic, safeParseJson(ev.data));
      });
    }

    es.addEventListener('chat', (ev: MessageEvent) => {
      hasConnectedOnce = true;
      hadDisconnect = false;
      backoffMs = initialBackoff;
      setStatus('live');
      const data = safeParseJson(ev.data) as ChatSseEvent;
      options.onChatEvent?.(data);
    });

    es.onerror = () => {
      if (manuallyClosed) return;
      hadDisconnect = true;
      setStatus('reconnecting');
      // readyState === 2 (CLOSED): EventSource stopped auto-reconnecting, so manually schedule
      if (source && source.readyState === 2) {
        source.close();
        source = null;
        scheduleReconnect();
      }
    };
  }

  connect();

  return {
    close() {
      manuallyClosed = true;
      clearTimer();
      if (source) {
        source.close();
        source = null;
      }
      setStatus('closed');
    },
    ensureConnected() {
      if (manuallyClosed) return;
      if (!source || source.readyState === 2) {
        connect();
      }
    },
    getStatus() {
      return status;
    },
  };
}
