export const DEFAULT_CLOCK_INTERVAL_MS = 30_000;

export interface VisibilityDocumentLike {
  visibilityState: string;
  addEventListener(type: string, listener: () => void): void;
  removeEventListener(type: string, listener: () => void): void;
}

export interface SharedClockControllerOptions {
  intervalMs?: number;
  nowFn?: () => number;
  doc?: VisibilityDocumentLike | null;
  setIntervalFn?: (fn: () => void, ms: number) => ReturnType<typeof setInterval>;
  clearIntervalFn?: (id: ReturnType<typeof setInterval>) => void;
  onTick: (nowMs: number) => void;
}

export interface SharedClockController {
  start(): () => void;
  stop(): void;
  tick(): number;
  readonly isRunning: boolean;
  readonly isPaused: boolean;
}

/**
 * Shared periodic clock controller that automatically pauses its interval when
 * `document.visibilityState === 'hidden'` and resumes with an immediate tick when visible.
 */
export function createSharedClockController(
  opts: SharedClockControllerOptions,
): SharedClockController {
  const intervalMs = opts.intervalMs ?? DEFAULT_CLOCK_INTERVAL_MS;
  const nowFn = opts.nowFn ?? Date.now;
  const setIntervalFn = opts.setIntervalFn ?? setInterval;
  const clearIntervalFn = opts.clearIntervalFn ?? clearInterval;
  const doc =
    opts.doc !== undefined ? opts.doc : typeof document !== 'undefined' ? document : null;

  let timer: ReturnType<typeof setInterval> | null = null;
  let started = false;
  let paused = false;

  function clearTimer(): void {
    if (timer !== null) {
      clearIntervalFn(timer);
      timer = null;
    }
  }

  function startTimer(): void {
    if (timer !== null) return;
    timer = setIntervalFn(() => {
      opts.onTick(nowFn());
    }, intervalMs);
  }

  function handleVisibilityChange(): void {
    if (!started || !doc) return;
    if (doc.visibilityState === 'hidden') {
      paused = true;
      clearTimer();
    } else {
      paused = false;
      opts.onTick(nowFn());
      startTimer();
    }
  }

  function stop(): void {
    if (!started && timer === null) return;
    started = false;
    paused = false;
    clearTimer();
    if (doc) {
      doc.removeEventListener('visibilitychange', handleVisibilityChange);
    }
  }

  function start(): () => void {
    if (!started) {
      started = true;
      if (doc) {
        doc.addEventListener('visibilitychange', handleVisibilityChange);
      }
      if (doc && doc.visibilityState === 'hidden') {
        paused = true;
        clearTimer();
      } else {
        paused = false;
        opts.onTick(nowFn());
        startTimer();
      }
    }
    return stop;
  }

  function tick(): number {
    const next = nowFn();
    opts.onTick(next);
    return next;
  }

  return {
    start,
    stop,
    tick,
    get isRunning() {
      return timer !== null;
    },
    get isPaused() {
      return started && paused;
    },
  };
}
