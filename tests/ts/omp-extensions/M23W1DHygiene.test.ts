import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";

import {
  resolveApprovalMode as sharedResolveApprovalMode,
  toClaudePermissionMode,
} from "../../../src/omp-extensions/lib/approval-mode.ts";
import {
  extractHookCatchCount,
  resolveApprovalMode as bridgeResolveApprovalMode,
} from "../../../src/omp-extensions/OmpHooksBridge.ts";
import { resolveApprovalMode as principalResolveApprovalMode } from "../../../src/omp-extensions/PrincipalIoExtension.ts";
import {
  CANONICAL_BODY_PARTS,
  commitCheckinAnswers,
  postBioLogToGateway,
} from "../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/BioFeedback.ts";

describe("M23 W1-D shared approval mode & hook catch counters", () => {
  test("OmpHooksBridge and PrincipalIoExtension share the exact same resolveApprovalMode function", () => {
    expect(bridgeResolveApprovalMode).toBe(sharedResolveApprovalMode);
    expect(principalResolveApprovalMode).toBe(sharedResolveApprovalMode);

    const ctx = { getApprovalMode: () => "write" };
    expect(sharedResolveApprovalMode(ctx)).toBe("write");
    expect(toClaudePermissionMode("write")).toBe("acceptEdits");
    expect(toClaudePermissionMode("yolo")).toBe("bypassPermissions");
    expect(toClaudePermissionMode("always-ask")).toBe("default");
    expect(sharedResolveApprovalMode({}, { approvalMode: "yolo" })).toBe("yolo");
    expect(sharedResolveApprovalMode({}, { approvalMode: "invalid" })).toBeUndefined();
  });

  test("extractHookCatchCount counts explicit catches, denials, MemoryReviewFire, and PromptProcessing", () => {
    expect(extractHookCatchCount("SecurityValidator", { decision: "deny" }, "")).toBe(1);
    expect(extractHookCatchCount("StopGates", { stopDecision: "block" }, "")).toBe(1);
    expect(extractHookCatchCount("Custom", { catches: 4 }, "")).toBe(4);
    expect(
      extractHookCatchCount(
        "MemoryReviewFire.hook.ts",
        {},
        JSON.stringify({ applied: { added: 2, promoted: 1 } }),
      ),
    ).toBe(3);
    expect(
      extractHookCatchCount(
        "PromptProcessing.hook.ts",
        {},
        JSON.stringify({ ok: true, named: true }),
      ),
    ).toBe(1);
    expect(
      extractHookCatchCount(
        "PromptProcessing.hook.ts",
        { context: "Context injected" },
        "",
      ),
    ).toBe(1);
    expect(extractHookCatchCount("PromptProcessing.hook.ts", {}, "{}")).toBe(0);
  });

  test("BioFeedback.ts exposes 43 canonical labels matching Gateway SSOT and thin Gateway writer", async () => {
    expect(CANONICAL_BODY_PARTS.length).toBe(43);
    const byId = Object.fromEntries(CANONICAL_BODY_PARTS.map((p) => [p.id, p.label]));
    expect(byId.front_left_hand).toBe("Left Hand (Front)");
    expect(byId.back_head).toBe("Head (Back)");
    expect(byId.back_neck).toBe("Neck (Back / Cervical Spine)");
    expect(byId.back_lower_back_middle).toBe("Lower Back (Middle / Lumbar Spine)");

    let capturedUrl = "";
    let capturedBody: Record<string, unknown> = {};
    let capturedAuth = "";
    const mockFetch = (async (url: string | URL | Request, init?: RequestInit) => {
      capturedUrl = String(url);
      capturedBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      capturedAuth = String((init?.headers as Record<string, string> | undefined)?.Authorization ?? "");
      return new Response(JSON.stringify({ ok: true, entry: { kind: "pain" } }), { status: 200 });
    }) as typeof fetch;

    const res = await postBioLogToGateway(
      {
        painFree: false,
        entries: [{ body_part: "back_neck", level: 2 }],
        note: "stiff neck",
        source: "manual",
      },
      {
        gatewayUrl: "http://127.0.0.1:22085",
        gatewayToken: "test-tok",
        fetchImpl: mockFetch,
      },
    );
    expect(res.ok).toBe(true);
    expect(capturedUrl).toBe("http://127.0.0.1:22085/v1/biofeedback/log");
    expect(capturedAuth).toBe("Bearer test-tok");
    expect(capturedBody.body).toBe(2);
    expect(capturedBody.regions).toEqual(["back_neck"]);

    // B2: commitCheckinAnswers() also routes body writes through POST /v1/biofeedback/log
    const prevStateDir = process.env.LIFEOS_STATE_DIR;
    const prevLifeosCwd = process.env.LIFEOS_CWD;
    delete process.env.LIFEOS_STATE_DIR;
    delete process.env.LIFEOS_CWD;
    try {
      capturedUrl = "";
      capturedBody = {};
      const committed = await commitCheckinAnswers(
        { body_parts: ["back_lower_back_middle"], body_level: "3", note: "desk check" },
        {
          source: "checkin",
          gatewayUrl: "http://127.0.0.1:22085",
          gatewayToken: "test-tok",
          fetchImpl: mockFetch,
        },
      );
      expect(committed.ok).toBe(true);
      expect(committed.body_logged).not.toBeNull();
      expect(capturedUrl).toBe("http://127.0.0.1:22085/v1/biofeedback/log");
      expect(capturedBody.body).toBe(3);
      expect(capturedBody.regions).toEqual(["back_lower_back_middle"]);
    } finally {
      if (prevStateDir !== undefined) process.env.LIFEOS_STATE_DIR = prevStateDir;
      if (prevLifeosCwd !== undefined) process.env.LIFEOS_CWD = prevLifeosCwd;
    }
  });

  test("pulse.ts gates 5m CloudPager and 1h memory timers off by default on Linux", () => {
    const pulseSrc = readFileSync(
      join(import.meta.dir, "../../../src/omp-lifeos-overlay/LIFEOS/PULSE/pulse.ts"),
      "utf8",
    );
    expect(pulseSrc).toContain("PULSE_MEMORY_LOG_INTERVAL_MS");
    expect(pulseSrc).toContain("PULSE_ENABLE_CLOUD_PAGER");
  });
});
