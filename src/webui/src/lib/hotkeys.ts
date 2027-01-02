import type { RouteView } from './types';

export type HotkeyCategory =
  | 'global'
  | 'spatial'
  | 'navigation'
  | 'actions'
  | 'escape';

export interface HotkeyEntry {
  id: string;
  chords: string[];
  label: string;
  description: string;
  category: HotkeyCategory;
  categoryLabel: string;
  scope: 'desktop' | 'in-app';
}

export const HOTKEY_CATEGORY_LABELS: Readonly<Record<HotkeyCategory, string>> = {
  global: 'Global Desktop Hotkeys (GNOME 51)',
  spatial: '2D Spatial Grid & Viewport',
  navigation: 'Search, Focus Halo & List Move',
  actions: 'Card & Approval Actions (Halo Target)',
  escape: 'Layered Escape',
};

export const GLOBAL_DESKTOP_HOTKEYS: readonly HotkeyEntry[] = [
  {
    id: 'global-console',
    chords: ['Super+Shift+<'],
    label: 'Toggle Console (<30 ms)',
    description: 'Central MyPAI key — opens/hides the right-docked console in its last state.',
    category: 'global',
    categoryLabel: HOTKEY_CATEGORY_LABELS.global,
    scope: 'desktop',
  },
  {
    id: 'global-inbox',
    chords: ['Super+Shift+A'],
    label: 'Open Attention Inbox',
    description: 'Summons the Console directly on pending Approvals & Questions.',
    category: 'global',
    categoryLabel: HOTKEY_CATEGORY_LABELS.global,
    scope: 'desktop',
  },
  {
    id: 'global-mode',
    chords: ['Super+Shift+Y'],
    label: 'Toggle Half (50%) ↔ Full (100%) Console',
    description: 'Switches Console width between right-docked 50% and full monitor width.',
    category: 'global',
    categoryLabel: HOTKEY_CATEGORY_LABELS.global,
    scope: 'desktop',
  },
  {
    id: 'global-capture',
    chords: ['Super+Shift+S'],
    label: 'Interactive Screen Capture',
    description: 'Captures a screen region and attaches it cleanly to Unified Chat.',
    category: 'global',
    categoryLabel: HOTKEY_CATEGORY_LABELS.global,
    scope: 'desktop',
  },
  {
    id: 'global-dictate',
    chords: ['Ctrl+Alt+Space'],
    label: 'Voice 1 · Dictate, Clean & Paste',
    description: 'Records speech locally, cleans punctuation, and pastes into the focused app.',
    category: 'global',
    categoryLabel: HOTKEY_CATEGORY_LABELS.global,
    scope: 'desktop',
  },
  {
    id: 'global-voicenote',
    chords: ['Super+Shift+E'],
    label: 'Voice 2 · Quick Voice Note',
    description: 'Records a quick voice note routed to bodyscale, tasks, or inbox.',
    category: 'global',
    categoryLabel: HOTKEY_CATEGORY_LABELS.global,
    scope: 'desktop',
  },
  {
    id: 'global-voice-live',
    chords: ['Super+Shift+C'],
    label: 'Voice 3 · Live Voice / Audio Dock',
    description: 'Toggles live voice conversation or Listen & Coach dock.',
    category: 'global',
    categoryLabel: HOTKEY_CATEGORY_LABELS.global,
    scope: 'desktop',
  },
] as const;

