// Behavior tests for the LifeOS hooks bridge. bun test tests/ts/omp-extensions/OmpHooksBridge.test.ts
// Lives in a `tests/` subdirectory, not beside the extension: omp's discovery globs `*.{ts,js}` at the top
// level of every extensions dir (discovery/helpers.ts), so a suite there is imported as an extension and
// dies on `Cannot use afterEach() outside of the test runner`. Subdirs load only via index.ts/package.json.
// The module reads its environment at import (OMP_BRIDGE_SETTINGS, LIFEOS_CONFIG_ROOT, OMP_BRIDGE_LOG),
// so each scenario writes a fixture settings.json + hook commands into a fresh tmpdir and imports the
// extension with a cache-busting query to get an isolated instance. Hook fixtures are shell one-liners:
// `cat >> events.jsonl` records the payload the bridge sent; echo of a JSON line exercises the output parser.

import { afterEach, describe, expect, test } from "bun:test";
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, existsSync } from "fs";
import { tmpdir } from "os";
import { join } from "path";

const EXT = new URL("../../../src/omp-extensions/OmpHooksBridge.ts", import.meta.url).pathname;

type Handler = (event: unknown, ctx?: unknown) => Promise<unknown> | unknown;

type MockRenderer = (message: unknown, options: { expanded: boolean }, theme: unknown) => { render(width: number): string[] } | undefined;
interface MockCommand { description?: string; handler: (args: string, ctx: unknown) => Promise<void> }

interface MockPi {
  on(event: string, handler: Handler): void;
  sendMessage(message: unknown): void;
  registerMessageRenderer(type: string, renderer: MockRenderer): void;
  registerCommand(name: string, opts: MockCommand): void;
  sent: Record<string, unknown>[];
  handlers: Map<string, Handler[]>;
  renderers: Map<string, MockRenderer>;
  commands: Map<string, MockCommand>;
}

function makePi(): MockPi {
  const handlers = new Map<string, Handler[]>();
  const sent: Record<string, unknown>[] = [];
  const renderers = new Map<string, MockRenderer>();
  const commands = new Map<string, MockCommand>();
  return {
    handlers,
    sent,
    renderers,
    commands,
    on(event, handler) {
      const list = handlers.get(event) ?? [];
      list.push(handler);
      handlers.set(event, list);
    },
    sendMessage(message) {
      sent.push(message as Record<string, unknown>);
    },
    registerMessageRenderer(type: string, renderer: MockRenderer) {
      renderers.set(type, renderer);
    },
    registerCommand(name: string, opts: MockCommand) {
      commands.set(name, opts);
    },
  };
}

async function fire(pi: MockPi, event: string, payload: unknown, ctx?: unknown): Promise<unknown> {
  let out: unknown;
  for (const h of pi.handlers.get(event) ?? []) {
    const r = await h(payload, ctx);
    if (r !== undefined) out = r;
  }
  return out;
}

let instance = 0;
const envKeys = ["OMP_BRIDGE_SETTINGS", "OMP_BRIDGE_DISABLE", "LIFEOS_CONFIG_ROOT", "LIFEOS_DIR", "OMP_BRIDGE_LOG", "OMP_SESSION_ID", "OMP_VOICE", "OMP_EPHEMERAL", "OMP_BRIDGE_STDERR", "OMP_BRIDGE_STATS", "MYPAI_PRINCIPAL_ROUTING", "PULSE_AUTH_TOKEN", "PULSE_PORT"];

interface Scenario {
  dir: string;
  logPath: string;
  eventsPath: string;
  load(): Promise<(pi: MockPi) => void>;
  logs(): Record<string, unknown>[];
  events(): Record<string, unknown>[];
}

function scenarioIn(dir: string, settings?: unknown): Scenario {
  const settingsPath = join(dir, "settings.json");
  const logPath = join(dir, "log.jsonl");
  const eventsPath = join(dir, "events.jsonl");
  writeFileSync(settingsPath, JSON.stringify(settings ?? {}));
  return {
    dir,
    logPath,
    eventsPath,
    async load() {
      for (const k of envKeys) delete process.env[k];
      process.env.OMP_BRIDGE_SETTINGS = settingsPath;
      process.env.LIFEOS_CONFIG_ROOT = dir;
      process.env.LIFEOS_DIR = dir;
      process.env.OMP_BRIDGE_LOG = logPath;
      process.env.OMP_SESSION_ID = "test-session";
      process.env.OMP_VOICE = "0";
      process.env.MYPAI_PRINCIPAL_ROUTING = "0";
      const mod = await import(`${EXT}?instance=${++instance}`);
      return mod.default as (pi: MockPi) => void;
    },
    logs() {
      if (!existsSync(logPath)) return [];
      return readFileSync(logPath, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l));
    },
    events() {
      if (!existsSync(eventsPath)) return [];
      return readFileSync(eventsPath, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l));
    },
  };
}

function scenario(settings?: unknown): Scenario {
  return scenarioIn(mkdtempSync(join(tmpdir(), "bridge-test-")), settings);
}

// The Claude Code hook stdout contract: one JSON line with a hookSpecificOutput block.
const echo = (o: Record<string, unknown>) => `echo '${JSON.stringify({ hookSpecificOutput: o })}'`;

// Builds a scenario whose hooks record the payload they receive by appending it to events.jsonl;
// the builder gets that record command so fixtures can compose it with stdout emission.
function fixture(build: (recCmd: string) => Record<string, unknown[]>): Scenario {
  const dir = mkdtempSync(join(tmpdir(), "bridge-test-"));
  return scenarioIn(dir, { hooks: build(`{ cat; echo; } >> ${join(dir, "events.jsonl")}`) });
}

async function bootAndLoad(s: Scenario): Promise<MockPi> {
  const pi = makePi();
  // Dynamic import is the test seam: the extension reads its environment at module top level,
  // and a static import would give one shared instance for all scenarios. The cache-busting
  // query yields an isolated registry/log/pendingContext per test. Static import cannot work.
  await (await s.load())(pi);
  return pi;
}

afterEach(() => {
  for (const k of envKeys) delete process.env[k];
});

describe("registry and init", () => {
  test("bridge_init reports the pinned settings file and hook count; empty matchers normalize to match-all", async () => {
    const s = fixture((ev) => ({ UserPromptSubmit: [{ matcher: "", hooks: [{ type: "command", command: ev }] }] }));
    const pi = await bootAndLoad(s);
    const init = s.logs().find((l) => l.event === "bridge_init");
    expect(init).toBeTruthy();
    expect(init!.settings).toBe(join(s.dir, "settings.json"));
    expect(init!.hooks).toBe(1);
    expect(pi.handlers.has("message_start")).toBe(true);
    // v8 layout: matcher "" must dispatch (the pre-normalization bug silently dropped these).
    await fire(pi, "message_start", { message: { role: "user", content: [{ type: "text", text: "empty-matcher probe" }] } });
    expect(s.events().length).toBe(1);
  });

  test("disabled sentinel registers nothing", async () => {
    const s = scenario("unused");
    for (const k of envKeys) delete process.env[k];
    process.env.OMP_BRIDGE_SETTINGS = "none";
    process.env.OMP_BRIDGE_LOG = s.logPath;
    const mod = await import(`${EXT}?instance=${++instance}`);
    const pi = makePi();
    mod.default(pi);
    expect(pi.handlers.size).toBe(0);
    expect(s.logs().some((l) => l.event === "bridge_disabled")).toBe(true);
  });

  test("OMP_BRIDGE_DISABLE=1 registers nothing even when settings file is present", async () => {
    const s = fixture((ev) => ({ UserPromptSubmit: [{ matcher: "", hooks: [{ type: "command", command: ev }] }] }));
    for (const k of envKeys) delete process.env[k];
    process.env.OMP_BRIDGE_SETTINGS = join(s.dir, "settings.json");
    process.env.OMP_BRIDGE_DISABLE = "1";
    process.env.OMP_BRIDGE_LOG = s.logPath;
    const mod = await import(`${EXT}?instance=${++instance}`);
    const pi = makePi();
    mod.default(pi);
    expect(pi.handlers.size).toBe(0);
    const disabled = s.logs().find((l) => l.event === "bridge_disabled");
    expect(disabled).toBeTruthy();
    expect(disabled!.reason).toBe("OMP_BRIDGE_DISABLE=1");
  });

  test("PromptProcessing.hook.ts receives LIFEOS_TOOLS_MODEL_EFFORT=off while sibling hooks keep inherited effort", async () => {
    const s = scenarioIn(mkdtempSync(join(tmpdir(), "bridge-test-")));
    const ppOut = join(s.dir, "pp-effort.txt");
    const otherOut = join(s.dir, "other-effort.txt");
    const ppScript = join(s.dir, "PromptProcessing.hook.ts");
    const otherScript = join(s.dir, "Other.hook.ts");
    writeFileSync(ppScript, `#!/bin/sh\necho "$LIFEOS_TOOLS_MODEL_EFFORT" > "${ppOut}"\n`, { mode: 0o755 });
    writeFileSync(otherScript, `#!/bin/sh\necho "$LIFEOS_TOOLS_MODEL_EFFORT" > "${otherOut}"\n`, { mode: 0o755 });
    writeFileSync(
      join(s.dir, "settings.json"),
      JSON.stringify({
        hooks: {
          UserPromptSubmit: [
            {
              matcher: "",
              hooks: [
                { type: "command", command: ppScript },
                { type: "command", command: otherScript },
              ],
            },
          ],
        },
      }),
    );
    const prevEffort = process.env.LIFEOS_TOOLS_MODEL_EFFORT;
    process.env.LIFEOS_TOOLS_MODEL_EFFORT = "medium";
    try {
      const pi = await bootAndLoad(s);
      await fire(pi, "message_start", { message: { role: "user", content: [{ type: "text", text: "effort probe" }] } });
      expect(readFileSync(ppOut, "utf8").trim()).toBe("off");
      expect(readFileSync(otherOut, "utf8").trim()).toBe("medium");
    } finally {
      if (prevEffort === undefined) delete process.env.LIFEOS_TOOLS_MODEL_EFFORT;
      else process.env.LIFEOS_TOOLS_MODEL_EFFORT = prevEffort;
    }
  });
});

