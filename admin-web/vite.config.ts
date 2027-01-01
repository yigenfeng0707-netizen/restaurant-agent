/// <reference types="vitest/config" />
import react from "@vitejs/plugin-react";
import { loadEnv } from "vite";
import { defineConfig } from "vitest/config";

// 模式 A（同域路径）：base=/admin/（默认）
// 模式 B（跨域，admin.<domain> 独立托管）：构建期注入 VITE_BASE=/ + VITE_API_BASE=https://api.<domain>
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, ".", "VITE_");
  return {
    base: env.VITE_BASE || "/admin/",
    plugins: [react()],
    server: {
      port: 5173,
      proxy: {
        "/api": { target: "http://localhost:8000", changeOrigin: false },
      },
    },
    build: {
      outDir: "dist",
      sourcemap: false,
    },
    test: {
      environment: "jsdom",
      globals: true,
      setupFiles: ["./tests/setup.ts"],
      css: false,
    },
  };
});
