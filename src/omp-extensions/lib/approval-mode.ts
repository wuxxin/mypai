/**
 * Shared omp v19.8.15+ approval-mode resolver for MyPAI extensions.
 *
 * Single source of truth imported by both `OmpHooksBridge.ts` and `PrincipalIoExtension.ts`
 * so approval-mode handling never drifts between LifeOS hooks and Principal Gateway routing.
 */

export type OmpApprovalMode = "always-ask" | "always-ask-cached" | "write" | "yolo";

export const VALID_APPROVAL_MODES: ReadonlySet<string> = new Set([
  "always-ask",
  "always-ask-cached",
  "write",
  "yolo",
]);

/** Safely read the effective `omp v19.8.15+` approval mode from `ctx.getApprovalMode()` or event payload. */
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

/** Map `omp` ApprovalMode onto Claude Code's `permission_mode` hook field. */
export function toClaudePermissionMode(mode: OmpApprovalMode | undefined): string {
  if (mode === "yolo") return "bypassPermissions";
  if (mode === "write") return "acceptEdits";
  return "default";
}
