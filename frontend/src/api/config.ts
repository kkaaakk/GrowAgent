export const API_BASE = (import.meta.env.VITE_API_BASE_URL || "/api").replace(/\/+$/, "");

export const USE_MOCKS = import.meta.env.VITE_USE_MOCKS === "true";

export const PROXY_AUTH = import.meta.env.VITE_PROXY_AUTH === "true";

const TOKEN_KEY = "growagent.api_token";

/**
 * VITE_API_TOKEN is a local-development convenience only: it is read from
 * import.meta.env.DEV so production builds never bake a shared token or model
 * key into the frontend bundle. In production the token is entered in Settings
 * and kept in this browser's localStorage (see docs/API_INTEGRATION.md).
 */
function envToken(): string {
  return import.meta.env.DEV ? import.meta.env.VITE_API_TOKEN || "" : "";
}

export function getStoredToken(): string {
  try {
    return window.localStorage.getItem(TOKEN_KEY) || "";
  } catch {
    return "";
  }
}

export function setStoredToken(token: string): void {
  try {
    if (token) window.localStorage.setItem(TOKEN_KEY, token);
    else window.localStorage.removeItem(TOKEN_KEY);
  } catch {
    // ignore storage failures (private mode)
  }
}

export function getAuthToken(): string {
  return PROXY_AUTH ? "" : getStoredToken() || envToken();
}

export function hasEnvToken(): boolean {
  return Boolean(envToken());
}

export function apiUrl(path: string): string {
  const normalized = path.startsWith("/") ? path : `/${path}`;
  return `${API_BASE}${normalized}`;
}
