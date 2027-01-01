import { describe, expect, test } from "bun:test";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@oh-my-pi/pi-coding-agent";
import {
  createSkillCatalogExtension,
  loadHotSkills,
  parseHotSkillsFromYaml,
  resolveConfigPaths,
  searchSkills,
  tokenizeIdentifier,
  type SkillEntry,
  type SkillMatch,
} from "../../../src/omp-extensions/SkillCatalogExtension.ts";

type Handler = (event: unknown, ctx: ExtensionContext) => Promise<unknown> | unknown;

interface RegisteredToolRecord {
  name: string;
  label: string;
  description: string;
  parameters: unknown;
  approval?: string;
  loadMode?: string;
  execute: (
    toolCallId: string,
    params: Record<string, unknown>,
    signal: AbortSignal | undefined,
    onUpdate: unknown,
    ctx: ExtensionContext,
  ) => Promise<{
    content: Array<{ type: "text"; text: string }>;
    details?: Record<string, unknown>;
  }>;
}

const SAMPLE_SKILLS: SkillEntry[] = [
  {
    name: "mypai",
    description:
      "Authoritative MCP-first operational guide to manage and use MyPAI across local omp, LifeOS, and cloud harnesses.",
    source: "shared",
  },
  {
    name: "sandbox-ctl",
    description: "Inspect active sandbox capabilities and operate cleanly inside sandbox-ctl v2 containers.",
    source: "shared",
  },
  {
    name: "German",
    description: "Write German that sounds human. Not formal, not robotic, not AI-generated.",
    source: "shared",
  },
  {
    name: "StateLog",
    description:
      "Log mood and state shorthand such as M+2 or e+2 cf+1, workouts, walks, and affirmations.",
    source: "lifeos",
  },
  {
    name: "BioFeedback",
    description:
      "Generalized Mind/Mood and WellTrack Body/Pain check-in tool. USE WHEN logging pain, headaches, or Schmerz Frei.",
    source: "lifeos",
  },
  {
    name: "geosphere",
    description:
      "Read-only Austria weather observations and forecasts. Use when checking Austrian weather, Vienna alerts, or air quality.",
    source: "shared",
  },
  {
    name: "archlinux-pkgbuild",
    description:
      "Use when creating or reviewing Arch Linux PKGBUILD files, preparing AUR submissions, or fixing namcap/FHS issues.",
    source: "shared",
  },
  {
    name: "NewLifeOSSkill",
    description: "Freshly added LifeOS workflow skill.",
    triggers: ["weekly review", "retrospective cadence"],
    source: "lifeos",
  },
];

function createMockHarness(
  skills: SkillEntry[],
  opts?: Parameters<typeof createSkillCatalogExtension>[0],
  withTypebox = true,
) {
  const handlers = new Map<string, Handler[]>();
  const tools = new Map<string, RegisteredToolRecord>();
  const hiddenCalls: string[] = [];
  const unhiddenCalls: string[] = [];
  const currentlyHidden = new Set<string>();

  const typebox = withTypebox
    ? {
        Type: {
          Object: (properties: Record<string, unknown>, options?: Record<string, unknown>) => ({
            kind: "typebox-object",
            properties,
            options,
          }),
          String: (options?: Record<string, unknown>) => ({ kind: "typebox-string", options }),
          Number: (options?: Record<string, unknown>) => ({ kind: "typebox-number", options }),
          Boolean: (options?: Record<string, unknown>) => ({ kind: "typebox-boolean", options }),
          Optional: (schema: unknown) => ({ kind: "typebox-optional", schema }),
        },
      }
    : undefined;

  const pi = {
    typebox,
    on(event: string, handler: Handler) {
      const list = handlers.get(event) ?? [];
      list.push(handler);
      handlers.set(event, list);
    },
    registerTool(tool: RegisteredToolRecord) {
      tools.set(tool.name, tool);
    },
  };

  createSkillCatalogExtension(opts)(pi as unknown as ExtensionAPI);

  const ctx = {
    cwd: "/tmp/test-project",
    ui: { notify: () => {} },
    get skills() {
      return skills;
    },
    async hideSkill(name: string) {
      hiddenCalls.push(name);
      currentlyHidden.add(name);
    },
    async unhideSkill(name: string) {
      unhiddenCalls.push(name);
      currentlyHidden.delete(name);
    },
  } as unknown as ExtensionContext;

  return {
    tools,
    hiddenCalls,
    unhiddenCalls,
    currentlyHidden,
    ctx,
    async fire(event: string, payload?: unknown) {
      for (const h of handlers.get(event) ?? []) {
        await h(payload ?? {}, ctx);
      }
    },
  };
}

