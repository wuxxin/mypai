import { beforeEach, describe, expect, test } from 'bun:test';
import {
  ApiError,
  AuthRequiredError,
  apiFetch,
  clearCsrfToken,
  fetchSession,
  getCsrfToken,
  setCsrfToken,
} from '../src/lib/api';

describe('API client auth bootstrap & CSRF enforcement', () => {
  beforeEach(() => {
    clearCsrfToken();
  });

  test('fetchSession stores csrf_token in memory', async () => {
    const mockFetch = (async () =>
      new Response(
        JSON.stringify({
          ok: true,
          username: 'principal',
          csrf_token: 'tok-secret-123',
          auth_method: 'password',
          expires_at: '2026-12-22T00:00:00Z',
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      )) as unknown as typeof fetch;

    const session = await fetchSession({ fetchImpl: mockFetch, redirectOn401: false });
    expect(session.username).toBe('principal');
    expect(getCsrfToken()).toBe('tok-secret-123');
  });

  test('attaches X-CSRF-Token on POST/PATCH/DELETE and omits on GET', async () => {
    setCsrfToken('csrf-abc');
    const captured: Array<{ method: string; headers: Record<string, string>; credentials?: string }> = [];

    const mockFetch = (async (_url: string | URL | Request, init?: RequestInit) => {
      captured.push({
        method: String(init?.method ?? 'GET'),
        headers: (init?.headers as Record<string, string>) ?? {},
        credentials: init?.credentials,
      });
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    }) as unknown as typeof fetch;

    await apiFetch('/ui/attention', { method: 'GET', fetchImpl: mockFetch, redirectOn401: false });
    await apiFetch('/ui/actions', {
      method: 'POST',
      body: { action: 'approve' },
      fetchImpl: mockFetch,
      redirectOn401: false,
    });
    await apiFetch('/ui/board/cards/WK-1', {
      method: 'PATCH',
      body: { title: 'Updated' },
      fetchImpl: mockFetch,
      redirectOn401: false,
    });
    await apiFetch('/ui/board/cards/WK-1', {
      method: 'DELETE',
      fetchImpl: mockFetch,
      redirectOn401: false,
    });

    expect(captured[0].credentials).toBe('include');
    expect(captured[0].headers['X-CSRF-Token']).toBeUndefined();
    expect(captured[1].headers['X-CSRF-Token']).toBe('csrf-abc');
    expect(captured[2].headers['X-CSRF-Token']).toBe('csrf-abc');
    expect(captured[3].headers['X-CSRF-Token']).toBe('csrf-abc');
  });

  test('clears csrf token and throws AuthRequiredError on 401', async () => {
    setCsrfToken('stale-token');
    const mockFetch = (async () =>
      new Response(JSON.stringify({ error: 'Unauthorized' }), { status: 401 })) as unknown as typeof fetch;

    await expect(
      apiFetch('/ui/overview', { fetchImpl: mockFetch, redirectOn401: false }),
    ).rejects.toBeInstanceOf(AuthRequiredError);
    expect(getCsrfToken()).toBe('');
  });

  test('throws ApiError with backend error message on 422', async () => {
    setCsrfToken('csrf-ok');
    const mockFetch = (async () =>
      new Response(JSON.stringify({ error: 'Invalid URL scheme' }), { status: 422 })) as unknown as typeof fetch;

    try {
      await apiFetch('/ui/devices/dev1/action', {
        method: 'POST',
        body: { action: 'share_url', url: 'file:///etc/passwd' },
        fetchImpl: mockFetch,
        redirectOn401: false,
      });
      expect.unreachable('Should have thrown ApiError');
    } catch (err) {
      expect(err).toBeInstanceOf(ApiError);
      expect((err as ApiError).status).toBe(422);
      expect((err as ApiError).message).toBe('Invalid URL scheme');
    }
  });
});
