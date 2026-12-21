import { describe, expect, test } from 'bun:test';
import {
  CHAT_TRACE_STORAGE_KEY,
  applyLiveTraceSseEvent,
  createInitialLiveTraceState,
  isLiveTraceStreaming,
  readChatTracePreference,
  writeChatTracePreference,
} from '../src/lib/reconcile';
import type { StorageLike } from '../src/lib/theme';

class MemoryStorage implements StorageLike {
  private map = new Map<string, string>();
  getItem(key: string): string | null {
    return this.map.get(key) ?? null;
  }
  setItem(key: string, value: string): void {
    this.map.set(key, value);
  }
}

describe('Principal Chat Live Trace state transitions & persistence', () => {
  test('persists toggle state in mypai-chat-trace defaulting to false', () => {
    const storage = new MemoryStorage();
    expect(readChatTracePreference(storage)).toBe(false);

    writeChatTracePreference(true, storage);
    expect(storage.getItem(CHAT_TRACE_STORAGE_KEY)).toBe('true');
    expect(readChatTracePreference(storage)).toBe(true);

    writeChatTracePreference(false, storage);
    expect(readChatTracePreference(storage)).toBe(false);
  });

  test('streams chat_thinking_delta and enriched chat_tool_status by tool_call_id', () => {
    let trace = createInitialLiveTraceState();
    expect(isLiveTraceStreaming(trace)).toBe(false);

    trace = applyLiveTraceSseEvent(trace, {
      type: 'chat_turn_start',
      session_id: 'principal-chat',
      turn_id: 101,
      source_channel: 'ui',
      ts: '2026-12-21T20:00:00Z',
    });
    expect(trace.active).toBe(true);
    expect(isLiveTraceStreaming(trace)).toBe(true);

    trace = applyLiveTraceSseEvent(trace, {
      type: 'chat_thinking_delta',
      session_id: 'principal-chat',
      delta: 'Checking local weather ',
    });
    trace = applyLiveTraceSseEvent(trace, {
      type: 'chat_thinking_delta',
      session_id: 'principal-chat',
      delta: 'via geosphere.',
    });
    expect(trace.thinkingText).toBe('Checking local weather via geosphere.');

    // Tool start
    trace = applyLiveTraceSseEvent(trace, {
      type: 'chat_tool_status',
      tool_call_id: 'call_1',
      tool: 'geosphere_forecast',
      status: 'running',
      args_preview: '{"city":"Vienna"}',
    });
    expect(trace.tools).toHaveLength(1);
    expect(trace.tools[0].status).toBe('running');
    expect(trace.tools[0].argsPreview).toBe('{"city":"Vienna"}');

    // Tool partial output update
    trace = applyLiveTraceSseEvent(trace, {
      type: 'chat_tool_status',
      tool_call_id: 'call_1',
      tool: 'geosphere_forecast',
      status: 'running',
      partial_output: 'Fetching AROME grid...',
    });
    expect(trace.tools).toHaveLength(1);
    expect(trace.tools[0].argsPreview).toBe('{"city":"Vienna"}');
    expect(trace.tools[0].partialOutput).toBe('Fetching AROME grid...');

    // Second concurrent tool without tool_call_id fallback
    trace = applyLiveTraceSseEvent(trace, {
      type: 'chat_tool_status',
      tool: 'legacy_lookup',
      status: 'running',
    });
    expect(trace.tools).toHaveLength(2);
    trace = applyLiveTraceSseEvent(trace, {
      type: 'chat_tool_status',
      tool: 'legacy_lookup',
      status: 'error',
      duration_ms: 85,
      result_preview: 'timeout',
    });
    expect(trace.tools[1].status).toBe('error');
    expect(trace.tools[1].durationMs).toBe(85);
    expect(trace.tools[1].resultPreview).toBe('timeout');

    // First tool completes
    trace = applyLiveTraceSseEvent(trace, {
      type: 'chat_tool_status',
      tool_call_id: 'call_1',
      tool: 'geosphere_forecast',
      status: 'done',
      duration_ms: 420,
      result_preview: '{"temp_c":4}',
    });
    expect(trace.tools[0].status).toBe('done');
    expect(trace.tools[0].durationMs).toBe(420);
    expect(trace.tools[0].resultPreview).toBe('{"temp_c":4}');

    // Turn finishes -> active becomes false
    trace = applyLiveTraceSseEvent(trace, {
      type: 'chat_turn_done',
      turn_id: 102,
      ts: '2026-12-21T20:00:02Z',
    });
    expect(trace.active).toBe(false);
    expect(isLiveTraceStreaming(trace)).toBe(false);
    expect(trace.tools).toHaveLength(2);
    expect(trace.thinkingText).toBe('Checking local weather via geosphere.');

    // New turn clears prior thinking & tool trace
    trace = applyLiveTraceSseEvent(trace, {
      type: 'chat_turn_start',
      turn_id: 103,
      source_channel: 'ui',
      ts: '2026-12-21T20:01:00Z',
    });
    expect(trace.active).toBe(true);
    expect(trace.thinkingText).toBe('');
    expect(trace.tools).toEqual([]);
  });

  test('marks lingering running tools as error on chat_error', () => {
    let trace = createInitialLiveTraceState();
    trace = applyLiveTraceSseEvent(trace, {
      type: 'chat_tool_status',
      tool_call_id: 'call_err',
      tool: 'exec',
      status: 'running',
    });
    trace = applyLiveTraceSseEvent(trace, {
      type: 'chat_error',
      error: 'RPC disconnected',
    });
    expect(trace.active).toBe(false);
    expect(trace.lastError).toBe('RPC disconnected');
    expect(trace.tools[0].status).toBe('error');
  });
});
