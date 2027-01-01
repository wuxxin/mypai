import { describe, expect, test } from 'bun:test';
import {
  DEFAULT_CHAT_SCROLL_MEMORY,
  applyChatSseEvent,
  captureChatScroll,
  patchPresenceFromSse,
  planRefreshForTopic,
  resolveChatScrollTarget,
  type ChatStreamState,
} from '../src/lib/reconcile';
import { createSseClient, type EventSourceLike, type SseStatus } from '../src/lib/sse';
import type { OverviewResponse } from '../src/lib/types';

class FakeEventSource implements EventSourceLike {
  readyState = 1;
  onerror: ((ev: Event) => void) | null = null;
  closed = false;
  private listeners = new Map<string, Array<(ev: MessageEvent) => void>>();

  addEventListener(type: string, listener: (ev: MessageEvent) => void): void {
    const arr = this.listeners.get(type) ?? [];
    arr.push(listener);
    this.listeners.set(type, arr);
  }

  emit(type: string, payload: unknown): void {
    const ev = { type, data: JSON.stringify(payload) } as MessageEvent;
    for (const fn of this.listeners.get(type) ?? []) {
      fn(ev);
    }
  }

  triggerDisconnect(): void {
    this.readyState = 2;
    this.onerror?.(new Event('error'));
  }

  close(): void {
    this.closed = true;
    this.readyState = 2;
  }
}

describe('SSE client & reconnect behavior', () => {
  test('connects, dispatches topic & chat events, and reconnects after close', async () => {
    const sources: FakeEventSource[] = [];
    const statuses: SseStatus[] = [];
    const receivedTopics: string[] = [];
    const reconnectFlags: boolean[] = [];

    const client = createSseClient({
      initialBackoffMs: 100,
      maxBackoffMs: 200,
      eventSourceFactory: () => {
        const es = new FakeEventSource();
        sources.push(es);
        return es;
      },
      onStatusChange: (s) => statuses.push(s),
      onConnected: (_p, isReconnect) => reconnectFlags.push(isReconnect),
      onTopicEvent: (topic) => receivedTopics.push(topic),
    });

    expect(sources).toHaveLength(1);
    sources[0].emit('connected', { seq: 1, ts: '2026-12-21T12:00:00Z' });
    expect(client.getStatus()).toBe('live');
    expect(reconnectFlags).toEqual([false]);

    sources[0].emit('approvals', { request_id: 'AP-1', status: 'approved' });
    sources[0].emit('board', { action: 'board_ship', card_id: 'WK-1' });
    sources[0].emit('sessions', { session: 'principal-chat', busy: true });
    expect(receivedTopics).toEqual(['approvals', 'board', 'sessions']);

    // Simulate hard disconnect (readyState === 2)
    sources[0].triggerDisconnect();
    expect(client.getStatus()).toBe('reconnecting');

    await new Promise((r) => setTimeout(r, 140));
    expect(sources).toHaveLength(2);
    sources[1].emit('connected', { seq: 5, ts: '2026-12-21T12:01:00Z' });
    expect(reconnectFlags).toEqual([false, true]);
    expect(client.getStatus()).toBe('live');

    client.close();
    expect(client.getStatus()).toBe('closed');
    expect(sources[1].closed).toBe(true);
  });
});

