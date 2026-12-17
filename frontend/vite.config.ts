import path from "node:path";
import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "");
  const proxyTarget = env.VITE_PROXY_TARGET || "http://127.0.0.1:8000";
  const useMocks = env.VITE_USE_MOCKS === "true";

  return {
    // Separate dependency cache for mock mode so switching modes never
    // triggers a bulk optimizer re-bundle of the live-mode cache.
    cacheDir: useMocks ? "node_modules/.vite-mock" : "node_modules/.vite",
    plugins: [react()],
    resolve: {
      alias: { "@": path.resolve(__dirname, "./src") },
    },
    server: {
      port: 5173,
      host: "127.0.0.1",
      proxy: {
        "/api": {
          target: proxyTarget,
          changeOrigin: true,
          rewrite: (p) => p.replace(/^\/api/, ""),
        },
      },
    },
    preview: {
      port: 4173,
      host: "127.0.0.1",
    },
    test: {
      environment: "node",
      include: ["src/**/*.test.ts"],
    },
  };
});