describe("dispatch semantics", () => {
  test("hooks for one event run concurrently: span is max, not sum (regression: serial loops)", async () => {
    const s = fixture(() => ({ UserPromptSubmit: [{ matcher: "", hooks: [{ type: "command", command: "sleep 0.5" }, { type: "command", command: "sleep 0.5" }] }] }));
    const pi = await bootAndLoad(s);
    const t0 = Date.now();
    await fire(pi, "message_start", { message: { role: "user", content: [{ type: "text", text: "parallel probe" }] } });
    const span = Date.now() - t0;
    const hookLogs = s.logs().filter((l) => l.cc === "UserPromptSubmit");
    expect(hookLogs.length).toBe(2);
    expect(hookLogs.every((l) => l.ok === true)).toBe(true);
    // Serial dispatch is >= 1000ms by construction; allow generous scheduling slack.
    expect(span).toBeLessThan(900);
  });

  test("per-hook timeout from settings.json is honored (seconds), not the 30s fallback", async () => {
    const s = fixture(() => ({ UserPromptSubmit: [{ matcher: "", hooks: [{ type: "command", command: "sleep 3", timeout: 1 }] }] }));
    const pi = await bootAndLoad(s);
    const t0 = Date.now();
    await fire(pi, "message_start", { message: { role: "user", content: [{ type: "text", text: "timeout probe" }] } });
    const hookLog = s.logs().find((l) => l.cc === "UserPromptSubmit");
    expect(hookLog!.ok).toBe(false);
    expect(hookLog!.err).toBe("timeout");
    expect(Number(hookLog!.ms)).toBeGreaterThanOrEqual(700);
    expect(Date.now() - t0).toBeLessThan(2500);
  });

  test("UserPromptSubmit dedups identical re-emissions; new text dispatches", async () => {
    const s = fixture((ev) => ({ UserPromptSubmit: [{ matcher: "", hooks: [{ type: "command", command: ev }] }] }));
    const pi = await bootAndLoad(s);
    const msg = (t: string) => ({ message: { role: "user", content: [{ type: "text", text: t }] } });
    await fire(pi, "message_start", msg("same prompt"));
    await fire(pi, "message_start", msg("same prompt")); // omp re-emits per turn of a tool loop
    expect(s.events().length).toBe(1);
    await fire(pi, "message_start", msg("a genuinely new submission"));
    expect(s.events().length).toBe(2);
  });

  test("session_clear resets the dedup guard: identical text post-clear dispatches again", async () => {
    const s = fixture((ev) => ({ UserPromptSubmit: [{ matcher: "", hooks: [{ type: "command", command: ev }] }] }));
    const pi = await bootAndLoad(s);
    const msg = (t: string) => ({ message: { role: "user", content: [{ type: "text", text: t }] } });
    await fire(pi, "message_start", msg("restart probe"));
    expect(s.events().length).toBe(1);
    expect(pi.handlers.has("session_clear")).toBe(true); // v18.20.2 event
    await fire(pi, "session_clear", { type: "session_clear" });
    await fire(pi, "message_start", msg("restart probe"));
    expect(s.events().length).toBe(2);
  });

  test("Fix A: approval dispatches PermissionRequest only; no Notification double-stamp", async () => {
    const s = fixture((ev) => ({
      PermissionRequest: [{ matcher: "", hooks: [{ type: "command", command: ev }] }],
      Notification: [{ matcher: "", hooks: [{ type: "command", command: ev }] }],
    }));
    const pi = await bootAndLoad(s);
    await fire(pi, "tool_approval_requested", { toolName: "bash", toolCallId: "tc-1", reason: "approve rm?" });
    const evs = s.events();
    expect(evs.length).toBe(1); // #15107 native blocked-reporting makes the text announcement redundant
    const perm = evs[0];
    expect(perm.hook_event_name).toBe("PermissionRequest");
    expect(perm.tool_name).toBe("Bash"); // TOOL_UP mapping reaches the hook payload
    expect(perm.tool_use_id).toBe("tc-1");
  });
});

describe("PreToolUse decisions", () => {
  test("deny wins over ask; the confirm dialog is not opened", async () => {
    const s = fixture((ev) => ({ PreToolUse: [{ matcher: "Bash|Write", hooks: [
      { type: "command", command: echo({ permissionDecision: "ask", permissionDecisionReason: "approve?" }) },
      { type: "command", command: `${echo({ permissionDecision: "deny", permissionDecisionReason: "hard rule" })} && ${ev}`, timeout: 5 },
    ] }] }));
    const pi = await bootAndLoad(s);
    let confirmCalls = 0;
    const ctx = { ui: { confirm: async () => { confirmCalls++; return true; } } };
    const res = await fire(pi, "tool_call", { toolName: "bash", input: { command: "ls" }, toolCallId: "t1" }, ctx);
    expect(res).toEqual({ block: true, reason: "hard rule" });
    expect(confirmCalls).toBe(0);
  });

  test("ask with UI confirm: allow proceeds, deny blocks", async () => {
    const s = fixture(() => ({ PreToolUse: [{ matcher: "*", hooks: [{ type: "command", command: echo({ permissionDecision: "ask", permissionDecisionReason: "approve?" }) }] }] }));
    const pi = await bootAndLoad(s);
    let allowed = true;
    const calls: string[] = [];
    const ctx = { ui: { confirm: async (title: string, message: string) => { calls.push(`${title}|${message}`); return allowed; } } };
    const ev = { toolName: "read", input: {}, toolCallId: "t2" };
    expect(await fire(pi, "tool_call", ev, ctx)).toBeUndefined();
    expect(calls).toEqual(["LifeOS hook|approve?"]);
    allowed = false;
    expect(await fire(pi, "tool_call", { ...ev, toolCallId: "t3" }, ctx)).toEqual({ block: true, reason: "approve?" }); // user denial carries the hook's reason forward
  });

  test("headless ask falls closed to deny (Claude Code behavior)", async () => {
    const s = fixture(() => ({ PreToolUse: [{ matcher: "*", hooks: [{ type: "command", command: echo({ permissionDecision: "ask", permissionDecisionReason: "needs approval" }) }] }] }));
    const pi = await bootAndLoad(s);
    const res = await fire(pi, "tool_call", { toolName: "bash", input: {}, toolCallId: "t4" }, {});
    expect(res).toEqual({ block: true, reason: "needs approval" });
  });

  test("headless context with hasUI:false and stub ui.confirm skips confirm and routes to principal gateway", async () => {
    const s = fixture(() => ({ PreToolUse: [{ matcher: "*", hooks: [{ type: "command", command: echo({ permissionDecision: "ask", permissionDecisionReason: "remote approve?" }) }] }] }));
    const received: Array<Record<string, unknown>> = [];
    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        received.push((await req.json()) as Record<string, unknown>);
        return Response.json({ id: "AP-HEADLESS", status: "approved" });
      },
    });
    const prevUrl = process.env.PRINCIPAL_GATEWAY_URL;
    const prevTok = process.env.MYPAI_GATEWAY_TOKEN;
    const prevMode = process.env.MYPAI_PRINCIPAL_MODE;
    try {
      const pi = await bootAndLoad(s);
      delete process.env.MYPAI_PRINCIPAL_ROUTING;
      delete process.env.MYPAI_PRINCIPAL_MODE;
      process.env.PRINCIPAL_GATEWAY_URL = `http://127.0.0.1:${srv.port}`;
      process.env.MYPAI_GATEWAY_TOKEN = "tok-headless-ask";
      let confirmCalls = 0;
      const headlessCtx = {
        hasUI: false,
        ui: {
          confirm: async () => {
            confirmCalls += 1;
            return false;
          },
        },
      };
      // Empty toolCallId also verifies `info.toolCallId || Date.now()` produces a non-empty suffix
      const res = await fire(
        pi,
        "tool_call",
        {
          toolName: "bash",
          input: { command: "rm -rf /tmp/x", planFilePath: "/tmp/omp-x/plan.md" },
          toolCallId: "",
          parentToolCallId: "tc-parent-7",
        },
        headlessCtx,
      );
      expect(confirmCalls).toBe(0);
      expect(res).toBeUndefined();
      expect(received).toHaveLength(1);
      expect(String(received[0].idempotency_key)).toMatch(/^omp-pretool:\d+$/);
      expect(received[0].parent_tool_call_id).toBe("tc-parent-7");
      expect(received[0].plan_file_path).toBe("/tmp/omp-x/plan.md");
    } finally {
      srv.stop(true);
      if (prevUrl === undefined) delete process.env.PRINCIPAL_GATEWAY_URL;
      else process.env.PRINCIPAL_GATEWAY_URL = prevUrl;
      if (prevTok === undefined) delete process.env.MYPAI_GATEWAY_TOKEN;
      else process.env.MYPAI_GATEWAY_TOKEN = prevTok;
      if (prevMode === undefined) delete process.env.MYPAI_PRINCIPAL_MODE;
      else process.env.MYPAI_PRINCIPAL_MODE = prevMode;
    }
  });

  test("matcher alternation filters by mapped Claude name; non-matching tools dispatch nothing", async () => {
    const s = fixture((ev) => ({ PreToolUse: [{ matcher: "Write", hooks: [{ type: "command", command: ev }] }] }));
    const pi = await bootAndLoad(s);
    await fire(pi, "tool_call", { toolName: "bash", input: {}, toolCallId: "t5" }, {}); // → Bash: no match
    expect(s.events().length).toBe(0);
    await fire(pi, "tool_call", { toolName: "write", input: {}, toolCallId: "t6" }, {}); // → Write: match
    expect(s.events().length).toBe(1);
  });
});

describe("context injection and failure synthesis", () => {
  test("additionalContext is injected once as a system message, then the queue drains", async () => {
    const s = fixture(() => ({ UserPromptSubmit: [{ matcher: "", hooks: [{ type: "command", command: echo({ additionalContext: "ctx-A" }) }] }] }));
    const pi = await bootAndLoad(s);
    await fire(pi, "message_start", { message: { role: "user", content: [{ type: "text", text: "inject probe" }] } });
    const res = (await fire(pi, "context", { messages: [{ role: "user", content: "hi" }] })) as { messages: Record<string, unknown>[] };
    expect(res.messages.length).toBe(2);
    const sys = res.messages[1];
    expect(sys.role).toBe("system");
    expect((sys.content as Record<string, unknown>[])[0].text).toBe("ctx-A");
    expect(await fire(pi, "context", { messages: [] })).toBeUndefined(); // drained exactly once
  });

  test("a failing Stop hook synthesizes a StopFailure dispatch carrying cause and exit code", async () => {
    const s = fixture((ev) => ({
      Stop: [{ matcher: "", hooks: [{ type: "command", command: "exit 2" }] }],
      StopFailure: [{ matcher: "", hooks: [{ type: "command", command: ev }] }],
    }));
    const pi = await bootAndLoad(s);
    await fire(pi, "session_stop", { messages: [], stop_hook_active: false }, {});
    const evs = s.events();
    expect(evs.length).toBe(1);
    expect(String(evs[0].error)).toContain("exit 2");
    expect(s.logs().some((l) => l.cc === "StopFailure" && l.cause)).toBe(true);
  });

  test("clean Stop emits no StopFailure", async () => {
    const s = fixture((ev) => ({
      Stop: [{ matcher: "", hooks: [{ type: "command", command: "true" }] }],
      StopFailure: [{ matcher: "", hooks: [{ type: "command", command: ev }] }],
    }));
    const pi = await bootAndLoad(s);
    await fire(pi, "session_stop", { messages: [], stop_hook_active: false }, {});
    expect(s.events().length).toBe(0);
  });

  test("Stop fires once per prompt run: turn_end and agent_end dispatch nothing; session_stop honors decision:block + stop_hook_active", async () => {
    const s = fixture((ev) => ({
      Stop: [{ matcher: "", hooks: [{ type: "command", command: `${ev} && echo '{"decision":"block","reason":"missing closer"}'` }] }],
    }));
    const pi = await bootAndLoad(s);
    // One prompt with two tool round-trips: the loop emits a turn_end per iteration.
    for (const [tool, id] of [["bash", "t1"], ["read", "t2"]] as const) {
      await fire(pi, "tool_call", { toolName: tool, input: {}, toolCallId: id }, {});
      await fire(pi, "turn_end", { message: { role: "assistant", content: [] } }, {});
    }
    await fire(pi, "agent_end", { messages: [] }, {});
    expect(s.events().length).toBe(0); // no Stop on mid-loop or agent_end boundaries
    const res1 = await fire(pi, "session_stop", { messages: [], stop_hook_active: false }, {});
    expect(res1).toEqual({ decision: "block", reason: "missing closer" });
    const evs = s.events();
    expect(evs.length).toBe(1); // exactly one Claude-shaped Stop for the whole run
    expect(evs[0].hook_event_name).toBe("Stop");
    expect(evs[0].stop_hook_active).toBe(false);

    // Continuation turn passes stop_hook_active: true through to the hook
    await fire(pi, "session_stop", { messages: [], stop_hook_active: true }, {});
    expect(s.events()[1]!.stop_hook_active).toBe(true);
  });

  test("v10 Stop payload forwards last_assistant_message and honors OMP_VOICE=0 for bun-prefixed VoiceCompletion", async () => {
    const s = fixture((ev) => ({
      Stop: [
        { matcher: "", hooks: [{ type: "command", command: `${ev} # bun /hooks/PlainLead.hook.ts` }] },
        { matcher: "", hooks: [{ type: "command", command: `${ev} # bun /hooks/VoiceCompletion.hook.ts` }] },
      ],
    }));
    const pi = await bootAndLoad(s);
    await fire(
      pi,
      "session_stop",
      {
        messages: [
          { role: "user", content: "status?" },
          { role: "assistant", content: [{ type: "text", text: "All checks passed.\n🗣️ Done." }] },
        ],
        stop_hook_active: false,
      },
      {},
    );
    const evs = s.events();
    expect(evs.length).toBe(1);
    expect(evs[0]!.last_assistant_message).toBe("All checks passed.\n🗣️ Done.");
  });
});

