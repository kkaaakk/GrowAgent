import { afterEach, expect, it, vi } from "vitest";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.resetModules();
});

it("leaves authentication to the proxy even with a stale local token", async () => {
  vi.stubEnv("VITE_PROXY_AUTH", "true");
  vi.stubEnv("VITE_USE_MOCKS", "false");
  vi.stubEnv("VITE_API_BASE_URL", "/api");
  vi.stubGlobal("window", { localStorage: { getItem: () => "old-browser-token" } });
  const fetch = vi.fn(async (_url: string, _init: RequestInit) => new Response());
  vi.stubGlobal("fetch", fetch);
  const { apiFetch } = await import("./client");
  await apiFetch("/chat", { method: "POST", headers: { Authorization: "Bearer stale" } });
  const [url, init] = fetch.mock.calls[0];
  const headers = new Headers(init.headers);
  expect(url).toBe("/api/chat");
  expect(headers.has("Authorization")).toBe(false);
  expect(headers.get("X-GrowAgent")).toBe("1");
});
