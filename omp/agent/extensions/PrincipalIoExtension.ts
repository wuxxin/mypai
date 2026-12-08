/**
 * PrincipalIoExtension.ts — Unified principal I/O routing extension for omp / lifeos.
 *
 * Split cleanly out of OmpHooksBridge.ts (Phase 5 M3):
 * - Disabled entirely when MYPAI_PRINCIPAL_ROUTING=0 or OMP_EPHEMERAL=1.
 * - Interactive TTY sessions: routes notifications ONLY to :22085 (leaves native TUI
 *   approvals and `ask` dialogs completely untouched).
 * - Non-interactive / RPC / background sessions: routes notifications, tool approvals,
 *   AND `ask` tool prompts through :22085 (supporting Track 2 presence resolution,
 *   delegated peer-controller review, and PARKED async follow_up suspension).
 */

import {
  isInteractiveSession,
  isPrincipalRoutingEnabled,
  postPrincipalNotify,
  requestPrincipalApproval,
  requestPrincipalAsk,
} from "./lib/principal-client.ts";

interface ExtensionAPI {
  on(event: string, handler: (event: unknown, ctx?: unknown) => unknown): void;
}

function resolveSessionId(ctx: unknown): string | undefined {
  if (!ctx || typeof ctx !== "object") return undefined;
  const rec = ctx as Record<string, unknown>;
  const sm = rec.sessionManager as { getSessionId?: () => string | undefined } | undefined;
  if (typeof sm?.getSessionId === "function") {
    const id = sm.getSessionId();
    if (typeof id === "string" && id.trim()) return id.trim();
  }
  if (typeof rec.sessionId === "string" && rec.sessionId.trim()) return rec.sessionId.trim();
  return undefined;
}

function extractAskPayload(input: Record<string, unknown>): {
  question: string;
  options: string[];
  allowMultiple: boolean;
  freeText: boolean;
} | null {
  const questions = Array.isArray(input.questions) ? input.questions : null;
  if (questions && questions.length > 0 && typeof questions[0] === "object" && questions[0] !== null) {
    const first = questions[0] as Record<string, unknown>;
    const qText = typeof first.question === "string" ? first.question.trim() : "";
    if (!qText) return null;
    const rawOpts = Array.isArray(first.options) ? first.options : [];
    const options = rawOpts
      .map((item) => {
        if (typeof item === "string") return item.trim();
        if (item && typeof item === "object") {
          const obj = item as Record<string, unknown>;
          return String(obj.label ?? obj.value ?? "").trim();
        }
        return "";
      })
      .filter(Boolean);
    return {
      question: qText,
      options,
      allowMultiple: Boolean(first.multi ?? first.allow_multiple ?? first.allowMultiple),
      freeText: options.length < 2,
    };
  }
  const directQ = typeof input.question === "string" ? input.question.trim() : "";
  if (!directQ) return null;
  const rawOpts = Array.isArray(input.options) ? input.options : [];
  const options = rawOpts.map((o) => String(o).trim()).filter(Boolean);
  return {
    question: directQ,
    options,
    allowMultiple: Boolean(input.multi ?? input.allow_multiple ?? input.allowMultiple),
    freeText: options.length < 2,
  };
}

