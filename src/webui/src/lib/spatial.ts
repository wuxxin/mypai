import type { BoardInspectorTab } from './board';
import type { StorageLike } from './theme';
import type { RouteView } from './types';

export type ConsoleMode = 'half' | 'full';
export type SpatialDepth = 0 | 1 | 2;

/**
 * Exact 5 vertical rows of the Milestone 22 2D Spatial Slide Matrix:
 * Sessions (row 1) ↑ Chat (row 2, home) ↓ Board (row 3) ↓ PIM+Bio (row 4) ↓ Host (row 5).
 */
export const SPATIAL_ROWS: readonly RouteView[] = [
  'sessions',
  'chat',
  'board',
  'pim',
  'host',
] as const;

export const SPATIAL_HOME_ROW: RouteView = 'chat';

export interface SpatialRowMeta {
  view: RouteView;
  index: number;
  hotkey: string;
  label: string;
  shortLabel: string;
  depths: readonly [string, string, string];
}

export const SPATIAL_ROW_META: Readonly<Record<RouteView, SpatialRowMeta>> = {
  sessions: {
    view: 'sessions',
    index: 0,
    hotkey: '1',
    label: 'Sessions',
    shortLabel: 'Sess',
    depths: ['Roster', 'Live / Weekly', 'Fullscreen'],
  },
  chat: {
    view: 'chat',
    index: 1,
    hotkey: '2',
    label: 'Chat',
    shortLabel: 'Chat',
    depths: ['Unified Chat', 'Attention Inbox', 'Detail'],
  },
  board: {
    view: 'board',
    index: 2,
    hotkey: '3',
    label: 'Work Board',
    shortLabel: 'Board',
    depths: ['Pipeline', 'Card Detail', 'Fullscreen Diff/Plan'],
  },
  pim: {
    view: 'pim',
    index: 3,
    hotkey: '4',
    label: 'PIM + Bio',
    shortLabel: 'PIM',
    depths: ['Agenda & Mail', 'BioFeedback', 'Detail'],
  },
  host: {
    view: 'host',
    index: 4,
    hotkey: '5',
    label: 'Host',
    shortLabel: 'Host',
    depths: ['Presence', 'Sub-Tab', 'Fullscreen'],
  },
};

export function spatialRowIndex(view: RouteView): number {
  const idx = SPATIAL_ROWS.indexOf(view);
  return idx >= 0 ? idx : SPATIAL_ROWS.indexOf(SPATIAL_HOME_ROW);
}

export function stepSpatialRow(current: RouteView, delta: -1 | 1): RouteView {
  const idx = spatialRowIndex(current);
  const nextIdx = Math.max(0, Math.min(SPATIAL_ROWS.length - 1, idx + delta));
  return SPATIAL_ROWS[nextIdx];
}

export function stepSpatialDepth(current: SpatialDepth, delta: -1 | 1): SpatialDepth {
  const next = Math.max(0, Math.min(2, current + delta));
  return next as SpatialDepth;
}

export function rowTrackTransform(activeView: RouteView): string {
  const idx = spatialRowIndex(activeView);
  return `translate3d(0, ${-idx * 100}%, 0)`;
}

export function horizontalSlideTransform(depth: SpatialDepth, mode: ConsoleMode): string {
  if (mode === 'full') {
    // Full-GUI renders 2 adjacent half-pages side-by-side; depth 2 expands fullscreen.
    if (depth >= 2) return 'translate3d(-100%, 0, 0)';
    return 'translate3d(0, 0, 0)';
  }
  return `translate3d(${-depth * 100}%, 0, 0)`;
}

export function createDefaultRowDepths(): Record<RouteView, SpatialDepth> {
  return {
    sessions: 0,
    chat: 0,
    board: 0,
    pim: 0,
    host: 0,
  };
}

export const CONSOLE_MODE_STORAGE_KEY = 'mypai-console-mode';
export const FOCUS_HALO_STORAGE_KEY = 'mypai-focus-halo';
export const BOARD_REMEMBERED_TAB_STORAGE_KEY = 'mypai-board-remembered-tab';

const VALID_BOARD_TABS: ReadonlySet<string> = new Set([
  'overview',
  'plan',
  'diff',
  'run',
  'routing',
]);

function resolveStorage(storage?: StorageLike | null): StorageLike | null {
  if (storage !== undefined) return storage;
  return typeof window !== 'undefined' ? window.localStorage : null;
}

export function readConsoleModePref(
  fallback: ConsoleMode = 'full',
  storage?: StorageLike | null,
): ConsoleMode {
  const target = resolveStorage(storage);
  if (!target) return fallback;
  try {
    const raw = target.getItem(CONSOLE_MODE_STORAGE_KEY);
    if (raw === 'half' || raw === 'full') return raw;
  } catch {
    // Ignore storage read errors
  }
  return fallback;
}

export function writeConsoleModePref(mode: ConsoleMode, storage?: StorageLike | null): void {
  const target = resolveStorage(storage);
  if (!target) return;
  try {
    target.setItem(CONSOLE_MODE_STORAGE_KEY, mode);
  } catch {
    // Ignore storage quota errors
  }
}

export function readFocusHaloPref(fallback = true, storage?: StorageLike | null): boolean {
  const target = resolveStorage(storage);
  if (!target) return fallback;
  try {
    const raw = target.getItem(FOCUS_HALO_STORAGE_KEY);
    if (raw === '1' || raw === 'true' || raw === 'on') return true;
    if (raw === '0' || raw === 'false' || raw === 'off') return false;
  } catch {
    // Ignore storage read errors
  }
  return fallback;
}

export function writeFocusHaloPref(enabled: boolean, storage?: StorageLike | null): void {
  const target = resolveStorage(storage);
  if (!target) return;
  try {
    target.setItem(FOCUS_HALO_STORAGE_KEY, enabled ? 'on' : 'off');
  } catch {
    // Ignore storage quota errors
  }
}

export function readRememberedBoardTab(
  fallback: BoardInspectorTab | null = null,
  storage?: StorageLike | null,
): BoardInspectorTab | null {
  const target = resolveStorage(storage);
  if (!target) return fallback;
  try {
    const raw = target.getItem(BOARD_REMEMBERED_TAB_STORAGE_KEY);
    if (raw && VALID_BOARD_TABS.has(raw)) {
      return raw as BoardInspectorTab;
    }
  } catch {
    // Ignore storage read errors
  }
  return fallback;
}

export function writeRememberedBoardTab(
  tab: BoardInspectorTab,
  storage?: StorageLike | null,
): void {
  const target = resolveStorage(storage);
  if (!target) return;
  try {
    target.setItem(BOARD_REMEMBERED_TAB_STORAGE_KEY, tab);
  } catch {
    // Ignore storage quota errors
  }
}
