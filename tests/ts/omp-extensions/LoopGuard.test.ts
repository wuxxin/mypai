import { describe, expect, test } from "bun:test";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import loopGuard, { detectors } from "../../../src/omp-extensions/LoopGuard.ts";

type Handler = (event: unknown, ctx?: unknown) => Promise<unknown> | unknown;

function createMockPi() {
  const handlers = new Map<string, Handler[]>();
  const pi = {
    on(event: string, handler: Handler) {
      const list = handlers.get(event) ?? [];
      list.push(handler);
      handlers.set(event, list);
    },
  };
  loopGuard(pi as unknown as ExtensionAPI);
  return {
    async fire(event: string, payload?: unknown, ctx?: unknown): Promise<unknown> {
      let last: unknown;
      for (const h of handlers.get(event) ?? []) {
        const out = await h(payload, ctx);
        if (out !== undefined) last = out;
      }
      return last;
    },
  };
}

describe("LoopGuard pure detectors", () => {
  test("detectExactRepeat fires at 3 identical signatures", () => {
    const w = [
      { sig: "read:abc", tool: "read", failed: false },
      { sig: "bash:def", tool: "bash", failed: false },
      { sig: "read:abc", tool: "read", failed: false },
    ];
    expect(detectors.detectExactRepeat(w, "read:abc", { path: "a.ts" })).toBeNull();
    w.push({ sig: "read:abc", tool: "read", failed: false });
    const hit = detectors.detectExactRepeat(w, "read:abc", { path: "a.ts" });
    expect(hit).not.toBeNull();
    expect(hit!.episodeKey).toBe("exact:read:abc");
    expect(hit!.message).toContain("[LOOP DETECTED]");
    expect(hit!.message).toContain("read");
  });

  test("detectOscillation fires on a-b-a-b pattern", () => {
    const w = [
      { sig: "read:a", tool: "read", failed: false },
      { sig: "edit:b", tool: "edit", failed: false },
      { sig: "read:a", tool: "read", failed: false },
      { sig: "edit:b", tool: "edit", failed: false },
    ];
    const hit = detectors.detectOscillation(w);
    expect(hit).not.toBeNull();
    expect(hit!.episodeKey).toBe("osc:read:a|edit:b");
    expect(hit!.message).toContain("flip-flopping");
  });

  test("detectHammering fires on >=5 calls to one tool in last 8 with >=3 failures", () => {
    const w = [
      { sig: "bash:1", tool: "bash", failed: true },
      { sig: "bash:2", tool: "bash", failed: false },
      { sig: "bash:3", tool: "bash", failed: true },
      { sig: "bash:4", tool: "bash", failed: false },
    ];
    expect(detectors.detectHammering(w)).toBeNull();
    w.push({ sig: "bash:5", tool: "bash", failed: true });
    const hit = detectors.detectHammering(w);
    expect(hit).not.toBeNull();
    expect(hit!.episodeKey).toBe("hammer:bash");
    expect(hit!.message).toContain("3 failed");
  });
});