export default function (pi: ExtensionAPI): void {
  const pendingApprovals = new Map<string, AbortController>();

  // Non-interactive / RPC / background tool approval routing to :22085.
  // Interactive TTY sessions keep approvals strictly in the native TUI.
  pi.on("tool_approval_requested", async (event: unknown, ctx?: unknown) => {
    if (!isPrincipalRoutingEnabled()) return;
    if (isInteractiveSession(ctx)) return;

    const e = event as Record<string, unknown> | undefined;
    const toolName = typeof e?.toolName === "string" ? e.toolName : "tool";
    const approvalId = typeof e?.approvalId === "string" ? e.approvalId : undefined;
    const answerable = e?.answerable === true;
    const resolveFn =
      ctx && typeof (ctx as Record<string, unknown>).resolveToolApproval === "function"
        ? ((ctx as Record<string, unknown>).resolveToolApproval as (
            id: string,
            answer: "once" | "deny",
          ) => boolean)
        : undefined;

    if (!approvalId || !answerable || !resolveFn) return;

    const ac = new AbortController();
    pendingApprovals.set(approvalId, ac);
    const extSignal = e?.signal instanceof AbortSignal ? e.signal : undefined;
    if (extSignal) {
      if (extSignal.aborted) ac.abort();
      else extSignal.addEventListener("abort", () => ac.abort(), { once: true });
    }

    const promptObj = e?.prompt as Record<string, unknown> | undefined;
    const summary =
      (typeof promptObj?.full === "string" && promptObj.full.trim()) ||
      (typeof e?.reason === "string" && e.reason.trim()) ||
      `Approve tool call: ${toolName}`;

    const risk = e?.risk === "high" ? "high" : "normal";

    void requestPrincipalApproval({
      title: `omp tool approval: ${toolName}`,
      summary: summary.slice(0, 1200),
      risk,
      idempotencyKey: `omp-approval:${approvalId}`,
      metadata: {
        tool: toolName,
        approval_id: approvalId,
        session_id: resolveSessionId(ctx),
        mode: "headless",
      },
      signal: ac.signal,
    }).then((res) => {
      pendingApprovals.delete(approvalId);
      if (!res || ac.signal.aborted) return;
      if (res.status === "approved") {
        resolveFn(approvalId, "once");
      } else if (res.status === "denied" || res.status === "expired" || res.status === "cancelled") {
        resolveFn(approvalId, "deny");
      }
    });
  });

  pi.on("tool_approval_resolved", async (event: unknown) => {
    const e = event as Record<string, unknown> | undefined;
    const approvalId = typeof e?.approvalId === "string" ? e.approvalId : undefined;
    if (!approvalId) return;
    const ac = pendingApprovals.get(approvalId);
    if (ac) {
      pendingApprovals.delete(approvalId);
      ac.abort();
    }
  });

  // Non-interactive / RPC / background `ask` tool interception -> :22085/v1/asks.
  // Interactive TTY sessions keep native TUI `ask` untouched.
  // Gateway rpc-ui sessions set MYPAI_RPC_FORM_BRIDGE=1 so built-in AskTool emits
  // native extension_ui_request (method="form") frames to form_bridge.py instead.
  pi.on("tool_call", async (event: unknown, ctx?: unknown) => {
    if (!isPrincipalRoutingEnabled()) return;
    if (isInteractiveSession(ctx)) return;
    if (process.env.MYPAI_RPC_FORM_BRIDGE === "1") return;

    const e = event as Record<string, unknown> | undefined;
    const rawName = typeof e?.toolName === "string" ? e.toolName : typeof e?.name === "string" ? e.name : "";
    if (rawName !== "ask" && rawName !== "AskUserQuestion") return;

    const rawInput = (e?.input ?? e?.arguments ?? {}) as Record<string, unknown>;
    const extracted = extractAskPayload(rawInput);
    if (!extracted) return;

    const callId = typeof e?.toolCallId === "string" ? e.toolCallId : String(Date.now());
    const res = await requestPrincipalAsk({
      question: extracted.question,
      options: extracted.options,
      allowMultiple: extracted.allowMultiple,
      freeText: extracted.freeText,
      idempotencyKey: `omp-ask:${callId}`,
      metadata: {
        tool: rawName,
        tool_call_id: callId,
        session_id: resolveSessionId(ctx),
        mode: "headless",
      },
    });

    if (!res) {
      return {
        block: true,
        reason: "Principal gateway unavailable for headless ask; please retry or notify principal.",
      };
    }

    if (res.status === "parked" || res.async_follow_up) {
      return {
        block: true,
        reason:
          `Ask request ${res.id ?? ""} is PARKED (principal away/silent hours; TTL paused). ` +
          "Do not spin-wait; pause this branch until the answer arrives via async follow_up.",
      };
    }

    const answer =
      res.answer ||
      (Array.isArray(res.selected_options) && res.selected_options.length > 0
        ? res.selected_options.join(", ")
        : null);

    if (res.status === "answered" && answer) {
      return {
        block: true,
        reason: `Principal answered (${res.id ?? "ask"}): ${answer}`,
      };
    }

    return {
      block: true,
      reason: `Principal ask did not resolve (${res.status ?? "unknown"}).`,
    };
  });

  // Notifications: enabled for BOTH interactive TTY (when opted in via event/env) and headless sessions.
  pi.on("principal_notify", async (event: unknown) => {
    if (!isPrincipalRoutingEnabled()) return;
    const e = event as Record<string, unknown> | undefined;
    const text = typeof e?.text === "string" ? e.text.trim() : "";
    if (!text) return;
    await postPrincipalNotify({
      text,
      title: typeof e?.title === "string" ? e.title : undefined,
      mode: e?.mode === "text" || e?.mode === "markdown" || e?.mode === "structured" ? e.mode : undefined,
      priority: e?.priority === "high" ? "high" : "normal",
      idempotencyKey: typeof e?.idempotencyKey === "string" ? e.idempotencyKey : undefined,
    });
  });

  pi.on("session_stop", async (event: unknown, ctx?: unknown) => {
    if (!isPrincipalRoutingEnabled()) return;
    if (process.env.MYPAI_PRINCIPAL_NOTIFY_ON_STOP !== "1") return;
    const e = event as Record<string, unknown> | undefined;
    const summary =
      (typeof e?.summary === "string" && e.summary.trim()) ||
      (typeof e?.reason === "string" && e.reason.trim()) ||
      "Session finished.";
    const interactive = isInteractiveSession(ctx);
    await postPrincipalNotify({
      title: interactive ? "Interactive session finished" : "Background session finished",
      text: summary.slice(0, 600),
      mode: "structured",
      idempotencyKey: `omp-stop:${resolveSessionId(ctx) ?? "anon"}:${Date.now()}`,
    });
  });
}
