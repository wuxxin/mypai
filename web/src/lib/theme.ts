export type ColorSchemePreference = 'system' | 'light' | 'dark';
export type ResolvedColorScheme = 'light' | 'dark';

export const COLOR_SCHEME_STORAGE_KEY = 'mypai-color-scheme';

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export interface MediaQueryListLike {
  matches: boolean;
  addEventListener?: (type: 'change', listener: (ev: { matches: boolean }) => void) => void;
  removeEventListener?: (type: 'change', listener: (ev: { matches: boolean }) => void) => void;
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
