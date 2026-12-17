import type { HealthResponse } from "@/types/api";
import { apiFetch, readJson } from "@/api/client";
import { USE_MOCKS } from "@/api/config";

export async function checkHealth(): Promise<HealthResponse> {
  const response = await apiFetch("/health");
  return readJson<HealthResponse>(response);
}

export { USE_MOCKS };
