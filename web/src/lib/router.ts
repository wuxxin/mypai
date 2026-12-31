import type { RouteView } from './types';

export const ROUTE_VIEWS: readonly RouteView[] = ['sessions', 'chat', 'board', 'pim', 'host'] as const;

export const DEFAULT_VIEW: RouteView = 'chat';

export interface ParsedHashRoute {
  view: RouteView;
  params: URLSearchParams;
  redirectedFrom?: string | null;
}

export function isRouteView(value: string): value is RouteView {
  return (ROUTE_VIEWS as readonly string[]).includes(value);
}

/**
 * Unified Wide 50/50 split vs Half-Screen viewport threshold (Phase 21 WebUI spec §2.2).
 */
export function isWideViewport(width: number, height: number): boolean {
  if (!Number.isFinite(width) || width < 1180) return false;
  if (!Number.isFinite(height) || height <= 0) return true;
  return width / height >= 1.15;
}

/**
 * Detect `?surface=dropdown` Quake WebView mode from either location search or hash query params.
 */
export function detectDropdownSurface(search = '', hash = ''): boolean {
  const searchParams = new URLSearchParams(search.replace(/^\?/, ''));
  if (searchParams.get('surface')?.toLowerCase() === 'dropdown') return true;
  const qIdx = hash.indexOf('?');
  if (qIdx >= 0) {
    const hashParams = new URLSearchParams(hash.slice(qIdx + 1));
    if (hashParams.get('surface')?.toLowerCase() === 'dropdown') return true;
  }
  return false;
}

/**
 * Parse a client hash route (`#/chat`, `#/board?card=WK-1234`, `#/pim`, `#/bio`, `#/sessions`).
 * Cleanly redirects legacy `#/attention` and `#/activity` bookmarks to Unified Chat (`#/chat`).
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

  // Legacy #/attention & #/activity bookmarks redirect cleanly to Unified Chat (#/chat)
  if (firstSegment === 'attention' || firstSegment === 'activity') {
    const params = new URLSearchParams(queryPart);
    if (firstSegment === 'activity' && !params.has('section')) {
      params.set('section', 'news');
    }
    if (!params.has('pane')) {
      params.set('pane', 'inbox');
    }
    return { view: 'chat', params, redirectedFrom: firstSegment };
  }

  // Deep-link alias for PIM Bio-Feedback half (#/bio)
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
 * Build a canonical hash route for PIM halves (`#/pim` or `#/bio`).
 */
export function buildPimTabHash(tab: 'agenda' | 'bio'): string {
  return tab === 'bio' ? '#/bio' : '#/pim';
}

/**
 * Build a canonical hash route (`#/chat`, `#/board?card=WK-1234`) under `/ui`.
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
