import {
  COLOR_SCHEME_STORAGE_KEY,
  DEFAULT_FONT_SCALE,
  FONT_SCALE_STEP,
  FONT_SCALE_STORAGE_KEY,
  applyColorSchemeToDocument,
  applyFontScaleToDocument,
  clampFontScale,
  cycleColorSchemePreference,
  notifyDropdownPrefs,
  parseColorSchemePreference,
  readStoredColorScheme,
  readStoredFontScale,
  readSystemPrefersDark,
  resolveColorScheme,
  writeStoredColorScheme,
  writeStoredFontScale,
  type ColorSchemePreference,
  type ResolvedColorScheme,
} from './theme';

export {
  DEFAULT_FONT_SCALE,
  FONT_SCALE_STEP,
  MAX_FONT_SCALE,
  MIN_FONT_SCALE,
} from './theme';
export type { ColorSchemePreference, ResolvedColorScheme } from './theme';

class ThemeStore {
  preference = $state<ColorSchemePreference>('system');
  systemDark = $state<boolean>(false);
  fontScale = $state<number>(DEFAULT_FONT_SCALE);
  resolved = $derived<ResolvedColorScheme>(resolveColorScheme(this.preference, this.systemDark));

  private initialized = false;
  private cleanupFn: (() => void) | null = null;

  init(): () => void {
    this.preference = readStoredColorScheme();
    this.fontScale = readStoredFontScale();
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
      if (ev.key === COLOR_SCHEME_STORAGE_KEY) {
        this.preference = parseColorSchemePreference(ev.newValue);
        this.syncDom();
      } else if (ev.key === FONT_SCALE_STORAGE_KEY) {
        this.fontScale = clampFontScale(ev.newValue);
        this.syncDom();
      }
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
    notifyDropdownPrefs({ color_scheme: normalized });
    this.syncDom();
  }

  cycle(): ColorSchemePreference {
    const next = cycleColorSchemePreference(this.preference);
    this.setPreference(next);
    return next;
  }

  setFontScale(next: number): void {
    const clamped = clampFontScale(next);
    this.fontScale = clamped;
    writeStoredFontScale(clamped);
    notifyDropdownPrefs({ font_scale: clamped });
    applyFontScaleToDocument(clamped);
  }

  stepFontScale(deltaSteps: number): number {
    const next = clampFontScale(this.fontScale + deltaSteps * FONT_SCALE_STEP);
    this.setFontScale(next);
    return next;
  }

  resetFontScale(): void {
    this.setFontScale(DEFAULT_FONT_SCALE);
  }

  private syncDom(): void {
    const resolved = resolveColorScheme(this.preference, this.systemDark);
    applyColorSchemeToDocument(this.preference, resolved);
    applyFontScaleToDocument(this.fontScale);
  }
}

export const themeStore = new ThemeStore();

export function initTheme(): () => void {
  return themeStore.init();
}
