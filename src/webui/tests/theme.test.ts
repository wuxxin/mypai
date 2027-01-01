import { describe, expect, test } from 'bun:test';
import {
  COLOR_SCHEME_STORAGE_KEY,
  DEFAULT_FONT_SCALE,
  FONT_SCALE_STORAGE_KEY,
  MAX_FONT_SCALE,
  MIN_FONT_SCALE,
  applyColorSchemeToDocument,
  applyFontScaleToDocument,
  clampFontScale,
  cycleColorSchemePreference,
  parseColorSchemePreference,
  readStoredColorScheme,
  readStoredFontScale,
  resolveColorScheme,
  writeStoredColorScheme,
  writeStoredFontScale,
  type StorageLike,
} from '../src/lib/theme';

class MemoryStorage implements StorageLike {
  private map = new Map<string, string>();
  getItem(key: string): string | null {
    return this.map.get(key) ?? null;
  }
  setItem(key: string, value: string): void {
    this.map.set(key, value);
  }
}

describe('Color-scheme theme helpers', () => {
  test('defaults to system on missing or invalid storage values', () => {
    const storage = new MemoryStorage();
    expect(readStoredColorScheme(storage)).toBe('system');
    storage.setItem(COLOR_SCHEME_STORAGE_KEY, 'sepia');
    expect(readStoredColorScheme(storage)).toBe('system');
    expect(parseColorSchemePreference('light')).toBe('light');
    expect(parseColorSchemePreference('dark')).toBe('dark');
    expect(parseColorSchemePreference(undefined)).toBe('system');
  });

  test('persists and reads back valid preferences and handles storage exceptions', () => {
    const storage = new MemoryStorage();
    writeStoredColorScheme('light', storage);
    expect(storage.getItem(COLOR_SCHEME_STORAGE_KEY)).toBe('light');
    expect(readStoredColorScheme(storage)).toBe('light');

    writeStoredColorScheme('dark', storage);
    expect(readStoredColorScheme(storage)).toBe('dark');

    const throwingStorage: StorageLike = {
      getItem() {
        throw new Error('blocked');
      },
      setItem() {
        throw new Error('blocked');
      },
    };
    expect(() => writeStoredColorScheme('dark', throwingStorage)).not.toThrow();
    expect(readStoredColorScheme(throwingStorage)).toBe('system');
  });

  test('resolves system preference dynamically from matchMedia state', () => {
    expect(resolveColorScheme('system', true)).toBe('dark');
    expect(resolveColorScheme('system', false)).toBe('light');
    expect(resolveColorScheme('light', true)).toBe('light');
    expect(resolveColorScheme('dark', false)).toBe('dark');
  });

  test('cycles system -> light -> dark -> system cleanly', () => {
    expect(cycleColorSchemePreference('system')).toBe('light');
    expect(cycleColorSchemePreference('light')).toBe('dark');
    expect(cycleColorSchemePreference('dark')).toBe('system');
  });

  test('applies html classes and updates meta color-scheme cleanly', () => {
    const classes = new Set<string>(['dark']);
    let metaContent = 'dark light';
    const fakeDoc = {
      documentElement: {
        classList: {
          toggle(name: string, force?: boolean) {
            if (force) classes.add(name);
            else classes.delete(name);
            return Boolean(force);
          },
        },
        dataset: {} as Record<string, string>,
      },
      querySelector(sel: string) {
        if (sel === 'meta[name="color-scheme"]') {
          return {
            setAttribute(attr: string, val: string) {
              if (attr === 'content') metaContent = val;
            },
          };
        }
        return null;
      },
    } as unknown as Document;

    applyColorSchemeToDocument('light', 'light', fakeDoc);
    expect(classes.has('light')).toBe(true);
    expect(classes.has('dark')).toBe(false);
    expect(metaContent).toBe('light');

    applyColorSchemeToDocument('system', 'dark', fakeDoc);
    expect(classes.has('dark')).toBe(true);
    expect(classes.has('light')).toBe(false);
    expect(metaContent).toBe('dark light');
  });

  test('clamps, persists, and applies Console font scale (80%..140%, 5% steps)', () => {
    const storage = new MemoryStorage();
    expect(readStoredFontScale(storage)).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale('bogus')).toBe(100);
    expect(clampFontScale(50)).toBe(MIN_FONT_SCALE);
    expect(clampFontScale(200)).toBe(MAX_FONT_SCALE);
    expect(clampFontScale(113)).toBe(115);

    writeStoredFontScale(115, storage);
    expect(storage.getItem(FONT_SCALE_STORAGE_KEY)).toBe('115');
    expect(readStoredFontScale(storage)).toBe(115);

    const props: Record<string, string> = {};
    const style = {
      fontSize: '',
      setProperty(k: string, v: string) {
        props[k] = v;
      },
    };
    const dataset: Record<string, string> = {};
    const fakeDoc = { documentElement: { dataset, style } } as unknown as Document;

    applyFontScaleToDocument(115, fakeDoc);
    expect(dataset.fontScale).toBe('115');
    expect(style.fontSize).toBe('115%');
    expect(props['--mypai-font-scale']).toBe('1.15');

    applyFontScaleToDocument(100, fakeDoc);
    expect(dataset.fontScale).toBe('100');
    expect(style.fontSize).toBe('');
    expect(props['--mypai-font-scale']).toBe('1');
  });
});
