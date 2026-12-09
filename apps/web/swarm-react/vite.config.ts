import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  base: "/swarm-next/",
  build: { outDir: "dist", emptyOutDir: true },
});
