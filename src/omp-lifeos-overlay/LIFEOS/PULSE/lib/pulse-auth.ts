/**
 * pulse-auth.ts — MyPAI kernel-isolated token & HMAC cookie authentication for Pulse (:31337).
 *
 * Security boundary:
 *   The default token file lives inside `$LIFEOS_DIR/USER/MEMORY/STATE/pulse-auth.token`
 *   (under kernel-unmounted `~/agent-private/lifeos`), so cloud sandboxes physically cannot
 *   read it while local hooks, CLIs, and host daemons authenticate via Bearer / X-Pulse-Token
 *   and local browser sessions authenticate via an HttpOnly SameSite=Strict HMAC cookie.
 *
 * Zero non-node dependencies so both live Pulse and hermetic overlay tests can import directly.
 */

import { createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { chmodSync, lstatSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";

export const PULSE_AUTH_COOKIE_NAME = "mypai_pulse_auth";
export const PULSE_SESSION_LABEL = "mypai-pulse-session-v1";
export const PULSE_SESSION_MAX_AGE = 2_592_000; // 30 days
export const PULSE_AUTH_REALM = "mypai-pulse";
export const MAX_LOGIN_BODY_BYTES = 4096;

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);
const LOGIN_HTML_HEADERS = {
  "Content-Type": "text/html; charset=utf-8",
  "Cache-Control": "no-store",
  "X-Frame-Options": "DENY",
  "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
} as const;

/** Strict loopback-only HTTP URL guard (prevents SSRF and Bearer token exfiltration). */
export function isAllowedLoopbackHttpUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol !== "http:") return false;
    if (parsed.username || parsed.password) return false;
    return LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase());
  } catch {
    return false;
  }
}

export interface PulseAuthOptions {
  env?: Record<string, string | undefined>;
  home?: string;
  tokenPath?: string;
  /** Explicit expected token (null disables auth; undefined resolves from env/file). */
  token?: string | null;
}

function expandHome(raw: string, home: string): string {
  return raw
    .replace(/^\$HOME(?=\/|$)/, () => home)
    .replace(/^\$\{HOME\}(?=\/|$)/, () => home)
    .replace(/^~(?=\/|$)/, () => home);
}

/** Resolve LIFEOS root with the same precedence as LIFEOS/TOOLS/Paths.ts. */
export function resolvePulseLifeosDir(
  env: Record<string, string | undefined> = process.env,
  home: string = env.HOME ?? env.USERPROFILE ?? homedir(),
): string {
  if (env.CLAUDE_PLUGIN_ROOT?.trim()) {
    return join(expandHome(env.CLAUDE_PLUGIN_ROOT.trim(), home), "LIFEOS");
  }
  if (env.CLAUDE_CONFIG_DIR?.trim()) {
    return join(expandHome(env.CLAUDE_CONFIG_DIR.trim(), home), "LIFEOS");
  }
  if (env.LIFEOS_SKILLS_DIR?.trim()) {
    return join(dirname(expandHome(env.LIFEOS_SKILLS_DIR.trim(), home)), "LIFEOS");
  }
  if (env.LIFEOS_DIR?.trim()) {
    return expandHome(env.LIFEOS_DIR.trim(), home);
  }
  return join(home, ".claude", "LIFEOS");
}

export function isPulseAuthDisabled(
  env: Record<string, string | undefined> = process.env,
): boolean {
  return (env.PULSE_AUTH_DISABLED ?? "").trim() === "1";
}

export function pulseAuthTokenPath(opts: PulseAuthOptions = {}): string {
  if (opts.tokenPath) return opts.tokenPath;
  const env = opts.env ?? process.env;
  const home = opts.home ?? env.HOME ?? env.USERPROFILE ?? homedir();
  return join(resolvePulseLifeosDir(env, home), "USER", "MEMORY", "STATE", "pulse-auth.token");
}

/**
 * Client-side token reader: returns env token or reads existing token file.
 * Never creates or writes the token file (safe in read-only or unmounted sandboxes).
 */
export function readPulseAuthToken(opts: PulseAuthOptions = {}): string | null {
  const env = opts.env ?? process.env;
  if (isPulseAuthDisabled(env)) return null;
  const envToken = env.PULSE_AUTH_TOKEN?.trim();
  if (envToken) return envToken;

  const filePath = pulseAuthTokenPath(opts);
  try {
    const st = lstatSync(filePath);
    if (!st.isFile()) return null;
    const raw = readFileSync(filePath, "utf8").trim();
    return raw.length > 0 ? raw : null;
  } catch {
    return null;
  }
}

/**
 * Server-side token initializer: returns existing token or atomically creates a 0600
 * 32-byte random hex token file under USER/MEMORY/STATE/pulse-auth.token.
 */