describe("LoopGuard extension integration", () => {
  test("exact repeat injects system steer on context once per episode and drains", async () => {
    const pi = createMockPi();
    for (let i = 1; i <= 3; i++) {
      await pi.fire("tool_call", { toolCallId: `c${i}`, toolName: "bash", input: { command: "ls" } });
      await pi.fire("tool_result", { toolCallId: `c${i}`, toolName: "bash", isError: false });
    }
    const ctxOut = (await pi.fire("context", { messages: [{ role: "user", content: "hi" }] })) as {
      messages: Array<{ role: string; content: Array<{ text: string }> }>;
    };
    expect(ctxOut.messages).toHaveLength(2);
    expect(ctxOut.messages[1].role).toBe("system");
    expect(ctxOut.messages[1].content[0].text).toContain("[LOOP DETECTED]");

    // Drained on second context call
    expect(await pi.fire("context", { messages: [] })).toBeUndefined();

    // Repeating same episode does not re-alert
    await pi.fire("tool_call", { toolCallId: "c4", toolName: "bash", input: { command: "ls" } });
    await pi.fire("tool_result", { toolCallId: "c4", toolName: "bash", isError: false });
    expect(await pi.fire("context", { messages: [] })).toBeUndefined();
  });

  test("wait tool is exempt from loop detection", async () => {
    const pi = createMockPi();
    for (let i = 1; i <= 5; i++) {
      await pi.fire("tool_call", { toolCallId: `w${i}`, toolName: "wait", input: { seconds: 1 } });
      await pi.fire("tool_result", { toolCallId: `w${i}`, toolName: "wait", isError: true });
    }
    expect(await pi.fire("context", { messages: [] })).toBeUndefined();
  });

  test("turn_end and agent_end prune orphaned pending tool_call entries", async () => {
    const pi = createMockPi();
    // Orphaned tool_call whose tool_result never arrives before turn_end
    await pi.fire("tool_call", { toolCallId: "orphan-1", toolName: "bash", input: { command: "secret" } });
    await pi.fire("turn_end", {});

    // Later tool_result reusing the same id must not inherit the stale input from before turn_end
    for (let i = 0; i < 3; i++) {
      await pi.fire("tool_result", { toolCallId: "orphan-1", toolName: "bash", isError: false });
    }
    const ctxOut = (await pi.fire("context", { messages: [] })) as {
      messages: Array<{ role: string; content: Array<{ text: string }> }>;
    };
    expect(ctxOut.messages[0].content[0].text).toContain("Last input: {}");
    expect(ctxOut.messages[0].content[0].text).not.toContain("secret");

    // Same for agent_end
    await pi.fire("tool_call", { toolCallId: "orphan-2", toolName: "read", input: { path: "stale.ts" } });
    await pi.fire("agent_end", {});
    for (let i = 0; i < 3; i++) {
      await pi.fire("tool_result", { toolCallId: "orphan-2", toolName: "read", isError: false });
    }
    // Cooldown is 4 calls, so trigger one more to verify no stale input leaked
    await pi.fire("tool_result", { toolCallId: "orphan-2", toolName: "read", isError: false });
    const ctxOut2 = (await pi.fire("context", { messages: [] })) as
      | { messages: Array<{ role: string; content: Array<{ text: string }> }> }
      | undefined;
    if (ctxOut2) {
      expect(ctxOut2.messages[0].content[0].text).not.toContain("stale.ts");
    }
  });

  test("session_switch and session_clear reset window, alerted, seq, lastAlert, pending, and queued", async () => {
    for (const resetEvent of ["session_switch", "session_clear"] as const) {
      const pi = createMockPi();
      // Trigger an exact-repeat detection and leave it queued, plus an orphaned pending call
      for (let i = 1; i <= 3; i++) {
        await pi.fire("tool_call", { toolCallId: `pre-${i}`, toolName: "bash", input: { command: "pwd" } });
        await pi.fire("tool_result", { toolCallId: `pre-${i}`, toolName: "bash", isError: false });
      }
      await pi.fire("tool_call", { toolCallId: "pending-stale", toolName: "read", input: { path: "old.ts" } });

      await pi.fire(resetEvent, resetEvent === "session_switch" ? { reason: "new" } : {});

      // Queued alert from the prior session must be cleared
      expect(await pi.fire("context", { messages: [] })).toBeUndefined();

      // Pending call must be cleared so reusing its toolCallId does not leak old input
      await pi.fire("tool_result", { toolCallId: "pending-stale", toolName: "read", isError: false });

      // Same episode key (bash pwd x3) must fire again immediately without cooldown/alerted carryover
      for (let i = 1; i <= 3; i++) {
        await pi.fire("tool_call", { toolCallId: `post-${i}`, toolName: "bash", input: { command: "pwd" } });
        await pi.fire("tool_result", { toolCallId: `post-${i}`, toolName: "bash", isError: false });
      }
      const ctxOut = (await pi.fire("context", { messages: [] })) as {
        messages: Array<{ role: string; content: Array<{ text: string }> }>;
      };
      expect(ctxOut.messages).toHaveLength(1);
      expect(ctxOut.messages[0].content[0].text).toContain("[LOOP DETECTED]");
      expect(ctxOut.messages[0].content[0].text).toContain("pwd");
    }
  });
});
