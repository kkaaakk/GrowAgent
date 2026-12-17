import type {
  WikiDeleteResponse,
  WikiIndexResponse,
  WikiPageListResponse,
  WikiPageReadResponse,
  WikiSaveResponse,
  WikiSettings,
} from "@/types/api";
import { apiJson } from "@/api/client";

export function encodeWikiPath(path: string): string {
  return path
    .split("/")
    .map((segment) => encodeURIComponent(segment))
    .join("/");
}

export async function listWikiPages(): Promise<WikiPageListResponse> {
  return apiJson<WikiPageListResponse>("/wiki/pages");
}

export async function readWikiPage(path: string): Promise<WikiPageReadResponse> {
  return apiJson<WikiPageReadResponse>(`/wiki/pages/${encodeWikiPath(path)}`);
}

export async function saveWikiPage(
  path: string,
  input: { content: string; expectedVersion?: string },
): Promise<WikiSaveResponse> {
  return apiJson<WikiSaveResponse>(`/wiki/pages/${encodeWikiPath(path)}`, {
    method: "PUT",
    body: {
      content: input.content,
      ...(input.expectedVersion ? { expected_version: input.expectedVersion } : {}),
    },
  });
}

export async function deleteWikiPage(
  path: string,
  version: string,
): Promise<WikiDeleteResponse> {
  const query = new URLSearchParams({ version });
  return apiJson<WikiDeleteResponse>(
    `/wiki/pages/${encodeWikiPath(path)}?${query.toString()}`,
    { method: "DELETE" },
  );
}

export async function getWikiIndex(): Promise<WikiIndexResponse> {
  return apiJson<WikiIndexResponse>("/wiki/index");
}

export async function getWikiSettings(): Promise<WikiSettings> {
  return apiJson<WikiSettings>("/wiki/settings");
}

export async function updateWikiSettings(autoSave: boolean): Promise<WikiSettings> {
  return apiJson<WikiSettings>("/wiki/settings", {
    method: "PUT",
    body: { auto_save: autoSave },
  });
}
