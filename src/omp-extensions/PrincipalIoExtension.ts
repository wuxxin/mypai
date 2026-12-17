/**
 * PrincipalIoExtension.ts — Unified principal I/O routing extension for omp / lifeos.
 *
 * Split cleanly out of OmpHooksBridge.ts (Phase 5 M3) and extended in Phase 7 M1:
 * - Disabled entirely when MYPAI_PRINCIPAL_ROUTING=0 or OMP_EPHEMERAL=1.
 * - First-class session attribution: forwards `session_id` + `session_title` (via
 *   `pi.getSessionName()` / `sessionManager`) on all gateway requests.
 * - Interactive TTY sessions: keeps native TUI approvals and `ask` dialogs responsive,
 *   with configurable terminal inactivity escalation (`MYPAI_TERMINAL_IDLE_ESCALATE_SECONDS`,
 *   default 90 s, 0 disables) -> escalates unanswered approvals/asks to Principal Gateway
 *   and programmatically resolves the dialog (`first answer wins`).
 * - Non-interactive / RPC / background sessions: routes notifications, tool approvals,
 *   AND `ask` tool prompts directly through :22085 (supporting Track 2 presence resolution,
 *   delegated peer-controller review, and PARKED async follow_up suspension).
 */

import {
  isInteractiveSession,
  isPrincipalRoutingEnabled,
  postPrincipalInform,
  type PrincipalAskResponse,
  requestPrincipalApproval,
  requestPrincipalAsk,
  terminalIdleEscalateSeconds,
  waitForParkedApproval,
  waitForParkedAsk,
} from "./lib/principal-client.ts";

interface ExtensionAPI {
  on(event: string, handler: (event: unknown, ctx?: unknown) => unknown): void;
  getSessionName?: () => string | undefined;
  sendUserMessage?: (
    content: string,
    options?: { deliverAs?: "steer" | "followUp" },
  ) => void;
}

