import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The Cori API (uvicorn cori.api.main:app --port 8000) serves the data. In development Vite proxies
// to it; the production build is served by the API itself at /console.
const API = process.env.CORI_API ?? "http://localhost:8000";

export default defineConfig(({ command }) => ({
  base: command === "build" ? "/console/" : "/",
  plugins: [react()],
  server: {
    port: 5173,
    proxy: Object.fromEntries(["/cori", "/documents", "/reviews", "/health"].map((p) => [p, API])),
  },
}));