describe('SSE reconciliation & store reducers', () => {
  test('planRefreshForTopic targets only necessary stores', () => {
    const boardPlan = planRefreshForTopic('board', {
      activeView: 'board',
      drawerOpen: false,
      includeInformsInAttention: false,
    });
    expect(boardPlan.refreshAttention).toBe(true);
    expect(boardPlan.refreshOverview).toBe(true);
    expect(boardPlan.refreshCalibration).toBe(true);
    expect(boardPlan.refreshPim).toBe(false);

    const infPlan = planRefreshForTopic('inference', {
      activeView: 'attention',
      drawerOpen: false,
      includeInformsInAttention: false,
    });
    expect(infPlan.refreshOverview).toBe(true);
    expect(infPlan.includeHost).toBe(true);
    expect(infPlan.refreshAttention).toBe(false);

    const pimPlan = planRefreshForTopic('pim', {
      activeView: 'pim',
      drawerOpen: false,
      includeInformsInAttention: false,
    });
    expect(pimPlan.refreshPim).toBe(true);
    expect(pimPlan.refreshOverview).toBe(true);

    const sessPlan = planRefreshForTopic('sessions', {
      activeView: 'attention',
      drawerOpen: false,
      includeInformsInAttention: false,
    });
    expect(sessPlan.refreshOverview).toBe(true);
    expect(sessPlan.refreshAttention).toBe(false);
  });

  test('patchPresenceFromSse updates manual_dnd, in_meeting, and phone_call_active', () => {
    const baseOverview = {
      presence: { manual_dnd: false, in_meeting: false, phone_call_active: false, call_state: 'idle' },
      mobile_presence: { phone_call_active: false, call_state: 'idle' },
    } as unknown as OverviewResponse;

    const updated = patchPresenceFromSse(baseOverview, {
      manual_dnd: true,
      in_meeting: true,
      phone_call_active: true,
      call_state: 'talking',
    });

    expect(updated?.presence.manual_dnd).toBe(true);
    expect(updated?.presence.in_meeting).toBe(true);
    expect(updated?.presence.phone_call_active).toBe(true);
    expect(updated?.mobile_presence.call_state).toBe('talking');
  });

  test('applyChatSseEvent reconciles optimistic user turn, deltas, tool status, and completion', () => {
    let state: ChatStreamState = {
      turns: [
        {
          id: null,
          role: 'principal',
          source_channel: 'ui',
          content: 'Hello',
          created_at: '2026-12-21T12:00:00Z',
          attachments: [],
          optimistic: true,
        },
      ],
      streamingText: '',
      streamStatus: 'Sending…',
      streamTone: 'active',
      unreadCount: 0,
    };

    state = applyChatSseEvent(
      state,
      { type: 'chat_turn_start', turn_id: 42, source_channel: 'ui', ts: '2026-12-21T12:00:01Z' },
      { isChatActive: false },
    );
    expect(state.turns).toHaveLength(1);
    expect(state.turns[0].id).toBe(42);
    expect(state.turns[0].optimistic).toBe(false);

    state = applyChatSseEvent(state, { type: 'chat_delta', delta: 'Hi ' }, { isChatActive: false });
    state = applyChatSseEvent(
      state,
      { type: 'chat_delta', delta: 'there!' },
      { isChatActive: false },
    );
    expect(state.streamingText).toBe('Hi there!');

    state = applyChatSseEvent(
      state,
      { type: 'chat_tool_status', tool: 'geosphere', status: 'running' },
      { isChatActive: false },
    );
    expect(state.streamStatus).toBe('Tool: geosphere (running)');
    expect(state.streamTone).toBe('warn');

    state = applyChatSseEvent(
      state,
      {
        type: 'chat_turn_done',
        turn_id: 43,
        source_channel: 'ui',
        reply: 'Hi there!',
        ts: '2026-12-21T12:00:03Z',
      },
      { isChatActive: false },
    );
    expect(state.turns).toHaveLength(2);
    expect(state.turns[1].id).toBe(43);
    expect(state.turns[1].content).toBe('Hi there!');
    expect(state.streamingText).toBe('');
    expect(state.unreadCount).toBe(1);
  });

  test('chat scroll memory defaults to latest and preserves scrolled-up position across switches', () => {
    // Fresh visit defaults to bottom (latest message)
    expect(resolveChatScrollTarget(DEFAULT_CHAT_SCROLL_MEMORY, 2400, 600)).toBe(2400);

    // User scrolls up to read older history -> exact scrollTop remembered
    const scrolledUp = captureChatScroll(420, 2400, 600);
    expect(scrolledUp).toEqual({ pinnedToBottom: false, scrollTop: 420 });
    expect(resolveChatScrollTarget(scrolledUp, 2400, 600)).toBe(420);
    // Clamps cleanly if scrollable range shrinks
    expect(resolveChatScrollTarget(scrolledUp, 800, 600)).toBe(200);

    // User scrolls back near bottom -> re-pins to latest even when new messages grow scrollHeight
    const nearBottom = captureChatScroll(1760, 2400, 600);
    expect(nearBottom).toEqual({ pinnedToBottom: true, scrollTop: null });
    expect(resolveChatScrollTarget(nearBottom, 3100, 600)).toBe(3100);
  });
});