interface PendingApprovalEntry {
  timer?: ReturnType<typeof setTimeout>;
  ac?: AbortController;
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

function resolveSessionTitle(pi: ExtensionAPI, ctx: unknown): string | undefined {
  if (typeof pi.getSessionName === "function") {
    const name = pi.getSessionName();
    if (typeof name === "string" && name.trim()) return name.trim();
  }
  if (ctx && typeof ctx === "object") {
    const rec = ctx as Record<string, unknown>;
    const sm = rec.sessionManager as { getSessionName?: () => string | undefined } | undefined;
    if (typeof sm?.getSessionName === "function") {
      const name = sm.getSessionName();
      if (typeof name === "string" && name.trim()) return name.trim();
    }
  }
  return undefined;
}

function formatAskAnswer(res: PrincipalAskResponse): string | null {
  if (typeof res.answer === "string" && res.answer.trim()) {
    return res.answer;
  }
  if (Array.isArray(res.selected_options) && res.selected_options.length > 0) {
    return res.selected_options.join(", ");
  }
  if (res.form_answers && Object.keys(res.form_answers).length > 0) {
    return JSON.stringify(res.form_answers);
  }
  return null;
}

function stripHtmlTags(raw: string): string {
  return raw.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
}

function extractAskPayloadFromHtml(html: string): {
  question: string;
  options: string[];
  allowMultiple: boolean;
  freeText: boolean;
} | null {
  const legendMatch = html.match(/<legend[^>]*>([\s\S]*?)<\/legend>/i);
  const labelHeading = html.match(/<(?:h[1-6]|p|label)[^>]*>([\s\S]*?)<\/(?:h[1-6]|p|label)>/i);
  const question = stripHtmlTags(legendMatch?.[1] ?? labelHeading?.[1] ?? "");
  if (!question) return null;

  const options: string[] = [];
  let allowMultiple = false;
  const inputLabelRe = /<label[^>]*>([\s\S]*?)<\/label>/gi;
  for (const m of html.matchAll(inputLabelRe)) {
    const inner = m[1] ?? "";
    if (/type\s*=\s*["']?checkbox/i.test(inner)) allowMultiple = true;
    if (/type\s*=\s*["']?(?:radio|checkbox)/i.test(inner)) {
      const text = stripHtmlTags(inner);
      if (text) options.push(text);
    }
  }
  if (options.length === 0) {
    const optRe = /<option[^>]*>([\s\S]*?)<\/option>/gi;
    for (const m of html.matchAll(optRe)) {
      const text = stripHtmlTags(m[1] ?? "");
      if (text) options.push(text);
    }
  }
  return {
    question,
    options,
    allowMultiple,
    freeText: options.length < 2,
  };
}

export function extractAskPayload(input: Record<string, unknown>): {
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
  if (directQ) {
    const rawOpts = Array.isArray(input.options) ? input.options : [];
    const options = rawOpts.map((o) => String(o).trim()).filter(Boolean);
    return {
      question: directQ,
      options,
      allowMultiple: Boolean(input.multi ?? input.allow_multiple ?? input.allowMultiple),
      freeText: options.length < 2,
    };
  }
  if (typeof input.html === "string" && input.html.trim()) {
    return extractAskPayloadFromHtml(input.html);
  }
  return null;
}

export default function (pi: ExtensionAPI): void {
  const pendingApprovals = new Map<string, PendingApprovalEntry>();
  const pendingAskEscalations = new Map<string, AbortController>();
  const interactiveAskInputs = new Map<string, Record<string, unknown>>();

  function cancelPendingApproval(approvalId: string): void {
    const entry = pendingApprovals.get(approvalId);
    if (!entry) return;
    pendingApprovals.delete(approvalId);
    if (entry.timer !== undefined) clearTimeout(entry.timer);
    if (entry.ac && !entry.ac.signal.aborted) entry.ac.abort();
  }

  function clearAllPending(): void {
    for (const id of [...pendingApprovals.keys()]) {
      cancelPendingApproval(id);
    }
    for (const ac of pendingAskEscalations.values()) {
      if (!ac.signal.aborted) ac.abort();
    }
    pendingAskEscalations.clear();
    interactiveAskInputs.clear();
  }

  // Tool approval routing to :22085:
  // - Headless / RPC / background: routes immediately.
  // - Interactive TTY: waits `MYPAI_TERMINAL_IDLE_ESCALATE_SECONDS` (default 90s; 0 disables)
  //   before escalating to Principal Gateway and resolving the TUI dialog (`first answer wins`).
  pi.on("tool_approval_requested", async (event: unknown, ctx?: unknown) => {
    if (!isPrincipalRoutingEnabled()) return;
    const interactive = isInteractiveSession(ctx);
    const idleSeconds = interactive ? terminalIdleEscalateSeconds() : 0;
    if (interactive && idleSeconds <= 0) return;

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

    const entry: PendingApprovalEntry = {};
    pendingApprovals.set(approvalId, entry);

    const extSignal = e?.signal instanceof AbortSignal ? e.signal : undefined;
    if (extSignal) {
      if (extSignal.aborted) {
        cancelPendingApproval(approvalId);
        return;
      }
      extSignal.addEventListener("abort", () => cancelPendingApproval(approvalId), { once: true });
    }

    const promptObj = e?.prompt as Record<string, unknown> | undefined;
    const summary =
      (typeof promptObj?.full === "string" && promptObj.full.trim()) ||
      (typeof e?.reason === "string" && e.reason.trim()) ||
      `Approve tool call: ${toolName}`;

    const risk = e?.risk === "high" ? "high" : "normal";
    const sessionId = resolveSessionId(ctx);
    const sessionTitle = resolveSessionTitle(pi, ctx);

    const dispatchApproval = () => {
      if (pendingApprovals.get(approvalId) !== entry) return;
      const ac = new AbortController();
      entry.ac = ac;
      entry.timer = undefined;
      if (extSignal?.aborted) {
        cancelPendingApproval(approvalId);
        return;
      }

      void requestPrincipalApproval({
        title: interactive
          ? `omp terminal approval (idle ${idleSeconds}s): ${toolName}`
          : `omp tool approval: ${toolName}`,
        summary: summary.slice(0, 1200),
        risk,
        idempotencyKey: `omp-approval:${approvalId}`,
        sessionId,
        sessionTitle,
        metadata: {
          tool: toolName,
          approval_id: approvalId,
          caller_watch: true,
          mode: interactive ? "interactive_escalate" : "headless",
          ...(interactive ? { idle_escalate_seconds: idleSeconds } : {}),
        },
        signal: ac.signal,
      }).then(async (initialRes) => {
        try {
          if (ac.signal.aborted || extSignal?.aborted) return;
          let finalRes = initialRes;
          if (
            finalRes &&
            (finalRes.status === "parked" || finalRes.status === "pending") &&
            finalRes.id
          ) {
            finalRes = await waitForParkedApproval(finalRes.id, ac.signal);
          }
          if (ac.signal.aborted || extSignal?.aborted) return;
          resolveFn(approvalId, finalRes?.status === "approved" ? "once" : "deny");
        } finally {
          if (pendingApprovals.get(approvalId) === entry) {
            pendingApprovals.delete(approvalId);
          }
        }
      });
    };

    if (interactive) {
      entry.timer = setTimeout(dispatchApproval, Math.round(idleSeconds * 1000));
    } else {
      dispatchApproval();
    }
  });

  pi.on("tool_approval_resolved", async (event: unknown) => {
    const e = event as Record<string, unknown> | undefined;
    const approvalId = typeof e?.approvalId === "string" ? e.approvalId : undefined;
    if (!approvalId) return;
    cancelPendingApproval(approvalId);
  });

  pi.on("session_switch", async () => {
    clearAllPending();
  });

  pi.on("session_shutdown", async () => {
    clearAllPending();
  });

  // `ask` tool handling:
  // - Interactive TTY: records input by toolCallId (leaves native TUI `ask` untouched);
  //   if `ask` times out unanswered (`ask.timeout`), `tool_result` escalates asynchronously.
  // - Non-interactive / RPC / background: intercepts `ask` -> :22085/v1/asks
  //   (unless MYPAI_RPC_FORM_BRIDGE=1, where AskTool emits native form frames to form_bridge.py).
  pi.on("tool_call", async (event: unknown, ctx?: unknown) => {
    if (!isPrincipalRoutingEnabled()) return;

    const e = event as Record<string, unknown> | undefined;
    const rawName = typeof e?.toolName === "string" ? e.toolName : typeof e?.name === "string" ? e.name : "";
    if (rawName !== "ask" && rawName !== "AskUserQuestion") return;

    const rawInput = (e?.input ?? e?.arguments ?? {}) as Record<string, unknown>;
    const callId = typeof e?.toolCallId === "string" ? e.toolCallId : String(Date.now());

    if (isInteractiveSession(ctx)) {
      if (terminalIdleEscalateSeconds() > 0) {
        interactiveAskInputs.set(callId, rawInput);
        if (interactiveAskInputs.size > 64) {
          const oldest = interactiveAskInputs.keys().next().value;
          if (oldest !== undefined) interactiveAskInputs.delete(oldest);
        }
      }
      return;
    }

    if (process.env.MYPAI_RPC_FORM_BRIDGE === "1") return;

    const extracted = extractAskPayload(rawInput);
    if (!extracted) return;

    const sessionId = resolveSessionId(ctx);
    const sessionTitle = resolveSessionTitle(pi, ctx);

    const res = await requestPrincipalAsk({
      question: extracted.question,
      options: extracted.options,
      allowMultiple: extracted.allowMultiple,
      freeText: extracted.freeText,
      idempotencyKey: `omp-ask:${callId}`,
      sessionId,
      sessionTitle,
      metadata: {
        tool: rawName,
        tool_call_id: callId,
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

    const answer = formatAskAnswer(res);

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

  // Interactive TTY `ask` inactivity escalation:
  // When `ask.timeout` expires unanswered in TUI, escalate to Principal Gateway in the background
  // (never blocking `tool_result`'s 30s handler deadline) and deliver the reply via followUp.
  pi.on("tool_result", async (event: unknown, ctx?: unknown) => {
    if (!isPrincipalRoutingEnabled()) return;
    if (!isInteractiveSession(ctx)) return;
    const idleSeconds = terminalIdleEscalateSeconds();
    if (idleSeconds <= 0) return;

    const e = event as Record<string, unknown> | undefined;
    const rawName = typeof e?.toolName === "string" ? e.toolName : "";
    if (rawName !== "ask" && rawName !== "AskUserQuestion") return;

    const callId = typeof e?.toolCallId === "string" ? e.toolCallId : undefined;
    const savedInput = callId ? interactiveAskInputs.get(callId) : undefined;
    if (callId) interactiveAskInputs.delete(callId);

    const details = e?.details as Record<string, unknown> | undefined;
    if (details?.timedOut !== true) return;

    const rawInput = (savedInput ?? e?.input ?? {}) as Record<string, unknown>;
    const extracted = extractAskPayload(rawInput);
    if (!extracted) return;

    const escalationId = callId ?? String(Date.now());
    const sessionId = resolveSessionId(ctx);
    const sessionTitle = resolveSessionTitle(pi, ctx);
    const ac = new AbortController();
    pendingAskEscalations.set(escalationId, ac);

    void requestPrincipalAsk({
      question: extracted.question,
      options: extracted.options,
      allowMultiple: extracted.allowMultiple,
      freeText: extracted.freeText,
      idempotencyKey: `omp-ask-escalate:${escalationId}`,
      sessionId,
      sessionTitle,
      metadata: {
        tool: rawName,
        tool_call_id: escalationId,
        caller_watch: true,
        mode: "interactive_escalate",
        idle_escalate_seconds: idleSeconds,
      },
      signal: ac.signal,
    }).then(async (initialRes) => {
      try {
        if (ac.signal.aborted || !initialRes) return;
        let finalRes: typeof initialRes | null = initialRes;
        if (
          (finalRes.status === "parked" ||
            finalRes.status === "pending" ||
            finalRes.async_follow_up) &&
          finalRes.id
        ) {
          finalRes = await waitForParkedAsk(finalRes.id, ac.signal);
        }
        if (ac.signal.aborted || !finalRes) return;
        const answer = formatAskAnswer(finalRes);
        if (finalRes.status === "answered" && answer && typeof pi.sendUserMessage === "function") {
          pi.sendUserMessage(
            `Principal answered escalated ask (${finalRes.id ?? escalationId}): ${answer}`,
            { deliverAs: "followUp" },
          );
        }
      } finally {
        if (pendingAskEscalations.get(escalationId) === ac) {
          pendingAskEscalations.delete(escalationId);
        }
      }
    });

    return {
      content: [
        {
          type: "text",
          text:
            `Terminal ask timed out unanswered and was escalated to Principal Gateway ` +
            `(idempotency=omp-ask-escalate:${escalationId}). Wait for the principal's follow-up answer.`,
        },
      ],
      details: { ...(details ?? {}), escalatedToGateway: true },
    };
  });

  // Informs: enabled for BOTH interactive TTY (when opted in via event/env) and headless sessions.
  pi.on("principal_inform", async (event: unknown, ctx?: unknown) => {
    if (!isPrincipalRoutingEnabled()) return;
    const e = event as Record<string, unknown> | undefined;
    const body =
      (typeof e?.body === "string" && e.body.trim()) ||
      (typeof e?.text === "string" && e.text.trim()) ||
      "";
    if (!body) return;
    const tier =
      e?.tier === "work_complete" || e?.tier === "alert" || e?.tier === "info"
        ? e.tier
        : "info";
    const targetChannel =
      e?.targetChannel === "auto" ||
      e?.targetChannel === "messenger" ||
      e?.targetChannel === "desktop"
        ? e.targetChannel
        : undefined;
    await postPrincipalInform({
      body,
      title: typeof e?.title === "string" ? e.title : undefined,
      tier,
      targetChannel,
      idempotencyKey: typeof e?.idempotencyKey === "string" ? e.idempotencyKey : undefined,
      sessionId: resolveSessionId(ctx),
      sessionTitle: resolveSessionTitle(pi, ctx),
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
    const sessionId = resolveSessionId(ctx);
    await postPrincipalInform({
      title: interactive ? "Interactive session finished" : "Background session finished",
      body: summary.slice(0, 600),
      tier: "work_complete",
      idempotencyKey: `omp-stop:${sessionId ?? "anon"}:${Date.now()}`,
      sessionId,
      sessionTitle: resolveSessionTitle(pi, ctx),
    });
  });
}
