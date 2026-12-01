import type { Message } from "./api";

// Design decision B (2026-12-01): patient free text in a language other than English is NOT
// machine-translated for the care team. The clinician is told a qualified medical interpreter is
// needed instead (US language-access rules such as Section 1557). The text itself is not shown here.
const NON_LATIN_LETTER = /(?=\p{L})\P{Script=Latin}/u;

export function hasNonLatinLetters(text: unknown): boolean {
  return typeof text === "string" && NON_LATIN_LETTER.test(text);
}

// Patient or proxy free text (symptom reports, answers) that the English-speaking team cannot read:
// sent from a phone set to another language (covers Latin-script languages such as French), or
// written in a non-Latin script (covers text typed on a phone left in English).
export function needsInterpreter(events: readonly Message[]): boolean {
  return events.some((m) => {
    const body = m.body as { text?: unknown; locale?: unknown };
    return ["symptom_report", "answer"].includes(m.type) &&
      ["patient", "patient_proxy"].includes(m.sender?.role) &&
      typeof body.text === "string" && body.text.trim() !== "" &&
      ((typeof body.locale === "string" && body.locale !== "en") || hasNonLatinLetters(body.text));
  });
}

export const INTERPRETER_NOTICE =
  "Patient wrote in a language other than English · Arrange a qualified medical interpreter (no machine translation)";
