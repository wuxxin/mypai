import { describe, expect, test } from "bun:test";
import {
  cronPeriodMinutes,
  hasWorkflowRunTransition,
  lateSeverity,
  liveDaguLifeosWorkflows,
  liveMypaiServiceExits,
  liveMypaiServices,
  workflowRunOccurrence,
  type DaguDagItem,
} from "../../../src/omp-lifeos-overlay/LIFEOS/VIGIL/adapters/lib/MyPaiAdapters.ts";
import {
  DAGU_READ_ONLY_REASON,
  applyDaguLiveState,
  daguActivityRows,
  daguReadOnlyRefusal,
  fetchDaguLifeosSnapshot,
  mergeDaguInventory,
  parseDaguSchedule,
  projectDaguDagToRecord,
  type InventoryLike,
} from "../../../src/omp-lifeos-overlay/LIFEOS/PULSE/modules/lib/DaguWorkflows.ts";

const SAMPLE_SERVICES = [
  {
    id: "mypai-gateway.service",
    description: "MyPAI Principal Gateway",
    load_state: "loaded",
    active_state: "active",
    sub_state: "running",
    slice: "mypai-core.slice",
  },
  {
    id: "mypai-pulse.service",
    description: "LifeOS Pulse Daemon",
    load_state: "loaded",
    active_state: "activating",
    sub_state: "start",
    slice: "mypai-core.slice",
  },
  {
    id: "mypai-dagu.service",
    description: "Dagu Workflow Scheduler",
    load_state: "loaded",
    active_state: "failed",
    sub_state: "failed",
    slice: "mypai-workflows.slice",
  },
  {
    id: "mypai-optional.service",
    description: "Not Loaded Unit",
    load_state: "not-found",
    active_state: "inactive",
    sub_state: "dead",
    slice: null,
  },
];

const NOW = new Date("2026-12-22T12:00:00Z");

const SAMPLE_DAGS: DaguDagItem[] = [
  {
    fileName: "lifeos-morning-brief.yaml",
    suspended: false,
    dag: {
      name: "lifeos-morning-brief",
      description: "Generate morning briefing",
      schedule: [{ expression: "CRON_TZ=Europe/Vienna 0 8 * * *" }],
    },
    latestDAGRun: {
      dagRunId: "run-001",
      statusLabel: "succeeded",
      startedAt: "2026-12-22T07:00:00Z",
      finishedAt: "2026-12-22T07:01:30Z",
    },
  },
  {
    fileName: "lifeos-heartbeat.yaml",
    suspended: false,
    dag: {
      name: "lifeos-heartbeat",
      description: "Every 15m health sweep",
      schedule: [{ expression: "*/15 * * * *" }],
    },
    latestDAGRun: {
      dagRunId: "run-002",
      statusLabel: "failed",
      startedAt: "2026-12-22T10:00:00Z",
      finishedAt: "2026-12-22T10:00:10Z", // 2h ago = 8 periods (> 6 -> high)
    },
  },
  {
    fileName: "lifeos-paused-job.yaml",
    suspended: true,
    dag: {
      name: "lifeos-paused-job",
      description: "Paused nightly sync",
      schedule: [{ expression: "0 2 * * *" }],
    },
    latestDAGRun: {
      dagRunId: "run-003",
      statusLabel: "aborted",
      startedAt: "2026-12-10T02:00:00Z",
      finishedAt: "2026-12-10T02:05:00Z",
    },
  },
  {
    fileName: "lifeos-active-sync.yaml",
    suspended: false,
    dag: {
      name: "lifeos-active-sync",
      description: "Active running workflow",
      schedule: [{ expression: "0 * * * *" }],
    },
    latestDAGRun: {
      dagRunId: "run-004",
      statusLabel: "running",
      startedAt: "2026-12-22T11:59:00Z",
    },
  },
  {
    fileName: "lifeos-manual-audit.yaml",
    suspended: false,
    dag: {
      name: "lifeos-manual-audit",
      description: "On-demand audit DAG",
      schedule: [],
    },
    latestDAGRun: null,
  },
];

