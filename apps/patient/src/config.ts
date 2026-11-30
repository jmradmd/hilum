import { validateSafeDialConfig } from "./safety";

type RuntimeConfig = Partial<Record<
  "APP_PROFILE" | "DEMO_MODE" | "DEMO_SAFE_DIAL" | "PUBLIC_PATIENT_BASE_URL", string
>>;
declare global {
  interface Window { __OPENPACS_PATIENT_CONFIG__?: RuntimeConfig }
}

export function readConfig(raw: RuntimeConfig = {}) {
  const appProfile = raw.APP_PROFILE ?? "prod";
  const dial = String(raw.DEMO_SAFE_DIAL ?? "0");
  if (dial !== "0" && dial !== "1") throw new Error("Invalid DEMO_SAFE_DIAL");
  const demoSafeDial = dial === "1";
  validateSafeDialConfig(appProfile, demoSafeDial);
  return { appProfile, demoSafeDial, demoMode: raw.DEMO_MODE ?? "live",
    publicPatientBaseUrl: raw.PUBLIC_PATIENT_BASE_URL ?? "http://localhost:3200",
    standalone: raw.APP_PROFILE === undefined };
}

export type Config = ReturnType<typeof readConfig>;
