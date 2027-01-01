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
    initialTab?: 'talk' | 'coach';
  }

  let { onContinueInChat, onClose, initialTab = 'talk' }: Props = $props();

  let dockTab = $state<'talk' | 'coach'>('talk');
  let tabInitialized = false;
  let connState = $state<VoiceConnectionState>('disconnected');
  let activity = $state<VoiceActivityState>('idle');
  let entries = $state<VoiceTranscriptEntry[]>([]);
  let language = $state<'auto' | 'en' | 'de'>('auto');
  let voice = $state<string>('af_heart');
  let micLevel = $state<number>(0);
  let muted = $state<boolean>(false);
  let errorMsg = $state<string | null>(null);
  let handingOff = $state<boolean>(false);
  let coachMode = $state<'meeting' | 'focus'>('meeting');

  $effect(() => {
    if (!tabInitialized) {
      dockTab = initialTab;
      tabInitialized = true;
    }
  });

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

  const barMultipliers = [0.45, 0.78, 1.0, 0.84, 0.62, 0.94, 0.74, 0.52, 0.86];

  async function startTalk(): Promise<void> {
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
        err instanceof Error ? err.message : 'Microphone access denied or unavailable';
      connState = 'error';
    }
  }

  function stopTalk(): void {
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

  async function handleTransfer(): Promise<void> {
    const formatted = formatVoiceTranscriptForChat(entries);
    if (!formatted) return;
    handingOff = true;
    try {
      stopTalk();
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

<div
  data-audio-dock="true"
  class="shrink-0 rounded-xl border border-indigo-500/40 bg-white/95 p-2.5 shadow-sm dark:border-indigo-400/35 dark:bg-slate-900/95"
>
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div class="flex items-center gap-1.5">
      <span
        class="h-2 w-2 rounded-full {connState === 'connected'
          ? activity === 'speaking'
            ? 'animate-pulse bg-sky-400'
            : 'animate-pulse bg-indigo-500'
          : connState === 'connecting'
            ? 'animate-pulse bg-amber-400'
            : connState === 'error'
              ? 'bg-rose-500'
              : 'bg-slate-400 dark:bg-slate-600'}"
      ></span>
      <div class="inline-flex rounded-md border border-slate-200 bg-slate-100 p-0.5 text-[11px] dark:border-slate-800 dark:bg-slate-950">
        <button
          type="button"
          onclick={() => (dockTab = 'talk')}
          aria-pressed={dockTab === 'talk'}
          class="rounded px-2 py-0.5 font-semibold transition {dockTab === 'talk'
            ? 'bg-white text-indigo-700 shadow-xs dark:bg-slate-800 dark:text-indigo-200'
            : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
        >
          Talk
        </button>
        <button
          type="button"
          onclick={() => (dockTab = 'coach')}
          aria-pressed={dockTab === 'coach'}
          class="rounded px-2 py-0.5 font-semibold transition {dockTab === 'coach'
            ? 'bg-white text-indigo-700 shadow-xs dark:bg-slate-800 dark:text-indigo-200'
            : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'}"
        >
          Listen &amp; Coach
        </button>
      </div>
      {#if dockTab === 'talk'}
        <span class="rounded-full bg-slate-100 px-2 py-0.5 text-[10px] capitalize text-slate-600 dark:bg-slate-800 dark:text-slate-300">
          {connState === 'connected' ? activity : connState}
        </span>
      {/if}
    </div>

    <div class="flex items-center gap-1.5 text-[11px]">
      {#if dockTab === 'talk'}
        <select
          aria-label="Voice language"
          bind:value={language}
          onchange={applyConfigUpdate}
          class="rounded border border-slate-300 bg-white px-1.5 py-0.5 text-[10px] dark:border-slate-700 dark:bg-slate-950"
        >
          <option value="auto">Auto (DE/EN)</option>
          <option value="en">EN</option>
          <option value="de">DE</option>
        </select>

        <select
          aria-label="Assistant voice"
          bind:value={voice}
          onchange={applyConfigUpdate}
          class="rounded border border-slate-300 bg-white px-1.5 py-0.5 text-[10px] dark:border-slate-700 dark:bg-slate-950"
        >
          <option value="af_heart">af_heart</option>
          <option value="am_adam">am_adam</option>
          <option value="df_victoria">df_victoria</option>
          <option value="dm_martin">dm_martin</option>
        </select>
      {/if}

      <button
        type="button"
        onclick={() => {
          stopTalk();
          onClose();
        }}
        aria-label="Close Audio Dock"
        class="rounded border border-slate-300 px-1.5 py-0.5 text-[10px] text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
      >
        ×
      </button>
    </div>
  </div>

  {#if dockTab === 'talk'}
    {#if errorMsg}
      <div class="mt-2 rounded-md border border-rose-500/40 bg-rose-500/10 px-2.5 py-1 text-[11px] text-rose-700 dark:text-rose-200">
        {errorMsg}
      </div>
    {/if}

    <div class="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 dark:border-slate-800 dark:bg-slate-950/75">
      <div class="flex h-6 items-center gap-1" aria-label="Audio input level meter">
        {#each barMultipliers as mult, idx (idx)}
          <span
            class="w-1 rounded-full transition-all duration-75 {activity === 'speaking'
              ? 'bg-sky-500'
              : activity === 'listening'
                ? 'bg-indigo-500'
                : 'bg-slate-300 dark:bg-slate-700'}"
            style={`height: ${Math.max(18, Math.min(100, Math.round((activity === 'speaking' ? 0.65 : micLevel) * mult * 100)))}%`}
          ></span>
        {/each}
      </div>

      <div class="flex flex-wrap items-center gap-1.5">
        {#if connState === 'disconnected' || connState === 'error'}
          <button
            type="button"
            onclick={() => void startTalk()}
            class="rounded-md bg-indigo-600 px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-indigo-500"
          >
            Start Talk
          </button>
        {:else}
          <button
            type="button"
            onclick={() => (muted = !muted)}
            aria-pressed={muted}
            class="rounded-md border px-2 py-1 text-[11px] font-medium {muted
              ? 'border-amber-500/50 bg-amber-500/20 text-amber-900 dark:text-amber-100'
              : 'border-slate-300 bg-white text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200'}"
          >
            {muted ? 'Unmute' : 'Mute'}
          </button>
          <button
            type="button"
            onclick={handleBargeIn}
            class="rounded-md border border-amber-500/50 bg-amber-500/15 px-2 py-1 text-[11px] font-semibold text-amber-800 dark:text-amber-200"
          >
            Interrupt
          </button>
          <button
            type="button"
            onclick={stopTalk}
            class="rounded-md bg-rose-600 px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-rose-500"
          >
            End
          </button>
        {/if}

        {#if entries.length > 0}
          <button
            type="button"
            disabled={handingOff}
            onclick={() => void handleTransfer()}
            class="rounded-md bg-sky-600 px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
          >
            {handingOff ? 'Sending…' : 'Send to Chat →'}
          </button>
        {/if}
      </div>
    </div>

    {#if entries.length > 0}
      <div class="thin-scroll mt-2 max-h-24 space-y-1 overflow-y-auto rounded-lg border border-slate-200 bg-slate-50 p-2 text-[11px] dark:border-slate-800 dark:bg-slate-950/60">
        {#each entries as entry (entry.id)}
          <div class="leading-snug">
            <span class="font-semibold text-slate-500 dark:text-slate-400">
              {entry.role === 'user' ? 'You:' : 'AI:'}
            </span>
            <span class="ml-1 text-slate-800 dark:text-slate-200">{entry.text}</span>
          </div>
        {/each}
      </div>
    {/if}
  {:else}
    <!-- Listen & Coach extensible shell tab (Pillar 7 ready) -->
    <div class="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-[11px] dark:border-slate-800 dark:bg-slate-950/70">
      <div class="min-w-0 flex-1">
        <div class="font-semibold text-slate-800 dark:text-slate-200">
          Passive Listen &amp; Live Coaching
        </div>
        <div class="text-[10px] text-slate-500 dark:text-slate-400">
          Local PipeWire capture with low-latency meeting notes &amp; non-intrusive nudges (Pillar 7 pipeline).
        </div>
      </div>
      <div class="flex items-center gap-1.5">
        <select
          aria-label="Coaching mode"
          bind:value={coachMode}
          class="rounded border border-slate-300 bg-white px-2 py-1 text-[10px] dark:border-slate-700 dark:bg-slate-900"
        >
          <option value="meeting">Meeting Coach</option>
          <option value="focus">Study / Focus</option>
        </select>
        <span class="rounded-full border border-indigo-500/40 bg-indigo-500/12 px-2 py-0.5 text-[10px] font-semibold text-indigo-700 dark:text-indigo-200">
          Standby
        </span>
      </div>
    </div>
  {/if}
</div>
