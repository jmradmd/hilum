import { defineConfig } from "vite";

export default defineConfig({
  resolve: { dedupe: ["react", "react-dom"] },
  server: { port: 3100, strictPort: true, fs: { allow: [".."] } },
});