export function ensurePulseAuthToken(opts: PulseAuthOptions = {}): string | null {
  const env = opts.env ?? process.env;
  if (isPulseAuthDisabled(env)) return null;
  const envToken = env.PULSE_AUTH_TOKEN?.trim();
  if (envToken) return envToken;

  const filePath = pulseAuthTokenPath(opts);
  try {
    const st = lstatSync(filePath);
    if (st.isSymbolicLink()) {
      throw new Error(`Refusing symlink token path: ${filePath}`);
    }
    if (st.isFile()) {
      const existing = readFileSync(filePath, "utf8").trim();
      if (existing.length > 0) {
        try {
          chmodSync(filePath, 0o600);
        } catch {
          // Best-effort permission tightening
        }
        return existing;
      }
    }
  } catch (err) {
    if (err instanceof Error && err.message.startsWith("Refusing symlink")) {
      throw err;
    }
    // Missing file: fall through to generate a fresh token
  }

  const token = randomBytes(32).toString("hex");
  const dir = dirname(filePath);
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  const tmpPath = `${filePath}.${process.pid}.${randomBytes(8).toString("hex")}.tmp`;
  writeFileSync(tmpPath, `${token}\n`, { encoding: "utf8", mode: 0o600, flag: "wx" });
  try {
    chmodSync(tmpPath, 0o600);
  } catch {
    // Best-effort permission enforcement
  }
  renameSync(tmpPath, filePath);
  return token;
}

/** Resolve Pulse auth token (read-only by default; pass `{ create: true }` on server startup). */
export function resolvePulseAuthToken(
  opts: PulseAuthOptions & { create?: boolean } = {},
): string | null {
  return opts.create ? ensurePulseAuthToken(opts) : readPulseAuthToken(opts);
}

/** Client helper: returns `{ Authorization: "Bearer <tok>" }` when a local token is readable, else `{}`. */
export function pulseAuthHeaders(opts: PulseAuthOptions = {}): Record<string, string> {
  const token = readPulseAuthToken(opts);
  return token ? { Authorization: `Bearer ${token}` } : {};
}

export function sessionCookieValue(token: string): string {
  return createHmac("sha256", token).update(PULSE_SESSION_LABEL).digest("hex");
}

export function timingSafeEqualStrings(a: string, b: string): boolean {
  const bufA = Buffer.from(a, "utf8");
  const bufB = Buffer.from(b, "utf8");
  if (bufA.length === 0 || bufA.length !== bufB.length) return false;
  return timingSafeEqual(bufA, bufB);
}

export function parseCookieHeader(header: string | null, name: string): string | null {
  if (!header) return null;
  for (const part of header.split(";")) {
    const trimmed = part.trim();
    const eq = trimmed.indexOf("=");
    if (eq <= 0) continue;
    const key = trimmed.slice(0, eq).trim();
    if (key === name) {
      return trimmed.slice(eq + 1).trim();
    }
  }
  return null;
}

/** Validate and canonicalize a post-login redirect path: relative ByteString (`/...`), never `//...` or `/auth/*`. */
export function sanitizeNextPath(raw: string | null | undefined): string {
  if (typeof raw !== "string") return "/";
  const trimmed = raw.trim();
  if (!trimmed.startsWith("/")) return "/";
  if (trimmed.startsWith("//") || trimmed.startsWith("/\\")) return "/";
  if (/[\x00-\x1f\x7f]/.test(trimmed)) return "/";
  try {
    const u = new URL(trimmed, "http://pulse.local");
    if (u.origin !== "http://pulse.local") return "/";
    if (/^\/auth\/(?:login|logout)(?:\/|$)/i.test(u.pathname)) return "/";
    const canonical = `${u.pathname}${u.search}${u.hash}`;
    if (!canonical.startsWith("/") || canonical.startsWith("//")) return "/";
    return canonical;
  } catch {
    return "/";
  }
}

