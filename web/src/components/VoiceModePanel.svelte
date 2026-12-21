<script lang="ts">
  import { onDestroy } from 'svelte';
  import { appStore } from '../lib/store.svelte';
  import {
    VoiceAudioEngine,
    VoiceRealtimeClient,
    formatVoiceTranscriptForChat,
    type VoiceActivityState,
    type VoiceConnectionState,
    type VoiceTranscriptEntry,
  } from '../lib/voice';

  interface Props {
    onContinueInChat: (transcriptText: string) => Promise<void>;
    onClose: () => void;
  }

  let { onContinueInChat, onClose }: Props = $props();

  let connState = $state<VoiceConnectionState>('disconnected');
  let activity = $state<VoiceActivityState>('idle');
  let entries = $state<VoiceTranscriptEntry[]>([]);
  let language = $state<'auto' | 'en' | 'de'>('auto');
  let voice = $state<string>('af_heart');
  let micLevel = $state<number>(0);
  let muted = $state<boolean>(false);
  let errorMsg = $state<string | null>(null);
  let handingOff = $state<boolean>(false);

  const audioEngine = new VoiceAudioEngine();
  const client = new VoiceRealtimeClient({
    callbacks: {
      onConnectionChange: (st, err) => {
        connState = st;
        if (err) errorMsg = err;
      },
      onActivityChange: (act) => {
        activity = act;
      },
      onTranscriptUpdate: (next) => {
        entries = next;
      },
      onAudioDelta: (pcm24) => {
        audioEngine.playPcm24kChunk(pcm24);
      },
      onAudioInterrupted: () => {
        audioEngine.stopPlayback();
      },
      onError: (msg) => {
        errorMsg = msg;
        appStore.pushToast(msg, 'bad');
      },
    },
  });

  const barMultipliers = [0.45, 0.72, 1.0, 0.85, 0.62, 0.95, 0.78, 0.5, 0.88, 0.65, 0.4];

  async function startVoiceSession(): Promise<void> {
    errorMsg = null;
    try {
      client.connect({ language, voice });
      await audioEngine.startCapture((samples, sampleRate, rms) => {
        micLevel = muted ? 0 : rms;
        if (!muted && client.getConnectionState() === 'connected') {
          client.appendAudioFloat32(samples, sampleRate);
        }
      });
    } catch (err) {
      client.disconnect();
      audioEngine.stopCapture();
      errorMsg =
        err instanceof Error
          ? err.message
          : 'Microphone access denied or unavailable';
      connState = 'error';
    }
  }

  function stopVoiceSession(): void {
    audioEngine.stopCapture();
    audioEngine.stopPlayback();
    client.disconnect();
    micLevel = 0;
  }

  function handleBargeIn(): void {
    audioEngine.stopPlayback();
    client.cancelResponse();
  }

  function applyConfigUpdate(): void {
    if (connState === 'connected') {
      client.updateSession({ language, voice });
    }
  }

  async function handleContinueInChat(): Promise<void> {
    const formatted = formatVoiceTranscriptForChat(entries);
    if (!formatted) {
      appStore.pushToast('No voice transcript to transfer yet', 'warn');
      return;
    }
    handingOff = true;
    try {
      stopVoiceSession();
      await onContinueInChat(formatted);
      client.clearTranscript();
      onClose();
    } finally {
      handingOff = false;
    }
  }

  onDestroy(() => {
    audioEngine.dispose();
    client.disconnect();
  });
</script>

