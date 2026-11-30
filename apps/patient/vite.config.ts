import { defineConfig } from "vite";

export default defineConfig({
  build: { rolldownOptions: { output: { charset: "ascii" } } },
  server: { port: 3200, strictPort: true, fs: { allow: [".."] } }
});
