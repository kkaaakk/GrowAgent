export const API_BASE = (import.meta.env.VITE_API_BASE_URL || "/api").replace(/\/+$/, "");

export const USE_MOCKS = import.meta.env.VITE_USE_MOCKS === "true";

const TOKEN_KEY = "growagent.api_token";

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
  return getStoredToken() || import.meta.env.VITE_API_TOKEN || "";
}

export function hasEnvToken(): boolean {
  return Boolean(import.meta.env.VITE_API_TOKEN);
}

export function apiUrl(path: string): string {
  const normalized = path.startsWith("/") ? path : `/${path}`;
  return `${API_BASE}${normalized}`;
}
