import type { RouteView } from './types';

export const ROUTE_VIEWS: readonly RouteView[] = [
  'attention',
  'board',
  'chat',
  'pim',
  'sessions',
] as const;

export const DEFAULT_VIEW: RouteView = 'attention';

export interface ParsedHashRoute {
  view: RouteView;
  params: URLSearchParams;
}

export function isRouteView(value: string): value is RouteView {
  return (ROUTE_VIEWS as readonly string[]).includes(value);
}

/**
 * Parse a client hash route (`#/attention`, `#/board?card=WK-1234`, etc.).
 * Always falls back cleanly to `attention` for unknown or empty hashes.
 */
export function parseHashRoute(hash: string): ParsedHashRoute {
  const trimmed = String(hash ?? '').trim();
  const stripped = trimmed.replace(/^#\/?/, '');
  if (!stripped) {
    return { view: DEFAULT_VIEW, params: new URLSearchParams() };
  }
  const qIdx = stripped.indexOf('?');
  const pathPart = (qIdx >= 0 ? stripped.slice(0, qIdx) : stripped).replace(/^\/+|\/+$/g, '');
  const queryPart = qIdx >= 0 ? stripped.slice(qIdx + 1) : '';
  const firstSegment = pathPart.split('/')[0]?.toLowerCase() ?? '';
  // Clean hash alias redirect for retired #/activity bookmarks -> Unified Inbox (#/attention)
  if (firstSegment === 'activity') {
    const params = new URLSearchParams(queryPart);
    if (!params.has('section')) {
      params.set('section', 'news');
    }
    return { view: 'attention', params };
  }
  // Deep-link alias for PIM Bio-Feedback sub-tab keeping HeaderBar at 4 center items
  if (firstSegment === 'bio') {
    const params = new URLSearchParams(queryPart);
    if (!params.has('tab')) {
      params.set('tab', 'bio');
    }
    return { view: 'pim', params };
  }
  const view: RouteView = isRouteView(firstSegment) ? firstSegment : DEFAULT_VIEW;
  return { view, params: new URLSearchParams(queryPart) };
}

/**
 * Build a canonical hash route for PIM sub-tabs (`#/pim` or `#/bio`).
 */
export function buildPimTabHash(tab: 'agenda' | 'bio'): string {
  return tab === 'bio' ? '#/bio' : '#/pim';
}

/**
 * Build a canonical hash route (`#/attention`, `#/board?card=WK-1234`) under `/ui`.
 */
export function buildHashRoute(
  view: RouteView,
  params?: Record<string, string | null | undefined>,
): string {
  const qs = new URLSearchParams();
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      if (v !== null && v !== undefined && String(v).trim() !== '') {
        qs.set(k, String(v));
      }
    }
  }
  const suffix = qs.toString();
  return suffix ? `#/${view}?${suffix}` : `#/${view}`;
}

export function buildLoginRedirectUrl(pathname: string, hash: string): string {
  const safePath = pathname.startsWith('/ui') ? pathname : '/ui';
  const next = hash && hash.startsWith('#/') ? `${safePath}${hash}` : safePath;
  return `/ui/login?next=${encodeURIComponent(next)}`;
}
