export const VOICE_INPUT_SAMPLE_RATE = 16000;
export const VOICE_OUTPUT_SAMPLE_RATE = 24000;

export type VoiceConnectionState = 'disconnected' | 'connecting' | 'connected' | 'error';
export type VoiceActivityState = 'idle' | 'listening' | 'thinking' | 'speaking';

export interface VoiceTranscriptEntry {
  id: string;
  role: 'user' | 'assistant';
  text: string;
  final: boolean;
  ts: string;
}

export interface VoiceSessionConfig {
  voice?: string;
  language?: 'auto' | 'en' | 'de';
  instructions?: string;
  vad_threshold?: number;
  silence_ms?: number;
}

export interface WebSocketLike {
  readonly readyState: number;
  onopen: ((ev: Event) => void) | null;
  onmessage: ((ev: MessageEvent) => void) | null;
  onerror: ((ev: Event) => void) | null;
  onclose: ((ev: CloseEvent) => void) | null;
  send(data: string): void;
  close(code?: number, reason?: string): void;
}

/**
 * Clamp and convert normalized Float32 audio samples [-1.0, 1.0] to signed 16-bit PCM.
 */
export function float32ToPcm16(input: Float32Array): Int16Array {
  const out = new Int16Array(input.length);
  for (let i = 0; i < input.length; i++) {
    const s = Math.max(-1, Math.min(1, input[i]));
    out[i] = s < 0 ? Math.round(s * 0x8000) : Math.round(s * 0x7fff);
  }
  return out;
}

/**
 * Convert signed 16-bit PCM samples to normalized Float32 [-1.0, 1.0].
 */
export function pcm16ToFloat32(pcm16: Int16Array): Float32Array {
  const out = new Float32Array(pcm16.length);
  for (let i = 0; i < pcm16.length; i++) {
    out[i] = pcm16[i] < 0 ? pcm16[i] / 0x8000 : pcm16[i] / 0x7fff;
  }
  return out;
}

/**
 * Linearly resample mono Float32 audio between sample rates (e.g. 48 kHz -> 16 kHz).
 */
export function resampleLinear(
  input: Float32Array,
  fromRate: number,
  toRate: number,
): Float32Array {
  if (input.length === 0 || fromRate <= 0 || toRate <= 0 || fromRate === toRate) {
    return new Float32Array(input);
  }
  const ratio = fromRate / toRate;
  const outLen = Math.max(1, Math.round(input.length / ratio));
  const out = new Float32Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const srcPos = i * ratio;
    const idx = Math.floor(srcPos);
    const frac = srcPos - idx;
    const s0 = input[Math.min(idx, input.length - 1)];
    const s1 = input[Math.min(idx + 1, input.length - 1)];
    out[i] = s0 + (s1 - s0) * frac;
  }
  return out;
}

/**
 * Encode little-endian Int16Array PCM16 bytes to Base64 string.
 */
export function int16ToBase64(pcm16: Int16Array): string {
  const bytes = new Uint8Array(pcm16.buffer, pcm16.byteOffset, pcm16.byteLength);
  let binary = '';
  const chunkSize = 0x8000;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    const slice = bytes.subarray(i, Math.min(i + chunkSize, bytes.length));
    binary += String.fromCharCode(...slice);
  }
  return btoa(binary);
}

/**
 * Decode a Base64 string into little-endian Int16Array PCM16 samples.
 */
export function base64ToInt16(b64: string): Int16Array {
  if (!b64) return new Int16Array(0);
  const binary = atob(b64);
  const byteLen = binary.length - (binary.length % 2);
  const buf = new ArrayBuffer(byteLen);
  const view = new Uint8Array(buf);
  for (let i = 0; i < byteLen; i++) {
    view[i] = binary.charCodeAt(i);
  }
  return new Int16Array(buf);
}

/**
 * Compute normalized RMS amplitude level (0..1) for live VAD/waveform meter rendering.
 */
export function computeRmsLevel(samples: Float32Array): number {
  if (samples.length === 0) return 0;
  let sum = 0;
  for (let i = 0; i < samples.length; i++) {
    const v = samples[i];
    sum += v * v;
  }
  const rms = Math.sqrt(sum / samples.length);
  return Math.max(0, Math.min(1, rms * 3.2));
}

