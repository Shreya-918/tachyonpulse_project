import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const backend = process.env.PULSE_BACKEND_URL || "http://127.0.0.1:8050";
const backendWs = backend.replace(/^http/, "ws");

export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      "/api": { target: backend, changeOrigin: true },
      "/health": { target: backend, changeOrigin: true },
      "/ws": { target: backendWs, ws: true },
    },
  },
  test: {
    environment: "jsdom",
    globals: false,
    restoreMocks: true,
  },
});
