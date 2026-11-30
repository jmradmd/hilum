import { readdir, readFile, writeFile } from "node:fs/promises";

const output = new URL("../dist/", import.meta.url);
// TypeScript rewrites relative .ts imports in JavaScript output only.
for (const file of await readdir(output)) {
  if (!file.endsWith(".d.ts")) continue;
  const declaration = new URL(file, output);
  const source = await readFile(declaration, "utf8");
  const rewritten = source.replace(/(\bfrom "\.\/[^"]+)\.ts(")/g, "$1.js$2");
  if (rewritten !== source) await writeFile(declaration, rewritten);
}