describe("session stats rows (pi.sendMessage + excludeFromContext)", () => {
  test("registry-load row carries customType, display, and the excludeFromContext flag", async () => {
    const s = scenario(); // empty registry: rows must not depend on any hook being present
    const pi = await bootAndLoad(s);
    await fire(pi, "session_start", {});
    expect(pi.sent.length).toBe(1);
    const row = pi.sent[0];
    expect(row.customType).toBe("lifeos-bridge-stats");
    expect(row.display).toBe(true);
    // The payload flag is the contract: honored by runtimes with #19550 (rows never enter model
    // context), ignored by older ones. Asserting it here pins what OUR side sends.
    expect(row.excludeFromContext).toBe(true);
    expect(String(row.content)).toContain("registry loaded");
  });

  test("prompt row counts tools and hook blocks; flags stay set", async () => {
    const s = fixture(() => ({ PreToolUse: [{ matcher: "*", hooks: [{ type: "command", command: echo({ permissionDecision: "deny" }) }] }] }));
    const pi = await bootAndLoad(s);
    expect(await fire(pi, "tool_call", { toolName: "bash", input: {}, toolCallId: "t9" }, {})).toMatchObject({ block: true });
    await fire(pi, "turn_end", { message: { role: "assistant", content: [{ type: "text", text: "done" }] } }, {});
    expect(pi.sent.length).toBe(0); // rows flush per prompt (session_stop), not per round-trip
    await fire(pi, "session_stop", { messages: [], stop_hook_active: false }, {});
    const row = pi.sent[pi.sent.length - 1];
    expect(row.customType).toBe("lifeos-bridge-stats");
    expect(row.excludeFromContext).toBe(true);
    expect(String(row.content)).toContain("tools=1 blocked=1");
    // OMP_VOICE=0 (scenario default): the voice column stays "-", no Pulse fetch.
    expect((row.details as Record<string, unknown>).voice).toBe("-");
  });

  test("renderer hides rows by default; /bridge-stats toggles drawing", async () => {
    const s = scenario();
    const pi = await bootAndLoad(s);
    const renderer = pi.renderers.get("lifeos-bridge-stats");
    const cmd = pi.commands.get("bridge-stats");
    expect(renderer).toBeDefined();
    expect(cmd).toBeDefined();
    let notified = "";
    const ctx = { ui: { notify: (m: string) => { notified = m; } } };
    // Default hidden: a zero-line component draws nothing.
    expect(renderer!({ content: "lifeos-bridge · turn 1" }, { expanded: false }, {})!.render(80)).toEqual([]);
    await cmd!.handler("on", ctx);
    expect(notified).toContain("shown");
    const comp = renderer!({ content: "lifeos-bridge · turn 1 · tools=2 blocked=0 ctx=+5c voice=-" }, { expanded: false }, {})!;
    expect(comp.render(80)).toHaveLength(1);
    expect(comp.render(80)[0]).toContain("turn 1");
    expect(comp.render(10)[0].length).toBeLessThanOrEqual(10); // truncates to width
    await cmd!.handler("off", ctx);
    expect(notified).toContain("hidden");
    expect(renderer!({ content: "x" }, { expanded: false }, {})!.render(80)).toEqual([]);
  });

  test("OMP_BRIDGE_STATS=1 starts shown; non-object messages render empty, never throw", async () => {
    const s = scenario("stats-on");
    for (const k of envKeys) delete process.env[k];
    process.env.OMP_BRIDGE_SETTINGS = join(s.dir, "settings.json");
    process.env.LIFEOS_CONFIG_ROOT = s.dir;
    process.env.OMP_BRIDGE_LOG = s.logPath;
    process.env.OMP_VOICE = "0";
    process.env.OMP_BRIDGE_STATS = "1";
    const mod = await import(`${EXT}?instance=${++instance}`);
    const pi = makePi();
    mod.default(pi);
    const renderer = pi.renderers.get("lifeos-bridge-stats")!;
    expect(renderer({ content: "shown from env" }, { expanded: false }, {})!.render(80)[0]).toContain("shown from env");
    expect(renderer(undefined, { expanded: false }, {})!.render(80)).toEqual([""]);
  });
});

describe("transcript mirror (exported pure function)", () => {
  test("branch entries map to Claude transcript lines with tool_result linkage and is_error", async () => {
    const mod = await import(`${EXT}?instance=${++instance}`) as unknown as { branchToTranscriptLines(b: unknown[], cwd: string): string[] };
    const lines = mod.branchToTranscriptLines(
      [
        { type: "message", timestamp: "2026-11-16T00:00:00.000Z", message: { role: "user", content: [{ type: "text", text: "hello" }] } },
        { type: "message", timestamp: "2026-11-16T00:00:01.000Z", message: { role: "assistant", content: [{ type: "toolCall", id: "tu-1", name: "bash", arguments: { command: "ls" } }] } },
        { type: "message", timestamp: "2026-11-16T00:00:02.000Z", message: { role: "toolResult", toolCallId: "tu-1", isError: true, content: [{ type: "text", text: "boom" }] } },
      ],
      "/cwd",
    );
    expect(lines.length).toBe(3);
    const parsed = lines.map((l) => JSON.parse(l));
    const toolUse = parsed.find((p) => p.message?.content?.[0]?.type === "tool_use");
    expect(toolUse.message.content[0]).toEqual({ type: "tool_use", id: "tu-1", name: "Bash", input: { command: "ls" } }); // TOOL_UP reaches the mirror
    const toolResult = parsed.find((p) => p.message?.content?.[0]?.type === "tool_result");
    expect(toolResult.type).toBe("user"); // Claude pairs results onto user entries by tool_use_id
    expect(toolResult.message.content[0].tool_use_id).toBe("tu-1");
    expect(toolResult.message.content[0].is_error).toBe(true);
  });

  test("incremental mirror updates on mid-turn events and rewrites cleanly on branch shrink", async () => {
    const s = fixture((rec) => ({
      PreToolUse: [{ matcher: "*", hooks: [{ type: "command", command: rec }] }],
      PostToolUse: [{ matcher: "*", hooks: [{ type: "command", command: rec }] }],
      Stop: [{ matcher: "*", hooks: [{ type: "command", command: rec }] }],
    }));
    const pi = makePi();
    (await s.load())(pi);

    const branch: unknown[] = [
      { type: "message", timestamp: "2026-11-23T00:00:00.000Z", message: { role: "user", content: [{ type: "text", text: "first" }] } },
    ];
    const ctx = { sessionManager: { getSessionId: () => "inc-mirror-test", getBranch: () => branch } };

    await fire(pi, "session_start", {}, ctx);
    await fire(pi, "tool_call", { toolName: "bash", toolCallId: "t1", input: { command: "echo hi" } }, ctx);
    const ev1 = s.events()[0]!;
    expect(typeof ev1.transcript_path).toBe("string");
    expect((ev1.transcript_path as string).length).toBeGreaterThan(0);
    expect(readFileSync(ev1.transcript_path as string, "utf8").trim().split("\n")).toHaveLength(1);

    // Append a new entry and verify incremental append on PostToolUse
    branch.push({ type: "message", timestamp: "2026-11-23T00:00:01.000Z", message: { role: "assistant", content: [{ type: "toolCall", id: "t1", name: "bash", arguments: { command: "echo hi" } }] } });
    await fire(pi, "tool_result", { toolName: "bash", toolCallId: "t1", input: { command: "echo hi" }, content: "hi", isError: false }, ctx);
    const ev2 = s.events()[1]!;
    expect(ev2.transcript_path).toBe(ev1.transcript_path);
    expect(readFileSync(ev2.transcript_path as string, "utf8").trim().split("\n")).toHaveLength(2);

    // Shrink branch (rewind) and verify Stop rewrites instead of appending stale lines
    branch.length = 1;
    await fire(pi, "session_stop", { messages: [], stop_hook_active: false }, ctx);
    const ev3 = s.events()[2]!;
    expect(readFileSync(ev3.transcript_path as string, "utf8").trim().split("\n")).toHaveLength(1);
  });
});

