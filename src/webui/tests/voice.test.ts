import { describe, expect, test } from 'bun:test';
import {
  VOICE_INPUT_SAMPLE_RATE,
  VoiceRealtimeClient,
  base64ToInt16,
  buildRealtimeWsUrl,
  computeRmsLevel,
  float32ToPcm16,
  formatVoiceTranscriptForChat,
  int16ToBase64,
  pcm16ToFloat32,
  resampleLinear,
  type VoiceActivityState,
  type VoiceTranscriptEntry,
  type WebSocketLike,
} from '../src/lib/voice';

class FakeWebSocket implements WebSocketLike {
  readyState = 0;
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  sent: Array<Record<string, unknown>> = [];
  closed = false;

  open(): void {
    this.readyState = 1;
    this.onopen?.(new Event('open'));
  }

  receive(payload: Record<string, unknown>): void {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent);
  }

  send(data: string): void {
    this.sent.push(JSON.parse(data) as Record<string, unknown>);
  }

  close(): void {
    this.closed = true;
    this.readyState = 3;
    this.onclose?.({ code: 1000 } as CloseEvent);
  }
}

describe('Voice PCM16 framing & resampling', () => {
  test('float32 <-> pcm16 conversion clamps extremes cleanly', () => {
    const samples = new Float32Array([-1.5, -1.0, 0, 0.5, 1.0, 1.8]);
    const pcm = float32ToPcm16(samples);
    expect(pcm[0]).toBe(-32768);
    expect(pcm[1]).toBe(-32768);
    expect(pcm[2]).toBe(0);
    expect(pcm[4]).toBe(32767);
    expect(pcm[5]).toBe(32767);

    const back = pcm16ToFloat32(pcm);
    expect(back[0]).toBeCloseTo(-1.0, 4);
    expect(back[2]).toBe(0);
    expect(back[4]).toBeCloseTo(1.0, 4);
  });

  test('int16 <-> base64 roundtrips little-endian PCM16 accurately', () => {
    const pcm = new Int16Array([0, 1024, -1024, 32767, -32768, 42]);
    const b64 = int16ToBase64(pcm);
    const decoded = base64ToInt16(b64);
    expect(Array.from(decoded)).toEqual(Array.from(pcm));
  });

  test('resampleLinear downsamples 48kHz to 16kHz mono', () => {
    const input = new Float32Array(480);
    for (let i = 0; i < input.length; i++) {
      input[i] = Math.sin((2 * Math.PI * i) / 48);
    }
    const out = resampleLinear(input, 48000, VOICE_INPUT_SAMPLE_RATE);
    expect(out.length).toBe(160);
  });

  test('computeRmsLevel returns 0 for silence and bounded positive value for speech', () => {
    expect(computeRmsLevel(new Float32Array(128))).toBe(0);
    const loud = new Float32Array(128).fill(0.5);
    expect(computeRmsLevel(loud)).toBeGreaterThan(0.9);
    expect(computeRmsLevel(loud)).toBeLessThanOrEqual(1);
  });

  test('buildRealtimeWsUrl derives ws/wss same-origin URL', () => {
    expect(buildRealtimeWsUrl({ protocol: 'http:', host: '127.0.0.1:22085' })).toBe(
      'ws://127.0.0.1:22085/ui/voice/realtime',
    );
    expect(buildRealtimeWsUrl({ protocol: 'https:', host: 'mypai.local' })).toBe(
      'wss://mypai.local/ui/voice/realtime',
    );
  });
});

describe('VoiceRealtimeClient OpenAI-Realtime event protocol', () => {
  test('streams PCM16 input, handles transcripts, plays 24kHz audio, and supports barge-in', () => {
    let fakeWs!: FakeWebSocket;
    const activities: VoiceActivityState[] = [];
    const audioChunks: Int16Array[] = [];
    let interrupts = 0;
    let transcripts: VoiceTranscriptEntry[] = [];

    const client = new VoiceRealtimeClient({
      url: 'ws://127.0.0.1:22085/ui/voice/realtime',
      wsFactory: () => {
        fakeWs = new FakeWebSocket();
        return fakeWs;
      },
      callbacks: {
        onActivityChange: (a) => activities.push(a),
        onAudioDelta: (chunk) => audioChunks.push(chunk),
        onAudioInterrupted: () => {
          interrupts += 1;
        },
        onTranscriptUpdate: (entries) => {
          transcripts = entries;
        },
      },
    });

    client.connect({ language: 'de', voice: 'df_victoria' });
    fakeWs.open();
    expect(fakeWs.sent[0]).toEqual({
      type: 'session.update',
      session: { language: 'de', voice: 'df_victoria' },
    });

    // Send 48kHz audio frame -> resampled to 16kHz PCM16 base64
    client.appendAudioFloat32(new Float32Array(480).fill(0.25), 48000);
    expect(fakeWs.sent[1].type).toBe('input_audio_buffer.append');
    const sentPcm = base64ToInt16(String(fakeWs.sent[1].audio));
    expect(sentPcm.length).toBe(160);

    // Server VAD + user transcript + assistant streaming response
    fakeWs.receive({ type: 'input_audio_buffer.speech_started' });
    fakeWs.receive({ type: 'input_audio_buffer.speech_stopped' });
    fakeWs.receive({
      type: 'conversation.item.input_audio_transcription.completed',
      transcript: 'Wie ist das Wetter in Wien?',
    });
    fakeWs.receive({ type: 'response.created' });
    fakeWs.receive({ type: 'response.text.delta', delta: 'In Wien sind es ' });
    fakeWs.receive({ type: 'response.text.delta', delta: '12 Grad.' });

    const outPcm = new Int16Array([100, -100, 200, -200]);
    fakeWs.receive({ type: 'response.audio.delta', delta: int16ToBase64(outPcm) });
    expect(audioChunks).toHaveLength(1);
    expect(Array.from(audioChunks[0])).toEqual([100, -100, 200, -200]);

    // Trigger explicit barge-in cancellation
    client.cancelResponse();
    expect(fakeWs.sent[fakeWs.sent.length - 1]).toEqual({ type: 'response.cancel' });
    expect(interrupts).toBeGreaterThanOrEqual(2); // 1 from speech_started + 1 from cancelResponse

    expect(transcripts).toHaveLength(2);
    expect(transcripts[0].role).toBe('user');
    expect(transcripts[1].role).toBe('assistant');
    expect(transcripts[1].final).toBe(true);
    expect(transcripts[1].text).toBe('In Wien sind es 12 Grad.');

    const handoff = formatVoiceTranscriptForChat(transcripts);
    expect(handoff).toContain('[Continued from Voice Mode]');
    expect(handoff).toContain('Principal: Wie ist das Wetter in Wien?');
    expect(handoff).toContain('Assistant: In Wien sind es 12 Grad.');

    expect(activities).toContain('listening');
    expect(activities).toContain('speaking');
    client.disconnect();
  });
});
