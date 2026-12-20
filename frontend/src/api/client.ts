import { ApiError, toApiError } from "@/lib/errors";
import { apiUrl, getAuthToken, PROXY_AUTH, USE_MOCKS } from "./config";

export interface ApiRequestInit extends Omit<RequestInit, "body"> {
  body?: BodyInit | Record<string, unknown> | null;
  /** Skip JSON content type (used for FormData). */
  rawBody?: boolean;
}

function isPlainJsonBody(body: unknown): body is Record<string, unknown> {
  return (
    body != null &&
    typeof body === "object" &&
    !(body instanceof FormData) &&
    !(body instanceof Blob) &&
    !(body instanceof URLSearchParams) &&
    !(body instanceof ArrayBuffer)
  );
}

/**
 * Single HTTP entry point. In live mode it talks to the FastAPI backend through
 * the Vite proxy / configured base URL. In mock mode the same paths are served
 * by the in-browser development mock (never used in production builds unless
 * VITE_USE_MOCKS=true is explicitly set at build time).
 */
export async function apiFetch(path: string, init: ApiRequestInit = {}): Promise<Response> {
  const { body, rawBody, headers: rawHeaders, ...rest } = init;
  const headers = new Headers(rawHeaders);
  const token = getAuthToken();
  if (PROXY_AUTH) {
    headers.delete("Authorization");
    headers.set("X-GrowAgent", "1");
  } else if (token && !headers.has("Authorization")) {
    headers.set("Authorization", `Bearer ${token}`);
  }

  let payload: BodyInit | undefined;
  if (body != null) {
    if (isPlainJsonBody(body)) {
      headers.set("Content-Type", "application/json");
      payload = JSON.stringify(body);
    } else {
      payload = body as BodyInit;
    }
  } else if (rawBody) {
    payload = undefined;
  }

  const url = apiUrl(path);

  if (USE_MOCKS) {
    // Dynamic import keeps the dev-only mock out of the production entry chunk.
    const { mockFetch } = await import("./mock/mockServer");
    return mockFetch(path, { ...rest, headers, body: payload ?? undefined });
  }

  let response: Response;
  try {
    response = await fetch(url, { ...rest, headers, body: payload });
  } catch (error) {
    if ((error as Error)?.name === "AbortError") throw error;
    throw new ApiError(0, "无法连接后端服务，请确认服务已启动并检查 API 地址");
  }
  return response;
}

/** Parse a JSON response or throw a friendly ApiError. Returns null for 204/empty. */
export async function readJson<T>(response: Response): Promise<T> {
  if (!response.ok) {
    let payload: unknown = null;
    try {
      const text = await response.text();
      payload = text ? JSON.parse(text) : null;
    } catch {
      payload = null;
    }
    throw toApiError(response.status, payload);
  }
  if (response.status === 204) return undefined as T;
  const text = await response.text();
  if (!text) return undefined as T;
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new ApiError(response.status, "服务端返回了无法解析的数据");
  }
}

export async function apiJson<T>(path: string, init: ApiRequestInit = {}): Promise<T> {
  const response = await apiFetch(path, init);
  return readJson<T>(response);
}

export async function apiVoid(path: string, init: ApiRequestInit = {}): Promise<void> {
  const response = await apiFetch(path, init);
  if (!response.ok) {
    let payload: unknown = null;
    try {
      const text = await response.text();
      payload = text ? JSON.parse(text) : null;
    } catch {
      payload = null;
    }
    throw toApiError(response.status, payload);
  }
}
