import type { ReferenceItem } from "@/types/api";
import { apiJson } from "@/api/client";
import { USE_MOCKS } from "@/api/config";

export interface RunReferencesResponse {
  run_id: string;
  supported: boolean;
  items: ReferenceItem[];
}

/**
 * Reference details for a finished Run.
 *
 * The current backend persists full evidence records in PostgreSQL
 * (por_app.growth_evidence) but does not expose an HTTP endpoint yet, and the
 * SSE `tool` event only carries agent/name/status/call_id. In live mode we
 * therefore report `supported: false` and the UI shows the real tool-call trace
 * with a pending-integration note instead of fabricating citations.
 */
export async function fetchRunReferences(runId: string): Promise<RunReferencesResponse> {
  if (!USE_MOCKS) {
    return { run_id: runId, supported: false, items: [] };
  }
  try {
    const data = await apiJson<RunReferencesResponse>(
      `/runs/${encodeURIComponent(runId)}/references`,
    );
    return data;
  } catch {
    return { run_id: runId, supported: false, items: [] };
  }
}