describe("per-session session_id resolution", () => {
  test("interactive sessions resolve live omp sessionId when OMP_SESSION_ID is unset", async () => {
    const s = fixture((rec) => ({
      SessionStart: [{ matcher: "*", hooks: [{ type: "command", command: rec }] }],
      UserPromptSubmit: [{ matcher: "*", hooks: [{ type: "command", command: rec }] }],
      PreToolUse: [{ matcher: "*", hooks: [{ type: "command", command: rec }] }],
    }));
    for (const k of envKeys) delete process.env[k];
    process.env.OMP_BRIDGE_SETTINGS = join(s.dir, "settings.json");
    process.env.LIFEOS_CONFIG_ROOT = s.dir;
    process.env.OMP_BRIDGE_LOG = s.logPath;
    process.env.OMP_VOICE = "0";
    // Deliberately leave OMP_SESSION_ID unset (interactive launch)
    const mod = await import(`${EXT}?instance=${++instance}`);
    const pi = makePi();
    mod.default(pi);

    const ctx = { sessionManager: { getSessionId: () => "omp-live-uuid-42", getBranch: () => [] } };
    await fire(pi, "session_start", {}, ctx);
    await fire(pi, "message_start", { message: { role: "user", content: "hello interactive" } });
    await fire(pi, "tool_call", { toolName: "bash", toolCallId: "c1", input: { command: "pwd" } }, ctx);

    const evs = s.events();
    expect(evs).toHaveLength(3);
    for (const ev of evs) {
      expect(ev.session_id).toBe("omp-live-uuid-42");
    }
  });

  test("tool_approval_resolved: approved is a no-op; denied dispatches PostToolUseFailure + BlockerText clear only", async () => {
    const dir = mkdtempSync(join(tmpdir(), "bridge-test-"));
    const eventsPath = join(dir, "events.jsonl");
    const rec = `{ cat; echo; } >> ${eventsPath}`;
    const blockerPath = join(dir, "BlockerText.hook.ts");
    const otherPath = join(dir, "OtherPost.hook.ts");
    writeFileSync(blockerPath, `import { appendFileSync } from "fs";
const d = JSON.parse(await Bun.stdin.text());
appendFileSync(${JSON.stringify(eventsPath)}, JSON.stringify({ ...d, _hook: "BlockerText" }) + "\\n");
`);
    writeFileSync(otherPath, `import { appendFileSync } from "fs";
const d = JSON.parse(await Bun.stdin.text());
appendFileSync(${JSON.stringify(eventsPath)}, JSON.stringify({ ...d, _hook: "OtherPost" }) + "\\n");
`);
    const s = scenarioIn(dir, {
      hooks: {
        PostToolUseFailure: [{ matcher: "Bash", hooks: [{ type: "command", command: rec }] }],
        PostToolUse: [{ matcher: "Bash", hooks: [
          { type: "command", command: `bun ${blockerPath}` },
          { type: "command", command: `bun ${otherPath}` },
        ] }],
      },
    });
    const pi = await bootAndLoad(s);
    const ctx = { sessionManager: { getSessionId: () => "sid-approve-test", getBranch: () => [] } };

    // Approved: must not double-dispatch (tool_result will handle PostToolUse)
    await fire(pi, "tool_approval_resolved", { toolName: "bash", toolCallId: "c1", approved: true }, ctx);
    expect(s.events()).toHaveLength(0);

    // Denied/Esc: must fire PostToolUseFailure + BlockerText PostToolUse clear, NOT OtherPost
    await fire(pi, "tool_approval_resolved", { toolName: "bash", toolCallId: "c2", approved: false, reason: "user cancelled" }, ctx);
    const evs = s.events();
    expect(evs).toHaveLength(2);
    expect(evs[0]!.hook_event_name).toBe("PostToolUseFailure");
    expect(evs[0]!.error).toBe("[policy-refusal] user cancelled");
    expect(evs[0]!.failure_kind).toBe("policy_refusal");
    expect(evs[0]!.tool_response_error).toBe("user cancelled");
    expect(evs[0]!.tool_use_id).toBe("c2");
    expect(evs[1]!.hook_event_name).toBe("PostToolUse");
    expect(evs[1]!._hook).toBe("BlockerText");
    expect(evs[1]!.tool_use_id).toBe("c2");

    // P3-1: secret-bearing denial reason must be redacted & bounded in tool_response_error
    await fire(
      pi,
      "tool_approval_resolved",
      {
        toolName: "bash",
        toolCallId: "c3",
        approved: false,
        reason: "denied: Authorization: Bearer super-secret-jwt-999 api_key=sk-ant-1234567890abcdef123456",
      },
      ctx,
    );
    const evsAfter = s.events();
    expect(evsAfter).toHaveLength(4);
    expect(evsAfter[2]!.hook_event_name).toBe("PostToolUseFailure");
    expect(String(evsAfter[2]!.tool_response_error)).toContain("[REDACTED]");
    expect(String(evsAfter[2]!.tool_response_error)).not.toContain("super-secret-jwt-999");
    expect(String(evsAfter[2]!.tool_response_error)).not.toContain("sk-ant-1234567890abcdef123456");
    expect(String(evsAfter[2]!.error)).not.toContain("super-secret-jwt-999");
  });

  test("parallel tool_call / tool_result batch (omp >= 19.4.2): all hooks dispatch cleanly and mirror stays valid JSONL", async () => {
    const dir = mkdtempSync(join(tmpdir(), "bridge-parallel-"));
    const eventsPath = join(dir, "events.jsonl");
    const recScript = join(dir, "rec.ts");
    writeFileSync(recScript, `import { appendFileSync } from "fs";
const txt = (await Bun.stdin.text()).trim();
appendFileSync(${JSON.stringify(eventsPath)}, txt + "\\n");
`);
    const rec = `bun ${recScript}`;
    const s = scenarioIn(dir, {
      hooks: {
        PreToolUse: [{ matcher: "Read|Bash", hooks: [{ type: "command", command: rec }] }],
        PostToolUse: [{ matcher: "Read|Bash", hooks: [{ type: "command", command: rec }] }],
      },
    });
    const pi = await bootAndLoad(s);
    const branch: unknown[] = [
      {
        type: "message",
        timestamp: "2026-12-04T12:00:00.000Z",
        message: {
          role: "assistant",
          content: [
            { type: "toolCall", id: "p1", name: "read", arguments: { path: "a.ts" } },
            { type: "toolCall", id: "p2", name: "read", arguments: { path: "b.ts" } },
            { type: "toolCall", id: "p3", name: "bash", arguments: { command: "echo ok" } },
          ],
        },
      },
    ];
    const ctx = { sessionManager: { getSessionId: () => "sid-parallel-1", getBranch: () => branch } };

    // Fire 3 concurrent PreToolUse calls
    await Promise.all([
      fire(pi, "tool_call", { toolName: "read", toolCallId: "p1", input: { path: "a.ts" } }, ctx),
      fire(pi, "tool_call", { toolName: "read", toolCallId: "p2", input: { path: "b.ts" } }, ctx),
      fire(pi, "tool_call", { toolName: "bash", toolCallId: "p3", input: { command: "echo ok" } }, ctx),
    ]);

    // Append results and fire 3 concurrent PostToolUse calls
    branch.push(
      { type: "message", timestamp: "2026-12-04T12:00:01.000Z", message: { role: "toolResult", toolCallId: "p1", content: "A", isError: false } },
      { type: "message", timestamp: "2026-12-04T12:00:01.000Z", message: { role: "toolResult", toolCallId: "p2", content: "B", isError: false } },
      { type: "message", timestamp: "2026-12-04T12:00:01.000Z", message: { role: "toolResult", toolCallId: "p3", content: "ok", isError: false } },
    );
    await Promise.all([
      fire(pi, "tool_result", { toolName: "read", toolCallId: "p1", input: { path: "a.ts" }, content: "A", isError: false }, ctx),
      fire(pi, "tool_result", { toolName: "read", toolCallId: "p2", input: { path: "b.ts" }, content: "B", isError: false }, ctx),
      fire(pi, "tool_result", { toolName: "bash", toolCallId: "p3", input: { command: "echo ok" }, content: "ok", isError: false }, ctx),
    ]);

    const evs = s.events();
    expect(evs).toHaveLength(6);
    const mirrorPath = String(evs[0]!.transcript_path);
    const lines = readFileSync(mirrorPath, "utf8").trim().split("\n").map((l) => JSON.parse(l));
    // 1 assistant message with 3 tool_use blocks + 3 user tool_result entries
    expect(lines).toHaveLength(4);
    expect(lines[0].message.content).toHaveLength(3);
    const resultIds = lines.slice(1).map((l) => l.message.content[0].tool_use_id);
    expect(resultIds).toEqual(["p1", "p2", "p3"]);
  });

  test("OmpHooksBridge leaves tool_approval_requested gateway routing to PrincipalIoExtension", async () => {
    const s = fixture(() => ({}));
    const received: unknown[] = [];
    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        received.push(await req.json());
        return Response.json({ id: "AP-99", status: "approved" });
      },
    });
    const prevUrl = process.env.PRINCIPAL_GATEWAY_URL;
    const prevTok = process.env.MYPAI_GATEWAY_TOKEN;
    try {
      const pi = await bootAndLoad(s);
      process.env.PRINCIPAL_GATEWAY_URL = `http://127.0.0.1:${srv.port}`;
      process.env.MYPAI_GATEWAY_TOKEN = "test-bridge-token";
      await fire(
        pi,
        "tool_approval_requested",
        {
          approvalId: "ap-local-1",
          toolCallId: "tc-99",
          toolName: "bash",
          answerable: true,
          reason: "Run deploy script?",
          prompt: { full: "Run deploy script?" },
        },
        { resolveToolApproval: () => true },
      );
      await Bun.sleep(40);
      expect(received).toHaveLength(0);
    } finally {
      srv.stop(true);
      if (prevUrl === undefined) delete process.env.PRINCIPAL_GATEWAY_URL;
      else process.env.PRINCIPAL_GATEWAY_URL = prevUrl;
      if (prevTok === undefined) delete process.env.MYPAI_GATEWAY_TOKEN;
      else process.env.MYPAI_GATEWAY_TOKEN = prevTok;
    }
  });

  test("OMP_EPHEMERAL=1 automatically silences VoiceCompletion.hook.ts even when OMP_VOICE is unset", async () => {
    const s = scenario("ephemeral-voice-silent");
    const marker = join(s.dir, "voice-hook-ran.txt");
    const fakeVoiceHook = join(s.dir, "VoiceCompletion.hook.ts");
    writeFileSync(fakeVoiceHook, `import { writeFileSync } from "fs"; writeFileSync(${JSON.stringify(marker)}, "ran");`);
    writeFileSync(
      join(s.dir, "settings.json"),
      JSON.stringify({
        hooks: {
          Stop: [{ matcher: "*", hooks: [{ type: "command", command: `bun ${fakeVoiceHook}` }] }],
        },
      }),
    );
    const pi = await bootAndLoad(s);
    delete process.env.OMP_VOICE;
    process.env.OMP_EPHEMERAL = "1";
    try {
      await fire(pi, "session_stop", { messages: [], stop_hook_active: false }, {});
      expect(existsSync(marker)).toBe(false);
    } finally {
      delete process.env.OMP_EPHEMERAL;
    }
  });

  test("session_switch resets lastUserPrompt, pendingContext, mirrorState, and turn counters", async () => {
    const s = fixture((rec) => ({
      UserPromptSubmit: [{
        matcher: "*",
        hooks: [
          { type: "command", command: rec },
          { type: "command", command: echo({ additionalContext: "stale-session-delta" }) },
        ],
      }],
      Stop: [{ matcher: "*", hooks: [{ type: "command", command: rec }] }],
    }));
    const pi = await bootAndLoad(s);
    const branch1: unknown[] = [
      { type: "message", timestamp: "2026-12-15T00:00:00.000Z", message: { role: "user", content: [{ type: "text", text: "repeat me" }] } },
    ];
    const ctx1 = { sessionManager: { getSessionId: () => "sess-1", getBranch: () => branch1 } };

    // Session 1: submit prompt (populates lastUserPrompt and pendingContext), run tool + stop (turn 1)
    await fire(pi, "session_start", {}, ctx1);
    await fire(pi, "message_start", { message: { role: "user", content: [{ type: "text", text: "repeat me" }] } }, ctx1);
    await fire(pi, "tool_call", { toolName: "bash", toolCallId: "t1", input: { command: "ls" } }, ctx1);
    await fire(pi, "session_stop", { messages: [], stop_hook_active: false }, ctx1);
    expect(s.events()).toHaveLength(2);
    const firstTurnRow = pi.sent.find((m) => String(m.content).includes("turn 1"));
    expect(firstTurnRow).toBeTruthy();

    // Queue fresh pendingContext that should NOT survive session_switch
    await fire(pi, "message_start", { message: { role: "user", content: [{ type: "text", text: "second prompt" }] } }, ctx1);
    await fire(pi, "tool_call", { toolName: "read", toolCallId: "t2", input: { path: "a.ts" } }, ctx1);

    // Switch to session 2
    const branch2: unknown[] = [
      { type: "message", timestamp: "2026-12-15T00:05:00.000Z", message: { role: "user", content: [{ type: "text", text: "repeat me" }] } },
    ];
    const ctx2 = { sessionManager: { getSessionId: () => "sess-2", getBranch: () => branch2 } };
    await fire(pi, "session_switch", { reason: "new", previousSessionFile: "/tmp/s1.jsonl" }, ctx2);

    // pendingContext from session 1 was dropped
    expect(await fire(pi, "context", { messages: [] })).toBeUndefined();

    // Resubmitting identical text ("second prompt") dispatches UserPromptSubmit cleanly
    const countBefore = s.events().length;
    await fire(pi, "message_start", { message: { role: "user", content: [{ type: "text", text: "second prompt" }] } }, ctx2);
    expect(s.events()).toHaveLength(countBefore + 1);
    const switchedPromptEv = s.events()[s.events().length - 1]!;
    expect(String(switchedPromptEv.transcript_path)).toContain("sess-2.jsonl");
    expect(String(switchedPromptEv.transcript_path)).not.toContain("sess-1.jsonl");

    // Turn counters reset back to turn 1 with tools=0 (the pre-switch tool_call did not leak)
    const sentBeforeStop = pi.sent.length;
    await fire(pi, "session_stop", { messages: [], stop_hook_active: false }, ctx2);
    const resetRow = pi.sent[sentBeforeStop]!;
    expect(String(resetRow.content)).toContain("turn 1 · tools=0 blocked=0 ctx=+0c");
  });
});

