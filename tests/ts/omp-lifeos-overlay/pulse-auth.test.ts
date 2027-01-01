import { describe, expect, test } from "bun:test";
import { existsSync, mkdtempSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  PULSE_AUTH_COOKIE_NAME,
  ensurePulseAuthToken,
  isPulseAuthenticated,
  pulseAuthGate,
  pulseAuthHeaders,
  pulseAuthTokenPath,
  readPulseAuthToken,
  resolvePulseAuthToken,
  sanitizeNextPath,
  sessionCookieValue,
} from "../../../src/omp-lifeos-overlay/LIFEOS/PULSE/lib/pulse-auth.ts";

describe("pulse-auth token resolution & file isolation", () => {
  test("PULSE_AUTH_DISABLED=1 disables token lookup and authentication", async () => {
    const env = { PULSE_AUTH_DISABLED: "1", PULSE_AUTH_TOKEN: "should-ignore" };
    expect(readPulseAuthToken({ env })).toBeNull();
    expect(ensurePulseAuthToken({ env })).toBeNull();
    expect(resolvePulseAuthToken({ env, create: true })).toBeNull();
    expect(pulseAuthHeaders({ env })).toEqual({});

    const req = new Request("http://127.0.0.1:31337/api/workflows");
    expect(isPulseAuthenticated(req, { env })).toBe(true);
    expect(await pulseAuthGate(req, "/api/workflows", { env })).toBeNull();
  });

  test("PULSE_AUTH_TOKEN env overrides token file without writing disk", () => {
    const dir = mkdtempSync(join(tmpdir(), "pulse-auth-env-"));
    try {
      const tokenPath = join(dir, "USER", "MEMORY", "STATE", "pulse-auth.token");
      const env = { PULSE_AUTH_TOKEN: "env-secret-token" };
      expect(ensurePulseAuthToken({ env, tokenPath })).toBe("env-secret-token");
      expect(readPulseAuthToken({ env, tokenPath })).toBe("env-secret-token");
      expect(pulseAuthHeaders({ env, tokenPath })).toEqual({
        Authorization: "Bearer env-secret-token",
      });
      expect(existsSync(tokenPath)).toBe(false);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test("ensurePulseAuthToken creates 0600 32-byte hex file atomically; readPulseAuthToken never creates", () => {
    const dir = mkdtempSync(join(tmpdir(), "pulse-auth-file-"));
    try {
      const env = { LIFEOS_DIR: dir };
      const expectedPath = join(dir, "USER", "MEMORY", "STATE", "pulse-auth.token");
      expect(pulseAuthTokenPath({ env })).toBe(expectedPath);

      // Client read before server startup returns null and does not create the file.
      expect(readPulseAuthToken({ env })).toBeNull();
      expect(pulseAuthHeaders({ env })).toEqual({});
      expect(existsSync(expectedPath)).toBe(false);

      // Server startup creates 0600 64-char hex token.
      const created = ensurePulseAuthToken({ env });
      expect(created).toMatch(/^[0-9a-f]{64}$/);
      expect(existsSync(expectedPath)).toBe(true);
      expect(statSync(expectedPath).mode & 0o777).toBe(0o600);

      // Idempotent on subsequent ensure/read calls.
      expect(ensurePulseAuthToken({ env })).toBe(created);
      expect(readPulseAuthToken({ env })).toBe(created);
      expect(pulseAuthHeaders({ env })).toEqual({ Authorization: `Bearer ${created}` });
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test("fails closed when auth is enabled and token file is missing", async () => {
    const dir = mkdtempSync(join(tmpdir(), "pulse-auth-closed-"));
    try {
      const env = { LIFEOS_DIR: dir };
      const req = new Request("http://127.0.0.1:31337/api/workflows", {
        headers: { Authorization: "Bearer anything" },
      });
      expect(isPulseAuthenticated(req, { env })).toBe(false);
      const res = await pulseAuthGate(req, "/api/workflows", { env });
      expect(res?.status).toBe(401);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("pulseAuthGate HTTP auth, cookies & open-redirect protection", () => {
  const token = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2";

  test("exempts only GET /healthz and GET /api/pulse/health", async () => {
    const h1 = new Request("http://127.0.0.1:31337/healthz");
    const h2 = new Request("http://127.0.0.1:31337/api/pulse/health");
    expect(await pulseAuthGate(h1, "/healthz", { token })).toBeNull();
    expect(await pulseAuthGate(h2, "/api/pulse/health", { token })).toBeNull();

    // Unauthenticated healthz still reports false to isPulseAuthenticated so voice details are withheld.
    expect(isPulseAuthenticated(h1, { token })).toBe(false);

    // POST /healthz is not exempt.
    const postHealth = new Request("http://127.0.0.1:31337/healthz", { method: "POST" });
    expect((await pulseAuthGate(postHealth, "/healthz", { token }))?.status).toBe(401);
  });

  test("accepts Bearer, X-Pulse-Token, and valid HMAC session cookie", async () => {
    const cookieVal = sessionCookieValue(token);
    const rBearer = new Request("http://127.0.0.1:31337/api/workflows", {
      headers: { Authorization: `Bearer ${token}` },
    });
    const rHeader = new Request("http://127.0.0.1:31337/hooks/stop", {
      method: "POST",
      headers: { "X-Pulse-Token": token },
    });
    const rCookie = new Request("http://127.0.0.1:31337/today", {
      headers: { Cookie: `other=1; ${PULSE_AUTH_COOKIE_NAME}=${cookieVal}` },
    });

    expect(await pulseAuthGate(rBearer, "/api/workflows", { token })).toBeNull();
    expect(await pulseAuthGate(rHeader, "/hooks/stop", { token })).toBeNull();
    expect(await pulseAuthGate(rCookie, "/today", { token })).toBeNull();
  });

  test("rejects unauthenticated API/hooks/voice/notify/ws with 401 JSON + WWW-Authenticate", async () => {
    for (const path of ["/api/workflows", "/hooks/stop", "/voice/health", "/notify", "/ws"]) {
      const req = new Request(`http://127.0.0.1:31337${path}`, {
        headers: { Accept: "text/html,application/json" },
      });
      const res = await pulseAuthGate(req, path, { token });
      expect(res?.status).toBe(401);
      expect(res?.headers.get("www-authenticate")).toBe('Bearer realm="mypai-pulse"');
      expect(await res?.json()).toEqual({ error: "Pulse authentication required" });
    }
  });

  test("redirects unauthenticated browser HTML GET pages to /auth/login?next=...", async () => {
    const req = new Request("http://127.0.0.1:31337/workflows?tab=activity", {
      headers: { Accept: "text/html,application/xhtml+xml" },
    });
    const res = await pulseAuthGate(req, "/workflows", { token });
    expect(res?.status).toBe(302);
    expect(res?.headers.get("location")).toBe("/auth/login?next=%2Fworkflows%3Ftab%3Dactivity");
  });

  test("sanitizeNextPath prevents protocol-relative and external open redirects", () => {
    expect(sanitizeNextPath("/today")).toBe("/today");
    expect(sanitizeNextPath("/workflows?tab=live")).toBe("/workflows?tab=live");
    expect(sanitizeNextPath("//evil.example/phish")).toBe("/");
    expect(sanitizeNextPath("/\\evil.example")).toBe("/");
    expect(sanitizeNextPath("https://evil.example")).toBe("/");
    expect(sanitizeNextPath("/auth/login")).toBe("/");
    expect(sanitizeNextPath("/today\r\nSet-Cookie: bad=1")).toBe("/");
    expect(sanitizeNextPath(null)).toBe("/");
  });

  test("GET /auth/login, POST /auth/login (form + JSON), and POST /auth/logout end-to-end", async () => {
    const server = Bun.serve({
      port: 0,
      async fetch(req) {
        const pathname = new URL(req.url).pathname;
        const gate = await pulseAuthGate(req, pathname, { token });
        if (gate) return gate;
        return Response.json({ ok: true, path: pathname });
      },
    });
    try {
      const base = `http://127.0.0.1:${server.port}`;

      // 1. GET /auth/login renders dark HTML form with sanitized next.
      const loginPage = await fetch(`${base}/auth/login?next=%2Ftoday`);
      expect(loginPage.status).toBe(200);
      const html = await loginPage.text();
      expect(html).toContain('action="/auth/login"');
      expect(html).toContain('value="/today"');

      // 2. Wrong token via JSON returns 401.
      const badJson = await fetch(`${base}/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: "wrong-token" }),
      });
      expect(badJson.status).toBe(401);

      // 3. Valid token via form-urlencoded returns 303 + HttpOnly SameSite=Strict cookie.
      const goodForm = await fetch(`${base}/auth/login`, {
        method: "POST",
        redirect: "manual",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({ token, next: "/workflows" }).toString(),
      });
      expect(goodForm.status).toBe(303);
      expect(goodForm.headers.get("location")).toBe("/workflows");
      const setCookie = goodForm.headers.get("set-cookie") ?? "";
      expect(setCookie).toContain(`${PULSE_AUTH_COOKIE_NAME}=${sessionCookieValue(token)}`);
      expect(setCookie).toContain("HttpOnly");
      expect(setCookie).toContain("SameSite=Strict");
      expect(setCookie).toContain("Path=/");
      expect(setCookie).toContain("Max-Age=2592000");

      // 4. Subsequent request with the issued cookie authenticates cleanly.
      const cookiePair = setCookie.split(";")[0]!;
      const authed = await fetch(`${base}/api/test`, { headers: { Cookie: cookiePair } });
      expect(authed.status).toBe(200);
      expect(await authed.json()).toEqual({ ok: true, path: "/api/test" });

      // 5. Valid token via JSON returns 200 { ok: true }.
      const goodJson = await fetch(`${base}/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token, next: "//evil.example" }),
      });
      expect(goodJson.status).toBe(200);
      expect(await goodJson.json()).toEqual({ ok: true, next: "/" });

      // 6. POST /auth/logout clears cookie.
      const logout = await fetch(`${base}/auth/logout`, {
        method: "POST",
        headers: { Cookie: cookiePair, Accept: "application/json" },
      });
      expect(logout.status).toBe(200);
      expect(logout.headers.get("set-cookie")).toContain("Max-Age=0");
    } finally {
      server.stop(true);
    }
  });

  test("readPulseAuthToken reads pre-existing file token written externally", () => {
    const dir = mkdtempSync(join(tmpdir(), "pulse-auth-preexisting-"));
    try {
      const filePath = join(dir, "pulse-auth.token");
      writeFileSync(filePath, "  custom-hex-token-123  \n", { mode: 0o600 });
      expect(readPulseAuthToken({ tokenPath: filePath, env: {} })).toBe("custom-hex-token-123");
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test("POST /auth/login rejects oversize bodies with 413 and safely percent-encodes non-ASCII next", async () => {
    const token = "f".repeat(64);
    const bigReq = new Request("http://127.0.0.1:31337/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token, pad: "x".repeat(5000) }),
    });
    const bigRes = await pulseAuthGate(bigReq, "/auth/login", { token });
    expect(bigRes?.status).toBe(413);

    const unicodeReq = new Request("http://127.0.0.1:31337/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({ token, next: "/€?a=1" }).toString(),
    });
    const unicodeRes = await pulseAuthGate(unicodeReq, "/auth/login", { token });
    expect(unicodeRes?.status).toBe(303);
    expect(unicodeRes?.headers.get("location")).toBe("/%E2%82%AC?a=1");

    const loginPage = await pulseAuthGate(new Request("http://127.0.0.1:31337/auth/login?next=/auth/login%23loop"), "/auth/login", { token });
    expect(loginPage?.status).toBe(200);
    expect(loginPage?.headers.get("x-frame-options")).toBe("DENY");
    expect(loginPage?.headers.get("content-security-policy")).toContain("frame-ancestors 'none'");
    expect(sanitizeNextPath("/auth/login#x")).toBe("/");
    expect(sanitizeNextPath("/auth/login/")).toBe("/");
  });
});
