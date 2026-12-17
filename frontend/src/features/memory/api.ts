import type { MemoryFile, MemoryFileName, MemoryFilesResponse } from "@/types/api";
import { apiJson } from "@/api/client";
import { USE_MOCKS } from "@/api/config";
import { CapabilityUnavailableError } from "@/lib/errors";

/**
 * Memory management adapter.
 *
 * The current backend maintains memory/profile.md and memory/progress.md on
 * disk (see src/por/memory.py) but exposes no HTTP route to read, edit or clear
 * them. In live mode every call fails fast with CapabilityUnavailableError and
 * the UI renders a "待联调" state; it never fakes a successful write.
 *
 * The paths below are the proposed contract for the Phase 03 / follow-up
 * backend work and are implemented by the mock server for UI development.
 */
export const MEMORY_API_AVAILABLE = USE_MOCKS;

export const MEMORY_ENDPOINT_PROPOSAL = [
  "GET /memory/files — 返回 profile.md 与 progress.md 内容、版本和更新时间",
  "PUT /memory/files/{profile|progress} — 校验 expected_version 后保存 Markdown 内容",
  "DELETE /memory/files/{profile|progress}?version=... — 清除对应记忆文件",
];

function ensureAvailable() {
  if (!MEMORY_API_AVAILABLE) {
    throw new CapabilityUnavailableError(
      "memory",
      "后端尚未提供 Memory 管理接口，读取与编辑功能待后端补充路由后联调。",
    );
  }
}

export async function listMemoryFiles(): Promise<MemoryFile[]> {
  ensureAvailable();
  const data = await apiJson<MemoryFilesResponse>("/memory/files");
  return data.items;
}

export async function saveMemoryFile(
  name: MemoryFileName,
  content: string,
  expectedVersion: string | null,
): Promise<MemoryFile> {
  ensureAvailable();
  return apiJson<MemoryFile>(`/memory/files/${name}`, {
    method: "PUT",
    body: { content, ...(expectedVersion ? { expected_version: expectedVersion } : {}) },
  });
}

export async function clearMemoryFile(
  name: MemoryFileName,
  version: string | null,
): Promise<MemoryFile> {
  ensureAvailable();
  const query = version ? `?version=${encodeURIComponent(version)}` : "";
  return apiJson<MemoryFile>(`/memory/files/${name}${query}`, { method: "DELETE" });
}
