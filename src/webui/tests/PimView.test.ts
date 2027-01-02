import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { compile, compileModule, preprocess } from 'svelte/compiler';
import { render } from 'svelte/server';
import ts from 'typescript';
import type { PimUiSnapshotResponse } from '../src/lib/types';

let sveltePluginRegistered = false;
function ensureSvelteTestPlugin(): void {
  if (sveltePluginRegistered) return;
  sveltePluginRegistered = true;

  Bun.plugin({
    name: 'svelte5-ssr-pimview-test-loader',
    setup(build) {
      build.onLoad({ filter: /\.svelte\.ts$/ }, async (args) => {
        const source = readFileSync(args.path, 'utf8');
        const stripped = ts.transpileModule(source, {
          compilerOptions: {
            target: ts.ScriptTarget.ESNext,
            module: ts.ModuleKind.ESNext,
            verbatimModuleSyntax: true,
          },
        }).outputText;
        const compiled = compileModule(stripped, {
          filename: args.path,
          generate: 'server',
        });
        return { contents: compiled.js.code, loader: 'js' };
      });

      build.onLoad({ filter: /\.svelte$/ }, async (args) => {
        const source = readFileSync(args.path, 'utf8');
        const pre = await preprocess(
          source,
          {
            script: ({ content, attributes }) => {
              if (attributes.lang === 'ts') {
                return {
                  code: ts.transpileModule(content, {
                    compilerOptions: {
                      target: ts.ScriptTarget.ESNext,
                      module: ts.ModuleKind.ESNext,
                      verbatimModuleSyntax: true,
                    },
                  }).outputText,
                };
              }
              return { code: content };
            },
          },
          { filename: args.path },
        );
        const compiled = compile(pre.code, {
          filename: args.path,
          generate: 'server',
        });
        return { contents: compiled.js.code, loader: 'js' };
      });
    },
  });
}

type PimSnapshotWithDegraded = PimUiSnapshotResponse & { degraded?: boolean };

function makeHealthyPim(): PimSnapshotWithDegraded {
  return {
    configured: true,
    stale: false,
    degraded: false,
    generated_at: '2026-12-25T09:00:00Z',
    in_meeting: false,
    active_event: null,
    next_event: null,
    next_event_in_minutes: null,
    calendar: {
      configured: true,
      today: [
        {
          title: 'Daily Standup',
          start: '2026-12-25 09:30',
          end: '2026-12-25 09:45',
          calendar: 'work',
          location: 'Room A',
          all_day: false,
        },
      ],
      upcoming: [],
    },
    mail: {
      configured: true,
      unread_count: 1,
      envelopes: [
        {
          id: '10',
          subject: 'Release Checklist',
          from: 'Alice',
          date: '2026-12-25T08:15:00Z',
          unread: true,
        },
      ],
    },
    contacts: {
      configured: true,
      count: 12,
    },
    errors: {},
  };
}

describe('Phase 20 PimView degraded & error visibility', () => {
  test('renders healthy agenda and inbox without degraded banner', async () => {
    ensureSvelteTestPlugin();
    const { default: PimView } = await import('../src/components/PimView.svelte');
    const { body } = render(PimView, {
      props: {
        initialSubTab: 'agenda',
        initialPim: makeHealthyPim(),
      },
    });

    // Phase 21 §2.4: no plumbing badges or healthy contacts counts
    expect(body).not.toContain('Read-Only · Cookie-Only');
    expect(body).not.toContain('12 contacts');
    expect(body).toContain('Daily Standup');
    expect(body).toContain('Release Checklist');
    expect(body).toContain('1 unread');
    expect(body).not.toContain('pim-degraded-badge');
    expect(body).not.toContain('pim-degraded-banner');
  });

  test('visibly surfaces mail + sync errors instead of disguising broken IMAP/CalDAV as empty healthy state', async () => {
    ensureSvelteTestPlugin();
    const { default: PimView } = await import('../src/components/PimView.svelte');
    const degradedSnap: PimSnapshotWithDegraded = {
      ...makeHealthyPim(),
      degraded: true,
      calendar: { configured: true, today: [], upcoming: [] },
      mail: { configured: true, unread_count: 0, envelopes: [] },
      contacts: { configured: true, count: 0 },
      errors: {
        mail: 'IMAP envelope list failed: IMAP auth failed',
        sync: 'Missing credential(s): PIM_CALDAV_PASSWORD',
      },
    };

    const { body } = render(PimView, {
      props: {
        initialSubTab: 'agenda',
        initialPim: degradedSnap,
      },
    });

    expect(body).toContain('pim-degraded-badge');
    expect(body).toContain('Degraded (2)');
    expect(body).toContain('pim-degraded-banner');
    expect(body).toContain('PIM sync degraded');
    expect(body).toContain('pim-mail-error-badge');
    expect(body).toContain('Mail Error');
    expect(body).toContain('Mail unavailable:');
    expect(body).toContain('IMAP auth failed');
    expect(body).not.toContain('0 unread');
    expect(body).toContain('pim-sync-degraded-badge');
    expect(body).toContain('Sync Degraded');
    expect(body).toContain('CalDAV sync degraded:');
    expect(body).toContain('PIM_CALDAV_PASSWORD');
    expect(body).not.toContain('No events scheduled for today.');
    expect(body).not.toContain('No recent mail envelopes.');
  });

  test('visibly surfaces calendar/snapshot error state cleanly', async () => {
    ensureSvelteTestPlugin();
    const { default: PimView } = await import('../src/components/PimView.svelte');
    const calErrSnap: PimSnapshotWithDegraded = {
      ...makeHealthyPim(),
      degraded: true,
      calendar: { configured: true, today: [], upcoming: [] },
      errors: {
        calendar: 'CalDAV today query failed: malformed ics',
      },
    };

    const { body } = render(PimView, {
      props: {
        initialSubTab: 'agenda',
        initialPim: calErrSnap,
      },
    });

    expect(body).toContain('Degraded (1)');
    expect(body).toContain('Calendar Error');
    expect(body).toContain('Calendar unavailable:');
    expect(body).toContain('malformed ics');
    expect(body).not.toContain('No events scheduled for today.');
  });
});