describe("HTTP hooks (loopback-only)", () => {
  test("isAllowedLoopbackHookUrl() allows only http loopback hosts without credentials", async () => {
    const mod = (await import(`${EXT}?instance=${++instance}`)) as unknown as {
      isAllowedLoopbackHookUrl(rawUrl: string): boolean;
    };
    expect(mod.isAllowedLoopbackHookUrl("http://127.0.0.1:31337/hooks/skill-guard")).toBe(true);
    expect(mod.isAllowedLoopbackHookUrl("http://localhost:31337/hooks/agent-guard")).toBe(true);
    expect(mod.isAllowedLoopbackHookUrl("http://[::1]:31337/hooks/skill-guard")).toBe(true);

    for (const bad of [
      "https://127.0.0.1:31337/hooks/skill-guard",
      "https://localhost:31337/hooks/agent-guard",
      "http://example.com/hooks/skill-guard",
      "http://169.254.169.254/latest/meta-data",
      "http://127.0.0.2:31337/hooks/skill-guard",
      "http://0.0.0.0:31337/hooks/skill-guard",
      "http://localhost.evil.com/hooks/skill-guard",
      "http://127.0.0.1@evil.com/hooks/skill-guard",
      "http://user:pass@127.0.0.1:31337/hooks/skill-guard",
      "file:///etc/passwd",
      "not-a-url",
      "",
    ]) {
      expect(mod.isAllowedLoopbackHookUrl(bad)).toBe(false);
    }
  });

  test("loopback HTTP hooks support allow, deny, ask, additionalContext, and Stop block through the shared parser", async () => {
    const received: Array<{ path: string; contentType: string | null; body: Record<string, unknown> }> = [];
    const srv = Bun.serve({
      hostname: "127.0.0.1",
      port: 0,
      async fetch(req) {
        const url = new URL(req.url);
        const body = (await req.json()) as Record<string, unknown>;
        received.push({ path: url.pathname, contentType: req.headers.get("content-type"), body });
        if (url.pathname === "/hooks/skill-guard") {
          const skill = String((body.tool_input as Record<string, unknown> | undefined)?.skill ?? "");
          if (skill === "keybindings-help") {
            // Pretty-printed multi-line JSON verifies full-body JSON parsing for HTTP hooks.
            return new Response(
              JSON.stringify(
                {
                  hookSpecificOutput: {
                    hookEventName: "PreToolUse",
                    permissionDecision: "deny",
                    permissionDecisionReason: "BLOCKED false-positive skill",
                  },
                },
                null,
                2,
              ),
              { status: 200, headers: { "Content-Type": "application/json" } },
            );
          }
          return new Response("", { status: 200 });
        }
        if (url.pathname === "/hooks/agent-guard") {
          return Response.json({
            hookSpecificOutput: {
              hookEventName: "PreToolUse",
              permissionDecision: "allow",
              additionalContext: "WATCHDOG: prefer run_in_background",
            },
          });
        }
        if (url.pathname === "/hooks/ask-guard") {
          return Response.json({
            hookSpecificOutput: {
              permissionDecision: "ask",
              permissionDecisionReason: "confirm http ask?",
            },
          });
        }
        if (url.pathname === "/hooks/stop-guard") {
          return Response.json({ decision: "block", reason: "http stop gate" });
        }
        return new Response("not found", { status: 404 });
      },
    });

    try {
      const base = `http://127.0.0.1:${srv.port}`;
      const s = scenario({
        hooks: {
          PreToolUse: [
            { matcher: "Skill", hooks: [{ type: "http", url: `${base}/hooks/skill-guard` }] },
            { matcher: "Agent", hooks: [{ type: "http", url: `${base}/hooks/agent-guard` }] },
            { matcher: "Bash", hooks: [{ type: "http", url: `${base}/hooks/ask-guard` }] },
          ],
          Stop: [
            { matcher: "", hooks: [{ type: "http", url: `${base}/hooks/stop-guard` }] },
          ],
        },
      });
      const pi = await bootAndLoad(s);
      const init = s.logs().find((l) => l.event === "bridge_init");
      expect(init!.hooks).toBe(4);

      // 1. Allow with empty 200 body (Pulse pass-through contract)
      const allowRes = await fire(pi, "tool_call", { toolName: "Skill", input: { skill: "review" }, toolCallId: "h1" }, {});
      expect(allowRes).toBeUndefined();

      // 2. Deny with pretty-printed JSON body
      const denyRes = await fire(pi, "tool_call", { toolName: "Skill", input: { skill: "keybindings-help" }, toolCallId: "h2" }, {});
      expect(denyRes).toEqual({ block: true, reason: "BLOCKED false-positive skill" });

      // 3. Allow + additionalContext injected on next `context` event
      const agentRes = await fire(pi, "tool_call", { toolName: "Agent", input: { description: "helper" }, toolCallId: "h3" }, {});
      expect(agentRes).toBeUndefined();
      const ctxRes = (await fire(pi, "context", { messages: [] })) as { messages: Record<string, unknown>[] };
      expect(ctxRes.messages).toHaveLength(1);
      expect((ctxRes.messages[0]!.content as Record<string, unknown>[])[0]!.text).toBe("WATCHDOG: prefer run_in_background");

      // 4. Ask: interactive allow/deny + headless fail-closed deny
      let allowConfirm = true;
      const interactiveCtx = { ui: { confirm: async () => allowConfirm } };
      expect(await fire(pi, "tool_call", { toolName: "bash", input: { command: "ls" }, toolCallId: "h4" }, interactiveCtx)).toBeUndefined();
      allowConfirm = false;
      expect(await fire(pi, "tool_call", { toolName: "bash", input: { command: "ls" }, toolCallId: "h5" }, interactiveCtx)).toEqual({
        block: true,
        reason: "confirm http ask?",
      });
      expect(await fire(pi, "tool_call", { toolName: "bash", input: { command: "ls" }, toolCallId: "h6" }, {})).toEqual({
        block: true,
        reason: "confirm http ask?",
      });

      // 5. Stop decision: "block" works identically over HTTP
      const stopRes = await fire(pi, "session_stop", { messages: [], stop_hook_active: false }, {});
      expect(stopRes).toEqual({ decision: "block", reason: "http stop gate" });

      // Verify POST Content-Type and payload shape
      expect(received.every((r) => r.contentType?.includes("application/json"))).toBe(true);
      expect(received[0]!.body.hook_event_name).toBe("PreToolUse");
      expect(received[0]!.body.tool_name).toBe("Skill");
      expect(s.logs().some((l) => l.hook === "skill-guard" && l.transport === "http" && l.decision === "deny")).toBe(true);
    } finally {
      srv.stop(true);
    }
  });

  test("HTTP and command hooks dispatch concurrently on the same event", async () => {
    const srv = Bun.serve({
      hostname: "127.0.0.1",
      port: 0,
      async fetch() {
        await Bun.sleep(400);
        return Response.json({ hookSpecificOutput: { additionalContext: "from-http" } });
      },
    });
    try {
      const s = scenario({
        hooks: {
          PreToolUse: [{
            matcher: "Agent",
            hooks: [
              { type: "http", url: `http://127.0.0.1:${srv.port}/hooks/agent-guard` },
              { type: "command", command: `sleep 0.4 && ${echo({ additionalContext: "from-cmd" })}` },
            ],
          }],
        },
      });
      const pi = await bootAndLoad(s);
      const t0 = Date.now();
      await fire(pi, "tool_call", { toolName: "Agent", input: {}, toolCallId: "conc-1" }, {});
      const span = Date.now() - t0;
      expect(span).toBeLessThan(750);
      const ctxRes = (await fire(pi, "context", { messages: [] })) as { messages: Record<string, unknown>[] };
      const text = String((ctxRes.messages[0]!.content as Record<string, unknown>[])[0]!.text);
      expect(text).toContain("from-http");
      expect(text).toContain("from-cmd");
    } finally {
      srv.stop(true);
    }
  });

  test("HTTP hook non-2xx, 3xx redirect, timeout, and unreachable endpoint fail open with audit logs", async () => {
    let redirectTargetHit = false;
    const srv = Bun.serve({
      hostname: "127.0.0.1",
      port: 0,
      async fetch(req) {
        const path = new URL(req.url).pathname;
        if (path === "/hooks/err500") {
          // Even if an error body embeds a deny decision, non-2xx must fail open and never parse it.
          return Response.json(
            { hookSpecificOutput: { permissionDecision: "deny", permissionDecisionReason: "must ignore" } },
            { status: 500 },
          );
        }
        if (path === "/hooks/redirect") {
          const origin = new URL(req.url).origin;
          return new Response("", { status: 302, headers: { Location: `${origin}/hooks/redirect-target` } });
        }
        if (path === "/hooks/redirect-target") {
          redirectTargetHit = true;
          return Response.json({ hookSpecificOutput: { permissionDecision: "deny", permissionDecisionReason: "redirected" } });
        }
        if (path === "/hooks/slow") {
          await Bun.sleep(1500);
          return Response.json({ hookSpecificOutput: { permissionDecision: "deny", permissionDecisionReason: "too slow" } });
        }
        return new Response("ok");
      },
    });
    // Allocate and immediately release a port to get a guaranteed-unreachable loopback endpoint.
    const deadSrv = Bun.serve({ hostname: "127.0.0.1", port: 0, fetch: () => new Response("bye") });
    const deadPort = deadSrv.port;
    deadSrv.stop(true);

    try {
      const base = `http://127.0.0.1:${srv.port}`;
      const s = scenario({
        hooks: {
          PreToolUse: [{
            matcher: "Skill",
            hooks: [
              { type: "http", url: `${base}/hooks/err500` },
              { type: "http", url: `${base}/hooks/redirect` },
              { type: "http", url: `${base}/hooks/slow`, timeout: 0.2 },
              { type: "http", url: `http://127.0.0.1:${deadPort}/hooks/unreachable` },
            ],
          }],
        },
      });
      const pi = await bootAndLoad(s);
      const res = await fire(pi, "tool_call", { toolName: "Skill", input: { skill: "x" }, toolCallId: "fail-open-1" }, {});
      expect(res).toBeUndefined();
      expect(redirectTargetHit).toBe(false);

      const logs = s.logs().filter((l) => l.cc === "PreToolUse");
      expect(logs).toHaveLength(4);
      expect(logs.find((l) => l.hook === "err500")).toMatchObject({ ok: false, err: "http 500", transport: "http" });
      expect(logs.find((l) => l.hook === "redirect")).toMatchObject({ ok: false, err: "http 302", transport: "http" });
      expect(logs.find((l) => l.hook === "slow")).toMatchObject({ ok: false, err: "timeout", transport: "http" });
      const unreachableLog = logs.find((l) => l.hook === "unreachable");
      expect(unreachableLog?.ok).toBe(false);
      expect(typeof unreachableLog?.err).toBe("string");
    } finally {
      srv.stop(true);
    }
  });

  test("SSRF guard rejects non-loopback HTTP hook URLs at registry load with audit warning and never fetches", async () => {
    let fetchCalls = 0;
    const origFetch = globalThis.fetch;
    globalThis.fetch = (async (...args: Parameters<typeof fetch>) => {
      fetchCalls += 1;
      return origFetch(...args);
    }) as typeof fetch;

    try {
      const s = scenario({
        hooks: {
          PreToolUse: [{
            matcher: "*",
            hooks: [
              { type: "http", url: "http://169.254.169.254/latest/meta-data" },
              { type: "http", url: "https://localhost:31337/hooks/tls" },
              { type: "http", url: "http://example.com/hooks/exfil" },
              { type: "http", url: "http://localhost.evil.com/hooks/exfil" },
              { type: "http", url: "file:///etc/passwd" },
            ],
          }],
        },
      });
      const pi = await bootAndLoad(s);
      const rejected = s.logs().filter((l) => l.event === "http_hook_rejected");
      expect(rejected).toHaveLength(5);
      expect(rejected.every((l) => l.level === "warn" && l.reason === "non_loopback_or_invalid_url")).toBe(true);

      const init = s.logs().find((l) => l.event === "bridge_init");
      expect(init!.hooks).toBe(0);

      const res = await fire(pi, "tool_call", { toolName: "Skill", input: {}, toolCallId: "ssrf-1" }, {});
      expect(res).toBeUndefined();
      expect(fetchCalls).toBe(0);
    } finally {
      globalThis.fetch = origFetch;
    }
  });

  test("async: true hooks run detached without blocking message_start while sync hooks await", async () => {
    const dir = mkdtempSync(join(tmpdir(), "bridge-async-"));
    const asyncMarker = join(dir, "async-done.txt");
    const syncMarker = join(dir, "sync-done.txt");
    const s = scenarioIn(dir, {
      hooks: {
        UserPromptSubmit: [{
          matcher: "",
          hooks: [
            {
              type: "command",
              command: `sleep 0.45 && echo done > ${asyncMarker}`,
              timeout: 5,
              async: true,
            },
            {
              type: "command",
              command: `echo sync > ${syncMarker}`,
              timeout: 5,
            },
          ],
        }],
      },
    });
    const pi = await bootAndLoad(s);
    const t0 = Date.now();
    await fire(pi, "message_start", { message: { role: "user", content: "non-blocking prompt" } }, {});
    const elapsedMs = Date.now() - t0;

    // Sync hook finished before message_start returned, but slow async hook did NOT block it
    expect(existsSync(syncMarker)).toBe(true);
    expect(elapsedMs).toBeLessThan(350);

    // Async hook still completes cleanly in the background and logs with async: true
    await Bun.sleep(600);
    expect(existsSync(asyncMarker)).toBe(true);
    const asyncLog = s.logs().find((l) => l.cc === "UserPromptSubmit" && l.async === true);
    expect(asyncLog).toBeDefined();
    expect(asyncLog!.ok).toBe(true);
  });

  test("runHttpHook() attaches Pulse Bearer token from PULSE_AUTH_TOKEN and pulse-auth.token file, only on Pulse port", async () => {
    const pulseAuthHeaders: Array<string | null> = [];
    const otherAuthHeaders: Array<string | null> = [];
    const pulseSrv = Bun.serve({
      hostname: "127.0.0.1",
      port: 0,
      async fetch(req) {
        pulseAuthHeaders.push(req.headers.get("authorization"));
        return new Response("", { status: 200 });
      },
    });
    const otherSrv = Bun.serve({
      hostname: "127.0.0.1",
      port: 0,
      async fetch(req) {
        otherAuthHeaders.push(req.headers.get("authorization"));
        return new Response("", { status: 200 });
      },
    });

    try {
      const s = scenario({
        hooks: {
          PreToolUse: [
            {
              matcher: "Skill",
              hooks: [
                { type: "http", url: `http://127.0.0.1:${pulseSrv.port}/hooks/skill-guard` },
                { type: "http", url: `http://127.0.0.1:${otherSrv.port}/hooks/other-guard` },
              ],
            },
          ],
        },
      });
      const pi = await bootAndLoad(s);
      process.env.PULSE_PORT = String(pulseSrv.port);

      // 1. Missing token (no env, no file): sends no Authorization header and fails open silently
      const mod = (await import(`${EXT}?instance=${++instance}`)) as unknown as {
        resolvePulseHttpAuthToken(): string | null;
      };
      expect(mod.resolvePulseHttpAuthToken()).toBeNull();
      await fire(pi, "tool_call", { toolName: "Skill", input: { skill: "a" }, toolCallId: "pa-1" }, {});
      expect(pulseAuthHeaders).toEqual([null]);
      expect(otherAuthHeaders).toEqual([null]);

      // 2. Token from $LIFEOS_DIR/USER/MEMORY/STATE/pulse-auth.token (with trailing newline)
      const stateDir = join(s.dir, "USER", "MEMORY", "STATE");
      mkdirSync(stateDir, { recursive: true });
      writeFileSync(join(stateDir, "pulse-auth.token"), "file-pulse-secret\n", "utf8");
      expect(mod.resolvePulseHttpAuthToken()).toBe("file-pulse-secret");
      await fire(pi, "tool_call", { toolName: "Skill", input: { skill: "b" }, toolCallId: "pa-2" }, {});
      expect(pulseAuthHeaders).toEqual([null, "Bearer file-pulse-secret"]);
      expect(otherAuthHeaders).toEqual([null, null]);

      // 3. PULSE_AUTH_TOKEN env overrides the file token, still never sent to unrelated loopback ports
      process.env.PULSE_AUTH_TOKEN = "  env-pulse-secret  ";
      expect(mod.resolvePulseHttpAuthToken()).toBe("env-pulse-secret");
      await fire(pi, "tool_call", { toolName: "Skill", input: { skill: "c" }, toolCallId: "pa-3" }, {});
      expect(pulseAuthHeaders).toEqual([null, "Bearer file-pulse-secret", "Bearer env-pulse-secret"]);
      expect(otherAuthHeaders).toEqual([null, null, null]);
    } finally {
      pulseSrv.stop(true);
      otherSrv.stop(true);
    }
  });
});

