import type {
  DocumentListResponse,
  DocumentStatusResponse,
  KnowledgeDocument,
  UploadDocumentResponse,
} from "@/types/api";
import { apiFetch, apiJson, apiVoid } from "@/api/client";
import { toApiError } from "@/lib/errors";

export interface ListDocumentsParams {
  title?: string;
  page?: number;
  pageSize?: number;
}

export async function listDocuments(params: ListDocumentsParams = {}): Promise<DocumentListResponse> {
  const query = new URLSearchParams();
  if (params.title?.trim()) query.set("title", params.title.trim());
  query.set("page", String(params.page ?? 1));
  query.set("page_size", String(params.pageSize ?? 50));
  return apiJson<DocumentListResponse>(`/knowledge/documents?${query.toString()}`);
}

export async function uploadDocument(file: File, title?: string): Promise<UploadDocumentResponse> {
  const form = new FormData();
  form.append("file", file, file.name);
  if (title?.trim()) form.append("title", title.trim());
  return apiJson<UploadDocumentResponse>("/knowledge/documents", {
    method: "POST",
    body: form,
  });
}

export async function getDocument(documentId: string): Promise<KnowledgeDocument> {
  return apiJson<KnowledgeDocument>(
    `/knowledge/documents/${encodeURIComponent(documentId)}`,
  );
}

export async function getDocumentStatus(documentId: string): Promise<DocumentStatusResponse> {
  return apiJson<DocumentStatusResponse>(
    `/knowledge/documents/${encodeURIComponent(documentId)}/status`,
  );
}

export async function reprocessDocument(documentId: string): Promise<KnowledgeDocument> {
  return apiJson<KnowledgeDocument>(
    `/knowledge/documents/${encodeURIComponent(documentId)}/reprocess`,
    { method: "POST" },
  );
}

export async function deleteDocument(documentId: string): Promise<void> {
  return apiVoid(`/knowledge/documents/${encodeURIComponent(documentId)}`, {
    method: "DELETE",
  });
}

export interface DocumentFilePayload {
  blob: Blob;
  contentType: string;
  fileName: string;
  text?: string;
}

export async function fetchDocumentFile(documentId: string): Promise<DocumentFilePayload> {
  const response = await apiFetch(`/knowledge/documents/${encodeURIComponent(documentId)}/file`);
  if (!response.ok) {
    let payload: unknown = null;
    try {
      const raw = await response.text();
      payload = raw ? JSON.parse(raw) : null;
    } catch {
      payload = null;
    }
    throw toApiError(response.status, payload);
  }
  const contentType = response.headers.get("Content-Type") || "application/octet-stream";
  const disposition = response.headers.get("Content-Disposition") || "";
  const match = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
  const fileName = match ? decodeURIComponent(match[1]) : "download";
  const blob = await response.blob();
  const isText =
    contentType.startsWith("text/") ||
    contentType.includes("json") ||
    contentType.includes("markdown");
  const text = isText ? await blob.text() : undefined;
  return { blob, contentType, fileName, text };
}

export function isTextPreviewable(doc: Pick<KnowledgeDocument, "file_type">): boolean {
  return ["md", "markdown", "txt", "text", "json", "csv"].includes(
    doc.file_type.toLowerCase(),
  );
}

export function isImagePreviewable(doc: Pick<KnowledgeDocument, "file_type">): boolean {
  return ["png", "jpg", "jpeg", "webp", "gif"].includes(doc.file_type.toLowerCase());
}

export function isPdf(doc: Pick<KnowledgeDocument, "file_type">): boolean {
  return doc.file_type.toLowerCase() === "pdf";
}