describe("Vigil MyPaiAdapters (services, services_exit, workflows)", () => {
  test("liveMypaiServices and liveMypaiServiceExits map /v1/mypai with Bearer auth", async () => {
    const gwToken = "test-gw-bearer-token";
    let capturedAuth: string | null = null as string | null;
    const server = Bun.serve({
      port: 0,
      fetch(req) {
        capturedAuth = req.headers.get("authorization");
        const url = new URL(req.url);
        if (url.pathname === "/v1/mypai") {
          return Response.json({ ok: true, services: SAMPLE_SERVICES });
        }
        return new Response("not found", { status: 404 });
      },
    });

    try {
      const env = {
        PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${server.port}`,
        MYPAI_GATEWAY_TOKEN: gwToken,
      };

      const svcSnap = await liveMypaiServices({ env, now: NOW });
      expect(capturedAuth).toBe(`Bearer ${gwToken}`);
      expect(svcSnap.at).toBe(NOW.toISOString());
      expect(svcSnap.expected.map((e) => e.label)).toEqual([
        "mypai-gateway.service",
        "mypai-pulse.service",
        "mypai-dagu.service",
      ]);
      expect(svcSnap.expected[0]).toEqual({
        label: "mypai-gateway.service",
        title: "mypai-gateway",
        purpose: "MyPAI Principal Gateway",
        category: "mypai-core.slice",
        optIn: false,
      });
      expect(svcSnap.loaded).toEqual(["mypai-gateway.service", "mypai-pulse.service"]);

      const exitSnap = await liveMypaiServiceExits({ env, now: NOW });
      expect(exitSnap.jobs["mypai-gateway"]).toEqual({
        pid: true,
        status: 0,
        title: "mypai-gateway",
        purpose: "MyPAI Principal Gateway",
      });
      expect(exitSnap.jobs["mypai-pulse"]?.pid).toBe(true);
      expect(exitSnap.jobs["mypai-dagu"]).toEqual({
        pid: false,
        status: 1,
        title: "mypai-dagu",
        purpose: "Dagu Workflow Scheduler",
      });
    } finally {
      server.stop(true);
    }
  });

  test("liveDaguLifeosWorkflows maps statusLabel, suspended, and late severity", async () => {
    const gwToken = "test-gw-token";
    let capturedQuery = "";
    const server = Bun.serve({
      port: 0,
      fetch(req) {
        const url = new URL(req.url);
        if (url.pathname === "/v1/workflows/dags") {
          capturedQuery = url.search;
          return Response.json({ ok: true, prefix: "lifeos-", count: SAMPLE_DAGS.length, dags: SAMPLE_DAGS });
        }
        return new Response("not found", { status: 404 });
      },
    });

    try {
      const env = {
        PRINCIPAL_GATEWAY_URL: `http://127.0.0.1:${server.port}`,
        MYPAI_GATEWAY_TOKEN: gwToken,
      };
      const snap = await liveDaguLifeosWorkflows({ env, now: NOW });
      expect(capturedQuery).toBe("?prefix=lifeos-");

      expect(snap["lifeos-morning-brief"]).toEqual({
        status: "succeeded",
        at: "2026-12-22T07:01:30Z",
        runs: 1,
        runId: "run-001",
      });
      expect(snap["lifeos-heartbeat"]).toEqual({
        status: "failed",
        at: "2026-12-22T10:00:10Z",
        runs: 1,
        runId: "run-002",
        late: "high",
      });
      // Suspended DAG must never be marked late even with old finishedAt.
      expect(snap["lifeos-paused-job"]).toEqual({
        status: "failed",
        at: "2026-12-10T02:05:00Z",
        runs: 1,
        runId: "run-003",
      });
      expect(snap["lifeos-active-sync"]).toEqual({
        status: "running",
        at: "2026-12-22T11:59:00Z",
        runs: 1,
        runId: "run-004",
      });
      expect(snap["lifeos-manual-audit"]).toEqual({
        status: "succeeded",
        at: "",
        runs: 0,
      });
    } finally {
      server.stop(true);
    }
  });

  test("cronPeriodMinutes and lateSeverity cover standard schedules", () => {
    expect(cronPeriodMinutes([{ expression: "*/15 * * * *" }])).toBe(15);
    expect(cronPeriodMinutes("0 */2 * * *")).toBe(120);
    expect(cronPeriodMinutes("0,30 * * * *")).toBe(30);
    expect(cronPeriodMinutes("0 8 * * *")).toBe(1440);
    expect(cronPeriodMinutes("0 9 * * 1")).toBe(10080);
    expect(cronPeriodMinutes("@hourly")).toBe(60);
    expect(cronPeriodMinutes([])).toBeNull();

    // 15m period: 2*15+15 = 45m threshold -> 50m is medium, 100m (> 6*15=90m) is high.
    expect(lateSeverity(15, "2026-12-22T11:30:00Z", NOW)).toBeNull();
    expect(lateSeverity(15, "2026-12-22T11:05:00Z", NOW)).toBe("medium");
    expect(lateSeverity(15, "2026-12-22T10:15:00Z", NOW)).toBe("high");
  });
});

