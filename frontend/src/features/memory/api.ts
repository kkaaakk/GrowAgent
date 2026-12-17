import type { MemoryFile, MemoryFileName, MemoryFilesResponse } from "@/types/api";
import { apiJson } from "@/api/client";

export async function listMemoryFiles(): Promise<MemoryFile[]> {
  const data = await apiJson<MemoryFilesResponse>("/memory/files");
  return data.items;
}

export async function saveMemoryFile(
  name: MemoryFileName,
  content: string,
  expectedVersion: string | null,
): Promise<MemoryFile> {
  return apiJson<MemoryFile>(`/memory/files/${name}`, {
    method: "PUT",
    body: { content, ...(expectedVersion ? { expected_version: expectedVersion } : {}) },
  });
}

export async function clearMemoryFile(
  name: MemoryFileName,
  version: string | null,
): Promise<MemoryFile> {
  const query = version ? `?version=${encodeURIComponent(version)}` : "";
  return apiJson<MemoryFile>(`/memory/files/${name}${query}`, { method: "DELETE" });
}
