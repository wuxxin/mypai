/** Workflows run ledger: one event per typed-workflow run batch, so `Vigil.ts list --source workflows` shows runs, and one event when a scheduled workflow has gone quiet (discussion 3081). Reads the ledger's evidence index (one scan of appended bytes), never the whole file. @version 0.0.2.0 */
import type { VigilEvent } from "../../REPLAY/lib/refuse"; import { clock, event, withCursor } from "./common";
import { existsSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { ledgerEvidence, type RunStatus, type WorkflowEvidence } from "../../WORKFLOWS/engine/ledger"; import { DEFINITION_SUFFIX, definitionsDir, ledgerPath } from "../../WORKFLOWS/engine/paths";
import { loadDefinitionFile } from "../../WORKFLOWS/engine/format"; import { isPaused, triggerOf } from "../../WORKFLOWS/sources/v2"; import { lateSeverity } from "../../WORKFLOWS/sources/shared"; import { hasGatewayToken, hasWorkflowRunTransition, liveDaguLifeosWorkflows, workflowRunOccurrence } from "./lib/MyPaiAdapters";
export type Snapshot = Record<string, { status: RunStatus | "running"; at: string; runs: number; runId?: string; late?: "medium" | "high" }>;
const look = "Look: bun LIFEOS/WORKFLOWS/workflow.ts runs";
/** A workflow with more runs than the cursor remembers gets one event for the newest run; how many runs it covers is in the summary. A failed or abandoned last run is medium; a batch whose newest run succeeded emits nothing. */
export function diff(prev: Snapshot | undefined, next: Snapshot): VigilEvent[] {
  return [...runEvents(prev, next), ...lateEvents(prev, next)];
}
/** One event when a scheduled workflow goes late and one more if it gets later still; a run in between (a new `at`) starts the story again. A late workflow is news on the first read too: its silence is the state, not a transition. */
function lateEvents(prev: Snapshot | undefined, next: Snapshot): VigilEvent[] {
  return Object.entries(next).flatMap(([name, row]) => {
    if (!row.late || (prev?.[name]?.late === row.late && prev[name]!.at === row.at)) return [];
    const detail = `Its last run finished ${clock(row.at)} and its schedule says it should have run again by now. ${look} ${name}`;
    return [event("workflows", name, `late-${row.late}`, row.late, `${name} has stopped running on time`, detail, "infra", null, row.at)];
  });
}
function runEvents(prev: Snapshot | undefined, next: Snapshot): VigilEvent[] {
  if (!prev) return [];
  return Object.entries(next).flatMap(([name, row]) => {
    const was = prev[name], added = row.runs - (was?.runs ?? 0);
    // Successful runs already appear in the workflow ledger. Report batches whose newest run needs attention.
    if (!hasWorkflowRunTransition(was, row) || row.status === "succeeded" || row.status === "running") return [];
    const bad = true, occurrence = workflowRunOccurrence(row);
    const count = added > 0 ? added : 1;
    const batch = count === 1 ? "1 new run" : `${count} new runs`;
    const detail = `${batch} since the last read; ${row.runs} in the ledger. Newest finished ${clock(row.at)} with status ${row.status}${was ? `; the run before it was ${was.status}` : "; first run on record"}. ${look} ${name}`;
    return [event("workflows", name, bad ? row.status : "succeeded", bad ? "medium" : "info", bad ? `${name} run ${row.status}` : `${name} ran`, detail, "infra", null, occurrence)];
  });
}
/** Each enabled, scheduled definition that has run before and is past its period, by name. Inventory's `late` rule, over the definitions alone: no launchd, no systemd, no card. */
export function lateWorkflows(defsDir: string, by: ReadonlyMap<string, WorkflowEvidence>, now: Date): Map<string, "medium" | "high"> {
  const late = new Map<string, "medium" | "high">();
  if (!existsSync(defsDir)) return late;
  for (const file of readdirSync(defsDir).filter((f) => f.endsWith(DEFINITION_SUFFIX))) {
    try {
      const { def } = loadDefinitionFile(join(defsDir, file)), seen = by.get(def.name), trigger = triggerOf(def);
      const severity = trigger.kind === "schedule" && !isPaused(def) ? lateSeverity(trigger.periodMinutes, seen?.last_finished_at, now) : null;
      if (severity) late.set(def.name, severity);
    } catch { /* a definition that does not load is the validator's to report; it has no schedule to miss */ }
  }
  return late;
}
export async function live(): Promise<Snapshot> {
  const { by } = ledgerEvidence(ledgerPath()), late = lateWorkflows(definitionsDir(), by, new Date());
  const local: Snapshot = Object.fromEntries([...by].map(([name, e]) => [name, { status: e.last_status, at: e.last_finished_at, runs: e.runs, ...(late.has(name) ? { late: late.get(name)! } : {}) }]));
  return hasGatewayToken() ? { ...local, ...(await liveDaguLifeosWorkflows()) } : local;
}
export const read = () => withCursor("workflows", live, diff);
