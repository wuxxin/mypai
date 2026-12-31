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
 *   AND `ask` tool prompts directly through mypai-gateway (single-TTL pending lifecycle with
 *   Urgency x Channel attention policy and unified DecisionEngine review).
 */

import {
  isInteractiveSession,
  isPrincipalRoutingEnabled,
  postPrincipalInform,
  type PrincipalAskResponse,
  requestPrincipalApproval,
  requestPrincipalAsk,
  terminalIdleEscalateSeconds,
} from "./lib/principal-client.ts";

interface ExtensionAPI {
  on(event: string, handler: (event: unknown, ctx?: unknown) => unknown): void;
  getSessionName?: () => string | undefined;
  sendUserMessage?: (
    content: string,
    options?: { deliverAs?: "steer" | "followUp" },
  ) => void;
}

export type OmpApprovalMode = "always-ask" | "always-ask-cached" | "write" | "yolo";
export type OmpApprovalTrigger = "mode" | "tool" | "user" | "restriction";

const VALID_APPROVAL_MODES: ReadonlySet<string> = new Set([
  "always-ask",
  "always-ask-cached",
  "write",
  "yolo",
]);

const VALID_APPROVAL_TRIGGERS: ReadonlySet<string> = new Set([
  "mode",
  "tool",
  "user",
  "restriction",
]);