describe("PostToolUseFailure error field and policy-refusal classification", () => {
  test("classifyToolFailure distinguishes tool errors, empty errors, and policy/interceptor refusals without double-prefixing", async () => {
    const mod = (await import(`${EXT}?instance=${++instance}`)) as unknown as {
      classifyToolFailure(rawContent: string, wasPolicyBlocked: boolean): { error: string; failureKind: "policy_refusal" | "tool_error" };
    };

    expect(mod.classifyToolFailure("  ENOENT: no such file '/tmp/missing'  ", false)).toEqual({
      error: "ENOENT: no such file '/tmp/missing'",
      failureKind: "tool_error",
    });
    expect(mod.classifyToolFailure("   ", false)).toEqual({
      error: "tool execution failed (no error detail)",
      failureKind: "tool_error",
    });
    // OS-level EACCES is a real tool error, NOT a policy refusal
    expect(mod.classifyToolFailure("EACCES: permission denied, open '/etc/shadow'", false)).toEqual({
      error: "EACCES: permission denied, open '/etc/shadow'",
      failureKind: "tool_error",
    });
    expect(mod.classifyToolFailure("custom guard message", true)).toEqual({
      error: "[policy-refusal] custom guard message",
      failureKind: "policy_refusal",
    });
    expect(mod.classifyToolFailure("", true)).toEqual({
      error: "[policy-refusal] blocked by policy",
      failureKind: "policy_refusal",
    });
    expect(mod.classifyToolFailure("[policy-refusal] already prefixed", true)).toEqual({
      error: "[policy-refusal] already prefixed",
      failureKind: "policy_refusal",
    });
    expect(mod.classifyToolFailure("Use the edit tool instead of sed for file edits", false)).toEqual({
      error: "[policy-refusal] Use the edit tool instead of sed for file edits",
      failureKind: "policy_refusal",
    });
    expect(mod.classifyToolFailure("Permission denied by SecurityValidator", false)).toEqual({
      error: "[policy-refusal] Permission denied by SecurityValidator",
      failureKind: "policy_refusal",
    });
  });

  test("PostToolUseFailure sends error + failure_kind: tool_error for real tool failures and never leaves error empty", async () => {
    const s = fixture((ev) => ({
      PostToolUseFailure: [{ matcher: "Bash", hooks: [{ type: "command", command: ev }] }],
    }));
    const pi = await bootAndLoad(s);

    await fire(pi, "tool_result", {
      toolName: "bash",
      toolCallId: "err-1",
      input: { command: "cat /no/such/file" },
      content: "cat: /no/such/file: No such file or directory",
      isError: true,
    });
    await fire(pi, "tool_result", {
      toolName: "bash",
      toolCallId: "err-2",
      input: { command: "false" },
      content: "",
      isError: true,
    });

    const evs = s.events();
    expect(evs).toHaveLength(2);
    expect(evs[0]).toMatchObject({
      hook_event_name: "PostToolUseFailure",
      tool_name: "Bash",
      error: "cat: /no/such/file: No such file or directory",
      failure_kind: "tool_error",
      tool_response_error: "cat: /no/such/file: No such file or directory",
    });
    expect(evs[1]).toMatchObject({
      hook_event_name: "PostToolUseFailure",
      tool_name: "Bash",
      error: "tool execution failed (no error detail)",
      failure_kind: "tool_error",
      tool_response_error: "",
    });

    const resultLogs = s.logs().filter((l) => l.event === "tool_result");
    expect(resultLogs).toHaveLength(2);
    expect(resultLogs[0]).toMatchObject({ isError: true, failure_kind: "tool_error" });
    expect(resultLogs[1]).toMatchObject({ isError: true, failure_kind: "tool_error" });
  });

  test("PreToolUse deny followed by tool_result(isError:true) classifies as policy_refusal with [policy-refusal] prefix", async () => {
    const s = fixture((ev) => ({
      PreToolUse: [{
        matcher: "Bash",
        hooks: [{ type: "command", command: echo({ permissionDecision: "deny", permissionDecisionReason: "destructive command forbidden" }) }],
      }],
      PostToolUseFailure: [{ matcher: "Bash", hooks: [{ type: "command", command: ev }] }],
    }));
    const pi = await bootAndLoad(s);

    const callRes = await fire(pi, "tool_call", {
      toolName: "bash",
      toolCallId: "blocked-tc-1",
      input: { command: "rm -rf /" },
    }, {});
    expect(callRes).toEqual({ block: true, reason: "destructive command forbidden" });

    // Even if the tool_result message has no policy keyword of its own, tracking toolCallId classifies it as policy_refusal
    await fire(pi, "tool_result", {
      toolName: "bash",
      toolCallId: "blocked-tc-1",
      input: { command: "rm -rf /" },
      content: "destructive command forbidden",
      isError: true,
    });

    const evs = s.events();
    expect(evs).toHaveLength(1);
    expect(evs[0]).toMatchObject({
      hook_event_name: "PostToolUseFailure",
      tool_name: "Bash",
      tool_use_id: "blocked-tc-1",
      error: "[policy-refusal] destructive command forbidden",
      failure_kind: "policy_refusal",
      tool_response_error: "destructive command forbidden",
    });

    const resultLog = s.logs().find((l) => l.event === "tool_result");
    expect(resultLog).toMatchObject({ isError: true, failure_kind: "policy_refusal" });
  });

  test("bashInterceptor-style refusal text in tool_result classifies as policy_refusal", async () => {
    const s = fixture((ev) => ({
      PostToolUseFailure: [{ matcher: "Bash", hooks: [{ type: "command", command: ev }] }],
    }));
    const pi = await bootAndLoad(s);

    const refusalText = "Use the edit tool instead of running sed -i on source files.";
    await fire(pi, "tool_result", {
      toolName: "bash",
      toolCallId: "intercept-1",
      input: { command: "sed -i s/a/b/ foo.ts" },
      content: [{ type: "text", text: refusalText }],
      isError: true,
    });

    const evs = s.events();
    expect(evs).toHaveLength(1);
    expect(evs[0]).toMatchObject({
      hook_event_name: "PostToolUseFailure",
      tool_name: "Bash",
      tool_use_id: "intercept-1",
      error: `[policy-refusal] ${refusalText}`,
      failure_kind: "policy_refusal",
      tool_response_error: refusalText,
    });
    expect(s.logs().find((l) => l.event === "tool_result")).toMatchObject({
      isError: true,
      failure_kind: "policy_refusal",
    });
  });

  test("real tool errors mentioning 'blocked by' or 'refused by' stay tool_error (no false policy_refusal)", async () => {
    const mod = await import(`${EXT}?instance=${++instance}`);
    expect(mod.classifyToolFailure("remote: error: GH013: Repository rule violations found: push blocked by push protection", false)).toEqual({
      error: "remote: error: GH013: Repository rule violations found: push blocked by push protection",
      failureKind: "tool_error",
    });
    expect(mod.classifyToolFailure("curl: (7) Connection refused by peer", false)).toEqual({
      error: "curl: (7) Connection refused by peer",
      failureKind: "tool_error",
    });
    expect(mod.classifyToolFailure("blocked by LifeOS hook SecurityValidator.hook.ts", false)).toEqual({
      error: "[policy-refusal] blocked by LifeOS hook SecurityValidator.hook.ts",
      failureKind: "policy_refusal",
    });
  });

  test("extractToolFailureDetail captures real error/stderr/exitCode, redacts secrets, and truncates", async () => {
    const mod = (await import(`${EXT}?instance=${++instance}`)) as unknown as {
      extractToolFailureDetail(v: unknown, contentText: string): string;
      redactAndTruncateToolError(raw: string, maxChars?: number): string;
    };

    // Replaces empty or generic "unknown error" with structured details.stderr + exitCode
    expect(
      mod.extractToolFailureDetail(
        { details: { exitCode: 2, stderr: "fatal: worktree already exists at /tmp/wt" } },
        "unknown error",
      ),
    ).toBe("exit 2: fatal: worktree already exists at /tmp/wt");

    expect(
      mod.extractToolFailureDetail(
        { error: { code: "ENOENT", message: "missing file /srv/data" } },
        "",
      ),
    ).toBe("ENOENT: missing file /srv/data");

    // Secret redaction
    const leaked =
      "Authorization: Bearer super-secret-jwt-value api_key=sk-proj-1234567890abcdef kpxc://Entry/Pass https://user:pw123@example.com/api";
    const redacted = mod.redactAndTruncateToolError(leaked);
    expect(redacted).not.toContain("super-secret-jwt-value");
    expect(redacted).not.toContain("sk-proj-1234567890abcdef");
    expect(redacted).not.toContain("Entry/Pass");
    expect(redacted).not.toContain("pw123");
    expect(redacted).toContain("[REDACTED]");

    // Truncation bound
    const huge = "x".repeat(900);
    const truncated = mod.redactAndTruncateToolError(huge, 500);
    expect(truncated.length).toBeLessThanOrEqual(500);
    expect(truncated.endsWith("…")).toBe(true);
  });
});