<div class="rounded-xl border border-sky-500/35 bg-white p-4 shadow-lg dark:bg-slate-900/90">
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div class="flex items-center gap-2">
      <span
        class="h-2.5 w-2.5 rounded-full {connState === 'connected'
          ? activity === 'speaking'
            ? 'bg-sky-400 animate-pulse'
            : activity === 'listening'
              ? 'bg-emerald-400 animate-pulse shadow-[0_0_8px_rgba(52,211,153,0.75)]'
              : 'bg-emerald-400'
          : connState === 'connecting'
            ? 'bg-amber-400 animate-pulse'
            : connState === 'error'
              ? 'bg-rose-500'
              : 'bg-slate-400 dark:bg-slate-500'}"
      ></span>
      <span class="text-sm font-semibold text-slate-900 dark:text-slate-100">
        Realtime Voice Mode
      </span>
      <span class="rounded-full border border-slate-300 bg-slate-100 px-2 py-0.5 text-[11px] capitalize text-slate-700 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300">
        {connState === 'connected' ? activity : connState}
      </span>
    </div>

    <div class="flex flex-wrap items-center gap-1.5 text-xs">
      <select
        aria-label="Voice language"
        bind:value={language}
        onchange={applyConfigUpdate}
        class="rounded-lg border border-slate-300 bg-white px-2 py-1 text-xs text-slate-800 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200"
      >
        <option value="auto">Auto (DE/EN)</option>
        <option value="en">English</option>
        <option value="de">Deutsch</option>
      </select>

      <select
        aria-label="Assistant voice"
        bind:value={voice}
        onchange={applyConfigUpdate}
        class="rounded-lg border border-slate-300 bg-white px-2 py-1 text-xs text-slate-800 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200"
      >
        <option value="af_heart">af_heart (EN)</option>
        <option value="am_adam">am_adam (EN)</option>
        <option value="df_victoria">df_victoria (DE)</option>
        <option value="dm_martin">dm_martin (DE)</option>
      </select>

      <button
        type="button"
        onclick={() => {
          stopVoiceSession();
          onClose();
        }}
        class="rounded-lg border border-slate-300 px-2 py-1 text-xs text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
      >
        Close
      </button>
    </div>
  </div>

  {#if errorMsg}
    <div class="mt-3 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-200">
      {errorMsg}
    </div>
  {/if}

  <!-- Waveform / VAD Meter + Controls -->
  <div class="mt-3 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-slate-200 bg-slate-50 px-3.5 py-3 dark:border-slate-800 dark:bg-slate-950/75">
    <div class="flex h-9 items-center gap-1" aria-label="Audio input level meter">
      {#each barMultipliers as mult, idx (idx)}
        <span
          class="w-1.5 rounded-full transition-all duration-75 {activity === 'speaking'
            ? 'bg-sky-500 dark:bg-sky-400'
            : activity === 'listening'
              ? 'bg-emerald-500 dark:bg-emerald-400'
              : connState === 'connected'
                ? 'bg-slate-400 dark:bg-slate-500'
                : 'bg-slate-300 dark:bg-slate-700'}"
          style={`height: ${Math.max(14, Math.min(100, Math.round((activity === 'speaking' ? 0.65 : micLevel) * mult * 100)))}%`}
        ></span>
      {/each}
    </div>

    <div class="flex flex-wrap items-center gap-2">
      {#if connState === 'disconnected' || connState === 'error'}
        <button
          type="button"
          onclick={() => void startVoiceSession()}
          class="rounded-lg bg-emerald-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500"
        >
          Start Voice
        </button>
      {:else}
        <button
          type="button"
          onclick={() => (muted = !muted)}
          aria-pressed={muted}
          class="rounded-lg border px-2.5 py-1.5 text-xs font-medium {muted
            ? 'border-amber-500/50 bg-amber-500/20 text-amber-900 dark:text-amber-100'
            : 'border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700'}"
        >
          {muted ? 'Unmute Mic' : 'Mute Mic'}
        </button>

        <button
          type="button"
          onclick={handleBargeIn}
          class="rounded-lg border border-amber-500/50 bg-amber-500/20 px-3 py-1.5 text-xs font-semibold text-amber-900 hover:bg-amber-500/30 dark:text-amber-100"
        >
          Interrupt / Barge-In
        </button>

        <button
          type="button"
          onclick={stopVoiceSession}
          class="rounded-lg bg-rose-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-rose-500"
        >
          End Voice
        </button>
      {/if}
    </div>
  </div>

  <!-- Live Transcript -->
  <div class="mt-3 space-y-2">
    <div class="flex items-center justify-between text-[11px] text-slate-600 dark:text-slate-400">
      <span>Live Transcript ({entries.length})</span>
      <div class="flex items-center gap-2">
        {#if entries.length > 0}
          <button
            type="button"
            onclick={() => client.clearTranscript()}
            class="text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200"
          >
            Clear
          </button>
          <button
            type="button"
            disabled={handingOff}
            onclick={() => void handleContinueInChat()}
            class="rounded-lg bg-sky-600 px-2.5 py-1 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
          >
            {handingOff ? 'Transferring…' : 'Continue in Chat →'}
          </button>
        {/if}
      </div>
    </div>

    <div class="thin-scroll max-h-48 space-y-1.5 overflow-y-auto rounded-lg border border-slate-200 bg-slate-50 p-2.5 dark:border-slate-800 dark:bg-slate-950/60">
      {#if entries.length === 0}
        <p class="py-3 text-center text-xs text-slate-500">
          Start voice to talk over local Silero VAD → STT → Strata → Kokoro TTS.
        </p>
      {:else}
        {#each entries as entry (entry.id)}
          <div
            class="rounded-lg px-2.5 py-1.5 text-xs {entry.role === 'user'
              ? 'bg-sky-500/10 text-sky-900 dark:text-sky-100'
              : 'bg-white text-slate-800 dark:bg-slate-800/80 dark:text-slate-200'}"
          >
            <span class="mr-1.5 font-semibold text-slate-600 dark:text-slate-400">
              {entry.role === 'user' ? 'You:' : 'Assistant:'}
            </span>
            <span>{entry.text}</span>
            {#if !entry.final}
              <span class="ml-1 inline-block h-2 w-1 animate-pulse bg-sky-500 align-middle dark:bg-sky-400"></span>
            {/if}
          </div>
        {/each}
      {/if}
    </div>
  </div>
</div>