export function buildRealtimeWsUrl(locationLike?: Pick<Location, 'protocol' | 'host'>): string {
  const loc =
    locationLike ??
    (typeof window !== 'undefined'
      ? window.location
      : { protocol: 'http:', host: '127.0.0.1:22085' });
  const proto = loc.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${loc.host}/ui/voice/realtime`;
}

export function formatVoiceTranscriptForChat(entries: VoiceTranscriptEntry[]): string {
  const lines = entries
    .filter((e) => e.text.trim().length > 0)
    .map((e) => `${e.role === 'user' ? 'Principal' : 'Assistant'}: ${e.text.trim()}`);
  if (!lines.length) return '';
  return `[Continued from Voice Mode]\n${lines.join('\n')}`;
}

export interface VoiceRealtimeCallbacks {
  onConnectionChange?: (state: VoiceConnectionState, error?: string) => void;
  onActivityChange?: (activity: VoiceActivityState) => void;
  onTranscriptUpdate?: (entries: VoiceTranscriptEntry[]) => void;
  onAudioDelta?: (pcm24k: Int16Array) => void;
  onAudioInterrupted?: () => void;
  onError?: (message: string) => void;
}

/**
 * OpenAI-Realtime event subset WebSocket client for `WS /ui/voice/realtime`.
 */
export class VoiceRealtimeClient {
  private ws: WebSocketLike | null = null;
  private connectionState: VoiceConnectionState = 'disconnected';
  private activityState: VoiceActivityState = 'idle';
  private entries: VoiceTranscriptEntry[] = [];
  private activeAssistantEntryId: string | null = null;
  private seqCounter = 0;
  private readonly url: string;
  private readonly wsFactory: (url: string) => WebSocketLike;
  private readonly callbacks: VoiceRealtimeCallbacks;

  constructor(opts: {
    url?: string;
    wsFactory?: (url: string) => WebSocketLike;
    callbacks?: VoiceRealtimeCallbacks;
  } = {}) {
    this.url = opts.url ?? buildRealtimeWsUrl();
    this.wsFactory =
      opts.wsFactory ?? ((u: string) => new WebSocket(u) as unknown as WebSocketLike);
    this.callbacks = opts.callbacks ?? {};
  }

  getConnectionState(): VoiceConnectionState {
    return this.connectionState;
  }

  getActivityState(): VoiceActivityState {
    return this.activityState;
  }

  getTranscript(): VoiceTranscriptEntry[] {
    return this.entries.slice();
  }

  clearTranscript(): void {
    this.entries = [];
    this.activeAssistantEntryId = null;
    this.callbacks.onTranscriptUpdate?.([]);
  }

  connect(initialConfig?: VoiceSessionConfig): void {
    this.disconnect();
    this.setConnectionState('connecting');
    const socket = this.wsFactory(this.url);
    this.ws = socket;

    socket.onopen = () => {
      this.setConnectionState('connected');
      this.setActivityState('idle');
      if (initialConfig) {
        this.updateSession(initialConfig);
      }
    };

    socket.onmessage = (ev: MessageEvent) => {
      if (typeof ev.data !== 'string') return;
      let msg: Record<string, unknown>;
      try {
        msg = JSON.parse(ev.data) as Record<string, unknown>;
      } catch {
        return;
      }
      this.handleServerEvent(msg);
    };

    socket.onerror = () => {
      this.setConnectionState('error', 'Voice WebSocket connection error');
    };

    socket.onclose = () => {
      if (this.ws === socket) {
        this.ws = null;
      }
      this.setActivityState('idle');
      if (this.connectionState !== 'error') {
        this.setConnectionState('disconnected');
      }
    };
  }

  disconnect(): void {
    if (this.ws) {
      const s = this.ws;
      this.ws = null;
      try {
        s.close(1000, 'client_disconnect');
      } catch {
        // ignore close errors
      }
    }
    this.setActivityState('idle');
    this.setConnectionState('disconnected');
  }

  sendJson(payload: Record<string, unknown>): boolean {
    if (!this.ws || this.ws.readyState !== 1) return false;
    this.ws.send(JSON.stringify(payload));
    return true;
  }

  updateSession(config: VoiceSessionConfig): boolean {
    return this.sendJson({
      type: 'session.update',
      session: config,
    });
  }

  appendAudioPcm16(pcm16k: Int16Array): boolean {
    if (pcm16k.length === 0) return false;
    return this.sendJson({
      type: 'input_audio_buffer.append',
      audio: int16ToBase64(pcm16k),
    });
  }

  appendAudioFloat32(samples: Float32Array, sampleRate: number): boolean {
    const resampled = resampleLinear(samples, sampleRate, VOICE_INPUT_SAMPLE_RATE);
    const pcm16 = float32ToPcm16(resampled);
    return this.appendAudioPcm16(pcm16);
  }

  commitAudio(): boolean {
    return this.sendJson({ type: 'input_audio_buffer.commit' });
  }

  clearAudioBuffer(): boolean {
    return this.sendJson({ type: 'input_audio_buffer.clear' });
  }

  createResponse(): boolean {
    return this.sendJson({ type: 'response.create' });
  }

  /**
   * Instant barge-in: cancel active assistant generation & flush client audio playback.
   */
  cancelResponse(): boolean {
    this.callbacks.onAudioInterrupted?.();
    this.finalizeActiveAssistantEntry();
    this.setActivityState('idle');
    return this.sendJson({ type: 'response.cancel' });
  }

  handleServerEvent(msg: Record<string, unknown>): void {
    const type = String(msg.type ?? '');

    switch (type) {
      case 'session.created':
      case 'session.updated':
        this.setConnectionState('connected');
        break;

      case 'input_audio_buffer.speech_started':
        this.callbacks.onAudioInterrupted?.();
        this.setActivityState('listening');
        break;

      case 'input_audio_buffer.speech_stopped':
        this.setActivityState('thinking');
        break;

      case 'conversation.item.input_audio_transcription.completed': {
        const transcript = String(msg.transcript ?? '').trim();
        if (transcript) {
          this.entries = [
            ...this.entries,
            {
              id: this.nextId('u'),
              role: 'user',
              text: transcript,
              final: true,
              ts: new Date().toISOString(),
            },
          ];
          this.callbacks.onTranscriptUpdate?.(this.getTranscript());
        }
        break;
      }

      case 'response.created': {
        this.setActivityState('thinking');
        const id = this.nextId('a');
        this.activeAssistantEntryId = id;
        this.entries = [
          ...this.entries,
          {
            id,
            role: 'assistant',
            text: '',
            final: false,
            ts: new Date().toISOString(),
          },
        ];
        this.callbacks.onTranscriptUpdate?.(this.getTranscript());
        break;
      }

      case 'response.text.delta': {
        const delta = String(msg.delta ?? '');
        if (!delta) break;
        if (!this.activeAssistantEntryId) {
          const id = this.nextId('a');
          this.activeAssistantEntryId = id;
          this.entries = [
            ...this.entries,
            {
              id,
              role: 'assistant',
              text: delta,
              final: false,
              ts: new Date().toISOString(),
            },
          ];
        } else {
          this.entries = this.entries.map((entry) =>
            entry.id === this.activeAssistantEntryId
              ? { ...entry, text: entry.text + delta }
              : entry,
          );
        }
        this.callbacks.onTranscriptUpdate?.(this.getTranscript());
        break;
      }

      case 'response.audio.delta': {
        const b64 = String(msg.delta ?? '');
        if (b64) {
          this.setActivityState('speaking');
          const pcm24 = base64ToInt16(b64);
          if (pcm24.length > 0) {
            this.callbacks.onAudioDelta?.(pcm24);
          }
        }
        break;
      }

      case 'response.audio.done':
        break;

      case 'response.done': {
        const respObj = msg.response as { status?: string } | undefined;
        if (respObj?.status === 'cancelled') {
          this.callbacks.onAudioInterrupted?.();
        }
        this.finalizeActiveAssistantEntry();
        this.setActivityState('idle');
        break;
      }

      case 'error': {
        const errObj = msg.error as { message?: string } | string | undefined;
        const message =
          typeof errObj === 'string'
            ? errObj
            : errObj?.message || String(msg.message ?? 'Voice realtime error');
        this.callbacks.onError?.(message);
        break;
      }
    }
  }

  private finalizeActiveAssistantEntry(): void {
    if (!this.activeAssistantEntryId) return;
    const id = this.activeAssistantEntryId;
    this.activeAssistantEntryId = null;
    this.entries = this.entries
      .map((entry) => (entry.id === id ? { ...entry, final: true } : entry))
      .filter((entry) => entry.text.trim().length > 0);
    this.callbacks.onTranscriptUpdate?.(this.getTranscript());
  }

  private nextId(prefix: string): string {
    this.seqCounter += 1;
    return `${prefix}-${this.seqCounter}`;
  }

  private setConnectionState(state: VoiceConnectionState, error?: string): void {
    this.connectionState = state;
    this.callbacks.onConnectionChange?.(state, error);
  }

  private setActivityState(state: VoiceActivityState): void {
    if (this.activityState === state) return;
    this.activityState = state;
    this.callbacks.onActivityChange?.(state);
  }
}

/**
 * Browser WebAudio helper for 16kHz PCM16 mic capture & 24kHz PCM16 streaming playback.
 * Uses pure WebAudio APIs (zero blob: AudioWorklet scripts) for strict CSP compliance.
 */
export class VoiceAudioEngine {
  private captureCtx: AudioContext | null = null;
  private playbackCtx: AudioContext | null = null;
  private mediaStream: MediaStream | null = null;
  private processorNode: ScriptProcessorNode | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private activePlaybackNodes: Set<AudioBufferSourceNode> = new Set();
  private nextPlaybackTime = 0;

  async startCapture(
    onAudioChunk: (samples: Float32Array, sampleRate: number, rmsLevel: number) => void,
  ): Promise<void> {
    this.stopCapture();
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    });
    this.mediaStream = stream;
    const ctx = new AudioContext();
    this.captureCtx = ctx;
    const source = ctx.createMediaStreamSource(stream);
    this.sourceNode = source;
    const processor = ctx.createScriptProcessor(4096, 1, 1);
    this.processorNode = processor;

    processor.onaudioprocess = (ev) => {
      const channelData = ev.inputBuffer.getChannelData(0);
      const copy = new Float32Array(channelData.length);
      copy.set(channelData);
      const level = computeRmsLevel(copy);
      onAudioChunk(copy, ctx.sampleRate, level);
    };

    source.connect(processor);
    processor.connect(ctx.destination);
  }

  playPcm24kChunk(pcm16: Int16Array): void {
    if (pcm16.length === 0) return;
    if (!this.playbackCtx || this.playbackCtx.state === 'closed') {
      this.playbackCtx = new AudioContext({ sampleRate: VOICE_OUTPUT_SAMPLE_RATE });
      this.nextPlaybackTime = 0;
    }
    const ctx = this.playbackCtx;
    if (ctx.state === 'suspended') {
      void ctx.resume();
    }
    const float32 = pcm16ToFloat32(pcm16);
    const buffer = ctx.createBuffer(1, float32.length, VOICE_OUTPUT_SAMPLE_RATE);
    buffer.getChannelData(0).set(float32);

    const node = ctx.createBufferSource();
    node.buffer = buffer;
    node.connect(ctx.destination);

    const now = ctx.currentTime;
    const startAt = Math.max(now + 0.01, this.nextPlaybackTime);
    this.nextPlaybackTime = startAt + buffer.duration;
    this.activePlaybackNodes.add(node);
    node.onended = () => {
      this.activePlaybackNodes.delete(node);
    };
    node.start(startAt);
  }

  stopPlayback(): void {
    for (const node of this.activePlaybackNodes) {
      try {
        node.stop();
        node.disconnect();
      } catch {
        // ignore already stopped
      }
    }
    this.activePlaybackNodes.clear();
    this.nextPlaybackTime = 0;
  }

  stopCapture(): void {
    if (this.processorNode) {
      this.processorNode.onaudioprocess = null;
      this.processorNode.disconnect();
      this.processorNode = null;
    }
    if (this.sourceNode) {
      this.sourceNode.disconnect();
      this.sourceNode = null;
    }
    if (this.mediaStream) {
      for (const track of this.mediaStream.getTracks()) {
        track.stop();
      }
      this.mediaStream = null;
    }
    if (this.captureCtx) {
      void this.captureCtx.close();
      this.captureCtx = null;
    }
  }

  dispose(): void {
    this.stopCapture();
    this.stopPlayback();
    if (this.playbackCtx) {
      void this.playbackCtx.close();
      this.playbackCtx = null;
    }
  }
}