export const IN_APP_HOTKEYS: readonly HotkeyEntry[] = [
  {
    id: 'spatial-vertical',
    chords: ['Alt+Shift+W/S', 'Alt+Shift+↑/↓'],
    label: 'Move vertically across rows',
    description: 'Slides smoothly across Chat (1) ↓ Board (2) ↓ PIM (3) ↓ Sessions (4) ↓ Host (5).',
    category: 'spatial',
    categoryLabel: HOTKEY_CATEGORY_LABELS.spatial,
    scope: 'in-app',
  },
  {
    id: 'spatial-horizontal',
    chords: ['Alt+Shift+A/D', 'Alt+Shift+←/→'],
    label: 'Slide horizontal depth / focus',
    description: 'Drills deeper right (Main → Detail → Fullscreen) or steps back left.',
    category: 'spatial',
    categoryLabel: HOTKEY_CATEGORY_LABELS.spatial,
    scope: 'in-app',
  },
  {
    id: 'spatial-jump',
    chords: ['F1–F5', 'Alt+1..5 (Console)', 'Alt+Shift+1..5'],
    label: 'Direct view jump (works inside inputs)',
    description: '1 Chat · 2 Board · 3 PIM · 4 Sessions · 5 Host. Plain 1..5 stays free for sub-tabs & Ask options.',
    category: 'spatial',
    categoryLabel: HOTKEY_CATEGORY_LABELS.spatial,
    scope: 'in-app',
  },
  {
    id: 'spatial-console-mode',
    chords: ['Alt+Shift+F', 'f'],
    label: 'Toggle Half (50%) ↔ Full (100%)',
    description: 'Switches between single half-page and side-by-side 2-pane Full-GUI.',
    category: 'spatial',
    categoryLabel: HOTKEY_CATEGORY_LABELS.spatial,
    scope: 'in-app',
  },
  {
    id: 'nav-pane-tab',
    chords: ['Tab'],
    label: 'Switch Left ↔ Right pane focus',
    description: 'Moves keyboard focus between the adjacent left and right half-pages.',
    category: 'spatial',
    categoryLabel: HOTKEY_CATEGORY_LABELS.spatial,
    scope: 'in-app',
  },
  {
    id: 'nav-search',
    chords: ['/'],
    label: 'Focus search input',
    description: 'Search stays unfocused by default so single-key shortcuts never clash with typing.',
    category: 'navigation',
    categoryLabel: HOTKEY_CATEGORY_LABELS.navigation,
    scope: 'in-app',
  },
  {
    id: 'nav-hotkeys',
    chords: ['?', '/hotkeys'],
    label: 'Open searchable Hotkeys modal',
    description: 'Opens this searchable shortcut reference from any slide or view.',
    category: 'navigation',
    categoryLabel: HOTKEY_CATEGORY_LABELS.navigation,
    scope: 'in-app',
  },
  {
    id: 'nav-font-scale',
    chords: ['Ctrl++', 'Ctrl+-', 'Ctrl+0'],
    label: 'Adjust Console font size',
    description: 'Scales Console & WebUI text (80%–140%, 5% steps) or resets to 100% (also in Host header).',
    category: 'navigation',
    categoryLabel: HOTKEY_CATEGORY_LABELS.navigation,
    scope: 'in-app',
  },
  {
    id: 'nav-composer',
    chords: ['i'],
    label: 'Focus Chat composer',
    description: 'Jumps to Chat (1) and places the cursor inside the message composer.',
    category: 'navigation',
    categoryLabel: HOTKEY_CATEGORY_LABELS.navigation,
    scope: 'in-app',
  },
  {
    id: 'nav-composer-scroll',
    chords: ['PgUp / PgDn', 'Shift+PgUp / Shift+PgDn'],
    label: 'Scroll Chat timeline while typing',
    description: 'Smoothly scrolls chat history even while the composer textarea has focus.',
    category: 'navigation',
    categoryLabel: HOTKEY_CATEGORY_LABELS.navigation,
    scope: 'in-app',
  },
  {
    id: 'nav-list-move',
    chords: ['↑ / ↓', 'w / s', 'j / k'],
    label: 'Move Focus Halo',
    description: 'Steps the Focus Halo ring across sessions, turns, board cards, inbox items, and bio options.',
    category: 'navigation',
    categoryLabel: HOTKEY_CATEGORY_LABELS.navigation,
    scope: 'in-app',
  },
  {
    id: 'nav-halo-toggle',
    chords: ['Alt+Shift+H'],
    label: 'Toggle Focus Halo ON/OFF',
    description: 'Enables or hides the focus halo ring (also configurable in Host → Presence & Config).',
    category: 'navigation',
    categoryLabel: HOTKEY_CATEGORY_LABELS.navigation,
    scope: 'in-app',
  },
  {
    id: 'nav-subtabs',
    chords: ['1..4'],
    label: 'Remembered sub-tabs / Ask options',
    description: '1 Overview · 2 Plan · 3 Evidence & Diff · 4 Activity on Board cards, or picks Ask option.',
    category: 'navigation',
    categoryLabel: HOTKEY_CATEGORY_LABELS.navigation,
    scope: 'in-app',
  },
  {
    id: 'act-approve',
    chords: ['a'],
    label: 'Approve / Promote / Ship',
    description: 'Unified positive action on the focused approval, plan, idea, or review card.',
    category: 'actions',
    categoryLabel: HOTKEY_CATEGORY_LABELS.actions,
    scope: 'in-app',
  },
  {
    id: 'act-deny',
    chords: ['x'],
    label: 'Deny / Dismiss',
    description: 'Opens optional-note deny/dismiss modal (Enter confirms, Esc cancels).',
    category: 'actions',
    categoryLabel: HOTKEY_CATEGORY_LABELS.actions,
    scope: 'in-app',
  },
  {
    id: 'act-edit',
    chords: ['e'],
    label: 'Detail / Edit',
    description: 'Opens card editor modal or slides into the Detail half-pane.',
    category: 'actions',
    categoryLabel: HOTKEY_CATEGORY_LABELS.actions,
    scope: 'in-app',
  },
  {
    id: 'act-discuss',
    chords: ['d'],
    label: 'Discuss in Chat',
    description: 'Sends the focused card or item context straight into Unified Chat.',
    category: 'actions',
    categoryLabel: HOTKEY_CATEGORY_LABELS.actions,
    scope: 'in-app',
  },
  {
    id: 'act-verify',
    chords: ['v', 'Shift+V'],
    label: 'Verify Applicable (Shift+V: Verify All)',
    description: 'Checks whether the card (or all backlog/ideas) is still applicable against HEAD.',
    category: 'actions',
    categoryLabel: HOTKEY_CATEGORY_LABELS.actions,
    scope: 'in-app',
  },
  {
    id: 'act-merge',
    chords: ['m'],
    label: 'Merge (with Target ↔ Source swap)',
    description: 'Opens side-by-side Target vs. Source merge modal with 1-key swap.',
    category: 'actions',
    categoryLabel: HOTKEY_CATEGORY_LABELS.actions,
    scope: 'in-app',
  },
  {
    id: 'act-park',
    chords: ['p'],
    label: 'Park / Resume',
    description: 'Opens Park modal (blocked / someday / paused-in-review) or resumes parked card.',
    category: 'actions',
    categoryLabel: HOTKEY_CATEGORY_LABELS.actions,
    scope: 'in-app',
  },
  {
    id: 'act-replan',
    chords: ['r'],
    label: 'Replan (Fresh vs. Extend)',
    description: 'Rewinds planned, review, or approved-to-ship card with Fresh or Extend mode.',
    category: 'actions',
    categoryLabel: HOTKEY_CATEGORY_LABELS.actions,
    scope: 'in-app',
  },
  {
    id: 'act-delete',
    chords: ['Del'],
    label: 'Delete card',
    description: 'Opens permanent delete confirmation modal for the focused Work Board card (Enter confirms, Esc cancels).',
    category: 'actions',
    categoryLabel: HOTKEY_CATEGORY_LABELS.actions,
    scope: 'in-app',
  },
  {
    id: 'esc-layer-1',
    chords: ['Esc · 1'],
    label: 'Close open modal',
    description: 'Dismisses the topmost action modal (Replan, Park, Merge, Edit, Deny).',
    category: 'escape',
    categoryLabel: HOTKEY_CATEGORY_LABELS.escape,
    scope: 'in-app',
  },
  {
    id: 'esc-layer-2',
    chords: ['Esc · 2'],
    label: 'Clear search / close /hotkeys',
    description: 'Closes the /hotkeys modal or clears active search filter text.',
    category: 'escape',
    categoryLabel: HOTKEY_CATEGORY_LABELS.escape,
    scope: 'in-app',
  },
  {
    id: 'esc-layer-3',
    chords: ['Esc · 3'],
    label: 'Step horizontal depth back ←',
    description: 'Steps back from Fullscreen → Detail → Main (or closes Host drawer).',
    category: 'escape',
    categoryLabel: HOTKEY_CATEGORY_LABELS.escape,
    scope: 'in-app',
  },
] as const;

