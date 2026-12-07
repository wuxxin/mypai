#!/usr/bin/env bun
/**
 * @version 1.0.0
 * Sweep.ts — the machine-side session-tree reaper for omp sessions: what the LifeOSHooks plugin's
 * TREE_MS poller did from inside a Claude Code session, run from outside every session instead.
 * Registered as the Pulse [[job]] `session-tree-sweep` (USER/CONFIG/PULSE.user.toml) every 2 minutes:
 * Vigil's running adapter reads only state files younger than FRESH_MS=120s, so the cadence is the contract.
 *
 *   bun LIFEOS/PULSE/SessionTree/Sweep.ts          sweep + reap, one JSON line per session out
 *   bun LIFEOS/PULSE/SessionTree/Sweep.ts --dry    no kills; state files still written
 *
 * WHAT: every session id visible in the process table (PI_SESSION_ID / CLAUDE_CODE_SESSION_ID env tag —
 * a session with no live tagged process has nothing running under it, so its absence is the correct answer)
 * gets `snapshot()`: scan, kill this session's orphaned work-shaped processes, write
 * MEMORY/STATE/session-tree/<id>.json. Then machine-wide: dead-session stragglers — work launchd/systemd
 * adopted after their session died — get reaped here. That is the slot com.lifeos.orphanreaper held on
 * its launchd clock; there is no launchd here (OrphanReaper.ts itself is macOS-shaped: lsof, pgrep -x claude).
 *
 * WHY NOT A HOOK: omp runs no plugin loop (the function-hooks module loads in Claude Code only), and the
 * process/agent state this needs is harness-internal — the omp job supervisor keeps it, /proc exposes it;
 * a scheduled consumer is the native shape. No agent feed exists on omp, so `agent-stopped` never selects:
 * by design (SessionTree SOURCES). Intended long-running services started from a session carry
 * LIFEOS_DETACH_OK=1 and are never selected.
 */
import { appendFileSync, mkdirSync, readdirSync, readFileSync } from "node:fs";
import { dirname } from "node:path";
import { buildTree, readProcs, reapTree, selfChain, snapshot } from "../../TOOLS/SessionTree";
import { lifeosPath } from "../../TOOLS/Paths";

const dry = process.argv.includes("--dry");
const procs = readProcs();
const sessions = [...new Set(procs.map((p) => p.session).filter((s): s is string => !!s))];

// One ledger row per run: the Pulse job's stdout goes to /dev/null (output="log"), and the caller's
// view of the process table is exactly what needs observing when a session's file stops refreshing.
// The env counters answer the one question a zero-tagged row leaves open: can this caller read
// /proc/<pid>/environ at all, does it contain the tag, and did the command-prefix join drop it?
const LEDGER = lifeosPath("MEMORY", "OBSERVABILITY", "session-tree-sweep.jsonl");
function envDiag() {
  let scanned = 0, unreadable = 0, withTag = 0;
  for (const n of readdirSync("/proc")) {
    if (!/^\d+$/.test(n)) continue;
    scanned++;
    try { const e = readFileSync(`/proc/${n}/environ`, "utf8"); if (/PI_SESSION_ID=|CLAUDE_CODE_SESSION_ID=/.test(e)) withTag++; } catch { unreadable++; }
  }
  return { scanned, unreadable, withTag };
}
try { mkdirSync(dirname(LEDGER), { recursive: true }); appendFileSync(LEDGER, JSON.stringify({ ts: new Date().toISOString(), procs: procs.length, tagged_sessions: sessions.map((s) => s.slice(0, 8)), env: envDiag(), dry }) + "\n"); } catch (e) { console.log(JSON.stringify({ error: `ledger: ${String(e)}` })); }

for (const sid of sessions) {
  try {
    const r = await snapshot({ session_id: sid, agents: [], apply: !dry });
    console.log(JSON.stringify({
      session: sid.slice(0, 8),
      stragglers: r.stragglers.map((s) => `${s.kind}:${s.pid ?? s.label}`),
      reaped: r.reaped.killed.length,
      survived: r.reaped.survived.length,
    }));
  } catch (e) { console.log(JSON.stringify({ session: sid.slice(0, 8), error: String(e) })); }
}

// Machine-wide dead-session pass: the same tree build with no owning session selects them.
const tree = buildTree({ session: "", claudePid: null, agents: [], procs, now: Date.now(), exclude: selfChain(procs) });
const dead = tree.stragglers.filter((x) => x.kind === "dead-session");
let killed: number[] = [];
if (dead.length && !dry) { try { killed = (await reapTree(tree, ["dead-session"])).killed; } catch (e) { console.log(JSON.stringify({ error: `dead-session reap: ${String(e)}` })); } }
console.log(JSON.stringify({ dead_sessions: [...new Set(dead.map((d) => d.session?.slice(0, 8)))] , dead_pids: dead.map((d) => d.pid), reaped: killed.length, dry }));
