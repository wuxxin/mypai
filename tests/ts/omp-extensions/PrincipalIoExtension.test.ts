import { describe, expect, test } from "bun:test";
import principalIoExtension, {
  buildBoolDeckUiSurface,
  buildFormUiSurface,
  extractAskPayload,
  resolveApprovalMode,
} from "../../../src/omp-extensions/PrincipalIoExtension.ts";

type Handler = (event: unknown, ctx?: unknown) => unknown;

function createMockPi(opts?: {
  sessionName?: string;
  sendUserMessage?: (content: string, options?: { deliverAs?: "steer" | "followUp" }) => void;
}) {
  const handlers = new Map<string, Handler[]>();
  const pi = {
    on(event: string, handler: Handler) {
      const list = handlers.get(event) ?? [];
      list.push(handler);
      handlers.set(event, list);
    },
    ...(opts?.sessionName !== undefined ? { getSessionName: () => opts.sessionName } : {}),
    ...(opts?.sendUserMessage ? { sendUserMessage: opts.sendUserMessage } : {}),
  };
  principalIoExtension(pi);
  return {
    async fire(event: string, payload: unknown, ctx?: unknown): Promise<unknown> {
      let last: unknown;
      for (const h of handlers.get(event) ?? []) {
        const out = await h(payload, ctx);
        if (out !== undefined) last = out;
      }
      return last;
    },
  };
}

