import type { RunInfo, RunReferencesResponse, RunTraceEntry } from "@/types/api";
import { getRun } from "./api";
import { fetchRunReferences } from "./referencesApi";
import type { ExecutionStep, TurnMeta } from "./chatStore";

export function stepsFromTrace(trace?: RunTraceEntry[] | null): ExecutionStep[] {
  return (trace ?? []).map((entry, index) => {
    const startedAt = entry.at_ms ?? 0;
    if (entry.kind === "agent") {
      return {
        id: `trace-agent-${index}`,
        kind: "agent",
        agent: entry.agent,
        previous: entry.previous,
        status: entry.status === "failed" ? "failed" : "done",
        startedAt,
        endedAt: startedAt,
      };
    }
    const status =
      entry.status === "running" ? "running" : entry.status === "failed" ? "failed" : "done";
    return {
      id: `trace-tool-${index}`,
      kind: "tool",
      agent: entry.agent,
      name: entry.name,
      callId: entry.call_id,
      status,
      startedAt,
      endedAt: status === "running" ? undefined : startedAt + (entry.ms ?? 0),
    };
  });
}

export function metaFromRun(run: RunInfo, references: RunReferencesResponse): TurnMeta {
  const usage = run.usage ?? undefined;
  const status: TurnMeta["status"] =
    run.status === "completed"
      ? "done"
      : run.status === "cancelled"
        ? "aborted"
        : run.status === "failed"
          ? "error"
          : "streaming";
  return {
    runId: run.run_id,
    route: run.route ?? undefined,
    agent: run.agent ?? undefined,
    elapsedMs: run.elapsed_ms ?? undefined,
    usage,
    steps: stepsFromTrace(run.trace),
    references: references.supported ? references.items : undefined,
    referencesSupported: references.supported,
    wikiUpdates: run.wiki_updates?.length ? run.wiki_updates : undefined,
    memoryUpdate: usage?.memory?.update ?? null,
    memoryReadChars: usage?.memory?.read?.chars,
    wikiAutoSave: usage?.memory?.wiki?.auto_save,
    wikiExplicitSave: usage?.memory?.wiki?.explicit_save,
    status,
  };
}

export async function fetchRunMeta(runId: string): Promise<TurnMeta | null> {
  try {
    const [run, references] = await Promise.all([getRun(runId), fetchRunReferences(runId)]);
    return metaFromRun(run, references);
  } catch {
    return null;
  }
}
