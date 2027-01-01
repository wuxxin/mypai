import { createSharedClockController, DEFAULT_CLOCK_INTERVAL_MS } from './clock';

/**
 * Single shared reactive clock store (`nowMs`, 30s interval, auto-paused when tab is hidden).
 * Replaces ad-hoc `setInterval` timers across views and drawer components.
 */
class ClockStore {
  nowMs = $state<number>(Date.now());

  private controller = createSharedClockController({
    intervalMs: DEFAULT_CLOCK_INTERVAL_MS,
    onTick: (ts) => {
      this.nowMs = ts;
    },
  });

  start(): () => void {
    return this.controller.start();
  }

  stop(): void {
    this.controller.stop();
  }

  tick(): number {
    return this.controller.tick();
  }

  get isRunning(): boolean {
    return this.controller.isRunning;
  }

  get isPaused(): boolean {
    return this.controller.isPaused;
  }
}

export const clockStore = new ClockStore();