function escapeHtmlAttr(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

function resolveExpectedToken(opts: PulseAuthOptions = {}): { disabled: boolean; token: string | null } {
  if (opts.token !== undefined) {
    return { disabled: opts.token === null, token: opts.token };
  }
  const env = opts.env ?? process.env;
  if (isPulseAuthDisabled(env)) {
    return { disabled: true, token: null };
  }
  return { disabled: false, token: readPulseAuthToken(opts) };
}

/**
 * Constant-time check for Bearer header, X-Pulse-Token header, or valid HMAC session cookie.
 * Fails closed when auth is enabled and no token is readable.
 */
export function isPulseAuthenticated(req: Request, opts: PulseAuthOptions = {}): boolean {
  const { disabled, token } = resolveExpectedToken(opts);
  if (disabled) return true;
  if (!token) return false;

  const authHeader = req.headers.get("authorization");
  if (authHeader) {
    const match = /^Bearer\s+(.+)$/i.exec(authHeader.trim());
    if (match?.[1] && timingSafeEqualStrings(match[1].trim(), token)) {
      return true;
    }
  }

  const xToken = req.headers.get("x-pulse-token")?.trim();
  if (xToken && timingSafeEqualStrings(xToken, token)) {
    return true;
  }

  const cookieVal = parseCookieHeader(req.headers.get("cookie"), PULSE_AUTH_COOKIE_NAME);
  if (cookieVal && timingSafeEqualStrings(cookieVal, sessionCookieValue(token))) {
    return true;
  }

  return false;
}

export function isPulseExemptHealth(req: Request, pathname: string): boolean {
  return (
    req.method.toUpperCase() === "GET" &&
    (pathname === "/healthz" || pathname === "/api/pulse/health")
  );
}

function isNonHtmlEndpoint(pathname: string): boolean {
  return (
    pathname === "/api" ||
    pathname.startsWith("/api/") ||
    pathname === "/hooks" ||
    pathname.startsWith("/hooks/") ||
    pathname === "/voice" ||
    pathname.startsWith("/voice/") ||
    pathname === "/notify" ||
    pathname.startsWith("/notify/") ||
    pathname === "/ws" ||
    pathname.startsWith("/ws/")
  );
}

function renderLoginHtml(nextPath: string, errorMessage?: string): string {
  const safeNext = escapeHtmlAttr(sanitizeNextPath(nextPath));
  const errBlock = errorMessage
    ? `<p class="err" role="alert">${escapeHtmlAttr(errorMessage)}</p>`
    : "";
  return `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Pulse Login</title>
  <style>
    :root { color-scheme: dark; }
    body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: #0b0f17; color: #e5e7eb; font-family: ui-sans-serif, system-ui, -apple-system, sans-serif; }
    main { width: min(360px, calc(100vw - 2rem)); padding: 1.5rem; border: 1px solid #1f2937; border-radius: 12px; background: #111827; box-shadow: 0 12px 32px rgba(0,0,0,.45); }
    h1 { margin: 0 0 .5rem; font-size: 1.15rem; font-weight: 600; }
    p { margin: 0 0 1rem; font-size: .875rem; color: #9ca3af; }
    .err { color: #fca5a5; background: #450a0a; border: 1px solid #7f1d1d; padding: .5rem .75rem; border-radius: 8px; }
    label { display: block; font-size: .8rem; color: #d1d5db; margin-bottom: .35rem; }
    input[type="password"] { width: 100%; box-sizing: border-box; padding: .6rem .75rem; border-radius: 8px; border: 1px solid #374151; background: #030712; color: #f9fafb; font-size: .95rem; }
    button { margin-top: 1rem; width: 100%; padding: .65rem .9rem; border: 0; border-radius: 8px; background: #2563eb; color: #fff; font-weight: 600; font-size: .95rem; cursor: pointer; }
    button:hover { background: #1d4ed8; }
  </style>
</head>
<body>
  <main>
    <h1>Pulse Authentication</h1>
    <p>Enter your local Pulse token to open the dashboard.</p>
    ${errBlock}
    <form method="POST" action="/auth/login">
      <input type="hidden" name="next" value="${safeNext}" />
      <label for="token">Pulse Token</label>
      <input id="token" name="token" type="password" autocomplete="current-password" required autofocus />
      <button type="submit">Sign in</button>
    </form>
  </main>
</body>
</html>`;
}

function buildSessionCookie(token: string): string {
  return `${PULSE_AUTH_COOKIE_NAME}=${sessionCookieValue(token)}; HttpOnly; SameSite=Strict; Path=/; Max-Age=${PULSE_SESSION_MAX_AGE}`;
}

function buildClearCookie(): string {
  return `${PULSE_AUTH_COOKIE_NAME}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0`;
}

async function readBoundedText(
  req: Request,
  maxBytes: number,
): Promise<{ text: string } | { tooLarge: true }> {
  const clHeader = req.headers.get("content-length");
  if (clHeader !== null) {
    const cl = Number(clHeader.trim());
    if (Number.isFinite(cl) && cl > maxBytes) {
      return { tooLarge: true };
    }
  }
  if (!req.body) return { text: "" };
  const reader = req.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (value) {
        total += value.byteLength;
        if (total > maxBytes) {
          await reader.cancel().catch(() => {});
          return { tooLarge: true };
        }
        chunks.push(value);
      }
    }
  } finally {
    reader.releaseLock();
  }
  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return { text: new TextDecoder("utf-8").decode(merged) };
}

type ParsedLoginResult =
  | { ok: true; isJson: boolean; token: string; next: string }
  | { ok: false; status: 400 | 413; error: string };

