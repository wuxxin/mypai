export type ColorSchemePreference = 'system' | 'light' | 'dark';
export type ResolvedColorScheme = 'light' | 'dark';

export const COLOR_SCHEME_STORAGE_KEY = 'mypai-color-scheme';
export const FONT_SCALE_STORAGE_KEY = 'mypai-font-scale';
export const DEFAULT_FONT_SCALE = 100;
export const MIN_FONT_SCALE = 80;
export const MAX_FONT_SCALE = 140;
export const FONT_SCALE_STEP = 5;

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export interface MediaQueryListLike {
  matches: boolean;
  addEventListener?: (type: 'change', listener: (ev: { matches: boolean }) => void) => void;
  removeEventListener?: (type: 'change', listener: (ev: { matches: boolean }) => void) => void;
}

export function clampFontScale(raw: unknown): number {
  const num = typeof raw === 'number' ? raw : typeof raw === 'string' ? Number(raw.trim()) : Number.NaN;
  if (!Number.isFinite(num)) return DEFAULT_FONT_SCALE;
  const snapped = Math.round(num / FONT_SCALE_STEP) * FONT_SCALE_STEP;
  return Math.max(MIN_FONT_SCALE, Math.min(MAX_FONT_SCALE, snapped));
}

export function readStoredFontScale(storage?: StorageLike | null): number {
  const target =
    storage !== undefined
      ? storage
      : typeof window !== 'undefined'
        ? window.localStorage
        : null;
  if (!target) return DEFAULT_FONT_SCALE;
  try {
    return clampFontScale(target.getItem(FONT_SCALE_STORAGE_KEY));
  } catch {
    return DEFAULT_FONT_SCALE;
  }
}

export function writeStoredFontScale(scale: number, storage?: StorageLike | null): void {
  const target =
    storage !== undefined
      ? storage
      : typeof window !== 'undefined'
        ? window.localStorage
        : null;
  if (!target) return;
  try {
    target.setItem(FONT_SCALE_STORAGE_KEY, String(clampFontScale(scale)));
  } catch {
    // Ignore storage quota / privacy mode errors; in-memory font scale still applies.
  }
}

export function applyFontScaleToDocument(scale: number, doc?: Document | null): void {
  const target = doc !== undefined ? doc : typeof document !== 'undefined' ? document : null;
  if (!target) return;
  const clamped = clampFontScale(scale);
  const root = target.documentElement;
  if (root) {
    root.dataset.fontScale = String(clamped);
    root.style.fontSize = clamped === DEFAULT_FONT_SCALE ? '' : `${clamped}%`;
    root.style.setProperty('--mypai-font-scale', String(clamped / 100));
  }
}

export function parseColorSchemePreference(raw: unknown): ColorSchemePreference {
  if (raw === 'light' || raw === 'dark' || raw === 'system') {
    return raw;
  }
  return 'system';
}

export function resolveColorScheme(
  preference: ColorSchemePreference,
  systemDark: boolean,
): ResolvedColorScheme {
  if (preference === 'light') return 'light';
  if (preference === 'dark') return 'dark';
  return systemDark ? 'dark' : 'light';
}

export function cycleColorSchemePreference(current: ColorSchemePreference): ColorSchemePreference {
  if (current === 'system') return 'light';
  if (current === 'light') return 'dark';
  return 'system';
}

export function readStoredColorScheme(storage?: StorageLike | null): ColorSchemePreference {
  const target =
    storage !== undefined
      ? storage
      : typeof window !== 'undefined'
        ? window.localStorage
        : null;
  if (!target) return 'system';
  try {
    return parseColorSchemePreference(target.getItem(COLOR_SCHEME_STORAGE_KEY));
  } catch {
    return 'system';
  }
}

export function writeStoredColorScheme(
  preference: ColorSchemePreference,
  storage?: StorageLike | null,
): void {
  const target =
    storage !== undefined
      ? storage
      : typeof window !== 'undefined'
        ? window.localStorage
        : null;
  if (!target) return;
  try {
    target.setItem(COLOR_SCHEME_STORAGE_KEY, preference);
  } catch {
    // Ignore storage quota / privacy mode errors; in-memory theme still applies.
  }
}

export function applyColorSchemeToDocument(
  preference: ColorSchemePreference,
  resolved: ResolvedColorScheme,
  doc?: Document | null,
): void {
  const target = doc !== undefined ? doc : typeof document !== 'undefined' ? document : null;
  if (!target) return;

  const root = target.documentElement;
  if (root) {
    root.classList.toggle('dark', resolved === 'dark');
    root.classList.toggle('light', resolved === 'light');
    root.dataset.colorScheme = preference;
  }

  const meta = target.querySelector?.('meta[name="color-scheme"]');
  if (meta) {
    meta.setAttribute('content', preference === 'system' ? 'dark light' : preference);
  }
}

export function readSystemPrefersDark(mql?: MediaQueryListLike | null): boolean {
  if (mql) return Boolean(mql.matches);
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    return Boolean(window.matchMedia('(prefers-color-scheme: dark)').matches);
  }
  return false;
}

export function notifyDropdownPrefs(patch: {
  console_mode?: 'half' | 'full';
  color_scheme?: ColorSchemePreference;
  font_scale?: number;
  focus_halo?: boolean;
}): void {
  if (typeof window === 'undefined') return;
  const webkitHandlers = (
    window as Window & {
      webkit?: {
        messageHandlers?: {
          mypaiDropdown?: { postMessage: (payload: Record<string, unknown>) => void };
        };
      };
    }
  ).webkit?.messageHandlers;
  webkitHandlers?.mypaiDropdown?.postMessage({ action: 'save_prefs', ...patch });
}
