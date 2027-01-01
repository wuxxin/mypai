import { describe, expect, test } from 'bun:test';
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

const WEB_ROOT = join(import.meta.dir, '..');
const SRC_ROOT = join(WEB_ROOT, 'src');

function collectFiles(dir: string): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...collectFiles(full));
    } else if (entry.name.endsWith('.ts') || entry.name.endsWith('.svelte')) {
      out.push(full);
    }
  }
  return out;
}

describe('Phase 13 SPA CSP & security invariants', () => {
  test('index.html has zero inline scripts and zero csrf-token meta tags', () => {
    const html = readFileSync(join(WEB_ROOT, 'index.html'), 'utf-8');
    expect(html).not.toMatch(/<meta[^>]+csrf-token/i);
    expect(html).not.toMatch(/<html[^>]+class=["'][^"']*\bdark\b/i);
    expect(html).toContain('<meta name="color-scheme" content="dark light"');
    // Only external module script tag allowed
    const scriptTags = html.match(/<script[\s\S]*?<\/script>/gi) ?? [];
    for (const tag of scriptTags) {
      expect(tag).toMatch(/<script\s+type="module"\s+src="\/src\/main\.ts"><\/script>/);
    }
    const appCss = readFileSync(join(SRC_ROOT, 'app.css'), 'utf-8');
    expect(appCss).toContain('@custom-variant dark');
    expect(appCss).toContain('light-dark(');
  });

  test('src/** contains zero eval, Function constructor, or meta csrf-token reads', () => {
    const files = collectFiles(SRC_ROOT);
    expect(files.length).toBeGreaterThan(10);
    for (const file of files) {
      const content = readFileSync(file, 'utf-8');
      expect(content).not.toMatch(/\beval\s*\(/);
      expect(content).not.toMatch(/\bnew\s+Function\s*\(/);
      expect(content).not.toMatch(/meta\[name=["']csrf-token["']\]/i);
    }
  });

  test('BoardInspectorPane renders diff.html inside sandbox="allow-scripts" iframe', () => {
    const inspector = readFileSync(join(SRC_ROOT, 'components', 'BoardInspectorPane.svelte'), 'utf-8');
    expect(inspector).toContain('sandbox="allow-scripts"');
    expect(inspector).toContain('boardEvidenceDiffUrl');
  });

  test('PimView is strictly read-only (zero reply/delete/flag/compose mutation controls)', () => {
    const pimView = readFileSync(join(SRC_ROOT, 'components', 'PimView.svelte'), 'utf-8');
    expect(pimView).toContain('Read-Only');
    expect(pimView).not.toMatch(/\b(Reply|Delete|Flag|Compose|Trash|Archive)\b/);
  });
});