export const ALL_HOTKEYS: readonly HotkeyEntry[] = [
  ...IN_APP_HOTKEYS,
  ...GLOBAL_DESKTOP_HOTKEYS,
];

export const HOTKEY_CATEGORY_ORDER: readonly HotkeyCategory[] = [
  'spatial',
  'navigation',
  'actions',
  'escape',
  'global',
] as const;

export function filterHotkeys(
  query: string,
  entries: readonly HotkeyEntry[] = ALL_HOTKEYS,
): HotkeyEntry[] {
  const tokens = query
    .trim()
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean);
  if (tokens.length === 0) return [...entries];

  return entries.filter((entry) => {
    const haystack = [
      entry.label,
      entry.description,
      entry.categoryLabel,
      entry.category,
      entry.scope,
      ...entry.chords,
    ]
      .join(' ')
      .toLowerCase();
    return tokens.every((tok) => haystack.includes(tok));
  });
}

export function groupHotkeysByCategory(
  entries: readonly HotkeyEntry[],
): Array<{ category: HotkeyCategory; label: string; items: HotkeyEntry[] }> {
  const map = new Map<HotkeyCategory, HotkeyEntry[]>();
  for (const item of entries) {
    const list = map.get(item.category) ?? [];
    list.push(item);
    map.set(item.category, list);
  }
  const out: Array<{ category: HotkeyCategory; label: string; items: HotkeyEntry[] }> = [];
  for (const cat of HOTKEY_CATEGORY_ORDER) {
    const items = map.get(cat);
    if (items && items.length > 0) {
      out.push({ category: cat, label: HOTKEY_CATEGORY_LABELS[cat], items });
    }
  }
  return out;
}

