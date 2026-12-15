import { describe, expect, test } from "bun:test";
import principalIoExtension from "../PrincipalIoExtension.ts";

type Handler = (event: unknown, ctx?: unknown) => unknown;

function createMockPi() {
  const handlers = new Map<string, Handler[]>();
  const pi = {
    on(event: string, handler: Handler) {
      const list = handlers.get(event) ?? [];
      list.push(handler);
      handlers.set(event, list);
    },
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
          PRINCIPAL_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          OMP_EPHEMERAL: undefined,
          OMP_PRINCIPAL_APPROVALS: undefined,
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
          PRINCIPAL_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "interactive",
          OMP_EPHEMERAL: undefined,
          OMP_PRINCIPAL_APPROVALS: undefined,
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
          await mock.fire("principal_notify", { text: "Build green" }, ttyCtx);
          await Bun.sleep(40);

          expect(askResult).toBeUndefined();
          expect(calls).toHaveLength(1);
          expect(calls[0].path).toBe("/v1/notifications");
        },
      );
    } finally {
      srv.stop(true);
    }
  });

  test("headless ask tool routes to /v1/asks and handles PARKED async follow_up cleanly", async () => {
    const calls: Array<{ path: string; body: Record<string, unknown> }> = [];
    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        const url = new URL(req.url);
        calls.push({ path: url.pathname, body: (await req.json()) as Record<string, unknown> });
        return Response.json({ id: "PL-PARK1", status: "parked", async_follow_up: true });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          PRINCIPAL_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          OMP_EPHEMERAL: undefined,
          OMP_PRINCIPAL_APPROVALS: undefined,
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
          expect(out.block).toBe(true);
          expect(out.reason).toContain("PARKED");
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
          PRINCIPAL_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "0",
          MYPAI_PRINCIPAL_MODE: "headless",
        },
        async () => {
          const mock = createMockPi();
          await mock.fire("principal_notify", { text: "Should not send" }, { hasUI: false });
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

  test("headless tool_approval_requested fails closed (deny) on gateway error (null) and parked status", async () => {
    let reqNum = 0;
    const srv = Bun.serve({
      port: 0,
      fetch() {
        reqNum += 1;
        if (reqNum === 1) return new Response("gateway down", { status: 503 });
        return Response.json({ id: "AP-PARK", status: "parked" });
      },
    });
    try {
      await withEnv(
        {
          PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${srv.port}`,
          PRINCIPAL_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          OMP_EPHEMERAL: undefined,
          OMP_PRINCIPAL_APPROVALS: undefined,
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
            { approvalId: "ap-park-2", toolName: "bash", answerable: true },
            ctx,
          );
          await Bun.sleep(50);
          expect(resolved).toEqual([
            ["ap-err-1", "deny"],
            ["ap-park-2", "deny"],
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
          PRINCIPAL_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          OMP_EPHEMERAL: undefined,
          OMP_PRINCIPAL_APPROVALS: undefined,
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
          PRINCIPAL_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          MYPAI_RPC_FORM_BRIDGE: "1",
          OMP_EPHEMERAL: undefined,
          OMP_PRINCIPAL_APPROVALS: undefined,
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
          PRINCIPAL_GATEWAY_TOKEN: "tok-123",
          MYPAI_PRINCIPAL_ROUTING: "1",
          MYPAI_PRINCIPAL_MODE: "headless",
          MYPAI_PRINCIPAL_NOTIFY_ON_STOP: "1",
          OMP_EPHEMERAL: undefined,
          OMP_PRINCIPAL_APPROVALS: undefined,
        },
        async () => {
          const mock = createMockPi();
          await mock.fire("session_stop", { summary: "All checks green" }, { hasUI: false, sessionId: "sid-stop" });
          expect(calls).toHaveLength(1);
          expect(calls[0].path).toBe("/v1/notifications");
          expect(calls[0].body.title).toBe("Background session finished");
          expect(calls[0].body.text).toBe("All checks green");
        },
      );
    } finally {
      srv.stop(true);
    }
  });
});