async function parseLoginBody(req: Request): Promise<ParsedLoginResult> {
  const ct = (req.headers.get("content-type") ?? "").toLowerCase();
  const isJson = ct.includes("application/json");
  const isForm = ct.includes("application/x-www-form-urlencoded");
  if (!isJson && !isForm) {
    return {
      ok: false,
      status: 400,
      error: "Expected application/x-www-form-urlencoded or application/json",
    };
  }
  const body = await readBoundedText(req, MAX_LOGIN_BODY_BYTES);
  if ("tooLarge" in body) {
    return { ok: false, status: 413, error: "Login payload too large" };
  }
  if (isJson) {
    try {
      const data = JSON.parse(body.text) as Record<string, unknown>;
      const token = typeof data?.token === "string" ? data.token.trim() : "";
      const next = sanitizeNextPath(typeof data?.next === "string" ? data.next : "/");
      return { ok: true, isJson: true, token, next };
    } catch {
      return { ok: false, status: 400, error: "Invalid JSON body" };
    }
  }
  try {
    const params = new URLSearchParams(body.text);
    const token = (params.get("token") ?? "").trim();
    const next = sanitizeNextPath(params.get("next"));
    return { ok: true, isJson: false, token, next };
  } catch {
    return { ok: false, status: 400, error: "Invalid form body" };
  }
}

/**
 * Main HTTP auth gate for Pulse. Returns a Response when handling `/auth/*` or rejecting
 * an unauthenticated caller, or `null` when the request may proceed to downstream routes.
 */
export async function pulseAuthGate(
  req: Request,
  pathname: string,
  opts: PulseAuthOptions = {},
): Promise<Response | null> {
  const { disabled, token } = resolveExpectedToken(opts);
  if (disabled) return null;
  if (isPulseExemptHealth(req, pathname)) return null;

  const method = req.method.toUpperCase();

  if (pathname === "/auth/login" && method === "GET") {
    const url = new URL(req.url);
    const next = sanitizeNextPath(url.searchParams.get("next"));
    return new Response(renderLoginHtml(next), {
      status: 200,
      headers: LOGIN_HTML_HEADERS,
    });
  }

  if (pathname === "/auth/login" && method === "POST") {
    const parsed = await parseLoginBody(req);
    if (!parsed.ok) {
      return Response.json(
        { ok: false, error: parsed.error },
        { status: parsed.status, headers: { "Cache-Control": "no-store" } },
      );
    }
    if (!token || !timingSafeEqualStrings(parsed.token, token)) {
      if (parsed.isJson) {
        return Response.json(
          { ok: false, error: "Invalid Pulse token" },
          { status: 401, headers: { "Cache-Control": "no-store" } },
        );
      }
      return new Response(renderLoginHtml(parsed.next, "Invalid Pulse token."), {
        status: 401,
        headers: LOGIN_HTML_HEADERS,
      });
    }

    const cookie = buildSessionCookie(token);
    if (parsed.isJson) {
      return Response.json(
        { ok: true, next: parsed.next },
        {
          status: 200,
          headers: {
            "Set-Cookie": cookie,
            "Cache-Control": "no-store",
          },
        },
      );
    }
    return new Response(null, {
      status: 303,
      headers: {
        Location: parsed.next,
        "Set-Cookie": cookie,
        "Cache-Control": "no-store",
      },
    });
  }

  if (pathname === "/auth/logout" && method === "POST") {
    const accept = (req.headers.get("accept") ?? "").toLowerCase();
    const ct = (req.headers.get("content-type") ?? "").toLowerCase();
    const clear = buildClearCookie();
    if (accept.includes("text/html") && !ct.includes("application/json")) {
      return new Response(null, {
        status: 303,
        headers: {
          Location: "/auth/login",
          "Set-Cookie": clear,
          "Cache-Control": "no-store",
        },
      });
    }
    return Response.json(
      { ok: true },
      {
        status: 200,
        headers: {
          "Set-Cookie": clear,
          "Cache-Control": "no-store",
        },
      },
    );
  }

  if (isPulseAuthenticated(req, opts)) return null;

  const accept = (req.headers.get("accept") ?? "").toLowerCase();
  if (method === "GET" && accept.includes("text/html") && !isNonHtmlEndpoint(pathname)) {
    const url = new URL(req.url);
    const next = sanitizeNextPath(`${pathname}${url.search}`);
    return new Response(null, {
      status: 302,
      headers: {
        Location: `/auth/login?next=${encodeURIComponent(next)}`,
        "Cache-Control": "no-store",
      },
    });
  }

  return Response.json(
    { error: "Pulse authentication required" },
    {
      status: 401,
      headers: {
        "WWW-Authenticate": `Bearer realm="${PULSE_AUTH_REALM}"`,
        "Cache-Control": "no-store",
      },
    },
  );
}
