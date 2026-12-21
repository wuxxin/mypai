import {
  COLOR_SCHEME_STORAGE_KEY,
  applyColorSchemeToDocument,
  cycleColorSchemePreference,
  parseColorSchemePreference,
  readStoredColorScheme,
  readSystemPrefersDark,
  resolveColorScheme,
  writeStoredColorScheme,
  type ColorSchemePreference,
  type ResolvedColorScheme,
} from './theme';

export type { ColorSchemePreference, ResolvedColorScheme } from './theme';

class ThemeStore {
  preference = $state<ColorSchemePreference>('system');
  systemDark = $state<boolean>(false);
  resolved = $derived<ResolvedColorScheme>(resolveColorScheme(this.preference, this.systemDark));

  private initialized = false;
  private cleanupFn: (() => void) | null = null;

  init(): () => void {
    this.preference = readStoredColorScheme();
    const mql =
      typeof window !== 'undefined' && typeof window.matchMedia === 'function'
        ? window.matchMedia('(prefers-color-scheme: dark)')
        : null;
    this.systemDark = readSystemPrefersDark(mql);
    this.syncDom();

    if (this.initialized && this.cleanupFn) {
      return this.cleanupFn;
    }
    this.initialized = true;

    const onMediaChange = (ev: MediaQueryListEvent) => {
      this.systemDark = Boolean(ev.matches);
      this.syncDom();
    };

    const onStorage = (ev: StorageEvent) => {
      if (ev.key !== COLOR_SCHEME_STORAGE_KEY) return;
      this.preference = parseColorSchemePreference(ev.newValue);
      this.syncDom();
    };

    mql?.addEventListener?.('change', onMediaChange);
    if (typeof window !== 'undefined') {
      window.addEventListener('storage', onStorage);
    }

    this.cleanupFn = () => {
      mql?.removeEventListener?.('change', onMediaChange);
      if (typeof window !== 'undefined') {
        window.removeEventListener('storage', onStorage);
      }
      this.initialized = false;
      this.cleanupFn = null;
    };
    return this.cleanupFn;
  }

  setPreference(next: ColorSchemePreference): void {
    const normalized = parseColorSchemePreference(next);
    this.preference = normalized;
    writeStoredColorScheme(normalized);
    this.syncDom();
  }

  cycle(): ColorSchemePreference {
    const next = cycleColorSchemePreference(this.preference);
    this.setPreference(next);
    return next;
  }

  private syncDom(): void {
    const resolved = resolveColorScheme(this.preference, this.systemDark);
    applyColorSchemeToDocument(this.preference, resolved);
  }
}

export const themeStore = new ThemeStore();

export function initTheme(): () => void {
  return themeStore.init();
}