describe("Pulse Workflows v2 DaguWorkflows read-only projection", () => {
  test("projectDaguDagToRecord projects Dagu DAGs into valid WorkflowRecords", () => {
    const rec = projectDaguDagToRecord(SAMPLE_DAGS[0]!);
    expect(rec).not.toBeNull();
    expect(rec!.id).toBe("dagu:lifeos-morning-brief");
    expect(rec!.runtime).toBe("workflow");
    expect(rec!.name).toBe("lifeos-morning-brief");
    expect(rec!.title).toBe("LifeOS Morning Brief");
    expect(rec!.group).toBe("dagu-lifeos");
    expect(rec!.enabled).toBe(true);
    expect(rec!.declared).toBe(true);
    expect(rec!.installed).toBe("loaded");
    expect(rec!.paused).toBe(false);
    expect(rec!.trigger).toEqual({
      kind: "schedule",
      expr: "0 8 * * *",
      display: "daily 08:00",
      periodMinutes: 1440,
    });
    expect(rec!.evidence).toEqual({
      kind: "run-log",
      lastRunAt: "2026-12-22T07:01:30Z",
      lastStatus: "ok",
      source: "~/.config/dagu/dags/lifeos-morning-brief.yaml",
      runs: 1,
    });
    expect(rec!.card.purpose).toBe("Generate morning briefing");
    expect(rec!.definedIn).toBe("~/.config/dagu/dags/lifeos-morning-brief.yaml");
    expect(rec!.linked).toEqual([]);

    const paused = projectDaguDagToRecord(SAMPLE_DAGS[2]!);
    expect(paused!.enabled).toBe(false);
    expect(paused!.paused).toBe(true);
    expect(paused!.installed).toBe("on-disk");
    expect(paused!.evidence.lastStatus).toBe("error");

    const manual = projectDaguDagToRecord(SAMPLE_DAGS[4]!);
    expect(manual!.trigger).toEqual({
      kind: "on-demand",
      expr: null,
      display: "on demand",
      periodMinutes: null,
    });
    expect(manual!.evidence.runs).toBe(0);
    expect(manual!.evidence.lastRunAt).toBeNull();
  });

  test("parseDaguSchedule formats common cron patterns", () => {
    expect(parseDaguSchedule("*/10 * * * *")).toEqual({
      kind: "schedule",
      expr: "*/10 * * * *",
      display: "every 10m",
      periodMinutes: 10,
    });
    expect(parseDaguSchedule("0 9 * * 1")).toEqual({
      kind: "schedule",
      expr: "0 9 * * 1",
      display: "weekly Mon 09:00",
      periodMinutes: 10080,
    });
  });

  test("fetchDaguLifeosSnapshot fetches via Gateway and falls back cleanly when unreachable", async () => {
    // Missing token -> graceful empty fallback.
    expect(await fetchDaguLifeosSnapshot({ env: {} })).toEqual({ items: [], records: [] });

    // Unreachable Gateway -> graceful empty fallback.
    expect(
      await fetchDaguLifeosSnapshot({
        env: { PRINCIPAL_GATEWAY_URL: "http://127.0.0.1:1", MYPAI_GATEWAY_TOKEN: "tok" },
        fetchImpl: (async () => {
          throw new Error("ECONNREFUSED");
        }) as unknown as typeof fetch,
      }),
    ).toEqual({ items: [], records: [] });

    // Reachable Gateway -> returns projected records.
    const snap = await fetchDaguLifeosSnapshot({
      env: { PRINCIPAL_GATEWAY_URL: "http://127.0.0.1:22085", MYPAI_GATEWAY_TOKEN: "tok" },
      fetchImpl: (async () =>
        Response.json({ ok: true, dags: SAMPLE_DAGS })) as unknown as typeof fetch,
    });
    expect(snap.records.length).toBe(5);
    expect(snap.records.map((r) => r.id)).toContain("dagu:lifeos-morning-brief");
  });

  test("mergeDaguInventory recomputes summary counts and strips stale launchd error on Linux", () => {
    const base: InventoryLike = {
      generatedAt: NOW.toISOString(),
      records: [
        {
          id: "pulse-cron:cost-aggregation",
          runtime: "pulse-cron",
          name: "cost-aggregation",
          title: "Cost Aggregation",
          enabled: true,
          trigger: { kind: "schedule", periodMinutes: 15 },
          evidence: { lastRunAt: "2026-12-22T11:55:00Z", lastStatus: "ok" },
        },
      ],
      findings: [],
      sops: [],
      errors: [
        { source: "launchd", message: "Live launchd state is macOS-only." },
        { source: "other", message: "keep me" },
      ],
      summary: {
        total: 1,
        byRuntime: { "pulse-cron": 1, workflow: 0, skill: 0 },
        scheduled: 1,
        onDemand: 0,
        healthy: 1,
        attention: 0,
      },
    };

    const daguRecords = SAMPLE_DAGS.map(projectDaguDagToRecord).filter((r): r is NonNullable<typeof r> => r !== null);
    const merged = mergeDaguInventory(base, daguRecords, { platform: "linux", now: NOW });

    expect(merged.summary.total).toBe(6);
    expect(merged.summary.byRuntime.workflow).toBe(5);
    expect(merged.summary.byRuntime["pulse-cron"]).toBe(1);
    // Scheduled & enabled: pulse-cron (1) + morning-brief + heartbeat + active-sync = 4 (paused is disabled, manual is on-demand).
    expect(merged.summary.scheduled).toBe(4);
    expect(merged.summary.onDemand).toBe(1);
    // heartbeat has both late (high) and failing (high) -> 1 afflicted scheduled record -> 3 healthy.
    expect(merged.summary.healthy).toBe(3);
    expect(merged.summary.attention).toBe(2);
    // Stale launchd error stripped on Linux while other errors remain.
    expect(merged.errors).toEqual([{ source: "other", message: "keep me" }]);
  });

  test("daguActivityRows, applyDaguLiveState, and daguReadOnlyRefusal enforce read-only contract", async () => {
    const rows = daguActivityRows(SAMPLE_DAGS);
    expect(rows.length).toBe(4); // manual-audit has null latestDAGRun
    const morning = rows.find((r) => r.recordId === "dagu:lifeos-morning-brief");
    expect(morning?.status).toBe("ok");
    expect(morning?.durationMs).toBe(90_000);
    expect(morning?.runId).toBe("run-001");
    expect(rows.find((r) => r.recordId === "dagu:lifeos-active-sync")?.status).toBe("running");

    const daguRecords = SAMPLE_DAGS.map(projectDaguDagToRecord).filter((r): r is NonNullable<typeof r> => r !== null);
    const live = applyDaguLiveState(
      {
        runnable: {
          "pulse-cron:foo": { allowed: false, reason: "pulse cron" },
        } as Record<string, { allowed: true; label: string } | { allowed: false; reason: string }>,
      },
      daguRecords,
    );
    expect(live.runnable["dagu:lifeos-morning-brief"]).toEqual({
      allowed: false,
      reason: DAGU_READ_ONLY_REASON,
    });

    // Write routes targeting dagu:* or lifeos-* (incl. case-insensitive & after:) are refused with HTTP 403.
    for (const payload of [
      { id: "dagu:lifeos-morning-brief" },
      { name: "lifeos-heartbeat" },
      { name: "LIFEOS-HEARTBEAT" },
      { workflow: "lifeos-morning-brief", input: {} },
      { upstream: "lifeos-a", downstream: "other" },
      { name: "my-new-wf", template: "after-chain", after: "lifeos-cost-aggregation" },
    ]) {
      const res = daguReadOnlyRefusal(payload);
      expect(res?.status).toBe(403);
      const body = (await res?.json()) as { ok: boolean; reason: string };
      expect(body.ok).toBe(false);
      expect(body.reason).toContain("Dagu");
    }

    // Non-Dagu workflow writes pass through (null).
    expect(daguReadOnlyRefusal({ name: "my-custom-workflow" })).toBeNull();
    expect(daguReadOnlyRefusal({ id: "systemd:com.lifeos.pulse" })).toBeNull();
  });

  test("security & diff regressions: SSRF guard, cron weekday guard, services_exit label, and repeat Dagu failures", async () => {
    // 1. Non-loopback PRINCIPAL_GATEWAY_URL rejected fail-closed (no Bearer exfiltration).
    await expect(
      liveMypaiServices({
        env: { PRINCIPAL_GATEWAY_URL: "https://evil.example", MYPAI_GATEWAY_TOKEN: "secret" },
      }),
    ).rejects.toThrow("Refusing non-loopback");
    const emptySnap = await fetchDaguLifeosSnapshot({
      env: { PRINCIPAL_GATEWAY_URL: "http://169.254.169.254", MYPAI_GATEWAY_TOKEN: "secret" },
      fetchImpl: (() => { throw new Error("should not fetch non-loopback"); }) as unknown as typeof fetch,
    });
    expect(emptySnap.records).toEqual([]);

    // 2. Weekday-constrained minute-step cron does not falsely report 15m period.
    expect(cronPeriodMinutes("*/15 * * * 1-5")).toBeNull();
    expect(parseDaguSchedule("*/15 * * * 1-5").periodMinutes).toBeNull();

    // 3. services_exit strips .service so diff() hint never says .service.service.
    const exits = await liveMypaiServiceExits({
      env: { MYPAI_GATEWAY_TOKEN: "tok" },
      fetchImpl: (async () =>
        new Response(
          JSON.stringify({
            services: [
              { id: "mypai-gateway.service", load_state: "loaded", active_state: "failed", description: "Gateway" },
            ],
          }),
          { status: 200 },
        )) as unknown as typeof fetch,
    });
    expect(exits.jobs["mypai-gateway"]).toBeDefined();
    expect(exits.jobs["mypai-gateway.service"]).toBeUndefined();

    // 4. Vigil workflows transition helper detects post-initial Dagu failures via runId even when runs stays 1.
    const prevRow = { status: "succeeded", at: "2026-12-22T01:00:00Z", runs: 1, runId: "run-1" };
    const nextFail = { status: "failed", at: "2026-12-22T01:15:00Z", runs: 1, runId: "run-2" };
    const sameFail = { status: "failed", at: "2026-12-22T01:15:00Z", runs: 1, runId: "run-2" };
    const runningToFail = { status: "failed", at: "2026-12-22T01:16:00Z", runs: 1, runId: "run-3" };
    expect(hasWorkflowRunTransition(prevRow, nextFail)).toBe(true);
    expect(hasWorkflowRunTransition(nextFail, sameFail)).toBe(false);
    expect(hasWorkflowRunTransition({ status: "running", at: "2026-12-22T01:15:00Z", runs: 1, runId: "run-3" }, runningToFail)).toBe(true);
    expect(workflowRunOccurrence(nextFail)).toBe("run-2:failed");
  });
});