describe("SkillCatalogExtension config parsing & repo SSOT", () => {
  test("parseHotSkillsFromYaml handles block sequences, flow arrays, empty lists, and missing keys", () => {
    expect(
      parseHotSkillsFromYaml(`
skills:
  customDirectories:
    - ~/.omp/skills
  hotSkills:
    - mypai
    - StateLog
    - MYPAI
`),
    ).toEqual(["mypai", "StateLog"]);

    expect(parseHotSkillsFromYaml("skills:\n  hotSkills: [mypai, German]\n")).toEqual([
      "mypai",
      "German",
    ]);
    expect(parseHotSkillsFromYaml("skills:\n  hotSkills: []\n")).toEqual([]);
    expect(parseHotSkillsFromYaml("skills:\n  enabled: true\n")).toBeUndefined();
    expect(parseHotSkillsFromYaml("modelRoles:\n  default: chat\n")).toBeUndefined();
    expect(parseHotSkillsFromYaml("")).toBeUndefined();
  });

  test("repo omp/agent/{config,lifeos-config}.yml both declare canonical skills.hotSkills", () => {
    const repoRoot = resolve(import.meta.dir, "../../..");
    const baseHot = loadHotSkills({ configPaths: [join(repoRoot, "omp/agent/config.yml")] });
    const lifeosHot = loadHotSkills({
      configPaths: [join(repoRoot, "omp/agent/lifeos-config.yml")],
    });

    for (const hot of [baseHot, lifeosHot]) {
      expect(hot).toBeDefined();
      const lower = new Set(hot!.map((s) => s.toLowerCase()));
      for (const required of [
        "mypai",
        "sandbox-ctl",
        "local-pim",
        "biofeedback",
        "chat-history-recall",
        "german",
        "review-work",
        "systematic-debugging",
        "system-prompts",
      ]) {
        expect(lower.has(required)).toBe(true);
      }
    }
  });

  test("loadHotSkills layers base config.yml -> --config overlays -> project .omp/config.yml", () => {
    const tmp = mkdtempSync(join(tmpdir(), "skill-catalog-"));
    try {
      const agentDir = join(tmp, "agent");
      const projDir = join(tmp, "project");
      mkdirSync(agentDir, { recursive: true });
      mkdirSync(join(projDir, ".omp"), { recursive: true });

      const basePath = join(agentDir, "config.yml");
      const overlayNoHot = join(agentDir, "principal-chat.yml");
      const lifeosOverlay = join(agentDir, "lifeos-config.yml");
      const projectCfg = join(projDir, ".omp", "config.yml");

      writeFileSync(basePath, "skills:\n  hotSkills:\n    - mypai\n    - German\n", "utf-8");
      writeFileSync(overlayNoHot, "advisor:\n  enabled: false\n", "utf-8");
      writeFileSync(
        lifeosOverlay,
        "skills:\n  hotSkills:\n    - StateLog\n    - BioFeedback\n",
        "utf-8",
      );

      // Overlay without hotSkills preserves base hotSkills
      const paths1 = resolveConfigPaths({
        agentDir,
        argv: ["omp", "--config", overlayNoHot],
        cwd: projDir,
      });
      expect(loadHotSkills({ configPaths: paths1 })).toEqual(["mypai", "German"]);

      // Overlay with hotSkills overrides base
      const paths2 = resolveConfigPaths({
        agentDir,
        argv: ["omp", `--config=${lifeosOverlay}`],
        cwd: projDir,
      });
      expect(loadHotSkills({ configPaths: paths2 })).toEqual(["StateLog", "BioFeedback"]);

      // Project .omp/config.yml overrides if it declares hotSkills: []
      writeFileSync(projectCfg, "skills:\n  hotSkills: []\n", "utf-8");
      expect(loadHotSkills({ configPaths: paths2 })).toEqual([]);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe("SkillCatalogExtension search & performance", () => {
  test("tokenizeIdentifier splits CamelCase, kebab-case, and snake_case", () => {
    expect(tokenizeIdentifier("BioFeedback")).toEqual(["bio", "feedback"]);
    expect(tokenizeIdentifier("archlinux-pkgbuild")).toEqual(["archlinux", "pkgbuild"]);
    expect(tokenizeIdentifier("chat_history_recall")).toEqual(["chat", "history", "recall"]);
  });

  test("searchSkills ranks name, description, and trigger phrase matches accurately", () => {
    const weather = searchSkills(SAMPLE_SKILLS, "Vienna weather");
    expect(weather[0]?.name).toBe("geosphere");
    expect(weather[0]?.handle).toBe("skill://geosphere");

    const pkg = searchSkills(SAMPLE_SKILLS, "AUR PKGBUILD namcap");
    expect(pkg[0]?.name).toBe("archlinux-pkgbuild");

    const pain = searchSkills(SAMPLE_SKILLS, "Schmerz Frei pain");
    expect(pain[0]?.name).toBe("BioFeedback");

    const trig = searchSkills(SAMPLE_SKILLS, "retrospective cadence");
    expect(trig[0]?.name).toBe("NewLifeOSSkill");
  });

  test("searchSkills runs in <2 ms across 250 loaded skills", () => {
    const manySkills: SkillEntry[] = [];
    for (let i = 0; i < 250; i += 1) {
      manySkills.push({
        name: `SkillCatalogItem${i}`,
        description: `Synthetic local skill number ${i}. Use when handling topic alpha-${i} or workflow beta.`,
        triggers: [`trigger-${i}`, "common-workflow"],
      });
    }
    // Warm up JIT once, then time hot execution
    searchSkills(manySkills, "alpha-199");
    const t0 = performance.now();
    const res = searchSkills(manySkills, "alpha-199", { limit: 8 });
    const elapsed = performance.now() - t0;

    expect(res[0]?.name).toBe("SkillCatalogItem199");
    expect(elapsed).toBeLessThan(2.0);
  });
});

describe("SkillCatalogExtension runtime lifecycle & find_skills tool", () => {
  test("hides all non-hotSkills on session_start (including newly added LifeOS skills, case-insensitive allowlist)", async () => {
    const harness = createMockHarness(SAMPLE_SKILLS, {
      hotSkills: ["mypai", "sandbox-ctl", "german", "StateLog", "BioFeedback"],
    });

    await harness.fire("session_start");

    // Hot skills stay visible (German matched case-insensitively against 'german')
    expect(harness.currentlyHidden.has("mypai")).toBe(false);
    expect(harness.currentlyHidden.has("sandbox-ctl")).toBe(false);
    expect(harness.currentlyHidden.has("German")).toBe(false);
    expect(harness.currentlyHidden.has("StateLog")).toBe(false);
    expect(harness.currentlyHidden.has("BioFeedback")).toBe(false);

    // Cold skills (and any newly added LifeOS skill) are hidden via exact skill.name
    expect(harness.currentlyHidden.has("geosphere")).toBe(true);
    expect(harness.currentlyHidden.has("archlinux-pkgbuild")).toBe(true);
    expect(harness.currentlyHidden.has("NewLifeOSSkill")).toBe(true);
    expect(harness.hiddenCalls).toEqual(["geosphere", "archlinux-pkgbuild", "NewLifeOSSkill"]);
  });

  test("does not hide skills when no config defines skills.hotSkills", async () => {
    const harness = createMockHarness(SAMPLE_SKILLS, {
      configPaths: ["/nonexistent/path/config.yml"],
    });

    await harness.fire("session_start");
    expect(harness.hiddenCalls).toEqual([]);
  });

  test("registers read-only essential find_skills tool returning skill:// handles and optional unhide_top", async () => {
    const harness = createMockHarness(SAMPLE_SKILLS, {
      hotSkills: ["mypai", "StateLog"],
    });
    await harness.fire("session_start");

    const tool = harness.tools.get("find_skills");
    expect(tool).toBeDefined();
    expect(tool!.approval).toBe("read");
    expect(tool!.loadMode).toBe("essential");

    // Default call: read-only, does not unhide
    const res1 = await tool!.execute(
      "call-1",
      { query: "Austrian weather Vienna", limit: 3 },
      undefined,
      undefined,
      harness.ctx,
    );
    expect(res1.content[0].text).toContain("skill://geosphere");
    expect(res1.content[0].text).toContain("[cold]");
    expect(harness.unhiddenCalls).toEqual([]);
    const matches1 = res1.details?.matches as SkillMatch[];
    expect(matches1[0]?.name).toBe("geosphere");
    expect(matches1[0]?.hidden).toBe(true);
    expect(res1.details?.unhidden).toBeNull();

    // Call with unhide_top: true unhides the top cold match
    const res2 = await tool!.execute(
      "call-2",
      { query: "Austrian weather Vienna", limit: 3, unhide_top: true },
      undefined,
      undefined,
      harness.ctx,
    );
    expect(harness.unhiddenCalls).toEqual(["geosphere"]);
    expect(harness.currentlyHidden.has("geosphere")).toBe(false);
    expect(res2.details?.unhidden).toBe("geosphere");
    expect(res2.content[0].text).toContain("Unhidden top match: geosphere");
  });

  test("falls back to plain JSON Schema parameters when pi.typebox is unavailable", () => {
    const harness = createMockHarness(SAMPLE_SKILLS, { hotSkills: ["mypai"] }, false);
    const tool = harness.tools.get("find_skills");
    expect(tool).toBeDefined();
    const params = tool!.parameters as Record<string, unknown>;
    expect(params.type).toBe("object");
    expect(params.required).toEqual(["query"]);
  });
});
