import { afterEach, describe, expect, test } from "bun:test";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import ephemeralStatus from "../../../src/omp-extensions/EphemeralStatus.ts";

type Handler = (event: unknown, ctx?: unknown) => Promise<unknown> | unknown;

const prevEphemeral = process.env.OMP_EPHEMERAL;

afterEach(() => {
  if (prevEphemeral === undefined) delete process.env.OMP_EPHEMERAL;
  else process.env.OMP_EPHEMERAL = prevEphemeral;
});

describe("EphemeralStatus", () => {
  test("applies badge on session_start and re-applies on session_switch when OMP_EPHEMERAL=1", async () => {
    process.env.OMP_EPHEMERAL = "1";
    const handlers = new Map<string, Handler[]>();
    const pi = {
      on(event: string, handler: Handler) {
        const list = handlers.get(event) ?? [];
        list.push(handler);
        handlers.set(event, list);
      },
    };
    ephemeralStatus(pi as unknown as ExtensionAPI);

    const statuses: Array<{ key: string; value: string }> = [];
    const sessionNames: Array<{ name: string; source?: string }> = [];
    const ctx = {
      sessionManager: {
        setSessionName: async (name: string, source?: string) => {
          sessionNames.push({ name, source });
        },
      },
      ui: {
        theme: { fg: (color: string, text: string) => `[${color}]${text}` },
        setStatus: (key: string, value: string) => {
          statuses.push({ key, value });
        },
      },
    };

    for (const h of handlers.get("session_start") ?? []) await h({}, ctx);
    for (const h of handlers.get("session_switch") ?? []) await h({ reason: "resume" }, ctx);

    expect(sessionNames).toEqual([{ name: "ephemeral", source: "user" }]);
    expect(statuses).toEqual([
      { key: "ephemeral", value: "[warning]priv ⚡ no-hist" },
      { key: "ephemeral", value: "[warning]priv ⚡ no-hist" },
    ]);
  });
});
