import type { Capabilities, HealthResponse } from "@/types/api";
import { apiFetch, apiJson, readJson } from "@/api/client";
import { USE_MOCKS } from "@/api/config";

export async function checkHealth(): Promise<HealthResponse> {
  const response = await apiFetch("/health");
  return readJson<HealthResponse>(response);
}

export async function getCapabilities(): Promise<Capabilities> {
  return apiJson<Capabilities>("/capabilities");
}

export { USE_MOCKS };
