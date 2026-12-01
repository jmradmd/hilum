import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import ts from "typescript";

globalThis.window = {
  __OPENPACS_CLINICIAN_CONFIG__: {
    APP_PROFILE: "demo",
    DEMO_MODE: "live",
    PUBLIC_PATIENT_BASE_URL: "http://127.0.0.1:3200",
  },
  location: new URL("http://127.0.0.1:3100/"),
};

const src = new URL("../src/", import.meta.url).href;
const shared = new URL("../../shared/", import.meta.url).href;

// Resolve the app's bundler-style imports and compile syntax Node cannot strip.
export function registerAppHooks(aliases = {}) {
  return registerHooks({
    resolve(specifier, context, nextResolve) {
      const parent = context.parentURL;
      if (parent?.startsWith(src) || parent?.startsWith(shared)) {
        if (Object.hasOwn(aliases, specifier)) return nextResolve(aliases[specifier], context);
        if (parent.startsWith(shared) && (specifier === "react" || specifier === "react/jsx-runtime")) {
          return nextResolve(specifier, { ...context, parentURL: import.meta.url });
        }
        if (specifier.startsWith(".")) {
          for (const suffix of [".ts", ".tsx", "/index.ts"]) {
            const candidate = new URL(specifier + suffix, parent);
            if (existsSync(candidate)) return nextResolve(candidate.href, context);
          }
        }
      }
      return nextResolve(specifier, context);
    },
    load(url, context, nextLoad) {
      if (url === src + "api.ts" || ((url.startsWith(src) || url.startsWith(shared)) && url.endsWith(".tsx"))) {
        const { outputText } = ts.transpileModule(readFileSync(new URL(url), "utf8"), {
          compilerOptions: {
            target: ts.ScriptTarget.ES2022,
            module: ts.ModuleKind.ESNext,
            jsx: ts.JsxEmit.ReactJSX,
          },
        });
        return { format: "module", source: outputText, shortCircuit: true };
      }
      return nextLoad(url, context);
    },
  });
}