const REDACTED = "[REDACTED]";
/** Canonical secret-redaction regex table shared across MyPAI omp extensions. */
export const SECRET_PATTERNS: ReadonlyArray<{ re: RegExp; repl: string }> = [
  { re: /-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----|$)/g, repl: REDACTED },
  { re: /(\??)kpxc:\/\/(?!\[REDACTED\])[^\s'"`,;)}\]]+/gi, repl: `$1kpxc://${REDACTED}` },
  { re: /([A-Za-z][A-Za-z0-9+.-]{0,31}:\/\/[^:\s/@'"`]{1,128}):([^@\s/'"`]{1,512})@/g, repl: `$1:${REDACTED}@` },
  { re: /\b(Authorization)(\s*[:=]\s*)(Bearer|Basic|Token|Digest|Bot|ApiKey)\s+(?!\[REDACTED\])([^\s'"`,;)}\]]+)/gi, repl: `$1$2$3 ${REDACTED}` },
  { re: /\b(Bearer|Basic)\s+(?!\[REDACTED\])([A-Za-z0-9._~+/=-]{6,})/gi, repl: `$1 ${REDACTED}` },
  { re: /\beyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b/g, repl: REDACTED },
  { re: /\b(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{16,}|hf_[A-Za-z0-9]{10,}|AIza[0-9A-Za-z_-]{20,}|xox[baprs]-[0-9A-Za-z-]{10,}|(?:AKIA|ASIA)[0-9A-Z]{16}|(?:glpat|gldt)-[A-Za-z0-9_-]{10,}|npm_[A-Za-z0-9]{10,}|pypi-[A-Za-z0-9_-]{10,})\b/g, repl: REDACTED },
  { re: /\b([A-Za-z0-9_.-]{0,48}(?:password|passwd|secret|api[_-]?key|access[_-]?key|private[_-]?key|token|credential|cookie))(\s*[:=]\s*)(?!\[REDACTED\])(?:"[^"\\]{0,256}"|'[^'\\]{0,256}'|[^\s,;&)}\]"']+)/gi, repl: `$1$2${REDACTED}` },
  { re: /(--(?:[A-Za-z0-9_-]{0,48}-)?(?:password|passwd|secret|token|api-key|api_key|authorization))(\s+)(?!\[REDACTED\])(?:"[^"\\]{0,256}"|'[^'\\]{0,256}'|[^\s"'-][^\s"']*)/gi, repl: `$1$2${REDACTED}` },
];

/** Scrub secrets and credentials from text using the canonical shared regex table. */
export function redactSecretText(raw: string): string {
  let out = raw.replace(/\r\n/g, "\n").trim();
  if (!out) return "";
  for (const { re, repl } of SECRET_PATTERNS) {
    out = out.replace(re, repl);
  }
  return out;
}

/** Extract real file path(s) from an omp v19.9.1 tool input (`edit` `paths`/`path`, `file_path`). */
export function extractToolPaths(input: unknown): string[] {
  if (!input || typeof input !== "object" || Array.isArray(input)) return [];
  const rec = input as Record<string, unknown>;
  const out: string[] = [];
  const seen = new Set<string>();
  const add = (val: unknown) => {
    if (typeof val !== "string") return;
    const trimmed = val.trim();
    if (!trimmed || seen.has(trimmed)) return;
    seen.add(trimmed);
    out.push(trimmed);
  };
  if (Array.isArray(rec.paths)) {
    for (const p of rec.paths) add(p);
  }
  add(rec.path);
  add(rec.file_path);
  return out;
}

function resolveApprovalTrigger(event: unknown): OmpApprovalTrigger | undefined {
  if (!event || typeof event !== "object") return undefined;
  const raw = (event as { source?: unknown; trigger?: unknown }).source ?? (event as { trigger?: unknown }).trigger;
  if (typeof raw === "string" && VALID_APPROVAL_TRIGGERS.has(raw)) {
    return raw as OmpApprovalTrigger;
  }
  return undefined;
}

function buildRedactedToolInputPreview(input: unknown, maxChars = 400): string | undefined {
  if (input === undefined || input === null) return undefined;
  let raw = "";
  if (typeof input === "string") {
    raw = input;
  } else {
    try {
      raw = JSON.stringify(input);
    } catch {
      raw = String(input);
    }
  }
  const scrubbed = redactSecretText(raw.slice(0, 4096));
  if (!scrubbed) return undefined;
  return scrubbed.length <= maxChars ? scrubbed : `${scrubbed.slice(0, Math.max(1, maxChars - 1))}…`;
}

function buildApprovalResolveReason(
  finalRes: { id?: string; status?: string; note?: string; delegated_to?: string | null } | null,
  approved: boolean,
): string {
  const note = typeof finalRes?.note === "string" ? redactSecretText(finalRes.note).slice(0, 300) : "";
  if (note) return note;
  const ref = finalRes?.id ? ` (${finalRes.id})` : "";
  const via = finalRes?.delegated_to ? ` via ${finalRes.delegated_to}` : "";
  if (approved) {
    return `Approved by Principal Gateway${ref}${via}`;
  }
  if (!finalRes) {
    return "Principal Gateway unavailable (fail-closed deny)";
  }
  return `Denied by Principal Gateway${ref}${via} (status: ${finalRes.status ?? "denied"})`;
}

/** Safely read effective `omp v19.8.15+` approval mode from `ctx.getApprovalMode()` or event payload. */
export function resolveApprovalMode(ctx: unknown, event?: unknown): OmpApprovalMode | undefined {
  if (ctx && typeof ctx === "object") {
    const getter = (ctx as { getApprovalMode?: unknown }).getApprovalMode;
    if (typeof getter === "function") {
      try {
        const mode = (getter as () => unknown).call(ctx);
        if (typeof mode === "string" && VALID_APPROVAL_MODES.has(mode)) {
          return mode as OmpApprovalMode;
        }
      } catch {
        /* fail open when runtime lacks an active session */
      }
    }
  }
  if (event && typeof event === "object") {
    const raw = (event as { approvalMode?: unknown }).approvalMode;
    if (typeof raw === "string" && VALID_APPROVAL_MODES.has(raw)) {
      return raw as OmpApprovalMode;
    }
  }
  return undefined;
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

export interface UiAction {
  id: string;
  label: string;
  style?: "default" | "primary" | "ok" | "warn" | "danger";
}

export interface UiChoiceOption {
  value: string;
  label: string;
}

export type UiComponent =
  | {
      type: "text";
      text: string;
      tone?: "default" | "muted" | "accent" | "ok" | "warn" | "bad";
      monospace?: boolean;
    }
  | {
      type: "choice_group";
      id: string;
      label: string;
      options: UiChoiceOption[];
      multiple?: boolean;
      required?: boolean;
      default?: string | string[] | null;
    }
  | {
      type: "text_input";
      id: string;
      label: string;
      placeholder?: string;
      multiline?: boolean;
      required?: boolean;
      default?: string;
    }
  | {
      type: "toggle";
      id: string;
      label: string;
      description?: string;
      default?: boolean;
    };

export interface UiSurface extends Record<string, unknown> {
  version: "a2ui/0.8";
  surface_id: string;
  title?: string;
  components: UiComponent[];
  actions: UiAction[];
}

export interface BoolDeckCardSpec {
  id: string;
  label: string;
  yesLabel?: string;
  noLabel?: string;
  defaultValue?: boolean;
}

function defaultFormActions(): UiAction[] {
  return [
    { id: "submit", label: "Submit", style: "primary" },
    { id: "cancel", label: "Cancel", style: "default" },
  ];
}

function readHtmlAttr(tagAttrs: string, name: string): string | undefined {
  const re = new RegExp(`(?:^|\\s)${name}\\s*=\\s*(?:"([^"]*)"|'([^']*)'|([^\\s"'>]+))`, "i");
  const m = tagAttrs.match(re);
  if (!m) return undefined;
  return (m[1] ?? m[2] ?? m[3] ?? "").trim();
}

function hasHtmlBoolAttr(tagAttrs: string, name: string): boolean {
  return new RegExp(`(?:^|\\s)${name}(?:\\s*=|\\s|$)`, "i").test(tagAttrs);
}

function stripHtmlTags(raw: string): string {
  return raw.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
}

function parseBoolDeckCardsFromHtml(html: string): BoolDeckCardSpec[] {
  const cards: BoolDeckCardSpec[] = [];
  const deckRe = /<booldeck\b([^>]*)>([\s\S]*?)<\/booldeck>/gi;
  for (const deckMatch of html.matchAll(deckRe)) {
    const deckAttrs = deckMatch[1] ?? "";
    const deckBody = deckMatch[2] ?? "";
    const deckYes = readHtmlAttr(deckAttrs, "yes") || "Yes";
    const deckNo = readHtmlAttr(deckAttrs, "no") || "No";

    const cardRe = /<card\b([^>]*)>([\s\S]*?)<\/card>/gi;
    for (const cardMatch of deckBody.matchAll(cardRe)) {
      const cardAttrs = cardMatch[1] ?? "";
      const cardName = readHtmlAttr(cardAttrs, "name") || "";
      if (!cardName) continue;
      const cardYes = readHtmlAttr(cardAttrs, "yes") || deckYes;
      const cardNo = readHtmlAttr(cardAttrs, "no") || deckNo;
      const label = stripHtmlTags(cardMatch[2] ?? "") || cardName;
      cards.push({
        id: cardName,
        label,
        yesLabel: cardYes,
        noLabel: cardNo,
        defaultValue: false,
      });
    }
  }
  return cards;
}

export function buildBoolDeckUiSurface(
  source: string | BoolDeckCardSpec[],
  opts?: { surfaceId?: string; title?: string },
): UiSurface | undefined {
  const cards = typeof source === "string" ? parseBoolDeckCardsFromHtml(source) : source;
  if (!cards || cards.length === 0) return undefined;

  const seen = new Set<string>();
  const components: UiComponent[] = [];
  for (const card of cards) {
    const id = card.id.trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    const yes = (card.yesLabel ?? "Yes").trim() || "Yes";
    const no = (card.noLabel ?? "No").trim() || "No";
    const comp: UiComponent = {
      type: "toggle",
      id,
      label: card.label.trim() || id,
      default: Boolean(card.defaultValue),
    };
    if (yes !== "Yes" || no !== "No") {
      comp.description = `${yes} / ${no}`;
    }
    components.push(comp);
  }
  if (components.length === 0) return undefined;

  const title = opts?.title?.trim() || undefined;
  return {
    version: "a2ui/0.8",
    surface_id: opts?.surfaceId?.trim() || "booldeck",
    ...(title ? { title } : {}),
    components,
    actions: defaultFormActions(),
  };
}

function buildHtmlFormUiSurface(
  html: string,
  opts?: { surfaceId?: string; title?: string },
): UiSurface | undefined {
  const components: UiComponent[] = [];
  const seenIds = new Set<string>();

  // 1. Extract <booldeck><card> toggles first
  const deckCards = parseBoolDeckCardsFromHtml(html);
  for (const card of deckCards) {
    const id = card.id.trim();
    if (!id || seenIds.has(id)) continue;
    seenIds.add(id);
    const yes = (card.yesLabel ?? "Yes").trim() || "Yes";
    const no = (card.noLabel ?? "No").trim() || "No";
    const toggleComp: UiComponent = {
      type: "toggle",
      id,
      label: card.label.trim() || id,
      default: Boolean(card.defaultValue),
    };
    if (yes !== "Yes" || no !== "No") {
      toggleComp.description = `${yes} / ${no}`;
    }
    components.push(toggleComp);
  }

  const legendMatch = html.match(/<legend[^>]*>([\s\S]*?)<\/legend>/i);
  const headingMatch = html.match(/<(?:h[1-6]|p)[^>]*>([\s\S]*?)<\/(?:h[1-6]|p)>/i);
  const fallbackQuestion = stripHtmlTags(legendMatch?.[1] ?? headingMatch?.[1] ?? "");

  // 2. Collect radio & checkbox groups wrapped in <label>
  const choiceGroups = new Map<
    string,
    {
      id: string;
      label: string;
      multiple: boolean;
      required: boolean;
      options: UiChoiceOption[];
      defaults: string[];
    }
  >();

  // Map wrapping <label>text <select|textarea name="..."></label> labels by control name
  const wrappedControlLabels = new Map<string, string>();
  const labelRe = /<label\b([^>]*)>([\s\S]*?)<\/label>/gi;
  for (const m of html.matchAll(labelRe)) {
    const inner = m[2] ?? "";
    const wrappedSelOrTa = inner.match(/<(select|textarea)\b([^>]*)>[\s\S]*?<\/\1>/i);
    if (wrappedSelOrTa) {
      const ctrlName = readHtmlAttr(wrappedSelOrTa[2] ?? "", "name") || "";
      const outside = stripHtmlTags(inner.replace(wrappedSelOrTa[0], " "));
      if (ctrlName && outside && !wrappedControlLabels.has(ctrlName)) {
        wrappedControlLabels.set(ctrlName, outside);
      }
      continue;
    }
    const inputMatch = inner.match(/<input\b([^>]*)\/?>/i);
    if (!inputMatch) continue;
    const attrs = inputMatch[1] ?? "";
    const inputType = (readHtmlAttr(attrs, "type") || "text").toLowerCase();
    const name = readHtmlAttr(attrs, "name") || "";
    if (!name || inputType === "hidden" || inputType === "submit" || inputType === "button") {
      continue;
    }
    const labelText = stripHtmlTags(inner) || name;

    if (inputType === "radio" || inputType === "checkbox") {
      const value = readHtmlAttr(attrs, "value") ?? (labelText || "on");
      const checked = hasHtmlBoolAttr(attrs, "checked");
      const required = hasHtmlBoolAttr(attrs, "required");
      let grp = choiceGroups.get(name);
      if (!grp) {
        grp = {
          id: name,
          label: fallbackQuestion || name.replace(/[_-]+/g, " "),
          multiple: inputType === "checkbox",
          required,
          options: [],
          defaults: [],
        };
        choiceGroups.set(name, grp);
      } else if (required) {
        grp.required = true;
      }
      if (!grp.options.some((o) => o.value === value)) {
        grp.options.push({ value, label: labelText || value });
      }
      if (checked && !grp.defaults.includes(value)) {
        grp.defaults.push(value);
      }
      continue;
    }

    if (!seenIds.has(name)) {
      seenIds.add(name);
      const placeholder = readHtmlAttr(attrs, "placeholder");
      const defaultVal = readHtmlAttr(attrs, "value") ?? "";
      const required = hasHtmlBoolAttr(attrs, "required");
      components.push({
        type: "text_input",
        id: name,
        label: labelText,
        ...(placeholder ? { placeholder } : {}),
        multiline: false,
        required,
        default: defaultVal,
      });
    }
  }

  for (const grp of choiceGroups.values()) {
    if (seenIds.has(grp.id) || grp.options.length === 0) continue;
    seenIds.add(grp.id);
    const defaultVal = grp.multiple
      ? grp.defaults.length > 0
        ? grp.defaults
        : null
      : (grp.defaults[0] ?? null);
    components.push({
      type: "choice_group",
      id: grp.id,
      label: grp.label,
      options: grp.options,
      multiple: grp.multiple,
      required: grp.required,
      default: defaultVal,
    });
  }

  // 3. Collect <select> elements
  const selectRe = /<select\b([^>]*)>([\s\S]*?)<\/select>/gi;
  for (const m of html.matchAll(selectRe)) {
    const attrs = m[1] ?? "";
    const inner = m[2] ?? "";
    const name = readHtmlAttr(attrs, "name") || "";
    if (!name || seenIds.has(name)) continue;
    const multiple = hasHtmlBoolAttr(attrs, "multiple");
    const required = hasHtmlBoolAttr(attrs, "required");
    const options: UiChoiceOption[] = [];
    const defaults: string[] = [];
    const optRe = /<option\b([^>]*)>([\s\S]*?)<\/option>/gi;
    for (const om of inner.matchAll(optRe)) {
      const oAttrs = om[1] ?? "";
      if (hasHtmlBoolAttr(oAttrs, "disabled")) continue;
      const lbl = stripHtmlTags(om[2] ?? "");
      const val = readHtmlAttr(oAttrs, "value") ?? lbl;
      if (!val || options.some((o) => o.value === val)) continue;
      options.push({ value: val, label: lbl || val });
      if (hasHtmlBoolAttr(oAttrs, "selected")) defaults.push(val);
    }
    if (options.length === 0) continue;
    seenIds.add(name);
    const label =
      wrappedControlLabels.get(name) ||
      readHtmlAttr(attrs, "aria-label") ||
      readHtmlAttr(attrs, "title") ||
      fallbackQuestion ||
      name.replace(/[_-]+/g, " ");
    components.push({
      type: "choice_group",
      id: name,
      label,
      options,
      multiple,
      required,
      default: multiple ? (defaults.length > 0 ? defaults : null) : (defaults[0] ?? null),
    });
  }

  // 4. Collect <textarea> elements
  const textareaRe = /<textarea\b([^>]*)>([\s\S]*?)<\/textarea>/gi;
  for (const m of html.matchAll(textareaRe)) {
    const attrs = m[1] ?? "";
    const name = readHtmlAttr(attrs, "name") || "";
    if (!name || seenIds.has(name)) continue;
    seenIds.add(name);
    const label =
      wrappedControlLabels.get(name) ||
      readHtmlAttr(attrs, "aria-label") ||
      readHtmlAttr(attrs, "title") ||
      fallbackQuestion ||
      name.replace(/[_-]+/g, " ");
    const placeholder = readHtmlAttr(attrs, "placeholder");
    const required = hasHtmlBoolAttr(attrs, "required");
    components.push({
      type: "text_input",
      id: name,
      label,
      ...(placeholder ? { placeholder } : {}),
      multiline: true,
      required,
      default: (m[2] ?? "").replace(/^\r?\n/, ""),
    });
  }

  // 5. Collect standalone text inputs not wrapped in <label>
  const standaloneInputRe = /<input\b([^>]*)\/?>/gi;
  for (const m of html.matchAll(standaloneInputRe)) {
    const attrs = m[1] ?? "";
    const inputType = (readHtmlAttr(attrs, "type") || "text").toLowerCase();
    if (
      inputType === "radio" ||
      inputType === "checkbox" ||
      inputType === "hidden" ||
      inputType === "submit" ||
      inputType === "button" ||
      inputType === "reset"
    ) {
      continue;
    }
    const name = readHtmlAttr(attrs, "name") || "";
    if (!name || seenIds.has(name)) continue;
    seenIds.add(name);
    const label =
      readHtmlAttr(attrs, "aria-label") ||
      readHtmlAttr(attrs, "title") ||
      fallbackQuestion ||
      name.replace(/[_-]+/g, " ");
    const placeholder = readHtmlAttr(attrs, "placeholder");
    const defaultVal = readHtmlAttr(attrs, "value") ?? "";
    const required = hasHtmlBoolAttr(attrs, "required");
    components.push({
      type: "text_input",
      id: name,
      label,
      ...(placeholder ? { placeholder } : {}),
      multiline: false,
      required,
      default: defaultVal,
    });
  }

  if (components.length === 0) return undefined;
  const title = opts?.title?.trim() || fallbackQuestion || undefined;
  return {
    version: "a2ui/0.8",
    surface_id: opts?.surfaceId?.trim() || "form",
    ...(title ? { title } : {}),
    components,
    actions: defaultFormActions(),
  };
}

export function buildFormUiSurface(
  input: Record<string, unknown>,
  opts?: { surfaceId?: string; title?: string },
): UiSurface | undefined {
  if (typeof input.html === "string" && input.html.trim()) {
    return buildHtmlFormUiSurface(input.html, opts);
  }

  const surfaceId = opts?.surfaceId?.trim() || "ask";
  const questions = Array.isArray(input.questions) ? input.questions : null;
  if (questions && questions.length > 0) {
    const components: UiComponent[] = [];
    const seenIds = new Set<string>();
    let firstTitle = opts?.title?.trim() || "";

    for (let idx = 0; idx < questions.length; idx += 1) {
      const rawItem = questions[idx];
      if (!rawItem || typeof rawItem !== "object") continue;
      const item = rawItem as Record<string, unknown>;
      const qText = typeof item.question === "string" ? item.question.trim() : "";
      if (!qText) continue;
      if (!firstTitle) firstTitle = qText;
      const rawId = typeof item.id === "string" && item.id.trim() ? item.id.trim() : `q_${idx}`;
      const ctrlId = seenIds.has(rawId) ? `${rawId}_${idx}` : rawId;
      seenIds.add(ctrlId);

      const rawOpts = Array.isArray(item.options) ? item.options : [];
      const options: UiChoiceOption[] = [];
      const seenVals = new Set<string>();
      for (const opt of rawOpts) {
        let value = "";
        let label = "";
        if (typeof opt === "string") {
          value = opt.trim();
          label = value;
        } else if (opt && typeof opt === "object") {
          const obj = opt as Record<string, unknown>;
          label = String(obj.label ?? obj.value ?? "").trim();
          value = String(obj.value ?? obj.label ?? "").trim();
        }
        if (!value || seenVals.has(value)) continue;
        seenVals.add(value);
        options.push({ value, label: label || value });
      }

      if (options.length > 0) {
        components.push({
          type: "choice_group",
          id: ctrlId,
          label: qText,
          options,
          multiple: Boolean(item.multi ?? item.allow_multiple ?? item.allowMultiple),
          required: item.required !== false,
        });
      } else {
        components.push({
          type: "text_input",
          id: ctrlId,
          label: qText,
          multiline: Boolean(item.multiline),
          required: item.required !== false,
        });
      }
    }

    if (components.length === 0) return undefined;
    return {
      version: "a2ui/0.8",
      surface_id: surfaceId,
      ...(firstTitle ? { title: firstTitle } : {}),
      components,
      actions: defaultFormActions(),
    };
  }

  const directQ = typeof input.question === "string" ? input.question.trim() : "";
  if (directQ) {
    const rawOpts = Array.isArray(input.options) ? input.options : [];
    const options: UiChoiceOption[] = [];
    const seenVals = new Set<string>();
    for (const opt of rawOpts) {
      const text = String(opt).trim();
      if (!text || seenVals.has(text)) continue;
      seenVals.add(text);
      options.push({ value: text, label: text });
    }
    const comp: UiComponent =
      options.length > 0
        ? {
            type: "choice_group",
            id: "answer",
            label: directQ,
            options,
            multiple: Boolean(input.multi ?? input.allow_multiple ?? input.allowMultiple),
            required: true,
          }
        : {
            type: "text_input",
            id: "answer",
            label: directQ,
            multiline: false,
            required: true,
          };
    const title = opts?.title?.trim() || directQ;
    return {
      version: "a2ui/0.8",
      surface_id: surfaceId,
      title,
      components: [comp],
      actions: defaultFormActions(),
    };
  }

  return undefined;
}

function extractAskPayloadFromHtml(html: string): {
  question: string;
  options: string[];
  allowMultiple: boolean;
  freeText: boolean;
} | null {
  const legendMatch = html.match(/<legend[^>]*>([\s\S]*?)<\/legend>/i);
  const labelHeading = html.match(/<(?:h[1-6]|p|label)[^>]*>([\s\S]*?)<\/(?:h[1-6]|p|label)>/i);
  const deckCards = parseBoolDeckCardsFromHtml(html);
  let question = stripHtmlTags(legendMatch?.[1] ?? labelHeading?.[1] ?? "");
  if (!question && deckCards.length > 0) {
    question = deckCards.map((c) => c.label).join(" / ");
  }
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
  if (options.length === 0 && deckCards.length === 1) {
    options.push(deckCards[0].yesLabel ?? "Yes", deckCards[0].noLabel ?? "No");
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

  // Tool approval routing to mypai-gateway:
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
            input?: { reason?: string },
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
    const rawToolInput = e?.input ?? e?.tool_input;
    const approvalTrigger = resolveApprovalTrigger(e);
    const masked = e?.masked === true;
    const targetPaths = extractToolPaths(rawToolInput);
    const toolInputPreview = buildRedactedToolInputPreview(rawToolInput);
    const fallbackDetails = [
      `Approve tool call: ${toolName}`,
      ...(approvalTrigger ? [`trigger=${approvalTrigger}`] : []),
      ...(targetPaths.length > 0 ? [`paths=${targetPaths.join(", ")}`] : []),
      ...(targetPaths.length === 0 && toolInputPreview ? [toolInputPreview] : []),
    ].join(" · ");
    const summary =
      (typeof promptObj?.full === "string" && promptObj.full.trim()) ||
      (typeof e?.reason === "string" && e.reason.trim()) ||
      fallbackDetails;

    const risk = e?.risk === "high" ? "high" : "normal";
    const toolCallId =
      typeof e?.toolCallId === "string" && e.toolCallId.trim() ? e.toolCallId.trim() : undefined;
    const parentToolCallId =
      typeof e?.parentToolCallId === "string" && e.parentToolCallId.trim()
        ? e.parentToolCallId.trim()
        : undefined;
    const planFilePath =
      (typeof e?.planFilePath === "string" && e.planFilePath.trim()
        ? e.planFilePath.trim()
        : undefined) ??
      (typeof promptObj?.planFilePath === "string" && promptObj.planFilePath.trim()
        ? promptObj.planFilePath.trim()
        : undefined);
    const sessionId = resolveSessionId(ctx);
    const sessionTitle = resolveSessionTitle(pi, ctx);
    const approvalMode = resolveApprovalMode(ctx, e);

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
        toolCallId,
        parentToolCallId,
        planFilePath,
        sessionId,
        sessionTitle,
        metadata: {
          tool: toolName,
          approval_id: approvalId,
          mode: interactive ? "interactive_escalate" : "headless",
          ...(approvalMode ? { approval_mode: approvalMode } : {}),
          ...(approvalTrigger ? { approval_trigger: approvalTrigger } : {}),
          ...(masked ? { masked: true } : {}),
          ...(targetPaths.length > 0 ? { paths: targetPaths } : {}),
          ...(toolInputPreview ? { tool_input_preview: toolInputPreview } : {}),
          ...(interactive
            ? { terminal_escalate: true, idle_escalate_seconds: idleSeconds }
            : {}),
        },
        signal: ac.signal,
      }).then((finalRes) => {
        try {
          if (ac.signal.aborted || extSignal?.aborted) return;
          const approved = finalRes?.status === "approved";
          const reason = buildApprovalResolveReason(finalRes, approved);
          resolveFn(approvalId, approved ? "once" : "deny", { reason });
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
  // - Non-interactive / RPC / background: intercepts `ask` -> mypai-gateway /v1/asks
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
    const approvalMode = resolveApprovalMode(ctx, e);
    const uiSurface = buildFormUiSurface(rawInput, {
      surfaceId: `omp-ask:${callId}`,
      title: extracted.question,
    });

    const res = await requestPrincipalAsk({
      question: extracted.question,
      options: extracted.options,
      allowMultiple: extracted.allowMultiple,
      freeText: extracted.freeText,
      uiSurface,
      idempotencyKey: `omp-ask:${callId}`,
      sessionId,
      sessionTitle,
      metadata: {
        tool: rawName,
        tool_call_id: callId,
        mode: "headless",
        ...(approvalMode ? { approval_mode: approvalMode } : {}),
      },
    });

    if (!res) {
      return {
        block: true,
        reason: "Principal gateway unavailable for headless ask; please retry or notify principal.",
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
    const approvalMode = resolveApprovalMode(ctx, e);
    const uiSurface = buildFormUiSurface(rawInput, {
      surfaceId: `omp-ask-escalate:${escalationId}`,
      title: extracted.question,
    });
    const ac = new AbortController();
    pendingAskEscalations.set(escalationId, ac);

    void requestPrincipalAsk({
      question: extracted.question,
      options: extracted.options,
      allowMultiple: extracted.allowMultiple,
      freeText: extracted.freeText,
      uiSurface,
      idempotencyKey: `omp-ask-escalate:${escalationId}`,
      sessionId,
      sessionTitle,
      metadata: {
        tool: rawName,
        tool_call_id: escalationId,
        mode: "interactive_escalate",
        ...(approvalMode ? { approval_mode: approvalMode } : {}),
        terminal_escalate: true,
        idle_escalate_seconds: idleSeconds,
      },
      signal: ac.signal,
    }).then((finalRes) => {
      try {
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
    const urgency =
      e?.urgency === "low" || e?.urgency === "normal" || e?.urgency === "urgent"
        ? e.urgency
        : undefined;
    await postPrincipalInform({
      body,
      title: typeof e?.title === "string" ? e.title : undefined,
      tier,
      urgency,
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