function withEnv(vars: Record<string, string | undefined>, fn: () => Promise<void>): Promise<void> {
  const prev = new Map<string, string | undefined>();
  for (const [k, v] of Object.entries(vars)) {
    prev.set(k, process.env[k]);
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
  return fn().finally(() => {
    for (const [k, v] of prev.entries()) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
  });
}

describe("PrincipalIoExtension", () => {
  test("headless tool_approval_requested routes to :22085 and resolves locally", async () => {
    const calls: Array<{ path: string; body: Record<string, unknown> }> = [];
    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        const url = new URL(req.url);
        calls.push({ path: url.pathname, body: (await req.json()) as Record<string, unknown> });
        return Response.json({ id: "AP-42", status: "approved" });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi();
          const resolved: Array<[string, string]> = [];
          await mock.fire(
            "tool_approval_requested",
            {
              approvalId: "ap-headless-1",
              toolName: "bash",
              answerable: true,
              prompt: { full: "Run pytest" },
            },
            {
              hasUI: false,
              resolveToolApproval: (id: string, answer: string) => {
                resolved.push([id, answer]);
                return true;
              },
            },
          );
          await Bun.sleep(40);
          expect(calls).toHaveLength(1);
          expect(calls[0].path).toBe("/v1/approvals");
          expect(resolved).toEqual([["ap-headless-1", "once"]]);
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("interactive TTY routes notifications only and leaves approvals + ask to TUI", async () => {
    const calls: Array<{ path: string; body: Record<string, unknown> }> = [];
    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        const url = new URL(req.url);
        calls.push({ path: url.pathname, body: (await req.json()) as Record<string, unknown> });
        return Response.json({ ok: true });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "interactive",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi();
          const ttyCtx = { hasUI: true, resolveToolApproval: () => true };

          await mock.fire(
            "tool_approval_requested",
            { approvalId: "ap-tty-1", toolName: "bash", answerable: true },
            ttyCtx,
          );
          const askResult = await mock.fire(
            "tool_call",
            { toolName: "ask", input: { question: "Pick one", options: ["A", "B"] } },
            ttyCtx,
          );
          await mock.fire("principal_inform", { body: "Build green" }, ttyCtx);
          await Bun.sleep(40);

          expect(askResult).toBeUndefined();
          expect(calls).toHaveLength(1);
          expect(calls[0].path).toBe("/v1/informs");
          expect(calls[0].body.body).toBe("Build green");
          expect(calls[0].body.tier).toBe("info");
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("headless ask tool routes to /v1/asks with urgency and handles expired single-TTL cleanly", async () => {
    const calls: Array<{ path: string; body: Record<string, unknown> }> = [];
    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        const url = new URL(req.url);
        calls.push({ path: url.pathname, body: (await req.json()) as Record<string, unknown> });
        return Response.json({ id: "AK-EXP1", status: "expired" });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi();
          const out = (await mock.fire(
            "tool_call",
            {
              toolCallId: "tc-ask-1",
              toolName: "ask",
              input: {
                questions: [
                  { question: "Deploy staging?", options: [{ label: "Yes" }, { label: "No" }] },
                ],
              },
            },
            { hasUI: false },
          )) as { block?: boolean; reason?: string };
          expect(calls).toHaveLength(1);
          expect(calls[0].path).toBe("/v1/asks");
          expect(calls[0].body.urgency).toBe("normal");
          expect(calls[0].body.on_timeout).toBeUndefined();
          expect(calls[0].body.max_parked_seconds).toBeUndefined();
          expect(out.block).toBe(true);
          expect(out.reason).toContain("expired");
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("MYPAI_PRINCIPAL_ROUTING=0 disables all routing (ephemeral-* safety)", async () => {
    let count = 0;
    const srv = Bun.serve({
      port: 0,
      fetch() {
        count += 1;
        return Response.json({ ok: true });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "0",
          MYPAI_PRINCIPAL_MODE: "headless",
        },
        async () => {
          const mock = createMockPi();
          await mock.fire("principal_inform", { body: "Should not send" }, { hasUI: false });
          await mock.fire(
            "tool_approval_requested",
            { approvalId: "ap-ephem", toolName: "bash", answerable: true },
            { hasUI: false, resolveToolApproval: () => true },
          );
          await mock.fire(
            "tool_call",
            { toolName: "ask", input: { question: "Q?", options: ["A", "B"] } },
            { hasUI: false },
          );
          await Bun.sleep(40);
          expect(count).toBe(0);
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("headless tool_approval_requested fails closed (deny) on gateway error (null) and expired", async () => {
    let postNum = 0;
    const srv = Bun.serve({
      port: 0,
      fetch(req) {
        const url = new URL(req.url);
        if (req.method === "POST" && url.pathname === "/v1/approvals") {
          postNum += 1;
          if (postNum === 1) return new Response("gateway down", { status: 503 });
          return Response.json({ id: "AP-EXP-2", status: "expired" });
        }
        return new Response("not found", { status: 404 });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi();
          const resolved: Array<[string, string]> = [];
          const ctx = {
            hasUI: false,
            resolveToolApproval: (id: string, answer: string) => {
              resolved.push([id, answer]);
              return true;
            },
          };
          await mock.fire(
            "tool_approval_requested",
            { approvalId: "ap-err-1", toolName: "bash", answerable: true },
            ctx,
          );
          await mock.fire(
            "tool_approval_requested",
            { approvalId: "ap-exp-2", toolName: "bash", answerable: true },
            ctx,
          );
          await Bun.sleep(60);
          expect(resolved).toEqual([
            ["ap-err-1", "deny"],
            ["ap-exp-2", "deny"],
          ]);
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("session_shutdown aborts in-flight approvals and does not call resolveToolApproval", async () => {
    let abortedOnServer = false;
    const srv = Bun.serve({
      port: 0,
      fetch(req) {
        return new Promise<Response>((resolve) => {
          req.signal.addEventListener("abort", () => {
            abortedOnServer = true;
            resolve(new Response("aborted", { status: 499 }));
          });
        });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi();
          const resolved: Array<[string, string]> = [];
          await mock.fire(
            "tool_approval_requested",
            { approvalId: "ap-shutdown-1", toolName: "bash", answerable: true },
            {
              hasUI: false,
              resolveToolApproval: (id: string, answer: string) => {
                resolved.push([id, answer]);
                return true;
              },
            },
          );
          await Bun.sleep(20);
          await mock.fire("session_shutdown", {});
          await Bun.sleep(40);
          expect(abortedOnServer).toBe(true);
          expect(resolved).toEqual([]);
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("MYPAI_RPC_FORM_BRIDGE=1 skips ask tool interception", async () => {
    let count = 0;
    const srv = Bun.serve({
      port: 0,
      fetch() {
        count += 1;
        return Response.json({ id: "PL-1", status: "answered", answer: "Yes" });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          MYPAI_RPC_FORM_BRIDGE: "1",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi();
          const out = await mock.fire(
            "tool_call",
            { toolCallId: "tc-form-1", toolName: "ask", input: { question: "Continue?", options: ["Y", "N"] } },
            { hasUI: false },
          );
          expect(out).toBeUndefined();
          expect(count).toBe(0);
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("MYPAI_PRINCIPAL_NOTIFY_ON_STOP=1 posts notification on session_stop", async () => {
    const calls: Array<{ path: string; body: Record<string, unknown> }> = [];
    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        const url = new URL(req.url);
        calls.push({ path: url.pathname, body: (await req.json()) as Record<string, unknown> });
        return Response.json({ ok: true });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          MYPAI_PRINCIPAL_NOTIFY_ON_STOP: "1",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi();
          await mock.fire("session_stop", { summary: "All checks green" }, { hasUI: false, sessionId: "sid-stop" });
          expect(calls).toHaveLength(1);
          expect(calls[0].path).toBe("/v1/informs");
          expect(calls[0].body.title).toBe("Background session finished");
          expect(calls[0].body.body).toBe("All checks green");
          expect(calls[0].body.tier).toBe("work_complete");
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("forwards session_id, session_title, and session_name in body and headers on approvals, asks, and informs", async () => {
    const calls: Array<{
      path: string;
      sessionIdHeader: string | null;
      sessionTitleHeader: string | null;
      sessionNameHeader: string | null;
      body: Record<string, unknown>;
    }> = [];
    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        const url = new URL(req.url);
        const body = (await req.json()) as Record<string, unknown>;
        calls.push({
          path: url.pathname,
          sessionIdHeader: req.headers.get("x-mypai-session-id"),
          sessionTitleHeader: req.headers.get("x-mypai-session-title"),
          sessionNameHeader: req.headers.get("x-mypai-session-name"),
          body,
        });
        if (url.pathname === "/v1/approvals") {
          return Response.json({ id: "AP-SESS-1", status: "approved" });
        }
        if (url.pathname === "/v1/asks") {
          return Response.json({ id: "AK-SESS-1", status: "answered", answer: "Yes" });
        }
        return Response.json({ ok: true });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          MYPAI_CALLER_SOURCE: "999/omp",
          MYPAI_RPC_FORM_BRIDGE: undefined,
          MYPAI_SESSION_ID: undefined,
          MYPAI_SESSION_TITLE: undefined,
          MYPAI_SESSION_NAME: "principal-chat",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi({ sessionName: "Repo Audit Session" });
          const ctx = {
            hasUI: false,
            sessionManager: { getSessionId: () => "sid-m1-attr" },
            resolveToolApproval: () => true,
          };

          await mock.fire(
            "tool_approval_requested",
            { approvalId: "ap-attr-1", toolName: "bash", answerable: true },
            ctx,
          );
          await mock.fire(
            "tool_call",
            {
              toolCallId: "tc-attr-1",
              toolName: "ask",
              input: { question: "Proceed?", options: ["Yes", "No"] },
            },
            ctx,
          );
          await mock.fire(
            "principal_inform",
            { body: "Attribution check", tier: "alert", targetChannel: "messenger" },
            ctx,
          );
          await Bun.sleep(40);

          expect(calls.map((c) => c.path)).toEqual(["/v1/approvals", "/v1/asks", "/v1/informs"]);
          for (const call of calls) {
            expect(call.sessionIdHeader).toBe("sid-m1-attr");
            expect(call.sessionTitleHeader).toBe("Repo Audit Session");
            expect(call.sessionNameHeader).toBe("principal-chat");
            expect(call.body.session_id).toBe("sid-m1-attr");
            expect(call.body.session_title).toBe("Repo Audit Session");
            expect(call.body.session_name).toBe("principal-chat");
            expect(call.body.source).toBe("999/omp");
          }
          expect(calls[2].body.tier).toBe("alert");
          expect(calls[2].body.target_channel).toBe("messenger");
          expect((calls[0].body.metadata as Record<string, unknown>).session_id).toBeUndefined();
          expect((calls[0].body.metadata as Record<string, unknown>).session_title).toBeUndefined();
          expect((calls[1].body.metadata as Record<string, unknown>).session_id).toBeUndefined();
          expect((calls[1].body.metadata as Record<string, unknown>).session_title).toBeUndefined();
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("interactive TTY tool_approval_requested escalates after idle timeout with interactive_escalate", async () => {
    const calls: Array<{ path: string; body: Record<string, unknown> }> = [];
    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        const url = new URL(req.url);
        calls.push({ path: url.pathname, body: (await req.json()) as Record<string, unknown> });
        return Response.json({ id: "AP-TTY-ESC", status: "approved" });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "interactive",
          MYPAI_TERMINAL_IDLE_ESCALATE_SECONDS: "0.05",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi({ sessionName: "TTY Session" });
          const resolved: Array<[string, string]> = [];
          await mock.fire(
            "tool_approval_requested",
            {
              approvalId: "ap-tty-esc-1",
              toolName: "bash",
              answerable: true,
              prompt: { full: "git status" },
            },
            {
              hasUI: true,
              resolveToolApproval: (id: string, answer: string) => {
                resolved.push([id, answer]);
                return true;
              },
            },
          );
          await Bun.sleep(15);
          expect(calls).toHaveLength(0);

          await Bun.sleep(75);
          expect(calls).toHaveLength(1);
          expect(calls[0].path).toBe("/v1/approvals");
          const meta = calls[0].body.metadata as Record<string, unknown>;
          expect(meta.mode).toBe("interactive_escalate");
          expect(meta.idle_escalate_seconds).toBe(0.05);
          expect(resolved).toEqual([["ap-tty-esc-1", "once"]]);
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("interactive TTY tool_approval_resolved before idle timer cancels escalation with zero gateway requests", async () => {
    let reqCount = 0;
    const srv = Bun.serve({
      port: 0,
      fetch() {
        reqCount += 1;
        return Response.json({ id: "AP-NOOP", status: "approved" });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "interactive",
          MYPAI_TERMINAL_IDLE_ESCALATE_SECONDS: "0.05",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi();
          const resolved: Array<[string, string]> = [];
          await mock.fire(
            "tool_approval_requested",
            { approvalId: "ap-tty-fast", toolName: "bash", answerable: true },
            {
              hasUI: true,
              resolveToolApproval: (id: string, answer: string) => {
                resolved.push([id, answer]);
                return true;
              },
            },
          );
          await Bun.sleep(15);
          await mock.fire("tool_approval_resolved", { approvalId: "ap-tty-fast" });
          await Bun.sleep(80);

          expect(reqCount).toBe(0);
          expect(resolved).toEqual([]);
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("MYPAI_TERMINAL_IDLE_ESCALATE_SECONDS=0 disables interactive approval and ask escalation", async () => {
    let reqCount = 0;
    const srv = Bun.serve({
      port: 0,
      fetch() {
        reqCount += 1;
        return Response.json({ ok: true });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "interactive",
          MYPAI_TERMINAL_IDLE_ESCALATE_SECONDS: "0",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const followUps: Array<{ content: string; options?: unknown }> = [];
          const mock = createMockPi({
            sendUserMessage: (content, options) => followUps.push({ content, options }),
          });
          const resolved: Array<[string, string]> = [];
          const ctx = {
            hasUI: true,
            resolveToolApproval: (id: string, answer: string) => {
              resolved.push([id, answer]);
              return true;
            },
          };

          await mock.fire(
            "tool_approval_requested",
            { approvalId: "ap-tty-disabled", toolName: "bash", answerable: true },
            ctx,
          );
          await mock.fire(
            "tool_call",
            { toolCallId: "tc-tty-disabled", toolName: "ask", input: { question: "Q?", options: ["A", "B"] } },
            ctx,
          );
          const resultOut = await mock.fire(
            "tool_result",
            { toolCallId: "tc-tty-disabled", toolName: "ask", details: { timedOut: true } },
            ctx,
          );
          await Bun.sleep(60);

          expect(resultOut).toBeUndefined();
          expect(reqCount).toBe(0);
          expect(resolved).toEqual([]);
          expect(followUps).toEqual([]);
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("interactive TTY ask timeout escalates asynchronously via /v1/asks and sends followUp on resolution", async () => {
    const calls: Array<{ path: string; body: Record<string, unknown> }> = [];
    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        const url = new URL(req.url);
        calls.push({ path: url.pathname, body: (await req.json()) as Record<string, unknown> });
        await Bun.sleep(25);
        return Response.json({ id: "PL-TTY-1", status: "answered", answer: "Staging" });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "interactive",
          MYPAI_TERMINAL_IDLE_ESCALATE_SECONDS: "0.05",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const followUps: Array<{ content: string; options?: { deliverAs?: string } }> = [];
          const mock = createMockPi({
            sessionName: "Interactive Ask",
            sendUserMessage: (content, options) => followUps.push({ content, options }),
          });
          const ttyCtx = { hasUI: true, sessionId: "sid-tty-ask" };

          const callOut = await mock.fire(
            "tool_call",
            {
              toolCallId: "tc-ask-esc-1",
              toolName: "ask",
              input: { question: "Deploy target?", options: ["Staging", "Production"] },
            },
            ttyCtx,
          );
          expect(callOut).toBeUndefined();
          expect(calls).toHaveLength(0);

          const resOut = (await mock.fire(
            "tool_result",
            {
              toolCallId: "tc-ask-esc-1",
              toolName: "ask",
              details: { timedOut: true, reason: "ask.timeout" },
            },
            ttyCtx,
          )) as {
            content?: Array<{ type: string; text: string }>;
            details?: Record<string, unknown>;
          };

          expect(resOut.details?.escalatedToGateway).toBe(true);
          expect(resOut.details?.timedOut).toBe(true);
          expect(resOut.content?.[0]?.text).toContain("omp-ask-escalate:tc-ask-esc-1");
          expect(followUps).toHaveLength(0);

          await Bun.sleep(70);
          expect(calls).toHaveLength(1);
          expect(calls[0].path).toBe("/v1/asks");
          expect(calls[0].body.question).toBe("Deploy target?");
          expect(calls[0].body.options).toEqual(["Staging", "Production"]);
          expect(calls[0].body.idempotency_key).toBe("omp-ask-escalate:tc-ask-esc-1");
          expect((calls[0].body.metadata as Record<string, unknown>).mode).toBe("interactive_escalate");
          expect(followUps).toHaveLength(1);
          expect(followUps[0].options).toEqual({ deliverAs: "followUp" });
          expect(followUps[0].content).toContain("PL-TTY-1");
          expect(followUps[0].content).toContain("Staging");
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("extractAskPayload parses omp HTML form legend, radio, and checkbox labels", () => {
    const radio = extractAskPayload({
      html: `<form><fieldset><legend>Target environment?</legend>
        <label><input type="radio" name="env" value="s" /> Staging</label>
        <label><input type="radio" name="env" value="p" /> Production</label>
      </fieldset></form>`,
    });
    expect(radio).toEqual({
      question: "Target environment?",
      options: ["Staging", "Production"],
      allowMultiple: false,
      freeText: false,
    });

    const checkbox = extractAskPayload({
      html: `<form><legend>Checks to run</legend>
        <label><input type="checkbox" name="chk" value="lint"> Lint</label>
        <label><input type="checkbox" name="chk" value="test"> Test</label>
      </form>`,
    });
    expect(checkbox).toEqual({
      question: "Checks to run",
      options: ["Lint", "Test"],
      allowMultiple: true,
      freeText: false,
    });

    expect(extractAskPayload({ html: "<form></form>" })).toBeNull();
  });

  test("session_switch cancels pending approval timers and aborts in-flight escalations", async () => {
    const abortedPaths: string[] = [];
    const seenPaths: string[] = [];
    const srv = Bun.serve({
      port: 0,
      fetch(req) {
        const url = new URL(req.url);
        seenPaths.push(url.pathname);
        return new Promise<Response>((resolve) => {
          req.signal.addEventListener("abort", () => {
            abortedPaths.push(url.pathname);
            resolve(new Response("aborted", { status: 499 }));
          });
        });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: undefined,
          MYPAI_TERMINAL_IDLE_ESCALATE_SECONDS: "0.06",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const followUps: string[] = [];
          const resolved: Array<[string, string]> = [];
          const mock = createMockPi({
            sendUserMessage: (content) => followUps.push(content),
          });

          // 1. Pending TTY approval timer should be cancelled before firing
          await mock.fire(
            "tool_approval_requested",
            { approvalId: "ap-switch-timer", toolName: "bash", answerable: true },
            {
              hasUI: true,
              resolveToolApproval: (id: string, answer: string) => {
                resolved.push([id, answer]);
                return true;
              },
            },
          );
          await mock.fire("session_switch", {});
          await Bun.sleep(85);
          expect(seenPaths).toEqual([]);

          // 2. In-flight approval and in-flight ask escalation should both abort on session_switch
          await mock.fire(
            "tool_approval_requested",
            { approvalId: "ap-switch-inflight", toolName: "bash", answerable: true },
            {
              hasUI: false,
              resolveToolApproval: (id: string, answer: string) => {
                resolved.push([id, answer]);
                return true;
              },
            },
          );
          await mock.fire(
            "tool_call",
            {
              toolCallId: "tc-switch-ask",
              toolName: "ask",
              input: { question: "Keep going?", options: ["Yes", "No"] },
            },
            { hasUI: true },
          );
          await mock.fire(
            "tool_result",
            { toolCallId: "tc-switch-ask", toolName: "ask", details: { timedOut: true } },
            { hasUI: true },
          );

          await Bun.sleep(20);
          expect(seenPaths.sort()).toEqual(["/v1/approvals", "/v1/asks"]);

          await mock.fire("session_switch", {});
          await Bun.sleep(40);

          expect(abortedPaths.sort()).toEqual(["/v1/approvals", "/v1/asks"]);
          expect(resolved).toEqual([]);
          expect(followUps).toEqual([]);
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("headless tool_approval_requested forwards top-level tool_call_id, parent_tool_call_id, and plan_file_path", async () => {
    const calls: Array<{ path: string; body: Record<string, unknown> }> = [];
    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        const url = new URL(req.url);
        calls.push({ path: url.pathname, body: (await req.json()) as Record<string, unknown> });
        return Response.json({ id: "AP-PLAN-1", status: "approved" });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi();
          const resolved: Array<[string, string]> = [];
          await mock.fire(
            "tool_approval_requested",
            {
              approvalId: "ap-plan-1",
              toolName: "exit_plan_mode",
              toolCallId: "tc-plan-1",
              parentToolCallId: "tc-parent-0",
              planFilePath: "/tmp/omp-plan-123/plan.md",
              answerable: true,
              prompt: { full: "Approve implementation plan" },
            },
            {
              hasUI: false,
              resolveToolApproval: (id: string, answer: string) => {
                resolved.push([id, answer]);
                return true;
              },
            },
          );
          await Bun.sleep(40);
          expect(calls).toHaveLength(1);
          expect(calls[0].path).toBe("/v1/approvals");
          expect(calls[0].body.tool_call_id).toBe("tc-plan-1");
          expect(calls[0].body.parent_tool_call_id).toBe("tc-parent-0");
          expect(calls[0].body.plan_file_path).toBe("/tmp/omp-plan-123/plan.md");
          expect(calls[0].body.on_timeout).toBeUndefined();
          expect(calls[0].body.max_parked_seconds).toBeUndefined();
          expect(resolved).toEqual([["ap-plan-1", "once"]]);
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("escalated ask expired at single TTL sends zero followUp messages", async () => {
    let postCount = 0;
    const srv = Bun.serve({
      port: 0,
      fetch(req) {
        const url = new URL(req.url);
        if (req.method === "POST" && url.pathname === "/v1/asks") {
          postCount += 1;
          return Response.json({ id: "AK-EXP-1", status: "expired" });
        }
        return new Response("not found", { status: 404 });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "interactive",
          MYPAI_TERMINAL_IDLE_ESCALATE_SECONDS: "0.05",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const followUps: string[] = [];
          const mock = createMockPi({
            sendUserMessage: (content) => followUps.push(content),
          });
          const ttyCtx = { hasUI: true };

          await mock.fire(
            "tool_call",
            { toolCallId: "tc-exp-1", toolName: "ask", input: { question: "Expire?" } },
            ttyCtx,
          );
          await mock.fire(
            "tool_result",
            { toolCallId: "tc-exp-1", toolName: "ask", details: { timedOut: true } },
            ttyCtx,
          );

          await Bun.sleep(100);
          expect(postCount).toBe(1);
          expect(followUps).toEqual([]);
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("headless ask formats form_answers when answer/selected_options are absent", async () => {
    const srv = Bun.serve({
      port: 0,
      fetch() {
        return Response.json({
          id: "AK-FORM-1",
          status: "answered",
          selected_options: [],
          answer: null,
          form_answers: { env: "Staging", dry_run: true },
        });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi();
          const out = (await mock.fire(
            "tool_call",
            {
              toolCallId: "tc-form-ans-1",
              toolName: "ask",
              input: { question: "Config?", options: ["Staging", "Prod"] },
            },
            { hasUI: false },
          )) as { block?: boolean; reason?: string };
          expect(out.block).toBe(true);
          expect(out.reason).toContain("AK-FORM-1");
          expect(out.reason).toContain('"env":"Staging"');
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("buildFormUiSurface emits valid a2ui/0.8 surface for HTML <form> controls", () => {
    const surf = buildFormUiSurface(
      {
        html: `<form>
          <fieldset>
            <legend>Release target</legend>
            <label><input type="radio" name="env" value="staging" checked required /> Staging</label>
            <label><input type="radio" name="env" value="prod" /> Production</label>
          </fieldset>
          <label>Notes <textarea name="notes" placeholder="Optional notes">Initial</textarea></label>
        </form>`,
      },
      { surfaceId: "surf-release" },
    );

    expect(surf).toBeDefined();
    expect(surf?.version).toBe("a2ui/0.8");
    expect(surf?.surface_id).toBe("surf-release");
    expect(surf?.title).toBe("Release target");
    expect(surf?.actions).toEqual([
      { id: "submit", label: "Submit", style: "primary" },
      { id: "cancel", label: "Cancel", style: "default" },
    ]);
    expect(surf?.components).toEqual([
      {
        type: "choice_group",
        id: "env",
        label: "Release target",
        options: [
          { value: "staging", label: "Staging" },
          { value: "prod", label: "Production" },
        ],
        multiple: false,
        required: true,
        default: "staging",
      },
      {
        type: "text_input",
        id: "notes",
        label: "Notes",
        placeholder: "Optional notes",
        multiline: true,
        required: false,
        default: "Initial",
      },
    ]);
  });

  test("buildBoolDeckUiSurface emits valid a2ui/0.8 toggles for <booldeck> cards", () => {
    const surf = buildBoolDeckUiSurface(
      `<form><booldeck yes="Allow" no="Block">
        <card name="run_tests">Run full integration suite?</card>
        <card name="push_tag" yes="Push" no="Skip">Push release git tag?</card>
      </booldeck></form>`,
      { surfaceId: "surf-deck", title: "Release Checks" },
    );

    expect(surf).toEqual({
      version: "a2ui/0.8",
      surface_id: "surf-deck",
      title: "Release Checks",
      components: [
        {
          type: "toggle",
          id: "run_tests",
          label: "Run full integration suite?",
          description: "Allow / Block",
          default: false,
        },
        {
          type: "toggle",
          id: "push_tag",
          label: "Push release git tag?",
          description: "Push / Skip",
          default: false,
        },
      ],
      actions: [
        { id: "submit", label: "Submit", style: "primary" },
        { id: "cancel", label: "Cancel", style: "default" },
      ],
    });
  });

  test("headless ask forwards a2ui/0.8 ui_surface alongside options fallback", async () => {
    const calls: Array<{ path: string; body: Record<string, unknown> }> = [];
    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        const url = new URL(req.url);
        calls.push({ path: url.pathname, body: (await req.json()) as Record<string, unknown> });
        return Response.json({ id: "AK-SURF-1", status: "answered", answer: "Staging" });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi();
          await mock.fire(
            "tool_call",
            {
              toolCallId: "tc-surf-1",
              toolName: "ask",
              input: {
                html: `<form><booldeck><card name="deploy">Deploy staging?</card></booldeck></form>`,
              },
            },
            { hasUI: false },
          );
          expect(calls).toHaveLength(1);
          expect(calls[0].path).toBe("/v1/asks");
          expect(calls[0].body.options).toEqual(["Yes", "No"]);
          const uiSurface = calls[0].body.ui_surface as Record<string, unknown>;
          expect(uiSurface.version).toBe("a2ui/0.8");
          expect(uiSurface.surface_id).toBe("omp-ask:tc-surf-1");
          const comps = uiSurface.components as Array<Record<string, unknown>>;
          expect(comps).toHaveLength(1);
          expect(comps[0].type).toBe("toggle");
          expect(comps[0].id).toBe("deploy");
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("omp v19.8.15 ctx.getApprovalMode() and event.approvalMode flow into gateway metadata", async () => {
    expect(resolveApprovalMode({ getApprovalMode: () => "write" })).toBe("write");
    expect(resolveApprovalMode({ getApprovalMode: () => "invalid-mode" }, { approvalMode: "yolo" })).toBe("yolo");
    expect(
      resolveApprovalMode(
        {
          getApprovalMode: () => {
            throw new Error("no session");
          },
        },
        { approvalMode: "always-ask-cached" },
      ),
    ).toBe("always-ask-cached");
    expect(resolveApprovalMode({})).toBeUndefined();

    const calls: Array<{ path: string; body: Record<string, unknown> }> = [];
    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        const url = new URL(req.url);
        const body = (await req.json()) as Record<string, unknown>;
        calls.push({ path: url.pathname, body });
        if (url.pathname === "/v1/approvals") {
          return Response.json({ id: "AP-MODE-1", status: "approved" });
        }
        return Response.json({ id: "AK-MODE-1", status: "answered", answer: "Go" });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi();
          const ctx = {
            hasUI: false,
            getApprovalMode: () => "always-ask" as const,
            resolveToolApproval: () => true,
          };
          await mock.fire(
            "tool_approval_requested",
            {
              approvalId: "ap-mode-1",
              toolName: "bash",
              answerable: true,
              prompt: { full: "Run git status" },
            },
            ctx,
          );
          await mock.fire(
            "tool_call",
            {
              toolCallId: "tc-mode-1",
              toolName: "ask",
              input: { question: "Proceed?", options: ["Go", "Stop"] },
            },
            ctx,
          );
          await Bun.sleep(40);
          expect(calls).toHaveLength(2);
          const apMeta = calls[0].body.metadata as Record<string, unknown>;
          expect(apMeta.approval_mode).toBe("always-ask");
          const askMeta = calls[1].body.metadata as Record<string, unknown>;
          expect(askMeta.approval_mode).toBe("always-ask");
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("omp v19.9.1: tool_approval_requested forwards redacted input, edit paths, trigger, and resolves with { reason }", async () => {
    const calls: Array<{ path: string; body: Record<string, unknown> }> = [];
    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        const url = new URL(req.url);
        calls.push({ path: url.pathname, body: (await req.json()) as Record<string, unknown> });
        return Response.json({ id: "AP-99", status: "denied", note: "Too broad — scope to single file" });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          MYPAI_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          OMP_EPHEMERAL: undefined,
        },
        async () => {
          const mock = createMockPi();
          const resolved: Array<[string, string, { reason?: string } | undefined]> = [];
          await mock.fire(
            "tool_approval_requested",
            {
              approvalId: "ap-v1991-1",
              toolName: "edit",
              answerable: true,
              source: "restriction",
              masked: true,
              input: {
                paths: ["src/foo.ts", "src/bar.ts"],
                note: "Authorization: Bearer super-secret-token-value",
              },
            },
            {
              hasUI: false,
              resolveToolApproval: (id: string, answer: string, input?: { reason?: string }) => {
                resolved.push([id, answer, input]);
                return true;
              },
            },
          );
          await Bun.sleep(40);
          expect(calls).toHaveLength(1);
          const meta = calls[0].body.metadata as Record<string, unknown>;
          expect(meta.approval_trigger).toBe("restriction");
          expect(meta.masked).toBe(true);
          expect(meta.paths).toEqual(["src/foo.ts", "src/bar.ts"]);
          expect(String(meta.tool_input_preview)).not.toContain("super-secret-token-value");
          expect(String(meta.tool_input_preview)).toContain("[REDACTED]");
          expect(resolved).toEqual([
            ["ap-v1991-1", "deny", { reason: "Too broad — scope to single file" }],
          ]);
        },
      );
    } finally {
      srv.stop(true);
    }
  });
});