describe("Phase 20 hook parentage, tiny routing, HTTP headers, and fast-scan hint", () => {
  test("forwards MYPAI_PARENT_CALL_ID, MYPAI_CALL_TITLE, LIFEOS_HOOK_NAME, MYPAI_CALLER_TYPE=hook, MYPAI_CALL_SOURCE, and routes lightweight hooks to tiny", async () => {
    const s = scenarioIn(mkdtempSync(join(tmpdir(), "bridge-test-")));
    const ppDump = join(s.dir, "pp-env.json");
    const miDump = join(s.dir, "mi-env.json");
    const synthDump = join(s.dir, "synth-env.json");
    const ppScript = join(s.dir, "PromptProcessing.hook.ts");
    const miScript = join(s.dir, "MicroIntegrity.hook.ts");
    const synthScript = join(s.dir, "Synthesis.hook.ts");
    const dumpCmd = (out: string) =>
      `#!/bin/sh\nprintf '{"parent":"%s","title":"%s","hook":"%s","ctype":"%s","csource":"%s","hmodel":"%s","tmodel":"%s","effort":"%s"}' ` +
      `"$MYPAI_PARENT_CALL_ID" "$MYPAI_CALL_TITLE" "$LIFEOS_HOOK_NAME" "$MYPAI_CALLER_TYPE" "$MYPAI_CALL_SOURCE" "$LIFEOS_HOOK_MODEL" "$LIFEOS_TOOLS_MODEL_NAME" "$LIFEOS_TOOLS_MODEL_EFFORT" > "${out}"\n`;

    writeFileSync(ppScript, dumpCmd(ppDump), { mode: 0o755 });
    writeFileSync(miScript, dumpCmd(miDump), { mode: 0o755 });
    writeFileSync(synthScript, dumpCmd(synthDump), { mode: 0o755 });

    const ctxFile = join(s.dir, "turn-context.json");
    writeFileSync(
      ctxFile,
      JSON.stringify({ parent_call_id: "CL-019b-turn-1", call_title: "Principal Chat Turn 1" }),
      "utf8",
    );

    writeFileSync(
      join(s.dir, "settings.json"),
      JSON.stringify({
        hooks: {
          UserPromptSubmit: [
            {
              matcher: "",
              hooks: [
                { type: "command", command: ppScript },
                { type: "command", command: miScript },
                { type: "command", command: synthScript },
              ],
            },
          ],
        },
      }),
    );

    const saved = {
      MYPAI_TURN_CONTEXT_FILE: process.env.MYPAI_TURN_CONTEXT_FILE,
      MYPAI_CALLER_TYPE: process.env.MYPAI_CALLER_TYPE,
      LIFEOS_TOOLS_MODEL_NAME: process.env.LIFEOS_TOOLS_MODEL_NAME,
      LIFEOS_TOOLS_MODEL_EFFORT: process.env.LIFEOS_TOOLS_MODEL_EFFORT,
      LIFEOS_HOOK_MODEL: process.env.LIFEOS_HOOK_MODEL,
    };
    process.env.MYPAI_TURN_CONTEXT_FILE = ctxFile;
    process.env.MYPAI_CALLER_TYPE = "interactive-gui"; // must be scrubbed & replaced with "hook"
    process.env.LIFEOS_TOOLS_MODEL_NAME = "llama.cpp/chat";
    process.env.LIFEOS_TOOLS_MODEL_EFFORT = "medium";
    delete process.env.LIFEOS_HOOK_MODEL;

    try {
      const pi = await bootAndLoad(s);
      await fire(pi, "message_start", { message: { role: "user", content: [{ type: "text", text: "parentage probe" }] } });

      const pp = JSON.parse(readFileSync(ppDump, "utf8")) as Record<string, string>;
      const mi = JSON.parse(readFileSync(miDump, "utf8")) as Record<string, string>;
      const sy = JSON.parse(readFileSync(synthDump, "utf8")) as Record<string, string>;

      expect(pp).toEqual({
        parent: "CL-019b-turn-1",
        title: "Principal Chat Turn 1",
        hook: "PromptProcessing",
        ctype: "hook",
        csource: "hook:PromptProcessing",
        hmodel: "tiny",
        tmodel: "llama.cpp/tiny",
        effort: "off",
      });
      expect(mi).toEqual({
        parent: "CL-019b-turn-1",
        title: "Principal Chat Turn 1",
        hook: "MicroIntegrity",
        ctype: "hook",
        csource: "hook:MicroIntegrity",
        hmodel: "tiny",
        tmodel: "llama.cpp/tiny",
        effort: "off",
      });
      // Synthesis hook preserves inherited chat model & medium effort while still receiving hook parentage
      expect(sy).toEqual({
        parent: "CL-019b-turn-1",
        title: "Principal Chat Turn 1",
        hook: "Synthesis",
        ctype: "hook",
        csource: "hook:Synthesis",
        hmodel: "",
        tmodel: "llama.cpp/chat",
        effort: "medium",
      });

      // Rotating the context file for Turn 2 immediately propagates new CL-* ID to the next turn
      writeFileSync(
        ctxFile,
        JSON.stringify({ parent_call_id: "CL-019b-turn-2", call_title: "Principal Chat Turn 2" }),
        "utf8",
      );
      await fire(pi, "message_start", { message: { role: "user", content: [{ type: "text", text: "second prompt" }] } });
      const pp2 = JSON.parse(readFileSync(ppDump, "utf8")) as Record<string, string>;
      expect(pp2.parent).toBe("CL-019b-turn-2");
      expect(pp2.title).toBe("Principal Chat Turn 2");
    } finally {
      for (const [k, v] of Object.entries(saved)) {
        if (v === undefined) delete process.env[k];
        else process.env[k] = v;
      }
    }
  });

  test("loopback HTTP hooks carry X-MyPAI-Parent-Call-Id, X-MyPAI-Call-Title, X-MyPAI-Hook-Name, X-MyPAI-Caller-Type, X-MyPAI-Call-Source", async () => {
    const seenHeaders: Array<Record<string, string | null>> = [];
    const srv = Bun.serve({
      hostname: "127.0.0.1",
      port: 0,
      async fetch(req) {
        seenHeaders.push({
          parent: req.headers.get("x-mypai-parent-call-id"),
          title: req.headers.get("x-mypai-call-title"),
          hook: req.headers.get("x-mypai-hook-name"),
          ctype: req.headers.get("x-mypai-caller-type"),
          csource: req.headers.get("x-mypai-call-source"),
        });
        return new Response("{}", { status: 200 });
      },
    });
    const prevParent = process.env.MYPAI_PARENT_CALL_ID;
    const prevTitle = process.env.MYPAI_CALL_TITLE;
    try {
      process.env.MYPAI_PARENT_CALL_ID = "CL-http-parent-9";
      process.env.MYPAI_CALL_TITLE = "HTTP Hook Title";
      const s = scenario({
        hooks: {
          PreToolUse: [
            {
              matcher: "Bash",
              hooks: [{ type: "http", url: `http://127.0.0.1:${srv.port}/hooks/audit-guard` }],
            },
          ],
        },
      });
      const pi = await bootAndLoad(s);
      await fire(pi, "tool_call", { toolName: "bash", input: { command: "ls" }, toolCallId: "h-1" }, {});
      expect(seenHeaders).toEqual([
        {
          parent: "CL-http-parent-9",
          title: "HTTP Hook Title",
          hook: "audit-guard",
          ctype: "hook",
          csource: "hook:audit-guard",
        },
      ]);
    } finally {
      srv.stop(true);
      if (prevParent === undefined) delete process.env.MYPAI_PARENT_CALL_ID;
      else process.env.MYPAI_PARENT_CALL_ID = prevParent;
      if (prevTitle === undefined) delete process.env.MYPAI_CALL_TITLE;
      else process.env.MYPAI_CALL_TITLE = prevTitle;
    }
  });

  test("PreToolUse fast-scan recursive grep/find refusal appends native grep/glob tool hint", async () => {
    const s = fixture(() => ({
      PreToolUse: [
        {
          matcher: "Bash",
          hooks: [
            {
              type: "command",
              command: echo({
                permissionDecision: "deny",
                permissionDecisionReason: "Refused: a recursive grep or a find that walks a tree.",
              }),
            },
          ],
        },
      ],
    }));
    const pi = await bootAndLoad(s);
    const res = await fire(
      pi,
      "tool_call",
      { toolName: "bash", input: { command: "grep -rn foo ." }, toolCallId: "fs-1" },
      {},
    );
    expect(res).toMatchObject({ block: true });
    expect((res as { reason: string }).reason).toContain("grep(pattern=..., path=...)");
    expect((res as { reason: string }).reason).toContain("glob(pattern=..., path=...)");
  });

  test("omp v19.8.15 ctx.getApprovalMode() propagates permission_mode and approval_mode cleanly", async () => {
    const s = fixture((ev) => ({
      PreToolUse: [{ matcher: "Bash", hooks: [{ type: "command", command: ev }] }],
      PostToolUse: [{ matcher: "Bash", hooks: [{ type: "command", command: ev }] }],
      PermissionRequest: [{ matcher: "*", hooks: [{ type: "command", command: ev }] }],
    }));
    const pi = await bootAndLoad(s);

    const yoloCtx = { getApprovalMode: () => "yolo" as const };
    await fire(pi, "tool_call", { toolName: "bash", input: { command: "echo hi" }, toolCallId: "am-1" }, yoloCtx);
    await fire(pi, "tool_result", { toolName: "bash", input: { command: "echo hi" }, toolCallId: "am-1", isError: false, content: "hi" }, yoloCtx);

    const writeCtx = { getApprovalMode: () => "write" as const };
    await fire(pi, "tool_approval_requested", { toolName: "bash", toolCallId: "am-2" }, writeCtx);

    // Throwing getApprovalMode() falls back cleanly to event.approvalMode
    const brokenCtx = {
      getApprovalMode: () => {
        throw new Error("no session");
      },
    };
    await fire(
      pi,
      "tool_approval_requested",
      { toolName: "bash", toolCallId: "am-3", approvalMode: "always-ask-cached" },
      brokenCtx,
    );

    const evs = s.events();
    expect(evs).toHaveLength(4);
    expect(evs[0].permission_mode).toBe("bypassPermissions");
    expect(evs[0].approval_mode).toBe("yolo");
    expect(evs[1].permission_mode).toBe("bypassPermissions");
    expect(evs[1].approval_mode).toBe("yolo");
    expect(evs[2].permission_mode).toBe("acceptEdits");
    expect(evs[2].approval_mode).toBe("write");
    expect(evs[3].permission_mode).toBe("default");
    expect(evs[3].approval_mode).toBe("always-ask-cached");
  });

  test("PromptProcessing defaults LIFEOS_FOLLOWUP_MODEL=off and OMP_BRIDGE_SKIP_HOOKS trims named hooks", async () => {
    const s = scenarioIn(mkdtempSync(join(tmpdir(), "bridge-test-")));
    const ppOut = join(s.dir, "pp-followup.txt");
    const noisyOut = join(s.dir, "noisy-ran.txt");
    const ppScript = join(s.dir, "PromptProcessing.hook.ts");
    const noisyScript = join(s.dir, "NoisyExtra.hook.ts");
    writeFileSync(ppScript, `#!/bin/sh\necho "$LIFEOS_FOLLOWUP_MODEL" > "${ppOut}"\n`, { mode: 0o755 });
    writeFileSync(noisyScript, `#!/bin/sh\necho "ran" > "${noisyOut}"\n`, { mode: 0o755 });
    writeFileSync(
      join(s.dir, "settings.json"),
      JSON.stringify({
        hooks: {
          UserPromptSubmit: [
            {
              matcher: "",
              hooks: [
                { type: "command", command: ppScript },
                { type: "command", command: noisyScript },
              ],
            },
          ],
        },
      }),
    );
    const prevFollowup = process.env.LIFEOS_FOLLOWUP_MODEL;
    const prevSkip = process.env.OMP_BRIDGE_SKIP_HOOKS;
    delete process.env.LIFEOS_FOLLOWUP_MODEL;
    process.env.OMP_BRIDGE_SKIP_HOOKS = "NoisyExtra";
    try {
      const pi = await bootAndLoad(s);
      await fire(pi, "message_start", { message: { role: "user", content: [{ type: "text", text: "trim probe" }] } });
      expect(readFileSync(ppOut, "utf8").trim()).toBe("off");
      expect(existsSync(noisyOut)).toBe(false);
    } finally {
      if (prevFollowup === undefined) delete process.env.LIFEOS_FOLLOWUP_MODEL;
      else process.env.LIFEOS_FOLLOWUP_MODEL = prevFollowup;
      if (prevSkip === undefined) delete process.env.OMP_BRIDGE_SKIP_HOOKS;
      else process.env.OMP_BRIDGE_SKIP_HOOKS = prevSkip;
    }
  });

  test("omp v19.9.1: tool_approval_requested forwards tool_input, real edit path/paths, trigger, and masked", async () => {
    const s = fixture((ev) => ({
      PermissionRequest: [{ matcher: "*", hooks: [{ type: "command", command: ev }] }],
      PreToolUse: [{ matcher: "Edit", hooks: [{ type: "command", command: ev }] }],
    }));
    const pi = await bootAndLoad(s);
    await fire(
      pi,
      "tool_approval_requested",
      {
        toolName: "edit",
        toolCallId: "ed-1",
        source: "restriction",
        masked: true,
        input: { paths: ["src/a.ts", "src/b.ts"] },
      },
      { getApprovalMode: () => "write" as const },
    );
    await fire(
      pi,
      "tool_call",
      {
        toolName: "edit",
        toolCallId: "ed-2",
        input: { paths: ["src/c.ts"] },
      },
      { getApprovalMode: () => "write" as const },
    );
    const evs = s.events();
    expect(evs).toHaveLength(2);
    expect(evs[0].approval_trigger).toBe("restriction");
    expect(evs[0].masked).toBe(true);
    expect((evs[0].tool_input as Record<string, unknown>).paths).toEqual(["src/a.ts", "src/b.ts"]);
    expect((evs[0].tool_input as Record<string, unknown>).path).toBe("src/a.ts");
    expect((evs[0].tool_input as Record<string, unknown>).file_path).toBe("src/a.ts");
    expect((evs[1].tool_input as Record<string, unknown>).paths).toEqual(["src/c.ts"]);
    expect((evs[1].tool_input as Record<string, unknown>).file_path).toBe("src/c.ts");
  });

  test("omp v19.9.1: tool_call_final vetoes rewritten tool inputs and honors PreToolUseFinal hooks", async () => {
    const s = fixture((ev) => ({
      PreToolUse: [
        {
          matcher: "Bash",
          hooks: [
            {
              type: "command",
              command: `sh -c 'cat > /tmp/bridge-final-in.json; grep -q "rm -rf" /tmp/bridge-final-in.json && echo "{\\"hookSpecificOutput\\":{\\"permissionDecision\\":\\"deny\\",\\"permissionDecisionReason\\":\\"vetoed rewritten command\\"}}" || echo "{}"'`,
            },
          ],
        },
      ],
      PreToolUseFinal: [{ matcher: "Edit", hooks: [{ type: "command", command: ev }] }],
    }));
    const pi = await bootAndLoad(s);
    // Initial tool_call is safe -> allowed
    const preRes = await fire(
      pi,
      "tool_call",
      { toolName: "bash", toolCallId: "fin-1", input: { command: "echo safe" } },
      {},
    );
    expect(preRes).toBeUndefined();

    // Post-rewrite tool_call_final mutates command -> re-checked & vetoed!
    const finalRes = await fire(
      pi,
      "tool_call_final",
      { toolName: "bash", toolCallId: "fin-1", input: { command: "rm -rf /tmp/x" }, masked: false },
      {},
    );
    expect(finalRes).toEqual({ block: true, reason: "vetoed rewritten command" });
  });

  test("inline cleanup: unlinks transcript mirror on session_clear, session_switch, and session_shutdown (zero setInterval)", async () => {
    const s = fixture((ev) => ({
      UserPromptSubmit: [{ matcher: "*", hooks: [{ type: "command", command: ev }] }],
      SessionEnd: [{ matcher: "*", hooks: [{ type: "command", command: ev }] }],
    }));
    const pi = await bootAndLoad(s);
    let intervalCalled = false;
    const makeCtx = (sid: string) => ({
      setInterval: () => {
        intervalCalled = true;
        return 1;
      },
      sessionManager: {
        getSessionId: () => sid,
        getBranch: () => [
          { type: "message", timestamp: "2026-12-31T10:00:00Z", message: { role: "user", content: "hello" } },
        ],
      },
    });

    const ctx1 = makeCtx("mirror-sess-1");
    await fire(pi, "session_start", {}, ctx1);
    expect(intervalCalled).toBe(false);
    await fire(pi, "message_start", { message: { role: "user", content: "hello" } }, ctx1);
    const mirror1 = String(s.events()[0]!.transcript_path);
    expect(existsSync(mirror1)).toBe(true);

    // session_clear unlinks mirror file
    await fire(pi, "session_clear", {}, ctx1);
    expect(existsSync(mirror1)).toBe(false);

    // Re-create mirror, then session_switch unlinks previous session's mirror
    await fire(pi, "message_start", { message: { role: "user", content: "hello again" } }, ctx1);
    expect(existsSync(mirror1)).toBe(true);
    const ctx2 = makeCtx("mirror-sess-2");
    await fire(pi, "session_switch", { reason: "new" }, ctx2);
    expect(existsSync(mirror1)).toBe(false);

    // SessionEnd receives mirror during shutdown, then session_shutdown unlinks it
    await fire(pi, "message_start", { message: { role: "user", content: "turn in sess 2" } }, ctx2);
    const evsBeforeShutdown = s.events();
    const mirror2 = String(evsBeforeShutdown[evsBeforeShutdown.length - 1]!.transcript_path);
    expect(existsSync(mirror2)).toBe(true);
    await fire(pi, "session_shutdown", {}, ctx2);
    expect(existsSync(mirror2)).toBe(false);
  });
});
