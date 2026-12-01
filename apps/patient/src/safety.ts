import { ALL_RED_FLAG_TERMS, EMERGENCY_NUMBER } from "../../shared/clinical-strings";

export interface DialConfig {
  appProfile: string;
  demoSafeDial: boolean;
}

export function validateSafeDialConfig(appProfile: string, demoSafeDial: boolean) {
  if (demoSafeDial && appProfile !== "demo") {
    throw new Error("DEMO_SAFE_DIAL=1 is strictly prohibited outside APP_PROFILE=demo");
  }
}

export const INSTITUTION_PHONE = "555-0100";
export type Phone = string;

// The facility's emergency number from config/institution.yaml ("911": the app is used in the US).
// It depends on where the facility is, not on the patient's language, so Japanese speakers also dial 911.
export function emergencyNumber(): string {
  return EMERGENCY_NUMBER;
}

// Only the facility's emergency number and its own phone may become tel: links.
export const DIALABLE_PHONES: readonly string[] = [EMERGENCY_NUMBER, INSTITUTION_PHONE];

export function resolveTelAction(phone: Phone, config: DialConfig) {
  validateSafeDialConfig(config.appProfile, config.demoSafeDial);
  if (!DIALABLE_PHONES.includes(phone)) throw new Error("Phone number is not in the approved clinical library");
  return config.demoSafeDial
    ? { kind: "button" as const, message: `Demo safety lock active: ${phone} call intercepted for stage demonstration.` }
    : { kind: "link" as const, href: `tel:${phone}` };
}

// Same folding as hilum/protocol/locales.py normalize_for_screen: NFKD after NFKC, so accents and
// other combining marks fall out with the punctuation below ("coracao" matches "coração").
function normalize(value: string) {
  return value.normalize("NFKC").toLowerCase().normalize("NFKD").replace(/[\u0027\u2018\u2019\u02bc\u00ad]/gu, "")
    .replace(/[^\p{L}\p{N}\s]/gu, " ").replace(/\s/gu, "");
}

// English terms plus every enabled, clinically approved locale pack (see config/question-library/locales).
const terms = ALL_RED_FLAG_TERMS.map(term => ({ term, needle: normalize(term) }));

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
  return !/dvt|thrombos|embol(?:ism|us|i)|clot|nodule/.test(compact)
    && !/\bp[\s.-]*e\b|\btel\s*:|<\s*10\s*ms|\u2014|\u2726/i.test(text)
    && !/offline[ -]safe|zero llm|relay|queued|grade 6|reading grade|copilot|imaging communication|open review gates|bridge:|packet|staged|grounded|servicerequest|medicationrequest|practitionerrole/i.test(text);
}