export function isEditableEventTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable;
}

const VIEW_BY_SLOT: readonly RouteView[] = ['chat', 'board', 'pim', 'sessions', 'host'];

/**
 * Resolve F1–F5 everywhere (Console + WebUI, even inside inputs/textareas):
 * F1=Chat · F2=Board · F3=PIM · F4=Sessions · F5=Host.
 */
export function resolveFunctionKeyRowJump(
  ev: Pick<KeyboardEvent, 'altKey' | 'shiftKey' | 'ctrlKey' | 'metaKey' | 'key' | 'code'>,
): RouteView | null {
  if (ev.altKey || ev.shiftKey || ev.ctrlKey || ev.metaKey) return null;
  const fMap: Record<string, RouteView> = {
    F1: 'chat',
    F2: 'board',
    F3: 'pim',
    F4: 'sessions',
    F5: 'host',
  };
  return fMap[ev.key] ?? fMap[ev.code] ?? null;
}

/**
 * Resolve Alt+1..5 inside standalone Console (`?surface=console`), where browser tab
 * switching does not compete.
 */
export function resolveAltRowJump(
  ev: Pick<KeyboardEvent, 'altKey' | 'shiftKey' | 'ctrlKey' | 'metaKey' | 'code' | 'key'>,
  isConsoleSurface: boolean,
): RouteView | null {
  if (!isConsoleSurface || !ev.altKey || ev.shiftKey || ev.ctrlKey || ev.metaKey) return null;
  if (ev.code === 'Digit1' || ev.key === '1') return VIEW_BY_SLOT[0];
  if (ev.code === 'Digit2' || ev.key === '2') return VIEW_BY_SLOT[1];
  if (ev.code === 'Digit3' || ev.key === '3') return VIEW_BY_SLOT[2];
  if (ev.code === 'Digit4' || ev.key === '4') return VIEW_BY_SLOT[3];
  if (ev.code === 'Digit5' || ev.key === '5') return VIEW_BY_SLOT[4];
  return null;
}

/**
 * Resolve Alt+Shift+1..5 to the exact 5 spatial rows using `ev.code` first
 * for conflict-free German ISO QWERTZ (`1..5` shifted produce `!"§$%`).
 */
export function resolveAltShiftRowJump(
  ev: Pick<KeyboardEvent, 'altKey' | 'shiftKey' | 'ctrlKey' | 'metaKey' | 'code' | 'key'>,
): RouteView | null {
  if (!ev.altKey || !ev.shiftKey || ev.ctrlKey || ev.metaKey) return null;
  if (ev.code === 'Digit1' || ev.key === '1' || ev.key === '!') return VIEW_BY_SLOT[0];
  if (ev.code === 'Digit2' || ev.key === '2' || ev.key === '"') return VIEW_BY_SLOT[1];
  if (ev.code === 'Digit3' || ev.key === '3' || ev.key === '§') return VIEW_BY_SLOT[2];
  if (ev.code === 'Digit4' || ev.key === '4' || ev.key === '$') return VIEW_BY_SLOT[3];
  if (ev.code === 'Digit5' || ev.key === '5' || ev.key === '%') return VIEW_BY_SLOT[4];
  return null;
}

export function resolveAltShiftVerticalDelta(
  ev: Pick<KeyboardEvent, 'altKey' | 'shiftKey' | 'ctrlKey' | 'metaKey' | 'code' | 'key'>,
): -1 | 1 | null {
  if (!ev.altKey || !ev.shiftKey || ev.ctrlKey || ev.metaKey) return null;
  const k = ev.key.toLowerCase();
  if (ev.code === 'KeyW' || k === 'w' || ev.key === 'ArrowUp') return -1;
  if (ev.code === 'KeyS' || k === 's' || ev.key === 'ArrowDown') return 1;
  return null;
}

export function resolveAltShiftHorizontalDelta(
  ev: Pick<KeyboardEvent, 'altKey' | 'shiftKey' | 'ctrlKey' | 'metaKey' | 'code' | 'key'>,
): -1 | 1 | null {
  if (!ev.altKey || !ev.shiftKey || ev.ctrlKey || ev.metaKey) return null;
  const k = ev.key.toLowerCase();
  if (ev.code === 'KeyA' || k === 'a' || ev.key === 'ArrowLeft') return -1;
  if (ev.code === 'KeyD' || k === 'd' || ev.key === 'ArrowRight') return 1;
  return null;
}
