import { FREE_TEXT_RED_FLAG_TERMS } from "../../shared/clinical-strings";

export interface DialConfig {
  appProfile: string;
  demoSafeDial: boolean;
}

export function validateSafeDialConfig(appProfile: string, demoSafeDial: boolean) {
  if (demoSafeDial && appProfile !== "demo") {
    throw new Error("DEMO_SAFE_DIAL=1 is strictly prohibited outside APP_PROFILE=demo");
  }
}

export type Phone = "911" | "555-0100";

export function resolveTelAction(phone: Phone, config: DialConfig) {
  validateSafeDialConfig(config.appProfile, config.demoSafeDial);
  return config.demoSafeDial
    ? { kind: "button" as const, message: `Demo safety lock active: ${phone} call intercepted for stage demonstration.` }
    : { kind: "link" as const, href: `tel:${phone}` };
}

function normalize(value: string) {
  return value.normalize("NFKC").toLowerCase().replace(/[\u0027\u2018\u2019\u02bc\u00ad]/gu, "")
    .replace(/[^\p{L}\p{N}\s]/gu, " ").replace(/\s/gu, "");
}

const terms = FREE_TEXT_RED_FLAG_TERMS.map(term => ({ term, needle: normalize(term) }));

export function screenFreeTextRedFlags(input: string) {
  const text = normalize(input);
  const matchedTerms = terms.filter(({ needle }) => text.includes(needle)).map(({ term }) => term);
  return { matched: matchedTerms.length > 0, matchedTerms, openCompanionCircuit: matchedTerms.length > 0 };
}

// Check dynamic gateway text before interpolation. Never display raw gateway errors.
export function isPatientText(value: unknown): value is string {
  if (typeof value !== "string" || !value.trim() || value.length > 1500) return false;
  const text = value.normalize("NFKC").replace(/[\p{Cf}\p{M}]/gu, "");
  const compact = normalize(text);
  return !/dvt|thrombos|embol(?:ism|us|i)|clot|nodule|cyst|mass(?:es)?|tumor|cancer|malignan|lesion|adenoma|adrenal|incidentaloma|carcinoma|hepatocellular|hcc|lirads|metastas/.test(compact)
    && !/\bp[\s.-]*e\b|\btel\s*:|<\s*10\s*ms|\u2014|\u2726/i.test(text)
    && !/offline[ -]safe|zero llm|relay|queued|grade 6|reading grade|copilot|imaging communication|open review gates|bridge:|packet|staged|grounded|servicerequest|medicationrequest|practitionerrole/i.test(text);
}
