/** Shared TypeScript contracts mirroring the real GrowAgent backend responses. */

export interface HealthResponse {
  status: string;
}

export interface SessionItem {
  session_id: string;
  created_at?: string;
}

export interface ChatMessage {
  role: "user" | "assistant";
  content: string;
}

export type RouteName = "learning" | "career" | "manager";

export type ReceiptStatus = "admitted" | "returned" | "failed" | "unconfirmed";

export interface UsageReceipt {
  kind: "model" | "tool";
  component: string;
  status: ReceiptStatus;
  call_id?: string;
  search?: boolean;
  ms?: number;
  input_tokens?: number;
  output_tokens?: number;
  total_tokens?: number;
  http_status?: number;
}

export interface MemoryUpdateStats {
  status?: "updated" | "deleted" | "unchanged";
  profile_chars?: number;
  progress_chars?: number;
  calls?: number;
  deleted_lines?: number;
  ms?: number;
  error?: string;
}

export interface MemoryUsageStats {
  read?: { chars?: number; error?: string };
  wiki?: { auto_save: boolean; explicit_save: boolean };
  update?: MemoryUpdateStats;
}

export interface UsageInfo {
  model_calls: number;
  tool_calls: number;
  search_calls: number;
  input_tokens: number | null;
  output_tokens: number | null;
  total_tokens: number | null;
  unknown_model_usage: number;
  receipts: UsageReceipt[];
  memory?: MemoryUsageStats;
}

export interface ChatResult {
  run_id: string;
  session_id: string;
  status: "completed";
  route: RouteName | string;
  agent: string;
  usage: UsageInfo;
  elapsed_ms: number;
  answer: string;
}

export interface ChatStreamStart {
  run_id: string;
  session_id: string;
}

export interface ChatStreamAgent {
  agent: string;
  previous?: string;
}

export type ToolEventStatus = "started" | "returned" | "failed";

export interface ChatStreamTool {
  agent: string;
  name: string;
  status: ToolEventStatus;
  call_id: string;
}

export interface ChatStreamDelta {
  text: string;
}

export interface ChatStreamError {
  run_id?: string;
  error: string;
  usage?: UsageInfo;
}

export interface RunInfo {
  run_id: string;
  session_id: string;
  request_id?: string;
  status: string;
  route: string | null;
  agent: string | null;
  usage: UsageInfo | null;
  elapsed_ms: number | null;
  created_at?: string;
}

/* ----------------------------- Documents ----------------------------- */

export type DocumentStatus = "pending" | "processing" | "ready" | "failed";

export interface KnowledgeDocument {
  document_id: string;
  user_id?: string;
  title: string;
  category?: string | null;
  organization?: string | null;
  data_origin?: string | null;
  file_name: string;
  file_type: string;
  file_size: number;
  storage_path?: string;
  sha256?: string;
  processing_status: DocumentStatus;
  processing_error: string | null;
  chunk_count: number;
  indexed_at: string | null;
  parsed_text?: string;
  metadata?: Record<string, unknown>;
  source_url?: string | null;
  is_seed?: boolean;
  created_at: string;
  updated_at: string;
}

export interface DocumentListResponse {
  items: KnowledgeDocument[];
  total: number;
  page: number;
  page_size: number;
}

export interface DocumentStatusResponse {
  document_id: string;
  status: DocumentStatus;
  error: string | null;
  chunk_count: number;
  indexed_at: string | null;
  updated_at: string;
}

export interface UploadDocumentResponse {
  document_id: string;
  duplicate: boolean;
  document: KnowledgeDocument;
}

/* -------------------------------- Wiki -------------------------------- */

export interface WikiPageSummary {
  path: string;
  title: string;
  summary: string;
  tags: string[];
  updated_at: string;
  created_at: string | null;
  size: number;
  valid: boolean;
}

export interface WikiPageListResponse {
  items: WikiPageSummary[];
  total: number;
}

export interface WikiSource {
  session_id?: string;
  run_id?: string;
  document_id?: string;
  chunk_id?: string;
  locator?: string;
}

export interface WikiPageMetadata {
  title: string;
  summary: string;
  tags: string[];
  created_at: string | null;
  updated_at: string | null;
  sources: WikiSource[];
}

export interface WikiPageReadResponse {
  path: string;
  content: string;
  version: string;
  size: number;
  offset?: number;
  total_chars?: number;
  next_offset?: number | null;
  metadata: WikiPageMetadata;
}

export interface WikiIndexResult {
  pages: number;
  version: string;
  invalid: string[];
}

export interface WikiSaveResponse {
  path: string;
  version: string;
  size: number;
  index: WikiIndexResult;
}

export interface WikiDeleteResponse {
  path: string;
  deleted: boolean;
  index: WikiIndexResult;
}

export interface WikiIndexResponse {
  path?: string;
  content: string;
  version: string;
}

export interface WikiSettings {
  wiki_auto_save: boolean;
}

/* ------------------------------- Memory ------------------------------- */

export type MemoryFileName = "profile" | "progress";

export interface MemoryFile {
  name: MemoryFileName;
  label: string;
  fileName: string;
  content: string;
  version: string | null;
  updated_at?: string | null;
}

export interface MemoryFilesResponse {
  items: MemoryFile[];
}

/* ---------------------------- Mock reference --------------------------- */

export interface ReferenceItem {
  id: string;
  kind: "personal" | "web" | "tool";
  title: string;
  snippet: string;
  locator?: string;
  url?: string;
  document_id?: string;
  tool_name?: string;
  status?: string;
  score?: number;
  mock?: boolean;
}
